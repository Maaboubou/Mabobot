"""Stage explicitly reviewed native workspace customizations."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile

from antigravity_backup import _publish
from antigravity_workspace import workspace_root


DIRECTORIES = frozenset({"skills", "rules", "agents", "workflows"})
MANIFEST = "mabobot-customizations.json"


def _files(path, *, staged):
    records, total = {}, 0
    for item in sorted(path.rglob("*")):
        relative = item.relative_to(path)
        info = item.lstat()
        if staged and relative.parts == (MANIFEST,):
            continue
        if (relative.parts[0] not in DIRECTORIES or any(part.startswith(".") for part in relative.parts)
                or info.st_uid != os.getuid() or (staged and info.st_mode & 0o277)
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
            raise ValueError("Unsupported or redirected native customization path")
        if item.is_dir():
            continue
        total += info.st_size
        if info.st_nlink != 1 or total > 16 * 1024 * 1024 or len(records) >= 1024:
            raise ValueError("Native customization bundle exceeds its size limit")
        with item.open("rb") as stream:
            records[relative.as_posix()] = [hashlib.file_digest(stream, "sha256").hexdigest(), bool(info.st_mode & 0o111)]
    if not records:
        raise ValueError("Native customization bundle is empty")
    return records


def _destination(root, workspace_id):
    if not isinstance(workspace_id, str) or not re.fullmatch(r"[a-f0-9]{64}", workspace_id):
        raise ValueError("Invalid customization workspace identity")
    return root / ".antigravity-customizations" / workspace_id


def _key(parent, *, create=False):
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Native customization approval directory is not private")
    key = parent / ".approval-key"
    if create and not os.path.lexists(key):
        with tempfile.TemporaryDirectory(dir=parent, prefix=".key-") as directory:
            temporary = Path(directory) / "key"
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(secrets.token_bytes(32))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                _publish(temporary, key)
            except FileExistsError:
                pass
    with os.fdopen(os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size != 32):
            raise ValueError("Native customization approval key is invalid")
        return stream.read(32)


def _signed_manifest(workspace_id, files, key):
    manifest = {"workspace_id": workspace_id, "files": files}
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {**manifest, "signature": hmac.digest(key, payload, "sha256").hex()}


def verify(root, workspace_id):
    target = _destination(root, workspace_id)
    if any(item.is_symlink() for item in (target, target.parent)):
        raise ValueError("Native customization bundle is redirected")
    if not target.exists():
        return None, ""
    record = target / MANIFEST
    if not record.exists():
        raise ValueError("Native customization approval is missing")
    target_info, record_info = (item.lstat() for item in (target, record))
    if (not stat.S_ISDIR(target_info.st_mode) or target_info.st_mode & 0o277
            or not stat.S_ISREG(record_info.st_mode) or record_info.st_mode & 0o277
            or record_info.st_nlink != 1 or record_info.st_size > 512 * 1024
            or any(info.st_uid != os.getuid() for info in (target_info, record_info))):
        raise ValueError("Native customization approval is missing")
    raw = record.read_bytes()
    expected = _signed_manifest(workspace_id, _files(target, staged=True), _key(target.parent))
    if not hmac.compare_digest(raw, json.dumps(expected, sort_keys=True).encode("utf-8")):
        raise ValueError("Native customization bundle changed after approval")
    return target, hashlib.sha256(raw).hexdigest()


def stage(root, workspace_id, source):
    root = workspace_root(root, create=True)
    source = Path(source).absolute()
    if not source.is_dir() or any(path.is_symlink() for path in (source, *source.parents)) or source.is_relative_to("/mnt"):
        raise ValueError("Choose a reviewed customization directory on the Linux filesystem")
    files = _files(source, staged=False)
    target = _destination(root, workspace_id)
    if target.parent.is_symlink():
        raise ValueError("Native customization root is redirected")
    target.parent.mkdir(mode=0o700, exist_ok=True)
    key = _key(target.parent, create=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".stage-") as staging:
        payload = Path(staging)
        shutil.copytree(source, payload, symlinks=True, dirs_exist_ok=True)
        if _files(payload, staged=False) != files:
            raise ValueError("Native customization bundle changed during staging")
        for item in payload.rglob("*"):
            item.chmod(0o500 if item.is_dir() or item.stat().st_mode & 0o111 else 0o400)
        if _files(payload, staged=True) != files:
            raise ValueError("Native customization bundle changed during staging")
        record = payload / MANIFEST
        record.write_text(json.dumps(_signed_manifest(workspace_id, files, key), sort_keys=True), encoding="utf-8")
        record.chmod(0o400)
        payload.chmod(0o500)
        _publish(payload, target)
    path, signature = verify(root, workspace_id)
    return {"path": str(path), "customization_revision": signature}


def runtime_view(verified, hook, runtime):
    if verified is None:
        return None
    agents = runtime / "agents"
    shutil.copytree(verified, agents, ignore=lambda folder, names: {MANIFEST} if Path(folder) == verified else set())
    agents.chmod(0o700)
    shutil.copyfile(hook, agents / "hooks.json")
    return agents
