# Adapted from StudioWright 0.2.13 (MIT). See LICENSE.
"""Drive flowmusic.app the way a person does, and read the replies its page receives.

Only a person's actions are used: typing into panels, flipping switches, choosing menu
entries and pressing buttons. The page's own /__api replies are read passively (see
``music.wire``) to learn what was made and where its audio lives.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from playwright.async_api import Page, Request, Response

from .video import FlowError
from .wire import Clip, clips_in, sse_events
from dataclasses import dataclass


@dataclass(frozen=True)
class MusicRequest:
    sound: str
    lyrics: str
    length_s: int | None
    title: str
    model: str

    @property
    def instrumental(self):
        return not self.lyrics.strip()


def format_length(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


log = logging.getLogger("studiowright.music")

ROOT = "https://www.flowmusic.app"
SESSION_URL = f"{ROOT}/session"
LIBRARY_URL = f"{ROOT}/library/my-songs"

SIGNED_IN = "a[href='/library/my-songs']"
COMPOSE_TOGGLE = "button[aria-label='Toggle compose panel']"
LYRICS = "textarea[aria-label='Lyrics']"

SOUND = "textarea[aria-label='Sound description']"
INSTRUMENTAL = "button[aria-label='Toggle instrumental mode']"
ADVANCED = "button[aria-label='Toggle advanced sound mode']"
SECTION = "button[aria-label='Expand {name} section']"
TITLE = "xpath=//*[normalize-space(text())='Details']/following::textarea[1]"

SONG_MENU = "main button[aria-haspopup='menu']"
CHAT_BOX = "textarea[aria-label='Chat message']"

SONG_KINDS = {"audio__create_song"}
EDIT_KINDS = {"audio__render_edit", "audio__create_song"}

CLOCK_SKEW_S = 30
#: How long results may lag behind Flow Music's own "done".
RESULT_GRACE_S = 180

#: Requests that start work on Flow Music's side (and may spend credits).
_SUBMIT_PATHS = ("/producer/tool-call", "/conversation", "/producer/upload-audio")
#: How long a pressed button may go without starting anything before it counts as not
#: pressed (seen once: a session opened, nothing was sent, nothing was spent).
START_GRACE_S = 45

#: Replies whose failure means the action failed.
_FAIL_PATHS = ("/producer", "/audio-create", "/conversation", "/video", "/download")


def _input_after(label: str) -> str:
    return f"xpath=//*[normalize-space(text())='{label}']/following::input[1]"


class NotStarted(FlowError):
    """The action sent nothing to Flow Music, so the result is unknown."""


class Watch:
    """Collects the page's own /__api replies while one action runs."""

    def __init__(self, page: Page, known: set[str] | None = None, kinds: set[str] | None = None) -> None:
        self.page = page
        self.known = set(known or ())
        #: Only songs of these kinds (``op_type``) count as results; None takes any kind.
        self.kinds = kinds
        self.started = time.time()
        self.bodies: list[tuple[str, int, str]] = []
        self.tasks: list[asyncio.Future[None]] = []
        self.changed = asyncio.Event()
        self.ops: dict[str, dict[str, Any]] = {}
        self.clips: dict[str, Clip] = {}
        self.jobs: set[str] = set()
        self.finished_jobs: set[str] = set()

        #: New songs of other kinds, kept to explain a result that never came.
        self.others: dict[str, str | None] = {}
        #: Work-starting requests the page sent (see ``_SUBMIT_PATHS``).
        self.submitted = 0
        self._seen = 0

    def __enter__(self) -> Watch:
        self.page.on("response", self._on_response)
        self.page.on("request", self._on_request)
        return self

    def __exit__(self, *_: object) -> None:
        self.page.remove_listener("response", self._on_response)
        self.page.remove_listener("request", self._on_request)

    def _on_request(self, request: Request) -> None:
        if request.method == "POST" and request.url.startswith(ROOT + "/__api/"):
            path = request.url.split("/__api", 1)[1].split("?")[0]
            if path in _SUBMIT_PATHS:
                self.submitted += 1

    def _on_response(self, response: Response) -> None:
        if response.url.startswith(ROOT + "/__api/"):
            self.tasks.append(asyncio.ensure_future(self._read(response)))

    async def _read(self, response: Response) -> None:
        try:
            text = await response.text()
        except Exception:
            return
        path = response.url.split("/__api", 1)[1]
        self.bodies.append((path, response.status, text))
        self.changed.set()

    def _wanted(self, clip: Clip) -> bool:
        """A song this action made: not seen before, of the right kind, created after the
        action began (pages also fetch recent songs for their lists and player)."""
        if clip.clip_id in self.known:
            return False
        if self.kinds is not None and clip.kind not in self.kinds:
            return False
        created = clip.created
        return created is None or created.timestamp() >= self.started - CLOCK_SKEW_S

    def digest(self) -> bool:
        """Read new replies; True when something relevant arrived."""
        relevant = False
        for full_path, status, text in self.bodies[self._seen :]:
            self._seen += 1
            path = full_path.split("?")[0]
            if status >= 400 and path.startswith(_FAIL_PATHS):
                raise FlowError(f"Flow Music answered HTTP {status}")
            data: Any = None
            with contextlib.suppress(ValueError):
                data = json.loads(text)
            if path in ("/producer/tool-call", "/conversation") and isinstance(data, dict):
                if data.get("job_id"):
                    self.jobs.add(data["job_id"])
                    relevant = True
            elif path.startswith("/messages/") and path.endswith("/stream"):
                job = path.split("/")[2]
                events = sse_events(text)

                if any(name == "final" for name, _ in events):
                    self.finished_jobs.add(job)

            elif path.startswith("/audio-create-song-status/") and isinstance(data, dict):
                key = data.get("operation_id") or path
                self.ops[key] = data
                state = data.get("status")
                if state in ("failed", "error") or data.get("error_type"):
                    reason = data.get("error_type") or state
                    raise FlowError(f"Flow Music could not make the song: {reason}")

            elif path == "/clips" and isinstance(data, dict):
                for clip in clips_in(data):
                    if self._wanted(clip):
                        self.clips[clip.clip_id] = clip
                        relevant = True
                    elif clip.clip_id not in self.known and self.kinds is not None:
                        self.others[clip.clip_id] = clip.kind

        return relevant

    def ready_clips(self) -> list[Clip]:
        return [c for c in self.clips.values() if c.complete]

    async def wait(
        self,
        *,
        timeout_s: float,
        min_clips: int = 0,
        need_turn: bool = False,
        settle_s: float = 4.0,
        until: Callable[[Watch], bool] | None = None,
        start_s: float | None = None,
    ) -> None:
        """Wait until the action's turn has ended, its songs are complete and nothing new
        arrived for ``settle_s``. With ``start_s``, raise :class:`NotStarted` when nothing
        was sent to Flow Music within that time."""
        begun = time.monotonic()
        deadline = begun + timeout_s
        settled_at: float | None = None
        finished_at: float | None = None
        while time.monotonic() < deadline:
            self.changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), timeout=1.0)
            if self.digest():
                settled_at = None
            idle = not (self.submitted or self.jobs or self.ops or self.clips)
            if start_s is not None and idle and time.monotonic() - begun > start_s:
                raise NotStarted("Flow Music did not start the job; nothing was spent")
            turn_done = self.jobs <= self.finished_jobs and (not need_turn or bool(self.finished_jobs))
            ops_done = all(o.get("status") == "complete" for o in self.ops.values())
            clips_done = len(self.ready_clips()) >= min_clips and all(c.complete for c in self.clips.values())
            extra = until(self) if until else True
            if turn_done and ops_done and self.jobs and not clips_done:
                # Flow Music says it is done, yet the expected songs have not shown up.
                finished_at = finished_at or time.monotonic()
                if time.monotonic() - finished_at > RESULT_GRACE_S:
                    seen = sorted(set(self.others.values()) - {None}) or ["none"]
                    raise FlowError(
                        f"Flow Music finished, but no new song of kind {sorted(self.kinds or [])}"
                        f" arrived (new kinds seen: {', '.join(map(str, seen))})"
                    )
            else:
                finished_at = None
            if turn_done and ops_done and clips_done and extra:
                settled_at = settled_at or time.monotonic()
                if time.monotonic() - settled_at >= settle_s:
                    return
            else:
                settled_at = None
        raise FlowError(f"Flow Music did not finish within {timeout_s:.0f} s")

    async def drain(self) -> None:
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.digest()


class MusicPage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.credits_remaining: float | None = None
        self.plan: str | None = None

    # --- navigation -----------------------------------------------------------------------

    async def goto(self, url: str, *, read_billing: bool = False) -> None:
        bodies: dict[str, str] = {}
        tasks: list[asyncio.Future[None]] = []

        async def grab(response: Response) -> None:
            with contextlib.suppress(Exception):
                bodies[response.url.split("/__api")[1].split("?")[0]] = await response.text()

        def on_response(response: Response) -> None:
            if read_billing and response.url.startswith(ROOT + "/__api/billing/"):
                tasks.append(asyncio.ensure_future(grab(response)))

        self.page.on("response", on_response)
        try:
            await self.page.goto(url, wait_until="domcontentloaded")
            try:
                await self.page.locator(SIGNED_IN).first.wait_for(state="attached", timeout=12_000)
            except Exception as exc:
                raise FlowError("Flow Music login is required") from exc
            if read_billing:
                # The page fetches its credit balance and plan on load; wait for both.
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and len(bodies) < 2:
                    await asyncio.sleep(0.25)
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self.page.remove_listener("response", on_response)
        if read_billing:
            self._read_billing(bodies)

    def _read_billing(self, bodies: dict[str, str]) -> None:
        with contextlib.suppress(KeyError, ValueError, TypeError):
            credits = json.loads(bodies["/billing/credits"])["data"]
            self.credits_remaining = credits["credits_remaining"]
        with contextlib.suppress(KeyError, ValueError, TypeError):
            subscription = json.loads(bodies["/billing/subscription"])["data"]
            self.plan = subscription["subscription_tier"]

    async def goto_song(self, clip_id: str) -> None:
        await self.goto(f"{ROOT}/song/{clip_id}")
        try:
            await self.page.locator(SONG_MENU).first.wait_for(state="visible", timeout=12_000)
        except Exception as exc:
            raise FlowError(f"song {clip_id} was not found in this Flow Music account") from exc

    async def song_menu(self, *path: str) -> None:
        """Choose an entry in the open song page's "..." menu, through submenus by keyboard
        (pointer travel closes Radix submenus)."""
        await self.page.locator(SONG_MENU).first.click()
        for index, name in enumerate(path):
            item = self.page.get_by_role("menuitem", name=name, exact=True)
            await item.wait_for(state="visible", timeout=8_000)
            await item.focus()
            await self.page.keyboard.press("ArrowRight" if index < len(path) - 1 else "Enter")
            await self.page.wait_for_timeout(250)

    # --- compose panel ----------------------------------------------------------------------
    async def _switch(self, selector: str, on: bool) -> None:
        switch = self.page.locator(selector)
        if (await switch.get_attribute("aria-checked") == "true") != on:
            await switch.click()

    async def _expand(self, name: str) -> None:
        button = self.page.locator(SECTION.format(name=name))
        if await button.count() and await button.first.get_attribute("aria-expanded") == "false":
            await button.first.click()

    async def model_selected(self, name: str) -> bool:
        button = self.page.get_by_role("button", name=name, exact=True)
        return await button.count() == 1 and await button.is_visible()

    async def _select_model(self, name: str) -> None:
        from ..store import CreationError

        try:
            if await self.model_selected(name):
                return
            button = self.page.get_by_role("button", name=re.compile(r"^Lyria 3"))
            await button.click(timeout=5000)
            item = self.page.get_by_role("menuitem", name=re.compile(r"^" + re.escape(name) + r"(?:\s|$)"))
            await item.click(timeout=5000)
            await self.page.get_by_role("button", name=name, exact=True).wait_for(
                state="visible", timeout=5000
            )
        except Exception as exc:
            raise CreationError(f"Flow Music 暂时无法选中 {name}，未提交作曲。") from exc

    async def compose(self, request: MusicRequest) -> None:
        page = self.page
        sound = page.locator(SOUND)
        if not await sound.is_visible():
            await page.locator(COMPOSE_TOGGLE).click()
        await sound.wait_for(state="visible", timeout=10_000)
        await self._switch(INSTRUMENTAL, request.instrumental)
        if not request.instrumental:
            await page.locator(LYRICS).fill(request.lyrics or "")
        await sound.fill(request.sound)

        await self._switch(ADVANCED, True)
        await self._select_model(request.model)
        await page.locator(_input_after("BPM")).fill("")
        length = page.locator(_input_after("Length"))
        await length.fill(format_length(request.length_s) if request.length_s else "")
        await length.press("Tab")
        await page.locator(_input_after("Seed")).fill("")
        if request.title:
            await self._expand("Details")
            await page.locator(TITLE).fill(request.title)
