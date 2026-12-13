"""StudioWright page drivers inside the project's signed-in Chrome. No remote shell or token API."""

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import time
from urllib.parse import urlsplit

from filelock import FileLock, Timeout
from playwright.async_api import async_playwright

from . import media
from .store import CreationError, CreationPolicy, private_root
from .studiowright.music import MusicPage, MusicRequest, Watch, SESSION_URL, ROOT, SONG_KINDS
from .studiowright.video import FLOW_ROOT, FlowError, FlowPage, UnusualActivity
from .studiowright.options import VideoMode, VideoModel, VideoOptions, Aspect
from .studiowright.replies import is_uuid, VIDEO_URL_PREFIX

log = logging.getLogger(__name__)
SONG_COST = 5
CHINESE_MODEL = "Lyria 3 Pro"
DEFAULT_MODEL = "Lyria 3.5"
FLOW_ACCOUNT = 'a[href*="accounts.google.com"][aria-label*="@"]'
NEW_PROJECT = re.compile(r"New project|新建项目|新增專案", re.I)


def fingerprint(site, value):
    if not isinstance(value, str) or not value.strip():
        return ""
    return hashlib.sha256((site + ":" + value.strip().lower()).encode()).hexdigest()


def require_account(expected, actual):
    if not actual or actual != expected:
        raise CreationError("共享 Chrome 的 Google 账号未登录或已切换，请在音乐与视频页核对绑定。")


def check_budget(balance, cost, label):
    if type(balance) not in (int, float) or not 0 <= balance < float("inf"):
        raise CreationError(f"无法确认 {label} 余额，已暂停生成。")
    if type(cost) not in (int, float) or not 0 <= cost < float("inf"):
        raise CreationError(f"无法确认 {label} 报价，已暂停生成。")
    if balance < cost:
        raise CreationError(f"{label} 余额 {balance:g} 点，预计需要 {cost:g} 点，已暂停生成。")


def music_identity(playlist_owners, profiles, profile_path):
    """Accept only the signed-in profile. /users can also list unrelated artists."""
    owners = set(playlist_owners)
    if profile_path:
        for record in profiles:
            if not isinstance(record, dict):
                continue
            handle = record.get("username")
            if (
                isinstance(handle, str)
                and handle
                and "/" not in handle
                and profile_path == "/" + handle
                and is_uuid(record.get("user_id"))
            ):
                owners.add(record["user_id"])
    if len(owners) > 1:
        raise CreationError("Flow Music 返回了不一致的账号信息，操作已暂停。请核对项目 Chrome 的当前账号。")
    return fingerprint("music", next(iter(owners))) if owners else ""


async def _read_music_identity(page):
    music = MusicPage(page)
    owners, profiles, pending = set(), [], []
    playlist_status = None

    async def collect(response):
        with contextlib.suppress(Exception):
            payload = await response.json()
            data = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(data, list):
                profiles.extend(data)

    def observe(response):
        nonlocal playlist_status
        path = response.url.split("?", 1)[0]
        if path == ROOT + "/__api/users" and response.ok:
            pending.append(asyncio.create_task(collect(response)))
            return
        match = re.fullmatch(r"https://www\.flowmusic\.app/__api/users/([a-f0-9-]{36})/playlists/?", path)
        if match and is_uuid(match[1]):
            playlist_status = response.status
            if response.ok:
                owners.add(match[1])

    page.on("response", observe)
    try:
        await music.goto(SESSION_URL, read_billing=True)
        deadline = time.monotonic() + 7
        while True:
            if not page.url.startswith(ROOT + "/session"):
                raise CreationError("Flow Music 创作页已跳转，操作已暂停。")
            # Restrict the username lookup to the Profile link beside the signed-in library.
            paths = await page.locator("nav a").evaluate_all(
                """links => links.filter(a => a.origin === location.origin &&
                  a.innerText.trim() === 'Profile' &&
                  a.parentElement.querySelector('a[href="/library/my-songs"]')).map(a => a.pathname)"""
            )
            path = paths[0] if len(set(paths)) == 1 else ""
            key = music_identity(owners, profiles, path)
            if key and (profiles or time.monotonic() >= deadline):
                if not owners:
                    log.info("Flow Music verified via profile (playlist status=%s)", playlist_status)
                return music, key
            if time.monotonic() >= deadline:
                log.warning(
                    "Flow Music identity missing (playlist status=%s, profile link=%s, profiles=%d)",
                    playlist_status,
                    bool(path),
                    len(profiles),
                )
                return music, ""
            await asyncio.sleep(0.2)
    finally:
        page.remove_listener("response", observe)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def music_page(page):
    # Retry only read-only navigation. Never repeat a click or assume a cached binding is current.
    for attempt in range(2):
        try:
            music, key = await _read_music_identity(page)
        except FlowError as exc:
            if attempt:
                raise CreationError(
                    "未看到 Flow Music 的已登录页面，请检查项目 Chrome 中的登录和网络。"
                ) from exc
            continue
        if key:
            return music, key
    raise CreationError("已打开 Flow Music，但暂时无法核对当前账号。操作已暂停，请稍后重试。")


async def video_profile(page):
    if not page.url.startswith(FLOW_ROOT):
        return ""
    # Extract only the account identifier from the account button, never page credentials.
    account = await page.locator(FLOW_ACCOUNT).first.get_attribute("aria-label", timeout=8000)
    match = re.search(r"[^\s()<>]+@[^\s()<>]+", account or "")
    return fingerprint("video", match.group(0) if match else "")


async def video_page(page):
    await page.goto(FLOW_ROOT + "?hl=en", wait_until="domcontentloaded")
    await page.get_by_role("button", name=NEW_PROJECT).first.wait_for(timeout=14000)
    key = await video_profile(page)
    await page.locator(".header-user-button").first.click()
    try:
        locator = page.locator(".credits-count").first
        await locator.filter(has_text=re.compile(r"\d")).wait_for(timeout=9500)
        value = await locator.inner_text()
        match = re.search(r"[0-9][0-9,\u00a0\u202f]*", value)
        return (int(re.sub(r"\D", "", match[0])) if match else None), key
    finally:
        await page.keyboard.press("Escape")


async def _operate(browser, action, check):
    context = browser.contexts[0]
    page = await context.new_page()
    page.set_default_timeout(15000)
    page.set_default_navigation_timeout(35000)
    operation = asyncio.create_task(action(page))
    try:
        while not operation.done():
            await asyncio.wait([operation], timeout=1)
            check()
        return operation.result()
    finally:
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        with contextlib.suppress(Exception):
            await page.close()


async def _run(endpoint, action, check):
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(endpoint, timeout=10000)
        if action is None:
            context = browser.contexts[0]
            for url in (SESSION_URL, FLOW_ROOT):
                if not any(urlsplit(tab.url).hostname == urlsplit(url).hostname for tab in context.pages):
                    tab = await context.new_page()
                    await tab.goto(url, wait_until="commit", timeout=20000)
            return {"opened": True}
        return await _operate(browser, action, check)


@contextlib.contextmanager
def browser_slot(root, check):
    """Queue chat actions until their existing deadline. Console probes have a short wait."""
    from app.services.shared_chrome import get_shared_chrome_operation_lock

    deadline = time.monotonic() + 25 if check is None else None

    def check_wait():
        if check is not None:
            check()
        elif time.monotonic() >= deadline:
            raise CreationError("当前有其他创作任务占用浏览器，请稍后重试。")

    lease = FileLock(str(root / "browser.lock"))
    while True:
        check_wait()
        try:
            lease.acquire(timeout=0.5)
            break
        except Timeout:
            continue
    try:
        lock = get_shared_chrome_operation_lock()
        while not lock.acquire(timeout=0.5):
            check_wait()
        try:
            check_wait()
            yield
        finally:
            lock.release()
    finally:
        lease.release()


def run(action, check=None):
    from app.services.shared_chrome_runtime import get_shared_chrome_runtime

    root = private_root()
    root.mkdir(exist_ok=True, parents=True, mode=0o700)
    cooldown = root / "flow.cooldown"
    try:
        with browser_slot(root, check):
            if action is not None and cooldown.exists() and time.time() - cooldown.stat().st_mtime < 1800:
                raise CreationError("Google Flow 提示异常活动，已暂停 30 分钟。请在项目 Chrome 核对。")
            endpoint = get_shared_chrome_runtime().ensure_browser()
            verify = check or (lambda: None)
            verify()
            factory = asyncio.ProactorEventLoop if os.name == "nt" else asyncio.new_event_loop
            with asyncio.Runner(loop_factory=factory) as runner:
                return runner.run(_run(endpoint, action, verify))
    except CreationError:
        raise
    except UnusualActivity:
        cooldown.touch()
        raise CreationError("Google Flow 提示异常活动，已暂停 30 分钟，请在项目 Chrome 核对。") from None
    except Exception:
        raise CreationError("Google 创作页面操作未完成。请检查项目 Chrome 的登录、验证提示和网络。") from None


async def probe(page):
    async def music_status():
        try:
            music, key = await music_page(page)
            return key, music.credits_remaining, music.plan, None
        except CreationError as exc:
            return "", None, None, str(exc)
        except Exception:
            return "", None, None, "Flow Music 页面加载失败，请检查项目 Chrome 和网络。"

    async def video_status():
        video = await page.context.new_page()
        try:
            return await video_page(video)
        except Exception:
            return None, ""
        finally:
            await video.close()

    (music_key, credits, plan, problem), (visuals, video_key) = await asyncio.gather(
        music_status(), video_status()
    )
    return dict(
        music_key=music_key,
        video_key=video_key,
        credits=credits,
        plan=plan,
        video_credits=visuals,
        music_error=problem,
    )


def verify_clip_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise CreationError("作品编号无效，未访问该文件。")
    return value


def completed_clips(watch):
    # Never substitute "the latest song" from the account-wide library.
    operation_ids = {op["clip_id"] for op in watch.ops.values() if op.get("clip_id")}
    clips = [
        clip
        for clip in watch.ready_clips()
        if clip.kind in SONG_KINDS
        and (
            clip.clip_id in operation_ids
            if operation_ids
            else (
                watch.submitted
                and watch.jobs & watch.finished_jobs
                and clip.created
                and clip.created.timestamp() >= watch.started - 5
            )
        )
    ]
    if not clips or len(clips) > 2:
        raise CreationError("未能核实本轮歌曲，请检查 Flow Music 曲库，勿重复提交。")
    return [
        (verify_clip_id(c.clip_id), {"duration": c.duration_s, "lyrics": (c.lyrics or "")[:6000]})
        for c in clips
    ]


def music_model(args, policy=None):
    policy = policy or CreationPolicy()
    if args.get("model"):
        return args["model"]
    if args.get("instrumental"):
        return policy.instrumental
    language = args.get("vocal_language")
    if language:
        return {"mandarin": policy.mandarin, "cantonese": policy.cantonese}.get(language, policy.other)
    # Older tool calls omit the language. Only consider sung words, never the chat or title.
    text = re.sub(r"\[[^\]]*\]", "", args.get("lyrics", ""))
    if re.search(r"[\u3040-\u30ff\uac00-\ud7af]", text):
        return policy.other
    han = len(re.findall(r"[\u3400-\u9fff]", text))
    return policy.mandarin if han and han >= len(re.findall(r"[A-Za-z]+", text)) else policy.other


async def create_music(page, key, args, reserve):
    music, actual = await music_page(page)
    require_account(key, actual)
    check_budget(music.credits_remaining, SONG_COST, "Flow Music")
    model = music_model(args)
    request = MusicRequest(
        args["style"], args.get("lyrics", ""), args.get("duration"), args.get("title", ""), model
    )
    await music.compose(request)
    button = page.get_by_role("button", name="Generate", exact=True).last
    await button.wait_for(state="visible")
    if not page.url.startswith(ROOT + "/session") or not await button.is_enabled():
        raise CreationError("Flow Music 创作面板不可用，未提交。")
    if not await music.model_selected(model):
        raise CreationError(f"未能确认已选中 {model}，已暂停作曲，未提交。")
    if not reserve(music.credits_remaining, SONG_COST):
        return []
    with Watch(page, kinds=SONG_KINDS) as watch:
        await button.click()
        await watch.wait(timeout_s=480, min_clips=1, need_turn=True, start_s=45)
        clips = completed_clips(watch)
        for _, info in clips:
            info["model"] = model
        return clips


def video_options(args):
    model = args.get("model", VideoModel.OMNI_FLASH_1_2.value)
    duration = args.get("duration", 8)
    mode = VideoMode.INGREDIENTS if args.get("reference_refs") else VideoMode.FRAMES
    if model == VideoModel.OMNI_FLASH_1_2.value:
        allowed = VideoModel.OMNI_FLASH_1_2.durations
        resolution = "720p"
    elif model == VideoModel.VEO_LITE.value:
        allowed = (8,) if mode == VideoMode.INGREDIENTS else VideoModel.VEO_LITE.durations
        resolution = None  # Veo Lite only offers 720p.
    else:
        raise CreationError("不支持该视频模型")
    if type(duration) is not int or duration not in allowed:
        raise CreationError("Omni 1.2 Flash 支持 3–15 秒。Veo Lite 支持 4、6、8 秒，多图参考只能选 8 秒。")
    return VideoOptions(
        model=VideoModel(model),
        mode=mode,
        resolution=resolution,
        duration=duration,
        aspect=Aspect.PORTRAIT if args.get("portrait") else Aspect.LANDSCAPE,
    )


async def create_video(page, key, args, reserve, *, files=(), preflight=None):
    options = video_options(args)
    balance, actual = await video_page(page)
    require_account(key, actual)
    if balance is None or balance <= 0:
        raise CreationError("未读到可用的 Google Flow 点数，已暂停制作镜头。")
    # A fresh project prevents picking up another chat's pending media records.
    await page.goto(FLOW_ROOT + "?hl=en", wait_until="domcontentloaded")
    await page.get_by_role("button", name=NEW_PROJECT).first.click()
    await page.wait_for_url(re.compile(r"^https://flow\.google\.com/project/[a-f0-9-]{36}"), timeout=30000)
    project = urlsplit(page.url).path.split("/")[2]
    return await generate_shot(
        page, key, args, reserve, project, balance, options, files=files, preflight=preflight
    )


async def generate_shot(page, key, args, reserve, project, balance, options, *, files=(), preflight=None):
    if not is_uuid(project):
        raise CreationError("未取得新的 Google Flow 项目，未提交镜头。")
    flow = FlowPage(page, project)
    await flow.ready()
    await flow.reset()
    ingredients = args.get("reference_refs", [])
    expected = len(ingredients) + int(bool(args.get("start_ref"))) + int(bool(args.get("end_ref")))
    if expected != len(files):
        raise CreationError("参考图不全，未提交生成。")
    try:
        price = await flow.apply_video_options(options)
    except UnusualActivity:
        raise
    except FlowError as exc:
        raise CreationError(f"无法确认 {options.model.label} 的镜头设置，未提交生成。") from exc
    check_budget(balance, price, "Google Flow")
    require_account(key, await video_profile(page))
    if files:
        if preflight:
            preflight(balance, price)
        try:
            # One file per chooser keeps frame order even when Flow omits filenames.
            ids = []
            for file in files:
                require_account(key, await video_profile(page))
                (uploaded,) = await flow.upload([file])
                ids.append(uploaded.media_id)
            await flow.reset()
            if not ingredients:
                await flow.set_start_frame(ids[0])
            await flow.apply_video_options(options)
            if ingredients:
                for mid in ids:
                    await flow.attach_reference(mid)
            elif len(ids) == 2:
                await flow.set_end_frame(ids[1])
            if await flow.attachments() != expected:
                raise CreationError("未确认全部参考图，已停止生成。")
            price = await flow.reference_price(options)
        except UnusualActivity:
            raise
        except FlowError as exc:
            raise CreationError("Flow 未能加载指定参考图。请检查上传权限和画面设置，未提交生成。") from exc
        check_budget(balance, price, "Google Flow")
        require_account(key, await video_profile(page))
    if not reserve(balance, price):
        return []
    videos = await flow.generate_video(args["prompt"], timeout_s=480)
    if len(videos) != 1 or not is_uuid(videos[0].media_id):
        raise CreationError("未确认本次镜头，勿重复生成。")
    return [
        (
            videos[0].media_id,
            {
                "project": project,
                "workflow": videos[0].workflow_id,
                "cost": price,
                "model": options.model.label,
                "requested_seconds": options.duration,
            },
        )
    ]


async def download_music(page, key, clip, target):
    music, actual = await music_page(page)
    require_account(key, actual)
    await music.goto_song(verify_clip_id(clip))
    if page.url.split("?")[0].rstrip("/") != f"{ROOT}/song/{clip}":
        raise CreationError("歌曲页面发生跳转，已停止下载。")
    async with page.expect_download(timeout=120000) as event:
        await music.song_menu("Download", "MP3")
    download = await event.value
    try:
        await download.save_as(target)
    finally:
        with contextlib.suppress(Exception):
            await download.delete()


async def download_video(page, key, clip, info, target):
    project = info["project"]
    if not is_uuid(project) or not is_uuid(clip):
        raise CreationError("无效的镜头编号。")
    flow = FlowPage(page, project)
    await flow.reload()
    require_account(key, await video_profile(page))
    url = (await flow.fresh_media_urls()).get(clip, {}).get("video", "")
    if url.split("?")[0] != VIDEO_URL_PREFIX + clip:
        raise CreationError("无法核实本次视频文件，请稍后重试导出。")
    response = await page.context.request.get(url, max_redirects=0, timeout=60000)
    try:
        if response.status != 200 or int(response.headers.get("content-length", 0)) > media.MAX_BYTES:
            raise CreationError("视频下载失败或文件过大。")
        target.write_bytes(await response.body())
    finally:
        await response.dispose()
