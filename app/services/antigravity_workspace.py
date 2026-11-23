"""Target-aware workspace identity and explicit private attachment transfers."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import uuid

from app.services.execution_contracts import ExecutionError, digest
from app.services.wechat_file_store import safe_file_name


CHUNK_BYTES = 256 * 1024
MAX_TRANSFER_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
IMAGE_FORMATS = {".png": ("PNG", "image/png"), ".jpg": ("JPEG", "image/jpeg"),
                 ".jpeg": ("JPEG", "image/jpeg"), ".webp": ("WEBP", "image/webp")}


def workspace_identity(chat_id, profile_id, purpose, generation=None):
    parts = [chat_id, profile_id, purpose]
    if generation:
        parts.append(generation)
    return digest(parts)


def host_export_root(run_id, *, staging_root=None):
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("Invalid Antigravity run ID")
    root = staging_root or Path(os.getenv("MABOBOT_ANTIGRAVITY_HOST_STAGING") or "data/antigravity-staging")
    return root / run_id / "exports"


def artifact_source(value):
    if not isinstance(value, str) or not value or "\\" in value or any(c in value for c in "\x00\r\n"):
        raise ExecutionError("artifact_transfer", "Antigravity 成果路径无效")
    relative = PurePosixPath(value)
    if (len(value.encode("utf-8")) > 2048 or relative.is_absolute() or not relative.parts
            or any(part.startswith(".") for part in relative.parts)):
        raise ExecutionError("artifact_transfer", "Antigravity 成果必须是工作区内明确选择的文件")
    return relative.as_posix()


def _check_export_path(path):
    for parent in (path, *path.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ExecutionError("artifact_transfer", "Antigravity 成果暂存路径被重定向")


def cleanup_pending_exports(root):
    _check_export_path(root.absolute())
    for folder in root.iterdir() if root.is_dir() else ():
        if not re.fullmatch(r"[a-f0-9]{32}", folder.name):
            continue
        _check_export_path(folder.absolute())
        part = folder / ".pending"
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            _check_export_path(part.absolute())
            part.unlink()
            if not any(folder.iterdir()):
                folder.rmdir()


def _transfer_name(value, fallback):
    name = safe_file_name(value, fallback=fallback)
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", name.partition(".")[0], re.IGNORECASE):
        name = "_" + name
    return name.encode("utf-8")[:240].decode("utf-8", "ignore").rstrip(" .") or fallback


def _image_mime(path, name, size):
    expected = IMAGE_FORMATS.get(Path(name).suffix.lower())
    if expected is None:
        return ""
    if size > MAX_IMAGE_BYTES:
        raise ExecutionError("attachment_limit", "单张 Antigravity 图片不能超过 2 MiB")
    from PIL import Image
    try:
        with Image.open(path) as image:
            if image.format != expected[0] or image.width * image.height > 20_000_000:
                raise ValueError("Unsupported image format or dimensions")
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ExecutionError("attachment_invalid", "微信图片内容损坏、格式不符或分辨率超限") from exc
    return expected[1]


@dataclass(frozen=True)
class WorkspaceRef:
    workspace_id: str
    runtime_target: str
    distribution: str
    runtime_user: str
    native_path: PurePosixPath
    host_staging: Path
    export_root: Path
    customization_revision: str = ""


class AntigravityWorkspace:
    def __init__(self, bridge, *, request, target, host_root=None, inspect=False):
        self.bridge = bridge
        self.request = request
        ctx, candidate = request.context, request.candidate
        generation = json.loads(candidate.profile_config_json).get("workspace_generation")
        workspace_id = workspace_identity(ctx.source_chat_id, candidate.profile_id, ctx.purpose, generation)
        opened = (bridge.request("workspace/inspect", {"workspace_id": workspace_id}) if inspect else
                  bridge.request("workspace/open", {"workspace_id": workspace_id, "run_id": ctx.run_id}))
        if opened.get("workspace_id") != workspace_id:
            raise ExecutionError("workspace_conflict", "Antigravity returned a different workspace identity")
        native_path = PurePosixPath(opened["native_path"])
        if not native_path.is_absolute() or native_path.name != workspace_id or ".." in native_path.parts:
            raise ExecutionError("workspace_conflict", "Antigravity returned an invalid Linux workspace")
        customization = opened.get("customization_revision", "")
        if not isinstance(customization, str) or customization and not re.fullmatch(r"[a-f0-9]{64}", customization):
            raise ExecutionError("workspace_conflict", "Antigravity returned an invalid customization signature")
        exports = host_export_root(ctx.run_id, staging_root=Path(host_root) if host_root is not None else None)
        self.ref = WorkspaceRef(workspace_id, target[0], target[1] if target[0] == "wsl" else "",
                                target[2] if target[0] == "wsl" else "", native_path, exports.parent, exports, customization)

    def import_attachment(self, descriptor, *, chat_name, file_store):
        size, checksum = descriptor["size"], descriptor["sha256"]
        if descriptor.get("kind") != "wechat_file" or size > MAX_TRANSFER_BYTES:
            raise ExecutionError("attachment_limit", "Antigravity 输入附件超过传输上限或类型不可用")
        try:
            record = file_store.managed_file(chat_name=chat_name, file_id=descriptor["id"])
        except (OSError, ValueError) as exc:
            raise ExecutionError("attachment_unavailable", "微信附件已不可用，请重新发送") from exc
        if (record["file_size"], record["sha256"]) != (size, checksum):
            raise ExecutionError("attachment_changed", "微信附件在收取后已变更")
        transfer = digest([descriptor["id"], checksum])[:32]
        name = _transfer_name(record["original_filename"], "attachment")
        image_mime = _image_mime(record["saved_path"], name, size)
        self.bridge.request("attachment/begin", {"transfer": transfer, "name": name, "size": size,
            "sha256": checksum, "image_mime": image_mime})
        offset = 0
        with record["saved_path"].open("rb") as stream:
            while raw := stream.read(CHUNK_BYTES):
                if offset + len(raw) > size:
                    raise ExecutionError("attachment_changed", "微信附件大小在传输期间已变更")
                result = self.bridge.request("attachment/chunk", {"transfer": transfer, "offset": offset,
                    "data": base64.b64encode(raw).decode("ascii")})
                offset += len(raw)
                if result.get("offset") != offset:
                    raise ExecutionError("attachment_transfer", "Antigravity 附件分块确认不一致")
        result = self.bridge.request("attachment/end", {"transfer": transfer})
        relative = PurePosixPath(result["path"])
        expected = PurePosixPath(".mabobot-input", self.request.context.run_id, transfer, name)
        if relative != expected or result.get("sha256") != checksum or result.get("size") != size:
            raise ExecutionError("attachment_transfer", "Antigravity 附件完整性确认不一致")
        return {**descriptor, "name": name, "native_path": str(self.ref.native_path / relative),
                "transfer_id": transfer, "image_mime": image_mime}

    def export_artifact(self, relative_path, *, observed=None, expected=None, transfer=None):
        transfer = transfer or uuid.uuid4().hex
        manifest = self.bridge.request("artifact/begin", {"transfer": transfer, "path": artifact_source(relative_path)})
        size = manifest["size"]
        sha = manifest.get("sha256")
        if type(size) is not int or not 0 <= size <= MAX_TRANSFER_BYTES:
            raise ExecutionError("artifact_limit", "Antigravity 成果超过传输上限")
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ExecutionError("artifact_transfer", "Antigravity 成果校验值无效")
        file_signature = {"size": size, "sha256": sha}
        if observed is not None:
            observed["manifest"] = file_signature
        if expected is not None and expected != file_signature:
            raise ExecutionError("artifact_changed", "Antigravity 原文件与导出中断时的校验值不同")
        folder = self.ref.export_root / transfer
        target = folder / _transfer_name(manifest["name"], "artifact")
        _check_export_path(target.absolute())
        result = {"path": str(target.absolute()), "name": target.name, **file_signature}
        if target.is_file():
            with target.open("rb") as stream:
                if os.fstat(stream.fileno()).st_size == size and hashlib.file_digest(stream, "sha256").hexdigest() == sha:
                    return result
            raise ExecutionError("artifact_transfer", "已保存的 Antigravity 成果校验失败")
        folder.mkdir(parents=True, exist_ok=False)
        part = folder / ".pending"
        checksum, offset = hashlib.sha256(), 0
        try:
            with part.open("xb") as stream:
                while True:
                    chunk = self.bridge.request("artifact/chunk", {"transfer": transfer, "offset": offset})
                    raw = base64.b64decode(chunk["data"], validate=True)
                    if (len(raw) > CHUNK_BYTES or offset + len(raw) > size or chunk.get("offset") != offset + len(raw)
                            or not raw and not chunk.get("eof")):
                        raise ExecutionError("artifact_transfer", "Antigravity 成果分块确认不一致")
                    checksum.update(raw)
                    stream.write(raw)
                    offset += len(raw)
                    if chunk.get("eof"):
                        break
                stream.flush()
                os.fsync(stream.fileno())
            if offset != size or checksum.hexdigest() != sha:
                raise ExecutionError("artifact_changed", "Antigravity 成果大小或哈希在传输中已变更")
            part.rename(target)
            return result
        except BaseException:
            try:
                part.unlink(missing_ok=True)
                folder.rmdir()
            except OSError:
                pass
            raise
