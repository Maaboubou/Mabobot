"""Pinned PDF dependencies for the native Teamwork document review path."""
from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath
import platform
import shutil
import stat
import sys
from zipfile import ZipFile


REVIEW_DIRECTORY = "teamwork-review"
REVIEW_SITE = "/usr/local/lib/python3.12/dist-packages"
WHEEL_PINS = {
    "pillow-13.0.0-cp312-cp312-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl": (
        "42d63be3af4f9b951b199b0a9d23365d37ab14687e6d77b74940432c8515c4ca",
        {"PIL", "pillow.libs", "pillow-13.0.0.dist-info"},
    ),
    "pypdfium2-5.15.2-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl": (
        "dc31aea5b0fb9fefc9b537a65f4113980b2c40798445736a7e6565bc85161e37",
        {"pypdfium2", "pypdfium2_cfg", "pypdfium2_cli", "pypdfium2_raw", "pypdfium2-5.15.2.dist-info"},
    ),
}
_MANIFEST = "review.json"


def _inventory(root):
    files = {}
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        if mode & 0o222 or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ValueError("Teamwork review dependencies must contain only read-only files and directories")
        if stat.S_ISREG(mode) and path != root / _MANIFEST:
            with path.open("rb") as file:
                files[path.relative_to(root).as_posix()] = hashlib.file_digest(file, "sha256").hexdigest()
    return files


def review_revision(package):
    root = package / REVIEW_DIRECTORY
    if not root.exists() and not root.is_symlink():
        return ""
    manifest = root / _MANIFEST
    if (root.is_symlink() or not root.is_dir() or root.stat().st_mode & 0o222
            or manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 256 * 1024):
        raise ValueError("Teamwork review dependency manifest is missing or redirected")
    raw = manifest.read_bytes()
    expected = {name: pin for name, (pin, _) in WHEEL_PINS.items()}
    parsed = json.loads(raw)
    files = _inventory(root)
    if (not isinstance(parsed, dict) or parsed.get("wheels") != expected
            or parsed.get("files") != files
            or not {"site-packages/PIL/__init__.py", "site-packages/pypdfium2/__init__.py"} <= files.keys()):
        raise ValueError("Teamwork review dependencies differ from their pinned manifest")
    return hashlib.sha256(raw).hexdigest()


def review_mount(package):
    if not review_revision(package):
        return ()
    if (sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12)
            or platform.machine() != "x86_64"):
        raise ValueError("Teamwork review dependencies require Linux x86-64 with CPython 3.12")
    return "--ro-bind", str(package / REVIEW_DIRECTORY / "site-packages"), REVIEW_SITE


def stage_review(package, wheels):
    root = package / REVIEW_DIRECTORY
    site = root / "site-packages"
    site.mkdir(parents=True)
    for name, (pin, allowed_roots) in WHEEL_PINS.items():
        with (wheels / name).open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != pin:
                raise ValueError(f"Teamwork review wheel SHA-256 did not match: {name}")
            source.seek(0)
            with ZipFile(source) as archive:
                for entry in archive.infolist():
                    relative = PurePosixPath(entry.filename)
                    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                            or "\\" in entry.filename or stat.S_ISLNK(entry.external_attr >> 16)):
                        raise ValueError("Invalid Teamwork review wheel member")
                    # Wheel .data entries are installation scripts, not imports.
                    if relative.parts[0] not in allowed_roots or entry.is_dir():
                        continue
                    path = site.joinpath(*relative.parts)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(entry) as data, path.open("xb") as target:
                        shutil.copyfileobj(data, target)
                    path.chmod(0o444)
    for path in site.rglob("*"):
        if path.is_dir():
            path.chmod(0o555)
    site.chmod(0o555)
    manifest = {"wheels": {name: pin for name, (pin, _) in WHEEL_PINS.items()}, "files": _inventory(root)}
    record = root / _MANIFEST
    record.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    record.chmod(0o444)
    root.chmod(0o555)
