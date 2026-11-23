"""Download and stage the fixed Linux browser used by Antigravity."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import platform
import shutil
import stat
import tarfile
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile

from antigravity_browser import MCP_SHA256, MCP_VERSION, stage_bundle, verify_bundle


NODE_VERSION = "22.22.2"
NODE_ARCHIVE_SHA256 = "88fd1ce767091fd8d4a99fdb2356e98c819f93f3b1f8663853a2dee9b438068a"
CHROME_VERSION = "158.0.8127.36"
CHROME_ARCHIVE_SHA256 = "dba9cc838e1ce269c33ea68170881127bd15d078fc3ca5891c90802819a4d7c7"
MIB = 1024 * 1024


def _download(url, destination, expected, limit):
    digest = hashlib.sha256()
    size = 0
    with urlopen(url, timeout=30) as response, destination.open("xb") as out:
        while chunk := response.read(MIB):
            size += len(chunk)
            if size > limit:
                raise ValueError("Browser download exceeds its size limit")
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != expected:
        raise ValueError("Browser download SHA-256 did not match the pinned release")


def _extract_chrome(archive, target):
    with ZipFile(archive) as package:
        members = package.infolist()
        if sum(member.file_size for member in members) > 800 * MIB:
            raise ValueError("Chrome archive exceeds its extraction limit")
        for member in members:
            relative = PurePosixPath(member.filename)
            mode = member.external_attr >> 16
            if (relative.is_absolute() or not relative.parts or relative.parts[0] != "chrome-linux64"
                    or ".." in relative.parts or stat.S_IFMT(mode) not in {0, stat.S_IFDIR, stat.S_IFREG}):
                raise ValueError("Unexpected path or file type in the Chrome archive")
            path = Path(package.extract(member, target))
            if not member.is_dir() and mode & 0o111:
                path.chmod(0o755)


def install(root=None):
    import fcntl

    if platform.machine().lower() not in {"amd64", "x86_64"} or os.geteuid() == 0:
        raise ValueError("The managed browser requires a non-root Linux x86-64 account")
    root = Path(root or Path.home() / ".local/share/mabobot-ai/antigravity/browser" / CHROME_VERSION).absolute()
    if root.is_relative_to("/mnt") or ".." in root.parts or any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError("The managed browser requires a local Linux directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o022:
        raise ValueError("The managed browser directory must be owned by the Linux account")
    lock_fd = os.open(root / ".install.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for bundle in sorted(root.glob("*/browser.json")):
            try:
                return verify_bundle(bundle.parent)
            except (OSError, ValueError, TypeError):
                continue
        with tempfile.TemporaryDirectory(prefix=".download-", dir=root) as temp:
            directory = Path(temp)
            node_archive = directory / "node.tar.xz"
            chrome_archive = directory / "chrome.zip"
            mcp = directory / "devtools.tgz"
            node_release = f"node-v{NODE_VERSION}-linux-x64"
            _download(f"https://nodejs.org/dist/v{NODE_VERSION}/{node_release}.tar.xz",
                      node_archive, NODE_ARCHIVE_SHA256, 64 * MIB)
            _download(f"https://storage.googleapis.com/chrome-for-testing-public/{CHROME_VERSION}/linux64/chrome-linux64.zip",
                      chrome_archive, CHROME_ARCHIVE_SHA256, 300 * MIB)
            _download(f"https://registry.npmjs.org/chrome-devtools-mcp/-/chrome-devtools-mcp-{MCP_VERSION}.tgz",
                      mcp, MCP_SHA256, 16 * MIB)
            node = directory / "node"
            with tarfile.open(node_archive) as archive:
                member = archive.getmember(f"{node_release}/bin/node")
                if not member.isfile() or member.size > 180 * MIB:
                    raise ValueError("Unexpected Node executable in the archive")
                with archive.extractfile(member) as source, node.open("xb") as out:
                    shutil.copyfileobj(source, out)
            node.chmod(0o700)
            _extract_chrome(chrome_archive, directory)
            return stage_bundle(root, node=node, chrome_dir=directory / "chrome-linux64", package=mcp)
