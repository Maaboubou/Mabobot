"""Freeze an owner-selected WeChat thumbnail or quote as a managed attachment."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

from app.services.antigravity_input import IMAGE_MESSAGE_TYPES
from app.services.antigravity_workspace import MAX_IMAGE_BYTES, _image_mime
from app.services.execution_contracts import ExecutionError, digest
from app.services.wechat_file_store import sha256_file
from app.utils.wechat_ingress_auth import sign_message


PURPOSE = "antigravity-image"
EXTENSIONS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


def image_file_id(delivery_id, message_id):
    return "agyimg_" + digest([delivery_id, message_id])


def fetch_attachment(bridge_url, asset, *, file_store, chat_name, delivery_id, deadline):
    import requests

    media, message_id = asset["media"], asset["message_id"]
    target = urlsplit(bridge_url)
    if (target.scheme != "http" or target.hostname not in {"localhost", "127.0.0.1", "::1"}
            or target.username or target.password or target.path not in {"", "/"} or target.query or target.fragment):
        raise ExecutionError("attachment_unavailable", "Antigravity 图片需通过本机微信监听器导入")
    body = {"purpose": PURPOSE, "chat_name": chat_name, "message_id": message_id, "media": media,
            "delivery_id": delivery_id}
    headers = sign_message(body)
    remaining = min(40, deadline - time.time())
    if not headers or remaining <= 1:
        raise ExecutionError("attachment_unavailable", "微信图片已超时或无法核验监听器")
    file_id = image_file_id(delivery_id, message_id)
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(bridge_url.rstrip("/") + "/api/antigravity_image", json=body, headers=headers,
                                    timeout=(min(2, remaining), remaining), allow_redirects=False)
        if response.status_code == 413:
            raise ExecutionError("attachment_limit", "单张 Antigravity 图片不能超过 2 MiB")
        receipt = response.json() if response.status_code == 200 else None
        if not isinstance(receipt, dict) or receipt.get("file_id") != file_id:
            raise ValueError("WeChat image did not return a verified managed ID")
        record = file_store.managed_file(chat_name=chat_name, file_id=file_id)
    except (requests.RequestException, OSError, ValueError) as exc:
        raise ExecutionError("attachment_unavailable", "微信图片已不可用，请重新发送") from exc
    return {"kind": "wechat_file", "id": file_id, "name": record["original_filename"],
            "size": record["file_size"], "sha256": record["sha256"]}


def capture_attachment(store, message, *, chat_name, message_id, delivery_id, media, received_at):
    from PIL import Image

    if media not in IMAGE_MESSAGE_TYPES:
        raise ValueError("Unsupported WeChat image type")
    file_id = image_file_id(delivery_id, message_id)
    try:
        store.managed_file(chat_name=chat_name, file_id=file_id)
        return file_id
    except FileNotFoundError:
        pass
    folder = store.prepare_download_dir(chat_name=chat_name, file_id=file_id, received_at=received_at)
    download = message.download if media == "image" else message.download_quote_media
    with TemporaryDirectory(dir=folder) as temp:
        path = Path(download(dir_path=Path(temp), timeout=28))
        if (path.parent.resolve() != Path(temp).resolve() or path.is_symlink() or not path.is_file()):
            raise ValueError("WeChat returned an unmanaged image path")
        size = path.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ExecutionError("attachment_limit", "单张 Antigravity 图片不能超过 2 MiB")
        with Image.open(path) as image:
            extension = EXTENSIONS.get(image.format)
        if not extension:
            raise ValueError("Unsupported WeChat image format")
        name = ("引用图片" if media == "quote_image" else "微信图片") + extension
        _image_mime(path, name, size)
        checksum = sha256_file(path)
        target = folder / name
        path.replace(target)
        store.record(file_id=file_id, source_message_id=message_id, chat_name=chat_name, sender=message.sender,
                     original_filename=name, received_at=received_at, status="ready", saved_path=target,
                     file_size=size, sha256=checksum)
    return file_id
