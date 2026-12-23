"""Bounded local editing. No shell, remote URLs, model paths or user filter graphs."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

from .store import CreationError


FORMATS = {".mp3": "mp3", ".m4a": "mov", ".mp4": "mov", ".mov": "mov", ".wav": "wav",
           ".png": "png_pipe", ".jpg": "jpeg_pipe", ".jpeg": "jpeg_pipe", ".webp": "webp_pipe"}
MAX_BYTES = 160 * 1024 * 1024


def stage(browser, source, check, *, title=None):
    from app.services.codex_proxy.client import _artifact_output_dir_is_safe
    check()
    if not _artifact_output_dir_is_safe(browser.output_dir) or not 0 < source.stat().st_size <= MAX_BYTES:
        raise CreationError("成果过大或输出目录不可用")
    from app.services.wechat_file_store import safe_path_component
    if title:
        folder = browser.output_dir / uuid.uuid4().hex
        folder.mkdir()
        target = folder / (safe_path_component(title, fallback="Flow", max_length=70) + source.suffix)
    else:
        target = browser.output_dir / (uuid.uuid4().hex + source.suffix)
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    check()
    return browser.delivery_refs.issue([target])[0]


def resolve(browser, ref, generated):
    from app.services.codex_delivery import collect_selected_files
    if ref.startswith("reference:"):
        from app.services.chat_image_references import resolve_reference
        from app.services.codex_browser_tool import CodexBrowserToolError
        try:
            path = resolve_reference(browser, ref)
        except CodexBrowserToolError as exc:
            raise CreationError(str(exc)) from None
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise CreationError("请使用静态图片作为参考")
        return path
    refs = browser.delivery_refs.snapshot()
    if ref not in refs:
        raise CreationError("请先通过 artifacts.list 获取本轮有效素材编号")
    files = collect_selected_files([ref], delivery_files=refs, generated_paths=list(generated),
                                   output_dir=browser.output_dir, use_wsl=browser.use_wsl)
    path = Path(files[0]["path"])
    if path.suffix.lower() not in FORMATS or path.stat().st_size > MAX_BYTES:
        raise CreationError("不支持的媒体类型或文件过大")
    return path


def motion_gif(browser, source, approved, check, center_crop):
    from app.services.wechat_file_store import sha256_file
    from app.utils.video_frames import _resolve_media_tools

    check()
    with tempfile.TemporaryDirectory(prefix="flow-gif-") as tmp:
        directory = Path(tmp)
        clip, target = directory / "shot.mp4", directory / "sticker.gif"
        shutil.copyfile(source, clip)
        if sha256_file(clip) not in approved:
            raise CreationError("请先验收本轮原始 Flow 镜头，禁止使用替换或拼接的视频。")
        ffmpeg, _ = _resolve_media_tools()
        crop = "crop='min(iw,ih*1.25)':'min(ih,iw*1.25)'," if center_crop else ""
        graph = (crop + "fps=15,scale=360:360:force_original_aspect_ratio=decrease:flags=lanczos,"
                 "split[a][b];[a]palettegen[p];[b][p]paletteuse=dither=bayer:bayer_scale=3")
        _run([ffmpeg, "-nostdin", "-v", "error", *_input(clip), "-filter_complex", graph,
              "-loop", "0", str(target)], directory, check, 60)
        digest = sha256_file(target)
        ref = stage(browser, target, check)
        browser.delivery_refs.motion_gif.approved.add(digest)
        return {"delivery_refs": [ref], "format": "gif"}


def video_references(browser, args, generated, directory, check):
    """Snapshot approved stills before the browser starts. Do not upload names or EXIF."""
    from PIL import Image, ImageOps

    first, last = args.get("start_ref"), args.get("end_ref")
    ingredients = args.get("reference_refs", [])
    if last and not first:
        raise CreationError("指定尾帧时也需要首帧")
    if first and ingredients:
        raise CreationError("请选择首尾帧或多图参考中的一种模式")
    paths = []
    for ref in ingredients or [x for x in (first, last) if x]:
        check()
        source = resolve(browser, ref, generated)
        if source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise CreationError("视频参考素材必须为本轮的静态图片")
        try:
            with Image.open(source, formats=["JPEG", "PNG", "WEBP"]) as original:
                if original.width * original.height > 40_000_000 or original.is_animated:
                    raise CreationError("请使用 4000 万像素以内的静态参考图")
                picture = ImageOps.exif_transpose(original)
                picture.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                if "A" in picture.getbands() or "transparency" in picture.info:
                    rgba = picture.convert("RGBA")
                    picture = Image.new("RGB", rgba.size, "white")
                    picture.paste(rgba, mask=rgba.getchannel("A"))
                else:
                    picture = picture.convert("RGB")
                picture.info.clear()
                target = directory / f"ref-{uuid.uuid4().hex}.jpg"
                picture.save(target, format="JPEG", quality=92)
                paths.append(target)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise CreationError("无法读取视频参考图，请检查文件") from exc
    return paths


def _run(command, directory, check, limit):
    check()
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(command, cwd=directory, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic() + limit
            while process.poll() is None:
                check()
                if time.monotonic() >= deadline:
                    raise CreationError("媒体处理超时")
                time.sleep(.2)
            if process.returncode:
                raise CreationError("媒体处理失败，请检查素材、字体和 FFmpeg 编码支持")
            output.seek(0)
            return output.read(65536)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _input(path, *, demuxer=None):
    return ["-protocol_whitelist", "file", "-f", demuxer or FORMATS[path.suffix.lower()], "-i", str(path)]


def inspect(path, check):
    from app.utils.video_frames import _resolve_media_tools
    _, probe = _resolve_media_tools()
    # External editors can produce additional delivery formats. Keep editing inputs restricted.
    extra = {".avi": "avi", ".mkv": "matroska", ".webm": "matroska"}
    raw = _run([probe, "-v", "error", "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height,duration:stream_disposition=attached_pic",
                "-of", "json", *_input(path, demuxer=extra.get(path.suffix.lower()))],
               path.parent, check, 20)
    data = json.loads(raw)
    return {"duration": float(data.get("format", {}).get("duration", 0)), "streams": data["streams"]}


def selected_movie(browser, selected, audio_refs, shots, check, *, shot_hashes, policy, soundtrack):
    """Validate one selected edit. Only a full-song MV must match the source track."""
    from app.services.codex_delivery import collect_selected_files

    refs = browser.delivery_refs.snapshot()
    candidates = [ref for ref in dict.fromkeys(selected)
                  if ref not in shots and Path(refs.get(ref, ref)).suffix.lower() == ".mp4"]
    if len(candidates) != 1 or not (soundtrack or audio_refs):
        return None
    movie = candidates[0]
    checked = collect_selected_files(
        [movie] if soundtrack else [movie, *audio_refs], delivery_files=refs, generated_paths=[],
        output_dir=browser.output_dir, use_wsl=browser.use_wsl,
    )
    video = checked[0]
    path = Path(video["path"])
    if (video["size"] > MAX_BYTES or video["sha256"] in shot_hashes
            or any(refs.get(ref) == str(path) for ref in shots)):
        return None
    info = inspect(path, check)
    policy.check_length(info["duration"])

    def complete(duration):
        kinds = set()
        for stream in info["streams"]:
            if stream.get("disposition", {}).get("attached_pic"):
                continue
            seconds = float(stream.get("duration", 0))
            if seconds > 0 and abs(seconds - duration) <= 0.5:
                kinds.add(stream["codec_type"])
        return duration > 0 and {"audio", "video"} <= kinds

    if soundtrack:
        # The score can be trimmed or mixed with narration. Validate the finished timeline.
        return (movie, None, video) if complete(info["duration"]) else None
    for track in checked[1:]:
        if Path(track["path"]).suffix.lower() != ".mp3":
            continue
        duration = inspect(Path(track["path"]), check)["duration"]
        if 0 < duration <= 900 and complete(duration):
            return movie, track, video
    return None


def save_movie_project(browser, store, account, scope, track, video):
    """Keep a flattened timeline so the original chat can restore the finished edit."""
    root = browser.output_dir.resolve()
    sources = {key: {"name": Path(item["path"]).relative_to(root).as_posix(), "hash": item["sha256"]}
               for key, item in (("audio", track), ("movie", video)) if item is not None}
    title = Path(video["name"]).stem
    # Keep the narration and final mix on restore, even if the score is gone.
    plan = {"title": title, "audio": "audio" if track else "movie",
            "scenes": [{"ref": "movie", "start": 0}], "fade": False}
    return store.save_project(account, scope, title, plan, {
        "request": root.parent.name, "sources": sources, "final": ["movie"],
    })


def _timestamp(seconds):
    ms = int(round(seconds * 1000))
    return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"


def subtitles(cues):
    blocks = []
    previous = 0
    for cue in cues:
        start, end = cue["start"], cue["end"]
        if not previous <= start < end <= 900:
            raise CreationError("请按顺序提供互不重叠的字幕时间")
        previous = end
        text = " ".join(cue["text"].split()).translate(str.maketrans("{}", "（）", "<>\\"))
        blocks.append(f"{len(blocks)+1}\n{_timestamp(start)} --> {_timestamp(end)}\n{text}\n\n")
    return "".join(blocks)


def _plan_scenes(browser, scenes, total, fps, generated, check):
    """Check the whole timeline before encoding. Do not silently pad missing action."""
    if scenes[0]["start"] != 0:
        raise CreationError("首个场景须从 0 秒开始")
    sources, lengths, cuts, gaps = {}, {}, [], []
    ends = [scene["start"] for scene in scenes[1:]] + [total]
    for index, (scene, end) in enumerate(zip(scenes, ends), 1):
        start = scene["start"]
        if not start < end <= total:
            raise CreationError("分镜时间必须递增且不超过音轨长度")
        frames = round(end * fps) - round(start * fps)
        if frames <= 0:
            raise CreationError("镜头时长不足一帧")
        ref = scene["ref"]
        if ref not in sources:
            sources[ref] = resolve(browser, ref, generated)
        path = sources[ref]
        offset = scene.get("offset", 0)
        still = FORMATS[path.suffix.lower()].endswith("_pipe")
        speed_factor = 1
        if still and offset:
            raise CreationError("静态图不支持 offset")
        if not still:
            if ref not in lengths:
                info = inspect(path, check)
                stream = next((s for s in info["streams"] if s["codec_type"] == "video"
                               and not s.get("disposition", {}).get("attached_pic")), None)
                if not stream:
                    raise CreationError(f"第 {index} 段缺少视频画面")
                lengths[ref] = float(stream.get("duration") or info["duration"])
            available = lengths[ref] - offset
            needed = frames / fps
            if available < 1 / fps:
                raise CreationError(f"第 {index} 段 offset 超出视频时长")
            if available < needed and scene.get("motion") != "hold":
                if needed > available * 1.12 + 1 / fps:
                    gaps.append(f"第 {index} 段缺 {needed-available:.2f} 秒")
                else:
                    speed_factor = needed / available
        cuts.append((path, start, frames, still, speed_factor))
    if gaps:
        raise CreationError("、".join(gaps) + "。请调整切点、素材起点或补足动作镜头，只有刻意定格才设 motion=hold。")
    return sources, cuts


def render(browser, args, generated, check, save=None):
    """Each scene starts on the song timeline. End the final scene at the measured duration."""
    from app.utils.video_frames import _resolve_media_tools
    ffmpeg, _ = _resolve_media_tools()
    command = [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-filter_threads", "2"]
    width, height = (720, 1280) if args.get("portrait") else (1280, 720)
    audio = resolve(browser, args["audio"], generated)
    info = inspect(audio, check)
    total = info["duration"]
    if not 0 < total <= 900 or not any(s["codec_type"] == "audio" for s in info["streams"]):
        raise CreationError("需要 15 分钟以内的有效音轨")
    scenes = args["scenes"]
    fps = 24
    sources, cuts = _plan_scenes(browser, scenes, total, fps, generated, check)
    with tempfile.TemporaryDirectory(prefix="mabobot-edit-") as temp:
        root = Path(temp)
        manifest = []
        captions = args.get("captions")
        if captions:
            (root / "lyrics.srt").write_text(subtitles(captions), encoding="utf-8")
            font = "Microsoft YaHei" if os.name == "nt" else "Noto Sans CJK SC"
            style = (f"FontName={font},FontSize=16,Bold=-1,PrimaryColour=&H00EDFAFF,"
                     "OutlineColour=&H001E1211,BackColour=&H80000000,Outline=1.3,Shadow=0.7,MarginV=17,Alignment=2")
        for index, (path, start, frames, still, speed_factor) in enumerate(cuts):
            scene = scenes[index]
            seek = ["-ss", str(scene["offset"])] if scene.get("offset") else []
            base = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1"
            if still:
                # Oversample the crop to reduce single-pixel jitter on slow moves.
                zoom = {"in": f"1+0.12*on/{frames}", "out": f"1.12-0.12*on/{frames}",
                        "hold": "1"}[scene.get("motion", "in")]
                base += (f",scale=iw*2:ih*2,zoompan=z='{zoom}':x='iw/2-iw/zoom/2':"
                         f"y='ih/2-ih/zoom/2':d={frames}:s={width}x{height}:fps={fps}")
            else:
                pad = frames if scene.get("motion") == "hold" else 2
                base += f",setpts=(PTS-STARTPTS)*{speed_factor:.8f},fps={fps},tpad=stop_mode=clone:stop={pad}"
            if frames >= 48 and args.get("fade", False):
                base += f",fade=in:s=0:n=6,fade=out:s={frames-6}:n=6"
            if captions:
                # Give libass the absolute song clock during the existing shot encode,
                # then return to a zero-based stream for concatenation without re-encoding.
                base += (f",setpts=PTS-STARTPTS+{round(start * fps)},"
                         f"subtitles=lyrics.srt:force_style='{style}',setpts=PTS-STARTPTS")
            name = f"scene{index}.mp4"
            _run([*command, *seek, *_input(path), "-an", "-vf", base, "-frames:v", str(frames),
                  "-c:v", "libx264", "-threads", "3", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                  "-crf", "21", name], root, check, 360)
            manifest.append(f"file '{name}'\n")
        (root / "shots.txt").write_text("".join(manifest), encoding="ascii")
        result = root / "video.mp4"
        _run([*command, "-protocol_whitelist", "file", "-f", "concat", "-safe", "1", "-i", "shots.txt",
              *_input(audio), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
              "-movflags", "+faststart", "-t", str(total), result.name], root, check, 600)
        final = inspect(result, check)
        if {s["codec_type"] for s in final["streams"] if abs(float(s.get("duration", 0))-total) <= .25} != {"audio", "video"}:
            raise CreationError("合成结果音画校验未通过")
        title = args.get("title") or "音乐视频"
        refs = [stage(browser, result, check, title=title + " - MV")]
        if captions and args.get("export_lyrics"):
            lyrics = root / "lyrics.lrc"
            lyrics.write_text("".join(f"[{int(c['start']//60):02}:{c['start']%60:05.2f}]{c['text']}\n"
                                      for c in captions), encoding="utf-8")
            refs.append(stage(browser, lyrics, check, title=title))
        output = {"duration": total, "delivery_refs": refs, "formats": ["mp4", "lrc"][:len(refs)]}
        if save:
            check()
            paths = {**sources, args["audio"]: audio}
            outputs = browser.delivery_refs.snapshot()
            paths.update({ref: Path(outputs[ref]) for ref in refs})
            from app.services.wechat_file_store import sha256_file
            root_dir = browser.output_dir.resolve()
            files = {}
            for key, path in paths.items():
                # Never make a reference-only image selectable for delivery, even after restoration.
                base = root_dir.parent / "inputs" if key.startswith("reference:") else root_dir
                files[key] = {"name": path.resolve().relative_to(base).as_posix(), "hash": sha256_file(path)}
            output["project"] = save({"request": root_dir.parent.name, "sources": files, "final": refs})
        return output


def restore(browser, plan, files, check):
    """Rehydrate only unchanged artifacts in the same chat root, honoring artifact retention."""
    from app.services.codex_proxy.client import _iter_artifact_files
    from app.services.wechat_file_store import sha256_file
    root = browser.output_dir.parent.parent.resolve()
    directory = root / files["request"] / "outputs"
    if directory.resolve().parent.parent != root:
        raise CreationError("项目目录无效")
    available = {path.relative_to(directory).as_posix(): path for path, _ in _iter_artifact_files(directory)}
    inputs = directory.parent / "inputs"
    new = {}
    for key, record in files["sources"].items():
        check()
        if key.startswith("reference:"):
            from app.services.chat_image_references import issue_reference, linked_image_path
            source = inputs / record["name"]
            dest = browser.request_dir / "inputs"
            if (source.parent != inputs or linked_image_path(source) or linked_image_path(dest)
                    or source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}
                    or not source.is_file() or source.stat().st_size > 50 * 1024 * 1024
                    or sha256_file(source) != record["hash"]):
                raise CreationError("原项目参考图已清理或发生变化，请重新选择素材")
            dest.mkdir(exist_ok=True)
            target = dest / ("reference-" + uuid.uuid4().hex + source.suffix)
            with source.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            if sha256_file(target) != record["hash"]:
                target.unlink(missing_ok=True)
                raise CreationError("复制期间参考图发生变化")
            new[key] = issue_reference(browser, target)
            continue
        source = available.get(record["name"])
        if not source or sha256_file(source) != record["hash"]:
            raise CreationError("原项目素材已清理或发生变化，请重新选择素材")
        ref = stage(browser, source, check, title=source.stem if key in files["final"] else None)
        target = Path(browser.delivery_refs.snapshot()[ref])
        if sha256_file(target) != record["hash"]:
            target.unlink(missing_ok=True)
            raise CreationError("复制期间原项目素材发生变化")
        new[key] = ref
    plan["audio"] = new[plan["audio"]]
    for scene in plan["scenes"]:
        scene["ref"] = new[scene["ref"]]
    return {"plan": plan, "delivery_refs": [new[key] for key in files["final"]]}
