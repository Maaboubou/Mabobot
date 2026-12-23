# Adapted from StudioWright 0.2.13 (MIT). See LICENSE.
"""Drive one Flow project tab through its own UI and read the replies it receives.

Everything here is something a person could do in the page: click, type, choose a file.
Requests are never intercepted or changed; replies are only read, through passive
listeners, to learn ids, signed URLs and status.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import CDPSession, FileChooser, Locator, Page

from . import batchexecute as be
from . import replies
from . import selectors as s
from .options import VideoOptions, count_pattern, duration_pattern


log = logging.getLogger("studiowright.flow")

FLOW_ROOT = "https://flow.google.com/"

UPLOAD_RPC = "maseQ"
VIDEO_SUBMIT_RPCS = ("YhhmEf", "eb1hJf", "MZZa6b", "nprQif")
VIDEO_STATUS_RPCS = ("jwpduf", "as29s")
UNUSUAL = "UNUSUAL_ACTIVITY"


class FlowError(RuntimeError):
    """Flow did not do what was asked."""


class UnusualActivity(FlowError):
    """Flow refused with an unusual-activity error; the profile must cool down."""


class GenerationRefused(FlowError):
    """Flow refused the generation, e.g. for its content policy."""


@dataclass(frozen=True)
class VideoClip:
    media_id: str
    url: str
    poster_url: str | None
    workflow_id: str | None = None


#: The text of failed tiles (Flow writes its reason there), newest first.
SCROLL_TOP_JS = "(sel) => { const g = document.querySelector(sel); if (g) g.scrollTop = 0; }"
FAILED_TILES_JS = r"""
() => [...document.querySelectorAll('mat-icon')]
  .filter((icon) => ['warning', 'warning_amber', 'error', 'error_outline', 'report']
    .includes(icon.textContent.trim()))
  .map((icon) => {
    let card = icon.closest('flow-video-tile, flow-image-tile') || icon.parentElement;
    for (let i = 0; i < 4 && card && card.textContent.trim().length < 40; i++) {
      card = card.parentElement;
    }
    const copy = card.cloneNode(true);
    copy.querySelectorAll('mat-icon, button').forEach((e) => e.remove());
    return copy.textContent.replace(/\s+/g, ' ').trim();
  })
  .filter(Boolean)
"""


def _rpcs(url: str) -> list[str]:
    """The RPC ids a batchexecute request carries; one request can carry several."""
    if not url.startswith(FLOW_ROOT) or "batchexecute" not in url:
        return []
    ids = parse_qs(urlsplit(url).query).get("rpcids", [""])[0]
    return [rpc for rpc in ids.split(",") if rpc]


@dataclass
class _Reply:
    rpcs: list[str]
    status: int
    chunks: list[bytes] = field(default_factory=list)
    streaming: bool = False
    stream: asyncio.Future[None] | None = None


class ReplyWatch:
    """Collect the bodies of selected batchexecute replies while it is attached to a page.

    Replies are read through a DevTools session of its own that streams each reply's data
    as it arrives. Flow's page cancels some replies once it has read them (a project's media
    list, at times an image reply), and Chrome keeps no body for a cancelled request; read
    the usual way, such a reply looks as if it never came. Requests are never intercepted
    or changed. ``unreadable`` lists wanted replies whose body was lost all the same.
    """

    def __init__(self, page: Page, rpcs: Sequence[str] | None) -> None:
        self.page = page
        #: None means every batchexecute reply.
        self.rpcs = set(rpcs) if rpcs is not None else None
        self.bodies: list[tuple[str, int, str]] = []
        self.unreadable: list[str] = []
        self.changed = asyncio.Event()
        self._cdp: CDPSession | None = None
        self._replies: dict[str, _Reply] = {}
        self._tasks: list[asyncio.Future[None]] = []

    def _wanted(self, rpc: str) -> bool:
        return self.rpcs is None or rpc in self.rpcs

    def _on_response(self, event: dict[str, Any]) -> None:
        rpcs = [rpc for rpc in _rpcs(event["response"]["url"]) if self._wanted(rpc)]
        if not rpcs:
            return
        reply = _Reply(rpcs, event["response"]["status"])
        reply.stream = asyncio.ensure_future(self._stream(event["requestId"], reply))
        self._replies[event["requestId"]] = reply

    async def _stream(self, request_id: str, reply: _Reply) -> None:
        assert self._cdp is not None
        try:
            started = await self._cdp.send("Network.streamResourceContent", {"requestId": request_id})
        except Exception:  # already finished (its body is kept), or an older Chrome
            return
        reply.chunks.insert(0, base64.b64decode(started.get("bufferedData", "")))
        reply.streaming = True

    def _on_data(self, event: dict[str, Any]) -> None:
        reply = self._replies.get(event["requestId"])
        if reply is not None and event.get("data"):
            reply.chunks.append(base64.b64decode(event["data"]))

    def _on_end(self, event: dict[str, Any], finished: bool) -> None:
        reply = self._replies.pop(event["requestId"], None)
        if reply is not None:
            read = self._read(event["requestId"], reply, finished)
            self._tasks.append(asyncio.ensure_future(read))

    async def _read(self, request_id: str, reply: _Reply, finished: bool) -> None:
        assert self._cdp is not None
        if reply.stream is not None:
            await reply.stream
        text: str | None = None
        if reply.streaming:
            text = b"".join(reply.chunks).decode("utf-8", "replace")
        elif finished:
            try:
                body = await self._cdp.send("Network.getResponseBody", {"requestId": request_id})
                text = body["body"]
                if body["base64Encoded"]:
                    text = base64.b64decode(text).decode("utf-8", "replace")
            except Exception as exc:
                log.info("reply %s could not be read: %s", ",".join(reply.rpcs), exc)
        if text is None:
            self.unreadable.extend(reply.rpcs)
        else:
            self.bodies.extend((rpc, reply.status, text) for rpc in reply.rpcs)
        self.changed.set()

    async def __aenter__(self) -> ReplyWatch:
        self._cdp = await self.page.context.new_cdp_session(self.page)
        self._cdp.on("Network.responseReceived", self._on_response)
        self._cdp.on("Network.dataReceived", self._on_data)
        self._cdp.on("Network.loadingFinished", lambda event: self._on_end(event, True))
        self._cdp.on("Network.loadingFailed", lambda event: self._on_end(event, False))
        await self._cdp.send("Network.enable")
        return self

    async def __aexit__(self, *_: object) -> None:
        # Replies that already ended are read before the session goes.
        pending = [task for task in self._tasks if not task.done()]
        if pending:
            await asyncio.wait(pending, timeout=5)
        if self._cdp is not None:
            with contextlib.suppress(Exception):
                await self._cdp.detach()

    async def wait(self, timeout_s: float) -> bool:
        """Wait for the next reply; False on timeout."""
        self.changed.clear()
        try:
            await asyncio.wait_for(self.changed.wait(), timeout=timeout_s)
        except TimeoutError:
            return False
        return True


class FlowPage:
    def __init__(self, page: Page, project_id: str) -> None:
        self.page = page
        self.project_id = project_id
        self.names: dict[str, str] = {}
        self.direct_icon: str | None = None

        #: Flow's credit balance after the last video submit, when its reply says.
        self.credits_left: int | None = None

    @property
    def url(self) -> str:
        return f"{FLOW_ROOT}project/{self.project_id}"

    async def ready(self, timeout_s: float = 30) -> None:
        await self._wait_for_editor(timeout_s)
        await self.clear_blockers()

    async def _wait_for_editor(self, timeout_s: float) -> None:
        """New projects expose direct commands in chat. Older ones have a mode toggle."""
        ready = self.page.locator(f"{s.READY}, {s.DIRECT_EDITOR}").first
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if await ready.is_visible():
                return
            for selector in (s.AGENT_PANEL_CLOSE, s.AGENT_CHIP_ON):
                button = self.page.locator(selector).first
                if await button.count() and await button.is_visible():
                    await button.click()
                    await self.page.wait_for_timeout(500)
            await self.page.wait_for_timeout(500)

        raise FlowError("the Flow project did not become ready")

    async def clear_blockers(self) -> None:
        for selector in (s.COOKIE_REJECT, s.DIALOG_CLOSE):
            button = self.page.locator(selector).first
            if await button.count() and await button.is_visible():
                await button.click()
                await self.page.wait_for_timeout(300)

    async def reload(self) -> None:
        await self.page.goto(self.url + "?hl=en", wait_until="domcontentloaded")
        await self.ready()

    async def attachments(self) -> int:
        return await self.page.locator(s.BOUND_CHIP).count() + await self.page.locator(s.MENTION_CHIP).count()

    async def reset(self) -> None:
        """Close popups and empty the prompt box: text and every attached reference."""
        await self.page.keyboard.press("Escape")
        clear = self.page.locator(s.BOX_CLEAR).first
        if await clear.count() and await clear.is_visible():
            await clear.click()
        deadline = time.monotonic() + 3
        while await self.attachments() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if await self.attachments():
            await self.reload()

    # --- settings ---------------------------------------------------------------------

    async def _select_direct_command(self, options: VideoOptions) -> None:
        editor = self.page.locator(s.DIRECT_EDITOR).first
        if not await editor.is_visible():
            self.direct_icon = None
            return
        # In the direct composer, /video accepts both text and ingredients.
        # Only explicit start/end frames use /animate.
        command, self.direct_icon = (
            ("/animate", "motion_blur") if options.start_frame else ("/video", "videocam")
        )
        chip = self.page.locator(s.DIRECT_CHIP + s.icon(self.direct_icon))
        if await chip.is_visible():
            return
        if await self.page.locator(s.DIRECT_CHIP).count() or (await editor.inner_text()).strip():
            raise FlowError("Flow direct command conflicts with an existing draft")
        await editor.click()
        await self.page.keyboard.press("/")
        await self.page.get_by_text(command, exact=True).click(timeout=5000)
        await chip.wait_for(state="visible", timeout=5000)

    async def _check_direct_command(self) -> None:
        if self.direct_icon and not await self.page.locator(s.DIRECT_CHIP + s.icon(self.direct_icon)).is_visible():
            raise FlowError("Flow direct command changed")

    async def _settings_pane(self) -> Locator:
        pane = self.page.locator(s.SETTINGS_PANE)
        for _ in range(4):
            if await pane.count():
                return pane.first
            await self.page.mouse.move(5, 5)
            await self.page.locator(s.READY).first.click()
            try:
                await pane.first.wait_for(state="visible", timeout=1500)
            except Exception:
                await self.page.wait_for_timeout(300)
        await pane.first.wait_for(state="visible", timeout=3000)
        return pane.first

    async def _radio(
        self, pane: Locator, *, icon: str | None = None, text: str | re.Pattern[str] | None = None
    ) -> None:
        radios = pane.locator(s.RADIO)
        target = (
            radios.filter(has=self.page.locator(f"mat-icon:text-is('{icon}')"))
            if icon
            else radios.filter(has_text=text)
        )
        if not await target.count():
            raise FlowError(f"Flow offers no option {icon or text!r} here")
        radio = target.first
        if await radio.get_attribute("aria-checked") != "true":
            await radio.click()
            await self.page.wait_for_timeout(150)

    async def _model(self, pane: Locator, label: str) -> None:
        button = pane.locator(s.MODEL_MENU_BUTTON).first
        current = " ".join((await button.inner_text()).replace("arrow_drop_down", "").split())
        if current.endswith(label):
            return
        await button.click()
        # The name has its own element; a caption after it ("removed on 5 Dec") means the
        # entry's whole text no longer ends with the name. Older menus have no such element.
        entries = self.page.locator(s.MENU_ITEM)
        exact = re.compile(rf"^\s*{re.escape(label)}\s*$")
        item = entries.filter(has=self.page.locator(s.MODEL_LABEL).filter(has_text=exact)).or_(
            entries.filter(has_text=re.compile(re.escape(label) + r"\s*$"))
        )
        try:
            await item.first.wait_for(state="visible", timeout=5000)
        except Exception as exc:
            await self.page.keyboard.press("Escape")
            raise FlowError(f"the model {label!r} is not offered on this account") from exc
        await item.first.click()
        await self.page.wait_for_timeout(200)

    async def _duration(self, pane: Locator, seconds: int) -> None:
        """Pick the clip length: a radio (Omni 1.1) or the slider (Omni 1.2, 3-15 s)."""
        if await pane.locator(s.RADIO).filter(has_text=duration_pattern(seconds)).count():
            await self._radio(pane, text=duration_pattern(seconds))
            return
        slider = pane.locator(s.DURATION_SLIDER).first
        if not await slider.count():
            raise FlowError(f"Flow offers no {seconds} s duration here")
        shown = pane.locator(s.DURATION_VALUE).first

        async def current() -> int:
            match = re.match(r"\s*(\d+)", await shown.inner_text())
            if match is None:
                raise FlowError("the duration slider shows no length")
            return int(match.group(1))

        await slider.focus()
        for _ in range(32):
            now = await current()
            if now == seconds:
                return
            await slider.press("ArrowRight" if now < seconds else "ArrowLeft")
            await self.page.wait_for_timeout(80)
            if await current() == now:
                raise FlowError(f"Flow offers no {seconds} s clip; the slider stops at {now} s")
        raise FlowError(f"could not set the clip length to {seconds} s")

    async def apply_video_options(self, options: VideoOptions) -> int | None:
        """Set every video option; returns the credit price the pane shows, if readable."""
        await self._select_direct_command(options)
        pane = await self._settings_pane()
        if not self.direct_icon:
            await self._radio(pane, icon=s.MODE_VIDEO)
            await self._radio(pane, icon=options.mode.icon)
        await self._model(pane, options.model.label)
        await self._radio(pane, icon=options.aspect.icon)
        if options.resolution:
            await self._radio(pane, text=options.resolution)
        if options.duration:
            await self._duration(pane, options.duration)
        await self._radio(pane, text=count_pattern(options.count))
        await self.page.wait_for_timeout(200)
        price = await self._checked_price(pane, options)
        await self.page.keyboard.press("Escape")
        await self.page.wait_for_timeout(250)
        return price

    async def _checked_price(self, pane: Locator, options: VideoOptions) -> int | None:
        """Read the live quote only for the requested model, duration and single output."""
        text = await pane.locator(s.MODEL_MENU_BUTTON).first.inner_text()
        if not " ".join(text.replace("arrow_drop_down", "").split()).endswith(options.model.label):
            raise FlowError("Flow switched models")
        selected = await pane.locator(s.RADIO + '[aria-checked="true"]').all_inner_texts()
        values = {line.strip() for item in selected for line in item.splitlines()}
        required = {options.aspect.icon, f"x{options.count}"}
        if self.direct_icon:
            await self._check_direct_command()
        else:
            required.update((s.MODE_VIDEO, options.mode.icon))
        if not required <= values:
            raise FlowError("Flow changed the mode, aspect or number of videos")
        if options.resolution and options.resolution not in values:
            raise FlowError("Flow changed the video resolution")
        if options.duration:
            shown = pane.locator(s.DURATION_VALUE).first
            durations = [await shown.inner_text()] if await shown.count() else selected
            if not any(duration_pattern(options.duration).match(value) for value in durations):
                raise FlowError("Flow changed the clip length")
        return credit_price(await pane.inner_text())

    async def reference_price(self, options: VideoOptions) -> int | None:
        """Recheck the live quote after the last reference is attached."""
        pane = await self._settings_pane()
        try:
            return await self._checked_price(pane, options)
        finally:
            await self.page.keyboard.press("Escape")

    async def _open_file_chooser(self) -> FileChooser:
        """Ctrl+U opens the upload chooser, but not while the prompt box has focus (there it
        means underline). Leave the box first; fall back to the toolbar's add menu."""
        await self.page.keyboard.press("Escape")
        await self.page.evaluate("() => document.activeElement && document.activeElement.blur()")
        try:
            async with self.page.expect_file_chooser(timeout=2500) as chooser_info:
                await self.page.keyboard.press("Control+U")
            return await chooser_info.value
        except Exception:
            pass
        await self.page.locator(s.TOOLBAR_ADD).first.click()
        item = self.page.locator(s.MENU_UPLOAD).first
        await item.wait_for(state="visible", timeout=5000)
        async with self.page.expect_file_chooser(timeout=8000) as chooser_info:
            await item.click()
        return await chooser_info.value

    async def upload(self, files: Sequence[Path], timeout_s: float = 90) -> list[replies.UploadResult]:
        """Upload files through one file chooser, in the order given."""
        log.info("upload %d file(s)", len(files))
        async with ReplyWatch(self.page, [UPLOAD_RPC]) as watch:
            chooser = await self._open_file_chooser()
            await chooser.set_files([str(f) for f in files])
            deadline = time.monotonic() + timeout_s
            while len(watch.bodies) < len(files) and time.monotonic() < deadline:
                if await self.page.locator("[role='dialog']").count():
                    raise FlowError("Flow is asking for upload consent; answer it once in the Chrome window")
                await watch.wait(1.0)
        results: list[replies.UploadResult] = []
        for _rpc_id, _status, text in watch.bodies:
            try:
                results.append(replies.upload_result(be.parse_reply(text, UPLOAD_RPC)))
            except be.RpcError as exc:
                raise FlowError("Flow refused the image upload") from exc
        if len(results) < len(files):
            raise FlowError("incomplete image upload")
        await self._wait_for_tiles([r.media_id for r in results])
        by_name = {r.name: r for r in results}
        if len(files) == 1 and len(results) == 1:
            ordered = results
        elif len(by_name) == len(files) and all(f.name in by_name for f in files):
            ordered = [by_name[f.name] for f in files]
        else:
            raise FlowError("cannot identify uploaded images in order")
        self.names.update({item.media_id: f.name for f, item in zip(files, ordered)})
        return ordered

    async def _wait_for_tiles(self, media_ids: Sequence[str]) -> None:
        for mid in media_ids:
            await self.page.locator(s.media_image(mid)).first.wait_for(state="attached", timeout=40000)

    async def _media_img(self, media_id: str) -> Locator:
        if not replies.is_uuid(media_id):
            raise FlowError("invalid reference")
        return self.page.locator(s.media_image(media_id)).first

    async def _pick_by_name(self, media_id: str, slot: Locator | None = None) -> bool:
        """Attach ``media_id`` from the prompt box's picker by searching its display name.

        Only used when the name is known and unique (uploads are named after their
        content hash), which avoids scrolling a large grid. ``slot`` opens a frame slot's
        picker instead of the add button's. False when the picker does not offer exactly
        one match; nothing is attached then.
        """
        name = self.names.get(media_id)
        if not name:
            return False
        await (slot or self.page.locator(s.PICKER_OPEN).first).click()
        search = self.page.locator(s.PICKER_SEARCH).first
        try:
            await search.wait_for(state="visible", timeout=5000)
        except Exception:
            await self.page.keyboard.press("Escape")
            return False
        await search.fill(name)
        items = self.page.locator(s.PICKER_ITEM).filter(has_text=name)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and await items.count() != 1:
            await asyncio.sleep(0.2)
        if await items.count() != 1:
            await self.page.keyboard.press("Escape")
            return False
        await items.first.click()
        add = self.page.locator(s.PICKER_ADD)
        with contextlib.suppress(Exception):
            await add.first.wait_for(state="visible", timeout=1500)
        if await add.count():
            await add.first.click()
        log.info("attached %s (%s) from the picker", media_id, name)
        return True

    async def _tile_menu(self, media_id: str, item_selector: str) -> None:
        img = await self._media_img(media_id)
        tile = img.locator(f"xpath=ancestor::{s.IMAGE_TILE}[1]")
        await img.hover()
        await tile.locator(s.TILE_MENU).first.click()
        item = self.page.locator(item_selector).first
        await item.wait_for(state="visible", timeout=5000)
        await item.click()

    async def _wait_attachments(self, at_least: int, timeout_s: float = 6) -> None:
        deadline = time.monotonic() + timeout_s
        while await self.attachments() < at_least:
            if time.monotonic() > deadline:
                raise FlowError("the reference did not attach to the prompt box")
            await asyncio.sleep(0.05)

    async def attach_reference(self, media_id: str) -> None:
        log.info("attach reference %s", media_id)
        before = await self.attachments()
        visible = await self.page.locator(s.media_image(media_id)).count()
        if not visible and await self._pick_by_name(media_id):
            await self._wait_attachments(before + 1)
            return
        await self._tile_menu(media_id, s.MENU_ADD_TO_PROMPT)
        await self._wait_attachments(before + 1)

    async def set_start_frame(self, media_id: str) -> None:
        """Animate from this image: switches to video / Frames with it as the start frame."""
        log.info("start frame %s", media_id)
        await self._tile_menu(media_id, s.MENU_ANIMATE)
        await self._wait_attachments(1)

    async def set_end_frame(self, media_id: str) -> None:
        log.info("end frame %s", media_id)
        before = await self.attachments()
        if await self._pick_by_name(media_id, self.page.locator(s.EMPTY_SLOT).last):
            await self._wait_attachments(before + 1)
            return
        raise FlowError("could not identify a unique end frame")

    async def _type_and_submit(self, prompt: str) -> None:
        composer = self.page.locator(s.COMPOSER).first
        await composer.click()
        await self.page.keyboard.press("Control+End")
        await self.page.keyboard.insert_text(prompt)
        submit = self.page.locator(s.SUBMIT).first
        deadline = time.monotonic() + 5
        while await submit.is_disabled():
            if await self.page.locator(s.CREDITS_WARNING).count():
                raise FlowError("Flow reports there are not enough credits for this generation")
            if time.monotonic() > deadline:
                raise FlowError("the generate button stayed disabled")
            await asyncio.sleep(0.05)
        await self._check_direct_command()
        await submit.click()

    async def generate_video(
        self,
        prompt: str,
        timeout_s: float = 600,
        *,
        on_ids: Callable[[list[str]], None] | None = None,
    ) -> list[VideoClip]:
        """Submit and follow the clip(s) until their signed URLs arrive.

        Flow's submit RPC differs per mode and can change, so the new clips are recognised
        by shape: any record of this project that appears queued or running after the click.
        ``on_ids`` receives a snapshot whenever a new media id is accepted, before URLs
        arrive. Observer errors are logged without interrupting the generation.
        """
        async with ReplyWatch(self.page, None) as watch:
            await self._type_and_submit(prompt)
            log.info("video submitted; following the project's replies")
            deadline = time.monotonic() + timeout_s
            new_ids: set[str] = set()
            records: dict[str, replies.VideoRecord] = {}
            urls: dict[str, dict[str, str]] = {}
            seen = 0
            finished_at: float | None = None
            while time.monotonic() < deadline:
                await watch.wait(2.0)
                for rpc_id, _status, text in watch.bodies[seen:]:
                    seen += 1
                    try:
                        payload = be.parse_reply(text, rpc_id)
                    except be.RpcError as exc:
                        if rpc_id in VIDEO_SUBMIT_RPCS or not new_ids:
                            log.info("refusal in %s: %s", rpc_id, exc)
                            if any(UNUSUAL in reason for reason in exc.reasons):
                                raise UnusualActivity(str(exc)) from exc
                            if rpc_id in VIDEO_SUBMIT_RPCS:
                                raise GenerationRefused(str(exc)) from exc
                        continue
                    except be.MissingReply:
                        continue
                    if rpc_id in VIDEO_SUBMIT_RPCS:
                        balance = replies.credit_balance(payload)
                        if balance is not None:
                            self.credits_left = balance
                            log.info("credits left: %s", balance)
                    for record in replies.video_records(payload, self.project_id):
                        active = record.status in (replies.STATUS_QUEUED, replies.STATUS_RUNNING)
                        if record.media_id not in new_ids and (active or rpc_id in VIDEO_SUBMIT_RPCS):
                            new_ids.add(record.media_id)
                            log.info("clip %s accepted via %s", record.media_id, rpc_id)
                            if on_ids is not None:
                                try:
                                    on_ids(sorted(new_ids))
                                except Exception:
                                    log.exception("could not report accepted clip ids")
                        if record.media_id in new_ids:
                            previous = records.get(record.media_id)
                            if previous is None or previous.status != record.status:
                                log.info("clip %s status %s", record.media_id, record.status)
                            records[record.media_id] = record
                    for media_id, found in replies.media_urls(payload).items():
                        urls.setdefault(media_id, {}).update(found)
                done = bool(new_ids) and all(
                    records.get(i) and records[i].status == replies.STATUS_DONE for i in new_ids
                )
                if done and finished_at is None:
                    finished_at = time.monotonic()
                if (
                    finished_at is not None
                    and time.monotonic() - finished_at > 8
                    and not all("video" in urls.get(i, {}) for i in new_ids)
                ):
                    # Some modes never fetch the finished clip's URL on their own; opening
                    # the edit view makes the page fetch fresh URLs for every medium.
                    log.info("clip done; fetching its URL through the edit view")
                    for media_id, found in (await self.fresh_media_urls()).items():
                        urls.setdefault(media_id, {}).update(found)
                if new_ids and all("video" in urls.get(i, {}) for i in new_ids):
                    log.info("clip URLs received")
                    return [
                        VideoClip(
                            i,
                            urls[i]["video"],
                            urls[i].get("image"),
                            records[i].workflow_id if i in records else urls[i].get("workflow"),
                        )
                        for i in sorted(new_ids)
                    ]
                failed = [
                    r
                    for r in records.values()
                    if r.status
                    not in (
                        None,
                        replies.STATUS_QUEUED,
                        replies.STATUS_RUNNING,
                        replies.STATUS_DONE,
                    )
                ]
                if failed:
                    # Flow writes its reason (a policy refusal, say) on the failed tile.
                    await asyncio.sleep(2)
                    with contextlib.suppress(Exception):
                        await self.page.evaluate(SCROLL_TOP_JS, s.GRID_SCROLLER)
                    reasons: list[str] = []
                    with contextlib.suppress(Exception):
                        reasons = await self.page.evaluate(FAILED_TILES_JS)
                    reason = f": {reasons[0]}" if reasons else ""
                    raise GenerationRefused(
                        f"Flow reported the clip failed (status {failed[0].status}){reason}"
                    )
        pending = " ".join(sorted(new_ids))
        hint = f"; it may still finish: sw download {pending}" if pending else ""
        raise FlowError(f"the clip was not ready within {timeout_s:.0f} s{hint}")

    async def fresh_media_urls(self) -> dict[str, dict[str, str]]:
        """Signed URLs for every medium in the project, keyed by media id.

        Opening any tile's edit view makes the page fetch fresh URLs for the whole project
        (``as29s``); they are read from that reply, then the page returns to the grid.
        """
        tile = self.page.locator(f"{s.VIDEO_TILE}, {s.IMAGE_TILE}").first
        await tile.wait_for(state="visible", timeout=15000)
        urls: dict[str, dict[str, str]] = {}
        async with ReplyWatch(self.page, ["as29s"]) as watch:
            await tile.click()
            await self.page.wait_for_url(re.compile(r".*/edit/.*"), timeout=10_000)
            # The page answers in several batches; wait until the replies go quiet.
            started = last = time.monotonic()
            while time.monotonic() - started < 20:
                if await watch.wait(0.5):
                    last = time.monotonic()
                elif watch.bodies and time.monotonic() - last > 2.5:
                    break
        for rpc_id, _status, text in watch.bodies:
            try:
                payload = be.parse_reply(text, rpc_id)
            except (be.RpcError, be.MissingReply):
                continue
            for media_id, found in replies.media_urls(payload).items():
                urls.setdefault(media_id, {}).update(found)
            for media_id, workflow_id in replies.workflow_ids(payload).items():
                urls.setdefault(media_id, {}).setdefault("workflow", workflow_id)
        await self.page.goto(self.url + "?hl=en", wait_until="domcontentloaded")
        await self.ready()
        return urls


_PRICE = re.compile(
    r"(?<![\d.,])(\d+)\s*(?:kredi|credits?|crédits?|créditos?|Kredite?|积分|點數|点数|点|點|[个個]\s*(?:AI\s*)?(?:积分|積分|点数|點數))",
    re.IGNORECASE,
)


def credit_price(pane_text: str) -> int | None:
    """Use the highest displayed cost when the panel contains multiple prices."""
    matches = _PRICE.findall(pane_text)
    return max(map(int, matches)) if matches else None
