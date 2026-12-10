"""Prepare a local video snapshot for WeChat without modifying the input."""
from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from app.utils.video_frames import _resolve_media_tools, _run_command


VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".wmv", ".3gp"})
MP4_SUFFIXES = {".mp4", ".mov", ".m4v", ".3gp"}
H264_PROFILES = {"Main", "Baseline", "Constrained Baseline"}
AAC_SAMPLE_RATES = {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000}
AUDIO_BITRATE = 64_000


class VideoCompatError(RuntimeError):
    error_code = "video_compat_failed"


@dataclass(frozen=True)
class PreparedVideo:
    path: Path
    mode: str


@dataclass(frozen=True)
class _VideoInfo:
    duration: float
    fps: Fraction
    video: dict
    audio: list[dict]
    stream_count: int
    mp4: bool
    faststart: bool
    size: int

    def compatible(self, max_bytes, max_side, max_fps):
        video = self.video
        width, height = int(video["width"]), int(video["height"])
        return (
            self.mp4 and 0 < self.size <= max_bytes
            and video.get("codec_name") == "h264" and video.get("profile") in H264_PROFILES
            and video.get("pix_fmt") == "yuv420p"
            and 0 < width <= max_side and 0 < height <= max_side and not (width % 2 or height % 2)
            and self.fps <= max_fps and len(self.audio) <= 1 and self.stream_count == 1 + len(self.audio)
            and all(a.get("codec_name") == "aac" and a.get("profile") == "LC"
                    and int(a.get("sample_rate") or 0) in AAC_SAMPLE_RATES
                    and a.get("channels") in {1, 2} for a in self.audio)
        )


def _limit(name, value, default, *, minimum=1):
    if value is None:
        value = int(os.environ.get(f"MABOBOT_WECHAT_VIDEO_{name}", default))
    if value < minimum:
        raise ValueError(f"Invalid video limit: {name}")
    return value


def _run(command, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("微信视频准备超时")
    result = _run_command(command, timeout=remaining)
    if time.monotonic() >= deadline:
        raise TimeoutError("微信视频准备超时")
    if result.returncode or result.stderr.strip():
        raise VideoCompatError(f"微信视频工具执行失败: {result.stderr.strip()[-400:]}")
    return result.stdout


def _mp4_faststart(path, size):
    """Read top-level atom headers and skip payloads, including extended sizes."""
    with path.open("rb") as stream:
        first_media = None
        position = 0
        while position + 8 <= size:
            stream.seek(position)
            length, tag = struct.unpack(">I4s", stream.read(8))
            header_size = 8
            if length == 1:
                length, = struct.unpack(">Q", stream.read(8))
                header_size = 16
            elif length == 0:
                length = size - position
            if length < header_size or position + length > size:
                return False
            if tag == b"mdat":
                return first_media == b"moov"
            if tag == b"moov":
                first_media = tag
            position += length
    return False


def _probe(path, ffprobe, deadline):
    raw = json.loads(_run([ffprobe, "-v", "error", "-protocol_whitelist", "file",
                           "-show_format", "-show_streams", "-of", "json", str(path)], deadline))
    streams = raw["streams"]
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    if video is None:
        raise VideoCompatError("未找到有效的视频流")
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    info = raw["format"]
    duration = float(info["duration"])
    rates = [Fraction(rate) for key in ("avg_frame_rate", "r_frame_rate")
             if (rate := video.get(key)) and rate not in {"0/0", "N/A"}]
    fps = max(rates, default=Fraction(0))
    if not math.isfinite(duration) or duration <= 0 or fps <= 0:
        raise VideoCompatError("视频时长或帧率无法确认")
    size = path.stat().st_size
    mp4 = path.suffix.lower() in MP4_SUFFIXES and "mp4" in info["format_name"].split(",")
    return _VideoInfo(duration, fps, video, audio, len(streams), mp4,
                      mp4 and _mp4_faststart(path, size), size)


def _verify(output, original, limits):
    if not output.compatible(*limits) or not output.faststart or len(output.audio) != bool(original.audio):
        raise VideoCompatError("微信视频输出未达到兼容规格")
    if abs(output.duration - original.duration) > max(0.25, 2 / float(output.fps)):
        raise VideoCompatError("微信视频输出时长与原文件不符")


def prepare_wechat_video(
    source: Path, output_dir: Path, *, deadline: float | None = None,
    target_bytes: int | None = None, max_side: int | None = None, max_fps: int | None = None,
) -> PreparedVideo:
    """Probe, optionally remux or transcode, and verify actual send bytes."""
    source = Path(source).absolute()
    if source.suffix.lower() not in VIDEO_SUFFIXES:
        return PreparedVideo(source, "passthrough")
    deadline = time.monotonic() + 180 if deadline is None else deadline
    try:
        limits = (_limit("MAX_BYTES", target_bytes, 8_000_000),
                  _limit("MAX_SIDE", max_side, 640, minimum=2), _limit("MAX_FPS", max_fps, 24))
        byte_limit, side, fps = limits
        ffmpeg, ffprobe = _resolve_media_tools()
        info = _probe(source, ffprobe, deadline)
        compatible = info.compatible(*limits)
        if compatible and info.faststart:
            return PreparedVideo(source, "passthrough")

        output_dir = Path(output_dir).absolute()
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / source.with_suffix(".mp4").name
        if destination.exists() or destination == source:
            raise VideoCompatError("微信视频输出路径已存在")
        with TemporaryDirectory(prefix="encode-", dir=output_dir) as scratch:
            encoded = Path(scratch) / "video.mp4"
            command = [ffmpeg, "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file",
                       "-i", str(source), "-map", f'0:{info.video["index"]}']
            if info.audio:
                command += ["-map", f'0:{info.audio[0]["index"]}']
            if compatible:
                try:
                    _run([*command, "-c", "copy", "-movflags", "+faststart", str(encoded)], deadline)
                    _verify(_probe(encoded, ffprobe, deadline), info, limits)
                except VideoCompatError:
                    pass
                else:
                    encoded.rename(destination)
                    return PreparedVideo(destination, "remux")

            rate = max(16_000, int(byte_limit * 8 * 0.95 / info.duration)
                       - (AUDIO_BITRATE if info.audio else 0))
            filters = (f"scale=w='min(iw,{side})':h='min(ih,{side})':"
                       f"force_original_aspect_ratio=decrease:force_divisible_by=2,fps={min(info.fps, fps)}")
            encode = [*command, "-map_metadata", "-1", "-map_chapters", "-1",
                      "-vf", filters, "-c:v", "libx264", "-profile:v", "main",
                      "-pix_fmt", "yuv420p", "-b:v", str(rate), "-passlogfile", str(Path(scratch) / "pass")]
            _run([*encode, "-pass", "1", "-an", "-f", "null", os.devnull], deadline)
            audio = (["-c:a", "aac", "-profile:a", "aac_low", "-b:a", str(AUDIO_BITRATE), "-ar", "24000",
                      "-ac", str(min(2, info.audio[0]["channels"]))] if info.audio else ["-an"])
            _run([*encode, "-pass", "2", *audio, "-movflags", "+faststart", str(encoded)], deadline)
            converted = _probe(encoded, ffprobe, deadline)
            _verify(converted, info, limits)
            if converted.video["profile"] != "Main" or any(int(a["sample_rate"]) != 24000 for a in converted.audio):
                raise VideoCompatError("微信视频输出未达到转码规格")
            encoded.rename(destination)
        return PreparedVideo(destination, "transcode")
    except VideoCompatError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError,
            ZeroDivisionError, OverflowError, struct.error) as exc:
        raise VideoCompatError(f"微信视频兼容准备失败: {exc}") from exc
