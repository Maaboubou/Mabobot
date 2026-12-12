"""Original attachment path metadata and bounded download coordination."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import threading
import time
import warnings
from datetime import datetime, timezone

from PIL import Image

_lock = threading.Lock()
_pending = {}
_IMAGE_EXTENSIONS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp", "GIF": ".gif", "BMP": ".bmp"}


def attachment_attempt_time():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def attachment_failure(error_code, *, retryable=False, attempted_at=None, message=""):
    code = error_code if isinstance(error_code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", error_code) else "image_download_failed"
    return {"status": "failed", "error_code": code, "retryable": bool(retryable),
            "attempted_at": attempted_at or attachment_attempt_time(),
            "error": message or "机器人本地暂时没能取到这张图"}


def quote_has_image(metadata):
    return (metadata.get("has_quote_image") is True or metadata.get("has_quote_emotion") is True
            or str(metadata.get("quote_content") or "").strip() in {"图片", "[图片]", "动画表情", "[动画表情]"})


def ready_attachment_exists(attachment):
    if not isinstance(attachment, dict) or attachment.get("status") != "ready" or not attachment.get("path"):
        return False
    from app.services.wechat_file_store import local_path_from_external

    try:
        path = local_path_from_external(attachment["path"])
        return path.is_file() and path.stat().st_size > 0
    except (OSError, TypeError, ValueError):
        return False


class _ImageArchiveValidationError(ValueError):
    pass


def begin_attachment(chat, row_id, *, read_deadline=None):
    done = threading.Event()
    with _lock:
        _pending[(chat, row_id)] = (done, read_deadline)
    return done


def finish_attachment(chat, row_id):
    with _lock:
        entry = _pending.pop((chat, row_id), None)
    if entry:
        entry[0].set()


def wait_for_candidate_read(chat, row):
    """Only an explicit read waits for a follow-on image still being archived."""
    with _lock:
        for source, legacy_id in row.get("source_refs", ()):
            entry = _pending.get((chat, legacy_id)) if source == "legacy_uuid" else None
            if entry and entry[1] is not None:
                break
        else:
            return False
    done, deadline = entry
    done.wait(max(0, deadline - time.monotonic()))
    return True


def wait_for_attachments(chat, timeout=3.0):
    """Wait once for current downloads, never for image understanding."""
    deadline = time.monotonic() + timeout
    with _lock:
        pending = [done for (name, _), (done, read_deadline) in _pending.items()
                   if name == chat and read_deadline is None]
    for done in pending:
        done.wait(max(0, deadline - time.monotonic()))


def attachment_metadata(source_path, *, name=""):
    """Record an existing file without creating a copy, link or directory."""
    from app.services.wechat_file_store import local_path_from_external

    source = local_path_from_external(source_path).absolute()
    if not source.is_file():
        raise FileNotFoundError("附件文件不可用")
    return {"status": "ready", "path": str(source),
            "name": name or source.name, "size": source.stat().st_size}


def archive_image_attachment(directory, chat, source_path):
    """Publish verified image bytes once under the chat's content hash."""
    from app.history.image_reader import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_VIEW_IMAGE_FRAMES
    from app.services.wechat_file_store import local_path_from_external
    from mabowx.utils.media_files import commit_media_file

    if not source_path:
        raise FileNotFoundError("图片下载未返回路径")
    source = local_path_from_external(source_path)
    info = source.stat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise _ImageArchiveValidationError("图片附件必须是非空普通文件")
    if info.st_size > MAX_IMAGE_BYTES:
        raise _ImageArchiveValidationError("图片附件超过 20 MiB")
    with source.open("rb") as stream:
        data = stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise _ImageArchiveValidationError("图片附件超过 20 MiB")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as picture:
            suffix = _IMAGE_EXTENSIONS.get(picture.format)
            if not suffix or picture.width * picture.height > MAX_IMAGE_PIXELS:
                raise _ImageArchiveValidationError("本地文件的图片格式或尺寸不受支持")
            if getattr(picture, "n_frames", 1) > MAX_VIEW_IMAGE_FRAMES:
                raise _ImageArchiveValidationError("动画图片帧数超过读取上限")
            picture.verify()
        with Image.open(io.BytesIO(data)) as picture:
            picture.load()

    chat_hash = hashlib.sha256(chat.encode("utf-8")).hexdigest()[:24]
    digest = hashlib.sha256(data).hexdigest()
    destination = Path(directory).absolute() / chat_hash / (digest + suffix)
    if destination.parent.resolve() != destination.parent:
        raise ValueError("图片归档目录包含链接")

    def existing_matches():
        try:
            saved = destination.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(saved.st_mode) or getattr(saved, "st_file_attributes", 0) & 0x400:
            raise ValueError("归档图片路径不是普通文件")
        if saved.st_size != len(data):
            return False
        with destination.open("rb") as stream:
            return stream.read(len(data) + 1) == data

    def stage(path):
        with path.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    commit_media_file(destination, stage, deadline=time.monotonic() + 5, reuse_existing=existing_matches)
    return {"status": "ready", "path": str(destination), "name": source.name, "size": len(data)}


def archive_image_attempt(directory, chat, source_path, *, attempted_at):
    """Archive an image and report only safe diagnostics from the host."""
    try:
        return archive_image_attachment(directory, chat, source_path)
    except FileNotFoundError:
        return attachment_failure("image_file_missing", retryable=True, attempted_at=attempted_at)
    except _ImageArchiveValidationError as exc:
        return attachment_failure("image_archive_validation_failed", attempted_at=attempted_at, message=str(exc))
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return attachment_failure("image_archive_failed", attempted_at=attempted_at,
                                  message="机器人本地未能验证或保存图片文件")


def attachment_text(message):
    attachment = (message.get("metadata") or {}).get("attachment") or {}
    status = attachment.get("status")
    image_id = str(message.get("id") or "") if message.get("message_type") in {"image", "emotion", "quote"} else ""
    read_hint = (f'图片附件 ID（attachment_id）：{image_id}；需要看图时调用 history.read_attachment。\n'
                 if image_id and attachment else "")
    if status == "pending":
        return read_hint + "附件路径正在获取，尚未就绪。"
    if status == "failed":
        return read_hint + "附件路径获取失败，暂无可读取路径。"
    path = str(attachment.get("path") or "")
    if status != "ready" or not path:
        return ""
    # Include both host and WSL forms when the bot runs on Windows. The runtime
    # profile decides which environment Codex uses, independently of logging.
    paths = [path]
    if re.match(r"^[A-Za-z]:[\\/]", path):
        windows = PureWindowsPath(path)
        paths.append(str(PurePosixPath('/mnt', windows.drive[0].lower(), *windows.parts[1:])))
    hint = read_hint or ("若当前任务需要图片内容，可通过 history.range 查找该图片的 attachment_id，再调用 history.read_attachment。\n" if message.get("message_type") in {"image", "emotion", "quote"} else "")
    return hint + "附件路径：" + "；WSL 路径：".join(paths)
