# Adapted from StudioWright 0.2.13 (MIT). See LICENSE.
"""Drive the Flow Music UI, reading billing on navigation and results from the submitted turn."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from dataclasses import dataclass

from playwright.async_api import Page, Response

from .video import FlowError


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


ROOT = "https://www.flowmusic.app"
SESSION_URL = f"{ROOT}/session"
LIBRARY_URL = f"{ROOT}/library/my-songs"

SIGNED_IN = "a[href='/library/my-songs']"
SONG_MENU = "main button[aria-haspopup='menu']"
CHAT_BOX = "textarea[aria-label='Chat message']"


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

    async def _attachment(self, name: str):
        await self.page.locator("main button[aria-label='Add audio or image']").click()
        await self.page.get_by_role("menuitem", name=name, exact=True).click()
        dialog = self.page.get_by_role("dialog").last
        await dialog.locator("textarea").wait_for(state="visible")
        return dialog

    async def _save(self, dialog, name):
        await dialog.locator('button[aria-label="Done"]').click()
        await dialog.wait_for(state="hidden")
        await self.page.locator(f'main button[aria-label="Remove {name}"]').wait_for(state="visible")

    async def compose(self, request: MusicRequest):
        """Prepare an empty side chat, keeping the shared Producer conversation untouched."""
        p = self.page
        main = p.locator("main").filter(has=p.locator(CHAT_BOX))
        # The sidebar also has a second, non-navigating button with the same label.
        await p.locator('button[aria-label="New side chat"]:not([data-sidechats-new-button])').press("Enter")
        await p.wait_for_url(SESSION_URL + "?side=1", timeout=10000)
        await main.get_by_text(re.compile(r"Producer.*Side chat")).first.wait_for(state="visible")
        if await main.locator("[data-user-turn], [data-producer-turn]").count():
            raise FlowError("Flow Music side chat is not empty")
        box = main.locator(CHAT_BOX)
        if await box.input_value() or await main.locator('button[aria-label^="Remove "]').count():
            raise FlowError("Flow Music has an existing draft")
        dialog = await self._attachment("Style")
        model = dialog.get_by_role("button", name=request.model, exact=True)
        if not await model.count():
            await dialog.get_by_role("button", name=re.compile("^Lyria ")).click()
            await p.get_by_text(request.model, exact=True).last.click()
        await model.wait_for(state="visible")
        await dialog.locator("textarea").fill(request.sound)
        if request.length_s:
            length = dialog.get_by_role("button", name=re.compile("^Duration"))
            await length.click()
            seconds = request.length_s
            preset = p.get_by_role("button", name=format_length(seconds), exact=True)
            if await preset.count():
                await preset.last.click()
            else:
                slider = p.get_by_role("slider", name="Song length")
                await slider.press("Home")
                for _ in range((seconds - 15) // 5):
                    await slider.press("ArrowRight")
            if await p.locator('input[aria-label="Song length"]').is_visible():
                await p.keyboard.press("Escape")
            await length.filter(has_text=format_length(seconds)).wait_for(state="visible")
        if not await model.is_visible() or await dialog.locator("textarea").input_value() != request.sound:
            raise FlowError("Could not verify music model or style")
        await self._save(dialog, "style")
        if not request.instrumental:
            dialog = await self._attachment("Lyrics")
            await dialog.locator("textarea").fill(request.lyrics)
            if await dialog.locator("textarea").input_value() != request.lyrics.replace("\r\n", "\n"):
                raise FlowError("Could not verify lyrics")
            await self._save(dialog, "lyrics")
        prompt = "Generate exactly ONE song now using the attached style. No alternate versions. "
        if request.length_s:
            prompt += f"Duration {request.length_s} seconds. "
        prompt += ("Instrumental only. No vocals." if request.instrumental else
                   "Sing the attached lyrics exactly as written. No rewriting, translation or extra lyrics.")
        if request.title:
            prompt += " Use this literal song title: " + json.dumps(request.title, ensure_ascii=False)
        await box.fill(prompt)
        button = main.locator("button[aria-label='Send message']")
        await button.wait_for(state="visible")
        if not await button.is_enabled() or await main.locator('a[href^="/song/"]').count():
            raise FlowError("Cannot confirm a fresh side chat")
        if p.url != SESSION_URL + "?side=1" or await main.locator("[data-user-turn]").count():
            raise FlowError("Flow Music side chat changed")
        return button, prompt

    async def result(self, prompt, model, known):
        # Follow only the reply adjacent to our exact request. The library and
        # other tabs can update concurrently, and the new SSE stream stays open.
        main = self.page.locator("main").filter(has=self.page.locator(CHAT_BOX))
        turn = main.locator("[data-user-turn]").filter(
            has=self.page.locator("[data-user-bubble]").filter(has_text=re.compile("^" + re.escape(prompt) + "$"))
        )
        await turn.wait_for(state="visible", timeout=30000)
        links = turn.locator('xpath=following-sibling::*[@data-producer-turn]//a[starts-with(@href,"/song/")]')
        await links.first.wait_for(state="visible", timeout=480000)
        rows = await turn.evaluate("""node => {
            const rows = new Map();
            for(let n=node.nextElementSibling; n && !n.hasAttribute('data-user-turn'); n=n.nextElementSibling){
                if(n.hasAttribute('data-producer-turn')){
                    for(const a of n.querySelectorAll('a[href^="/song/"]')){
                        rows.set(a.pathname.slice(6), a.closest('[data-clip-row]')?.innerText || '');
                    }
                }
            }
            return Object.fromEntries(rows);
        }""")
        clip = selected_song(list(rows), known)
        await self.goto_song(clip)
        await self.page.get_by_text(f"Made with {model}", exact=True).first.wait_for(timeout=12000)
        if self.page.url.split("?")[0].rstrip("/") != ROOT + "/song/" + clip:
            raise FlowError("Unexpected song page")
        info = {"model": model}
        # Card time is rounded. The exported file is measured again with ffprobe.
        if match := re.search(r"(?m)^(\d+):([0-5]\d)\s*•", rows[clip]):
            info["duration"] = int(match[1]) * 60 + int(match[2])
        return [(clip, info)]


def selected_song(ids, known):
    if len(ids) != 1 or ids[0] in known or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", ids[0]):
        raise FlowError("Could not verify a unique song for this request")
    return ids[0]
