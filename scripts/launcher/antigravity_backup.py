"""Verified portable Linux workspace files, separate from native sessions."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import threading
import zipfile

from antigravity_workspace import CHUNK_BYTES, MAX_TRANSFER_BYTES, _open_export, workspace_root


MAX_WORKSPACE_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_BYTES = MAX_WORKSPACE_BYTES + 4 * 1024 * 1024
MAX_ENTRIES = 4096
MANIFEST = "workspace.json"
SKIP = frozenset({"node_modules", "__pycache__", "credentials", "secrets", "cookies",
                  "antigravity-oauth-token", "mcp.json"})


def _workspace_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Invalid Antigravity workspace identity")
    return value


def _portable_path(value):
    if not isinstance(value, str) or not value or len(value.encode()) > 1024 or re.search(r"[\\\x00-\x1f\x7f:]", value):
        return False
    relative = PurePosixPath(value)
    return bool(relative.parts) and relative.as_posix() == value and not relative.is_absolute() and all(
        not part.startswith(".") and part.casefold() not in SKIP and len(part.encode()) <= 240 for part in relative.parts
    ) and relative.suffix.lower() not in {".pem", ".key", ".pfx", ".p12", ".log"}


def _copy_verified(source, target, limit):
    size, digest = 0, hashlib.sha256()
    while block := source.read(CHUNK_BYTES):
        size += len(block)
        if size > limit:
            raise ValueError("Workspace data exceeds its declared limit")
        digest.update(block)
        target.write(block)
    return size, digest.hexdigest()


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def export_workspace(root, key, output):
    workspace = workspace_root(root) / _workspace_id(key)
    info = workspace.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Workspace directory must be private")
    count = 0
    entries = []
    with zipfile.ZipFile(output, "x", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for folder, directories, files in os.walk(workspace, followlinks=False):
            base = Path(folder)
            directories[:] = sorted(name for name in directories if
                _portable_path((base / name).relative_to(workspace).as_posix()) and not (base / name).is_symlink())
            for name in sorted(files):
                path = base / name
                relative = path.relative_to(workspace).as_posix()
                if not _portable_path(relative):
                    continue
                before = path.lstat()
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    continue
                if (len(entries) >= MAX_ENTRIES or before.st_size > MAX_TRANSFER_BYTES
                        or count + before.st_size > MAX_WORKSPACE_BYTES):
                    raise ValueError("Workspace exceeds portable backup limits")
                with _open_export(workspace, relative) as source, archive.open("files/" + relative, "w") as target:
                    if _stamp(os.fstat(source.fileno())) != _stamp(before):
                        raise ValueError("Workspace file changed during backup")
                    size, sha256 = _copy_verified(source, target, before.st_size)
                    if size != before.st_size or _stamp(path.lstat()) != _stamp(before):
                        raise ValueError("Workspace file changed during backup")
                count += size
                entries.append({"path": relative, "size": size, "sha256": sha256})
        manifest = {"version": 1, "workspace_id": key, "consistency": "per_file_verified", "files": entries}
        archive.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=True, separators=(",", ":")))
    return manifest


def _publish(temporary, destination):
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = libc.renameat2
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    at_fdcwd, rename_noreplace = -100, 1
    if renameat2(at_fdcwd, os.fsencode(temporary), at_fdcwd, os.fsencode(destination), rename_noreplace) != 0:
        raise OSError(ctypes.get_errno(), "Unable to publish the workspace without overwriting an existing target")


def unpack_workspace(staging, key, bundle):
    with zipfile.ZipFile(bundle, "r") as archive:
        members = archive.infolist()
        names = {item.filename for item in members}
        if (len(members) != len(names) or len(members) > MAX_ENTRIES + 1 or MANIFEST not in names
                or archive.getinfo(MANIFEST).file_size > 3 * 1024 * 1024):
            raise ValueError("Invalid Antigravity workspace manifest")
        manifest = json.loads(archive.read(MANIFEST))
        if (not isinstance(manifest, dict) or manifest.get("version") != 1
                or manifest.get("consistency") != "per_file_verified"):
            raise ValueError("Antigravity workspace backup version is unsupported")
        _workspace_id(manifest["workspace_id"])
        entries = manifest["files"]
        if not isinstance(entries, list) or len(entries) != len(names) - 1:
            raise ValueError("Antigravity workspace backup data is incomplete")
        count = 0
        for entry in entries:
            relative, size, checksum = entry["path"], entry["size"], entry["sha256"]
            if (not _portable_path(relative) or type(size) is not int or not 0 <= size <= MAX_TRANSFER_BYTES
                    or count + size > MAX_WORKSPACE_BYTES or not isinstance(checksum, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", checksum)):
                raise ValueError("Invalid Antigravity workspace backup file")
            member = archive.getinfo("files/" + relative)
            if member.file_size != size or member.is_dir():
                raise ValueError("Antigravity workspace backup size mismatch")
            target = staging / Path(relative)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as output, archive.open(member) as source:
                if _copy_verified(source, output, size) != (size, checksum):
                    raise ValueError("Antigravity workspace backup checksum mismatch")
                output.flush()
                os.fsync(output.fileno())
            count += size
    return {"workspace_id": key, "files": len(entries), "bytes": count}


class WorkspaceBackup:
    def __init__(self, root):
        self.root = root
        self.temp = None
        self.prepared = None
        self.published = False
        self.stream = None
        self.offset = 0
        self.lock = threading.Lock()

    def _start(self):
        if self.temp is not None:
            raise ValueError("A workspace backup already owns the bridge")
        self.temp = tempfile.TemporaryDirectory(prefix="mabobot-agy-backup-")
        return Path(self.temp.name) / "workspace.zip"

    def begin_export(self, workspace_id):
        path = self._start()
        try:
            manifest = export_workspace(self.root, workspace_id, path)
        except FileNotFoundError:
            if path.exists():
                raise ValueError("Workspace changed while being copied")
            return {"exists": False}
        self.stream = path.open("rb")
        self.size = path.stat().st_size
        if self.size > MAX_ARCHIVE_BYTES:
            raise ValueError("Antigravity workspace archive exceeds the transfer limit")
        checksum = hashlib.file_digest(self.stream, "sha256").hexdigest()
        self.stream.seek(0)
        return {"exists": True, "size": self.size, "sha256": checksum, "files": len(manifest["files"]),
                "consistency": manifest["consistency"]}

    def export_chunk(self, offset):
        if self.stream is None or not self.stream.readable() or type(offset) is not int or offset != self.offset or offset >= self.size:
            raise ValueError("Invalid workspace backup offset")
        raw = self.stream.read(min(CHUNK_BYTES, self.size - offset))
        if not raw:
            raise ValueError("Workspace backup stream ended early")
        self.offset += len(raw)
        return {"offset": self.offset, "data": base64.b64encode(raw).decode("ascii"), "eof": self.offset == self.size}

    def begin_import(self, workspace_id, size, sha256):
        if (type(size) is not int or not 0 < size <= MAX_ARCHIVE_BYTES or not isinstance(sha256, str)
                or not re.fullmatch(r"[a-f0-9]{64}", sha256)):
            raise ValueError("Invalid workspace import metadata")
        key = _workspace_id(workspace_id)
        path = self._start()
        self.stream = path.open("xb")
        self.path, self.key, self.size, self.sha256 = path, key, size, sha256
        self.hash = hashlib.sha256()
        return {"offset": 0}

    def import_chunk(self, offset, data):
        if not hasattr(self, "hash") or self.stream.closed or type(offset) is not int or offset != self.offset:
            raise ValueError("Invalid workspace import offset")
        if not isinstance(data, str) or len(data) > CHUNK_BYTES * 2:
            raise ValueError("Invalid workspace import chunk")
        raw = base64.b64decode(data, validate=True)
        if not raw or len(raw) > CHUNK_BYTES or self.offset + len(raw) > self.size:
            raise ValueError("Invalid workspace import chunk size")
        self.stream.write(raw)
        self.hash.update(raw)
        self.offset += len(raw)
        return {"offset": self.offset}

    def prepare_import(self):
        if not hasattr(self, "hash") or self.stream.closed or self.offset != self.size or self.hash.hexdigest() != self.sha256:
            raise ValueError("Workspace archive size or checksum does not match")
        self.stream.close()
        root = workspace_root(self.root, create=True)
        self.destination = root / self.key
        if os.path.lexists(self.destination):
            raise FileExistsError("The destination Antigravity workspace is already in use")
        staging = tempfile.TemporaryDirectory(prefix=".antigravity-restore-", dir=root)
        try:
            self.summary = unpack_workspace(Path(staging.name), self.key, self.path)
        except BaseException:
            staging.cleanup()
            raise
        self.prepared = staging
        return self.summary

    def publish_import(self):
        if not self.published:
            if self.prepared is None:
                self.prepare_import()
            _publish(Path(self.prepared.name), self.destination)
            self.published = True
        return self.summary

    def dispatch(self, method, params):
        handlers = {"backup/export": self.begin_export, "backup/read": self.export_chunk, "backup/import": self.begin_import,
                    "backup/write": self.import_chunk, "backup/prepare": self.prepare_import, "backup/publish": self.publish_import}
        try:
            with self.lock:
                return handlers[method](**params)
        except (OSError, TypeError, KeyError, zipfile.BadZipFile) as exc:
            raise ValueError("Workspace backup operation could not be completed") from exc

    def close(self):
        with self.lock:
            if self.stream is not None:
                self.stream.close()
            if self.prepared is not None:
                self.prepared.cleanup()
            if self.temp is not None:
                self.temp.cleanup()
