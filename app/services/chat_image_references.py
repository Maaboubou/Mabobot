"""Chat-owned avatar snapshots and task-local, non-deliverable reference images."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import uuid

from PIL import Image

from app.services.codex_browser_tool import CodexBrowserToolError, _is_link_like


def linked_image_path(path: Path) -> bool:
    for part in (path, *path.parents):
        try:
            if _is_link_like(part) or getattr(part.lstat(), "st_file_attributes", 0) & 0x400:
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _catalog(chat):
    from app.services.chat_avatar_service import get_chat_avatar_service

    folder = get_chat_avatar_service().resolve_chat_avatars_dir(chat)
    if not folder:
        return {}
    index = folder / "index.json"
    if linked_image_path(index) or not index.is_file() or index.stat().st_size > 4 * 1024 * 1024:
        return {}
    try:
        data = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (
        not isinstance(data, dict)
        or data.get("chat_name") != chat
        or not isinstance(data.get("avatars"), dict)
    ):
        return {}
    records = {}
    for name, entry in data["avatars"].items():
        if not isinstance(entry, dict) or not name or name != entry.get("sender"):
            continue
        filename = entry.get("file")
        digest = entry.get("sha256")
        if (
            not isinstance(filename, str)
            or not re.fullmatch(r"[^/\\:]+\.png", filename, re.I)
            or not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)
        ):
            continue
        path = folder / filename
        if linked_image_path(path) or not path.is_file():
            continue
        key = json.dumps([chat, name, digest], ensure_ascii=False).encode()
        identity = "avatar:" + hashlib.sha256(key).hexdigest()[:32]
        records[identity] = (path, entry)
    return records


def list_avatars(chat, args):
    if not isinstance(args, dict) or set(args) - {"query", "offset", "limit"}:
        raise CodexBrowserToolError("头像查询参数无效")
    query, offset, limit = args.get("query", ""), args.get("offset", 0), args.get("limit", 50)
    if (
        not isinstance(query, str)
        or len(query) > 160
        or type(offset) != int
        or offset < 0
        or type(limit) != int
        or not 1 <= limit <= 100
    ):
        raise CodexBrowserToolError("头像查询参数无效")
    matches = []
    for identity, (_, entry) in _catalog(chat).items():
        if query.strip().casefold() in entry["sender"].casefold():
            matches.append(
                {
                    "avatar_id": identity,
                    "nickname": entry["sender"],
                    "is_bot": bool(entry.get("is_bot")),
                    "captured_at": entry.get("captured_at_iso"),
                    "width": entry.get("width"),
                    "height": entry.get("height"),
                }
            )
    return {
        "avatars": matches[offset : offset + limit],
        "total": len(matches),
        "next_offset": offset + limit if offset + limit < len(matches) else None,
        "untrusted_data": True,
    }


def avatar_inputs(chat, ids):
    from app.services.image_generation_service import ImageInput

    if not ids:
        return []
    records = _catalog(chat)
    result = []
    for identity in ids:
        if not isinstance(identity, str) or identity not in records:
            raise CodexBrowserToolError("本聊天没有此头像或头像已变更，请用 images.avatars 重新核对")
        path, entry = records[identity]
        try:
            with path.open("rb") as f:
                data = f.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise ValueError()
            with Image.open(io.BytesIO(data)) as image:
                if image.format != "PNG" or max(image.size) > 512 or image.is_animated:
                    raise ValueError()
                image.verify()
            result.append(ImageInput.from_bytes(data, "avatar.png"))
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise CodexBrowserToolError("头像文件已变化或无效，请重新查询") from exc
    return result


def issue_reference(browser, path):
    from app.services.wechat_file_store import sha256_file

    ref = "reference:" + uuid.uuid4().hex
    browser.reference_images[browser.chat_id, browser.request_id, ref] = (path, sha256_file(path))
    return ref


def current_image_hint(browser, paths):
    """Bind only current, host-staged inputs in the same order as the model sees them."""
    items = []
    for index, path in enumerate(paths, 1):
        if path.parent != browser.request_dir / "inputs" or path.suffix.lower() not in {
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
        }:
            continue
        if linked_image_path(path) or not path.is_file() or path.stat().st_size > 50 * 1024 * 1024:
            continue
        ref = issue_reference(browser, path)
        items.append(f"图片 {index} = {ref}")
    if not items:
        return ""
    return "\n\n本轮输入图编号（按附图顺序，仅供工具使用）\n" + "\n".join(items)


def resolve_reference(browser, ref):
    from app.services.wechat_file_store import sha256_file

    record = browser.reference_images.get((browser.chat_id, browser.request_id, ref))
    if record:
        path, digest = record
        if (
            not linked_image_path(path)
            and path.parent == browser.request_dir / "inputs"
            and path.is_file()
            and path.stat().st_size <= 50 * 1024 * 1024
            and sha256_file(path) == digest
        ):
            return path
    raise CodexBrowserToolError("参考图编号不属于本轮任务或文件已发生变化")
