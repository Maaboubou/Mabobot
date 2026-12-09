"""Validate sticker bytes and publish them to the shared emoticon cache."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
import time
from typing import Any
import warnings

from mabowx.param import WxParam
from mabowx.utils.media_files import commit_media_file


_EXTENSIONS = {"GIF": ".gif", "PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


@dataclass(frozen=True)
class EmoticonLimits:
    max_scan_bytes: int = 3 * 1024**3  # Shared by both passes, not per pass.
    chunk_bytes: int = 4 * 1024**2
    max_xml_bytes: int = 64 * 1024
    max_xml_candidates: int = 4096
    max_urls: int = 8
    max_download_bytes: int = 20 * 1024**2
    max_pixels: int = 16_000_000
    max_total_pixels: int = 128_000_000
    max_frames: int = 500
    max_reference_resources: int = 4  # Distinct files to fetch and compare for one quote.
    max_fallback_candidates: int = 20

    def __post_init__(self) -> None:
        for value in self.__dict__.values():
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("Emoticon limits must be positive integers")
        if self.chunk_bytes > 16 * 1024**2 or self.max_xml_bytes > 1024**2:
            raise ValueError("Emoticon block limits are too large")


class EmoticonResolutionError(Exception):
    """A fixed error code; exception text must never contain a CDN URL."""

    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


@dataclass
class _ImageBudget:
    deadline: float
    limits: EmoticonLimits

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise EmoticonResolutionError("deadline_exceeded")
        return remaining


def _validate_image(data: bytes, resource_md5: str, budget: _ImageBudget) -> dict[str, Any]:
    from PIL import Image

    budget.remaining()
    if not data or len(data) > budget.limits.max_download_bytes:
        raise EmoticonResolutionError("download_limit_exceeded")
    if hashlib.md5(data, usedforsecurity=False).hexdigest() != resource_md5:
        raise EmoticonResolutionError("resource_md5_mismatch")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as original:
                if original.format not in _EXTENSIONS:
                    raise EmoticonResolutionError("unsupported_image_format")
                image_format = original.format
                if original.width * original.height > budget.limits.max_pixels:
                    raise EmoticonResolutionError("image_limit_exceeded")
                original.verify()
            with Image.open(io.BytesIO(data)) as image:
                frames, total_pixels = 0, 0
                dimensions = image.size
                for index in range(budget.limits.max_frames + 1):
                    budget.remaining()
                    try:
                        image.seek(index)
                    except EOFError:
                        break
                    pixels = image.width * image.height
                    total_pixels += pixels
                    if (index >= budget.limits.max_frames or pixels <= 0
                            or pixels > budget.limits.max_pixels
                            or total_pixels > budget.limits.max_total_pixels):
                        raise EmoticonResolutionError("image_limit_exceeded")
                    image.load()
                    frames += 1
                budget.remaining()
        return {"format": image_format.lower(), "extension": _EXTENSIONS[image_format],
                "size": list(dimensions), "frames": frames, "bytes": len(data)}
    except EmoticonResolutionError:
        raise
    except Exception:
        raise EmoticonResolutionError("invalid_image") from None


def _cached_original(directory: Path, md5: str, budget: _ImageBudget):
    for extension in _EXTENSIONS.values():
        path = directory / (md5 + extension)
        if path.is_symlink() or not path.is_file():
            continue
        try:
            with path.open("rb") as source:
                data = source.read(budget.limits.max_download_bytes + 1)
            info = _validate_image(data, md5, budget)
            if info["extension"] == extension:
                return path, info
        except EmoticonResolutionError as exc:
            if exc.status == "deadline_exceeded":
                raise
        except OSError:
            continue
    return None


def _persist_original(directory: Path, md5: str, data: bytes, extension: str, budget: _ImageBudget) -> Path:
    budget.remaining()
    target = directory / (md5 + extension)

    def stage(temporary):
        if target.is_symlink():
            raise EmoticonResolutionError("cache_path_rejected")
        temporary.write_bytes(data)
        if temporary.read_bytes() != data:
            raise OSError("表情文件复制内容不一致")

    def reuse_existing():
        if target.is_symlink() or not target.is_file():
            return False
        try:
            with target.open("rb") as source:
                existing = source.read(budget.limits.max_download_bytes + 1)
        except FileNotFoundError:
            return False
        if existing == data:
            budget.remaining()
            return True
        if hashlib.md5(existing, usedforsecurity=False).hexdigest() == md5:
            raise EmoticonResolutionError("cache_content_conflict")
        return False

    try:
        return commit_media_file(target, stage, deadline=budget.deadline, reuse_existing=reuse_existing)
    except TimeoutError as exc:
        raise EmoticonResolutionError("deadline_exceeded") from exc


def emoticon_cache_dir(save_path: str | Path | None = None) -> Path:
    return Path(save_path or WxParam.DEFAULT_SAVE_PATH).expanduser().resolve() / "emoticons"


def _read_gif(path: Path, budget: _ImageBudget) -> bytes:
    budget.remaining()
    with path.open("rb") as source:
        data = source.read(budget.limits.max_download_bytes + 1)
    if len(data) > budget.limits.max_download_bytes:
        raise EmoticonResolutionError("download_limit_exceeded")
    if not data.startswith((b"GIF87a", b"GIF89a")):
        raise EmoticonResolutionError("unsupported_image_format")
    return data


def cache_sent_gif(path: str | Path) -> Path | None:
    """Publish a validated sent GIF under the MD5 of its unchanged bytes."""
    path = Path(path)
    if path.suffix.casefold() != ".gif":
        return None
    budget = _ImageBudget(time.monotonic() + 5.0, EmoticonLimits())
    data = _read_gif(path, budget)
    md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
    info = _validate_image(data, md5, budget)
    if info["format"] != "gif":
        raise EmoticonResolutionError("unsupported_image_format")
    return _persist_original(emoticon_cache_dir(), md5, data, ".gif", budget)
