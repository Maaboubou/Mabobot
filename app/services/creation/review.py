"""Request-scoped visual review of exported shots and finished edits."""

import math
from pathlib import Path
import tempfile
import uuid

from . import media
from .store import CreationError


def _frame(path, seconds, target, check, size):
    from app.utils.video_frames import _resolve_media_tools

    ffmpeg, _ = _resolve_media_tools()
    media._run([
        ffmpeg, "-v", "error", "-nostdin", "-ss", f"{seconds:.4f}", *media._input(path),
        "-map", "0:V:0", "-frames:v", "1", "-an", "-vf",
        f"scale='min(iw,{size})':'min(ih,{size})':force_original_aspect_ratio=decrease", "-q:v", "2", target.name,
    ], target.parent, check, 10)
    if not target.is_file():
        raise CreationError("未读到指定时间的视频帧，请检查片段时长和编码。")


def _duration(path, check, policy):
    info = media.inspect(path, check)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if not video:
        raise CreationError("没有可检查的动态视频轨道。")
    duration = float(video.get("duration") or info["duration"])
    if not math.isfinite(duration) or duration <= 0:
        raise CreationError("无法核实视频时长。")
    policy.check_length(max(duration, info["duration"]))
    return duration


def _sheets(path, times, directory, check):
    from PIL import Image, ImageDraw

    # Each page fits the existing 768px image feedback envelope, including portrait shots.
    sheets = []
    for index, seconds in enumerate(times):
        if index % 6 == 0:
            sheet = Image.new("RGB", (768, 768), "#11151c")
            draw = ImageDraw.Draw(sheet)
        target = directory / f"frame-{index}.jpg"
        _frame(path, seconds, target, check, 384)
        with Image.open(target) as frame:
            if index % 6 == 0:
                columns = 3 if frame.height > frame.width else 2
                width, height = 768 // columns, 768 // (6 // columns)
            frame.thumbnail((width - 2, height - 24))
            x, y = index % columns * width, index % 6 // columns * height
            sheet.paste(frame, (x + (width - frame.width) // 2, y + (height - 24 - frame.height) // 2))
            draw.text((x + 8, y + height - 22), f"{index + 1:02}    {seconds:.2f}s", fill="white")
        if index % 6 == 5 or index + 1 == len(times):
            dest = directory / f"page-{len(sheets)}.png"
            sheet.crop((0, 0, 768, y + height)).save(dest)
            sheets.append(dest)
    return sheets


class VisualReview:
    def __init__(self):
        self.pending = {}
        self.approved = set()
        self.rejected = {}
        self.latest_ref = None

    def preview(self, path, check, policy, *, at=None):
        from app.services.codex_image_tool import ImageToolResult
        from app.services.wechat_file_store import sha256_file

        if path.suffix.lower() not in {".mp4", ".mov"}:
            raise CreationError("请提供本轮 MP4 或 MOV 的文件编号。")
        digest = sha256_file(path)
        duration = _duration(path, check, policy)
        last = max(0, duration - 0.12)
        if at is None:
            start, end = 0, last
            count = min(18, max(6, math.ceil(duration * 2)))
        else:
            if not 0 <= at <= duration:
                raise CreationError("复查时间超出了视频时长。")
            start, end, count = min(last, max(0, at - 0.75)), min(last, at + 0.75), 12
        samples = [start + (end - start) * i / (count - 1) for i in range(count)]
        if at is not None:
            samples[min(range(count), key=lambda i: abs(samples[i] - at))] = min(last, at)
        times = sorted({round(t, 3) for t in samples})
        with tempfile.TemporaryDirectory(prefix="mabobot-review-") as directory:
            sheets = _sheets(path, times, Path(directory), check)
            result = ImageToolResult({
                "duration": duration, "sample_seconds": times, "untrusted_data": True,
                "layout": "Chronological, left to right, top to bottom. Visual samples only, no audio.",
            }, preview_paths=sheets)
            if len(result._previews) != len(sheets) or sha256_file(path) != digest:
                raise CreationError("预览不完整或文件发生变化，请重新检查。")
        check()
        if at is None:
            review_id = uuid.uuid4().hex
            self.pending[digest] = review_id
            self.approved.discard(digest)
            result.update(
                review_id=review_id,
                next_step="Display all pages before video.verdict. Track each subject against the background "
                          "and others through cuts. Check the requested outcome. Use video.review with at "
                          "in seconds for uncertain motion, interactions and transitions.",
            )
        else:
            result["next_step"] = "Use these close-ups with the full review. A detail alone cannot approve a film."
        return result

    def verdict(self, review_id, decision, observations):
        digest = next((key for key, value in self.pending.items() if value == review_id), None)
        if not digest or not observations.strip():
            raise CreationError("请先查看本轮全片抽帧并说明实际看到的画面。")
        if decision == "accept" and digest in self.rejected:
            raise CreationError("该版本已退回，请先实际修改，再验收新文件。")
        del self.pending[digest]
        if decision == "accept":
            self.approved.add(digest)
        else:
            self.rejected[digest] = observations.strip()
            return {"decision": decision, "visual_check_passed": False}
        return {"decision": decision, "visual_check_passed": True}

    def continuation_frame(self, path, directory, check, policy):
        from app.services.wechat_file_store import sha256_file

        digest = sha256_file(path)
        if digest not in self.approved:
            raise CreationError("续接前请先核对上一镜画面并通过验收。")
        duration = _duration(path, check, policy)
        target = directory / "continuation.jpg"
        _frame(path, max(0, duration - 0.12), target, check, 2048)
        if sha256_file(path) != digest:
            raise CreationError("上一镜已发生变化，请重新检查。")
        return target
