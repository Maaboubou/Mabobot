"""Workspace and bounded byte transfers on the Linux side of the bridge."""
from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile

from antigravity_acp import ACPError


CHUNK_BYTES = 256 * 1024
MAX_TRANSFER_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 4 * 1024 * 1024
IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
MAX_FILES = 20
REMOTE_FILESYSTEMS = frozenset({"9p", "cifs", "smb2", "fuseblk", "drvfs", "ntfs", "exfat", "vfat"})
DEFAULT_WORKSPACE_ROOT = "~/.local/share/mabobot-ai/workspaces"
WORKSPACE_UNAVAILABLE = "Antigravity 工作区不可用。请检查 WSL 路径位于 Linux 文件系统，且目录由运行用户拥有并只允许该用户访问。"


class WorkspaceConfigurationError(ValueError):
    pass


def storage_full(exc):
    return isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EDQUOT}


def _token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32,64}", value):
        raise ValueError("Invalid workspace transfer identity")
    return value


def _private_directory(path):
    if path.is_symlink():
        raise WorkspaceConfigurationError("Workspace path cannot be a symlink")
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except FileExistsError as exc:
        raise WorkspaceConfigurationError("Workspace path must be a directory") from exc
    info = path.stat()
    if not path.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise WorkspaceConfigurationError("Workspace directory must be private")
    return path


def workspace_root(root, *, create=False):
    root = Path(root).expanduser()
    if (not root.is_absolute() or ".." in root.parts or root in {Path.home(), Path(root.anchor)}
            or root.is_relative_to("/mnt") or any(part.is_symlink() for part in (root, *root.parents))):
        raise WorkspaceConfigurationError("Workspace must use a dedicated Linux directory")
    if create:
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private_directory(root)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise WorkspaceConfigurationError("Workspace directory must be private")
    filesystem = subprocess.run(["/usr/bin/stat", "-f", "-c", "%T", "--", str(root)],
                                capture_output=True, text=True, check=True, timeout=5).stdout.strip()
    if not filesystem or filesystem in REMOTE_FILESYSTEMS:
        raise WorkspaceConfigurationError("Workspace must use the Linux file system")
    return root


def _safe_leaf(value):
    if not isinstance(value, str) or not value.strip() or value.startswith(".") or len(value.encode("utf-8")) > 240:
        raise ValueError("Invalid attachment name")
    if any(char in value for char in ('/', '\\', '\x00', '\r', '\n')):
        raise ValueError("Invalid attachment name")
    return value


def _open_export(root, path):
    if not isinstance(path, str) or not path or len(path.encode("utf-8")) > 2048:
        raise ValueError("Invalid artifact path")
    relative = PurePosixPath(path)
    if relative.is_absolute() or any(part.startswith(".") for part in relative.parts) or not relative.parts:
        raise ValueError("Artifact must be an explicitly selected workspace file")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_TRANSFER_BYTES:
                raise ValueError("Unsupported artifact or transfer size")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(directory)


class WorkspaceTransfers:
    """One workspace and input staging directory per private RPC connection."""

    def __init__(self, root):
        self.root = Path(root).expanduser()
        self.workspace = self.stage = None
        self.run_id = ""
        self.imports = {}
        self.exports = {}
        self.total_import = self.total_export = 0

    def open(self, workspace_id, run_id):
        if self.workspace is not None:
            raise ValueError("Workspace is already assigned to this bridge")
        workspace_id, run_id = _token(workspace_id), _token(run_id)
        root = workspace_root(self.root, create=True)
        workspace = _private_directory(root / workspace_id)
        stage_root = _private_directory(workspace / ".mabobot-input")
        stage = stage_root / run_id
        stage.mkdir(mode=0o700)
        self.workspace, self.stage = workspace, stage
        self.run_id = run_id
        return {"native_path": str(workspace), "workspace_id": workspace_id}

    def inspect(self, workspace_id):
        if self.workspace is not None:
            raise ValueError("Workspace is already assigned to this bridge")
        path = workspace_root(self.root) / _token(workspace_id)
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise ACPError("artifact_missing", "Antigravity original workspace is missing") from exc
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise WorkspaceConfigurationError("Workspace directory must be private")
        self.workspace = path
        return {"native_path": str(path), "workspace_id": workspace_id}

    def check_storage(self):
        for folder in (workspace_root(self.root, create=True), Path("/tmp")):
            with tempfile.TemporaryFile(dir=folder) as handle:
                handle.write(b"mabobot-storage-check")
                handle.flush()
                os.fsync(handle.fileno())
        return {"writable": True}

    def begin_import(self, transfer, name, size, sha256, image_mime=""):
        transfer = _token(transfer)
        name = _safe_leaf(name)
        if (self.stage is None or transfer in self.imports or len(self.imports) >= MAX_FILES
                or type(size) is not int or size < 0 or self.total_import + size > MAX_TRANSFER_BYTES
                or not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256)
                or not isinstance(image_mime, str) or image_mime and (image_mime not in IMAGE_MIME_TYPES or size > MAX_IMAGE_BYTES)):
            raise ValueError("Invalid import metadata or transfer size")
        folder = self.stage / transfer
        folder.mkdir(mode=0o700)
        part = folder / ".pending"
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        self.imports[transfer] = {"file": os.fdopen(fd, "wb"), "part": part, "name": name, "size": size, "image_mime": image_mime,
                                  "sha256": sha256, "offset": 0, "hash": hashlib.sha256()}
        self.total_import += size
        return {"offset": 0}

    def import_chunk(self, transfer, offset, data):
        state = self.imports[_token(transfer)]
        if (state["file"].closed or type(offset) is not int or offset != state["offset"]
                or not isinstance(data, str) or len(data) > CHUNK_BYTES * 2):
            raise ValueError("Unexpected attachment chunk")
        chunk = base64.b64decode(data, validate=True)
        if not chunk or len(chunk) > CHUNK_BYTES or offset + len(chunk) > state["size"]:
            raise ValueError("Attachment chunk exceeds declared size")
        state["file"].write(chunk)
        state["hash"].update(chunk)
        state["offset"] += len(chunk)
        return {"offset": state["offset"]}

    def end_import(self, transfer):
        state = self.imports[_token(transfer)]
        output = state["part"].with_name(state["name"])
        if state["file"].closed or state["offset"] != state["size"] or state["hash"].hexdigest() != state["sha256"]:
            raise ValueError("Attachment checksum or size does not match")
        state["file"].flush()
        os.fsync(state["file"].fileno())
        state["file"].close()
        state["part"].rename(output)
        state["ready"] = output
        return {"path": output.relative_to(self.workspace).as_posix(), "sha256": state["sha256"], "size": state["size"]}

    def prompt_attachments(self, attachment_ids, *, accepts_image=False):
        import mimetypes

        if not isinstance(attachment_ids, list) or len(attachment_ids) > MAX_FILES:
            raise ValueError("Too many ACP input files")
        result, total_images = [], 0
        for key in attachment_ids:
            state = self.imports[_token(key)]
            path = state.get("ready")
            if path is None or path.is_symlink() or not path.is_file():
                raise ValueError("Attachment has not completed its verified import")
            if state["image_mime"]:
                total_images += state["size"]
                if not accepts_image or total_images > MAX_TOTAL_IMAGE_BYTES:
                    raise ValueError("Native image input is unavailable or too large")
                with path.open("rb") as stream:
                    data = stream.read(state["size"] + 1)
                if len(data) != state["size"] or hashlib.sha256(data).hexdigest() != state["sha256"]:
                    raise ValueError("Native image input hash did not match")
                result.append({"type": "image", "data": base64.b64encode(data).decode("ascii"),
                               "mimeType": state["image_mime"], "uri": path.as_uri()})
                continue
            mime_type = mimetypes.guess_type(state["name"])[0] or "application/octet-stream"
            result.append({"type": "resource_link", "uri": path.as_uri(), "name": state["name"],
                           "mimeType": mime_type, "size": state["size"]})
        return result

    def begin_export(self, transfer, path):
        transfer = _token(transfer)
        if self.workspace is None or transfer in self.exports or len(self.exports) >= MAX_FILES:
            raise ValueError("Workspace artifact transfer is unavailable")
        try:
            stream = _open_export(self.workspace, path)
        except FileNotFoundError as exc:
            raise ACPError("artifact_missing", "Antigravity original file is missing") from exc
        try:
            size = os.fstat(stream.fileno()).st_size
            if self.total_export + size > MAX_TRANSFER_BYTES:
                raise ValueError("Artifact export exceeds the total transfer limit")
            digest = hashlib.sha256()
            count = 0
            while chunk := stream.read(CHUNK_BYTES):
                count += len(chunk)
                if count > size:
                    raise ValueError("Artifact grew while reading")
                digest.update(chunk)
            if count != size:
                raise ValueError("Artifact changed while reading")
            stream.seek(0)
            sha256 = digest.hexdigest()
            self.exports[transfer] = {"file": stream, "offset": 0, "size": size}
            self.total_export += size
            return {"size": size, "sha256": sha256, "name": PurePosixPath(path).name}
        except BaseException:
            stream.close()
            raise

    def export_chunk(self, transfer, offset):
        state = self.exports[_token(transfer)]
        if type(offset) is not int or offset != state["offset"] or state["file"].closed:
            raise ValueError("Unexpected artifact chunk")
        raw = state["file"].read(min(CHUNK_BYTES, state["size"] - offset))
        state["offset"] += len(raw)
        eof = state["offset"] == state["size"]
        if eof:
            state["file"].close()
        elif not raw:
            raise ValueError("Artifact was truncated during export")
        return {"offset": state["offset"], "data": base64.b64encode(raw).decode("ascii"), "eof": eof}

    def close(self):
        for state in (*self.imports.values(), *self.exports.values()):
            try:
                state["file"].close()
            except OSError:
                pass
        if self.stage is not None:
            shutil.rmtree(self.stage, ignore_errors=True)

    def dispatch(self, method, params):
        handlers = {"workspace/open": self.open, "workspace/inspect": self.inspect, "storage/check": self.check_storage,
                    "attachment/begin": self.begin_import,
                    "attachment/chunk": self.import_chunk, "attachment/end": self.end_import,
                    "artifact/begin": self.begin_export, "artifact/chunk": self.export_chunk}
        handler = handlers.get(method)
        if handler is None:
            raise ValueError("Unknown workspace operation")
        try:
            return handler(**params)
        except (WorkspaceConfigurationError, PermissionError) as exc:
            raise ACPError("workspace_unavailable", WORKSPACE_UNAVAILABLE) from exc
        except (OSError, binascii.Error, subprocess.SubprocessError) as exc:
            if storage_full(exc):
                raise ACPError("antigravity_disk_full", "Antigravity WSL storage is full") from exc
            raise ValueError("Workspace operation could not be completed") from exc
