"""Pinned Linux Chrome DevTools for the native browser subagent."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile

from antigravity_acp import ACPError
from antigravity_sandbox import NAMESPACE_PYTHON


MCP_VERSION = "1.12.0"
MCP_SHA256 = "4aade3167c3e781c797d6109ed603a0ca5b8cb363a289e2eaacaa9b0c5d2a360"
MCP_ENTRY = "package/build/src/bin/chrome-devtools-mcp.js"
NATIVE_NPX_ARGS = ("-y", "chrome-devtools-mcp@latest", "--no-usage-statistics", "--no-performance-crux", "--autoConnect")
RULE = re.compile(r"https://[a-z0-9.-]+/\*")


def _origin_rules(origins):
    if not origins or len(origins) > 8:
        raise ValueError("No native browser origin")
    patterns, mappings = [], []
    for binding in origins:
        pattern, separator, address = binding.partition(" ")
        ip = ipaddress.ip_address(address) if separator else None
        if not RULE.fullmatch(pattern) or ip is None or not ip.is_global or ip.is_multicast:
            raise ValueError("Invalid native browser origin")
        hostname = pattern.removeprefix("https://").removesuffix("/*")
        endpoint = str(ip) if ip.version == 4 else f"[{ip}]"
        patterns.append(pattern)
        mappings.append(f"MAP {hostname} {endpoint}")
    return patterns, ",".join((*mappings, "MAP * ~NOTFOUND"))


def _files(root):
    result = {}
    for file in sorted(root.rglob("*")):
        if file.is_symlink():
            raise ValueError("Native browser dependencies may not contain symbolic links")
        if file.is_file() and file != root / "browser.json":
            with file.open("rb") as stream:
                result[file.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def verify_bundle(value):
    root = Path(value)
    if (not root.is_absolute() or ".." in root.parts or root.is_relative_to("/mnt")
            or any(part.is_symlink() for part in (root, *root.parents))):
        raise ValueError("The native browser bundle requires a fixed Linux path")
    record = root / "browser.json"
    if not record.is_file() or record.is_symlink() or record.stat().st_size > 1024 * 1024:
        raise ValueError("The native browser dependency manifest is unavailable")
    manifest = json.loads(record.read_text(encoding="utf-8"))
    if manifest.get("devtools") != MCP_VERSION or manifest.get("npm_sha256") != MCP_SHA256:
        raise ValueError("Native browser dependencies are unsupported")
    with record.open("rb") as file:
        revision = hashlib.file_digest(file, "sha256").hexdigest()
    if (manifest.get("files") != _files(root) or root.name != revision
            or any(path.stat().st_mode & 0o222 for path in (root, record, *root.rglob("*")))):
        raise ValueError("Native browser bundle differs from its pinned manifest")
    if not all((root / name).is_file() for name in ("node", "chrome/chrome", MCP_ENTRY)):
        raise ValueError("Native browser installation is incomplete")
    return root, revision


def stage_bundle(root, *, node, chrome_dir, package):
    root = Path(root).absolute()
    if root.is_relative_to("/mnt") or ".." in root.parts or any(path.is_symlink() for path in (root, *root.parents)):
        raise ValueError("Native browser releases require a dedicated Linux directory")
    node, chrome_dir = Path(node).resolve(strict=True), Path(chrome_dir).resolve(strict=True)
    with Path(package).open("rb") as tar:
        if hashlib.file_digest(tar, "sha256").hexdigest() != MCP_SHA256:
            raise ValueError("Chrome DevTools MCP archive SHA-256 did not match")
    node_version = subprocess.check_output([str(node), "--version"], text=True, timeout=8).strip()
    chrome_version = subprocess.check_output([str(chrome_dir / "chrome"), "--version"], text=True, timeout=8).strip()
    if not re.match(r"v(?:22\.(?:1[2-9]|[2-9]\d)|2[3-9]\.|[3-9]\d\.)", node_version):
        raise ValueError("Native browser requires Node 22.12 or newer")
    major = re.search(r"\b(\d+)\.\d+\.\d+", chrome_version)
    if not major or int(major[1]) < 149:
        raise ValueError("Native browser requires Chrome 149+ for origin restrictions")
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".browser-stage-", dir=root) as staging:
        stage = Path(staging) / "payload"
        stage.mkdir()
        shutil.copy2(node, stage / "node")
        shutil.copytree(chrome_dir, stage / "chrome", symlinks=True)
        with tarfile.open(package) as archive:
            archive.extractall(stage, filter="data")
        files = _files(stage)
        for path in stage.rglob("*"):
            path.chmod(0o555 if path.is_dir() or path.stat().st_mode & 0o111 else 0o444)
        record = {"devtools": MCP_VERSION, "npm_sha256": MCP_SHA256, "node": node_version, "chrome": chrome_version,
                  "files": files}
        manifest = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        (stage / "browser.json").write_bytes(manifest)
        (stage / "browser.json").chmod(0o444)
        revision = hashlib.sha256(manifest).hexdigest()
        target = root / revision
        if target.exists():
            return verify_bundle(target)
        stage.rename(target)
        target.chmod(0o555)
    return verify_bundle(target)


def prepare_browser(bundle, workspace, runtime, worker, origins):
    if bundle is None:
        raise ACPError("native_browser_unavailable", "A pinned Linux browser and explicit HTTPS origins are required")
    _origin_rules(origins)
    for path in (workspace.parent / ".antigravity-browser", workspace.parent / ".antigravity-browser" / workspace.name):
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ACPError("native_browser_unavailable", "The Linux browser profile directory is not private")
    state = path
    shims = runtime / "browser-bin"
    shims.mkdir(mode=0o700)
    launcher = shims / "npx"
    args = [NAMESPACE_PYTHON, "-B", str(worker), "native-browser-stdio", str(bundle), str(state), *origins]
    with launcher.open("x", encoding="utf-8") as file:
        file.write("#!/bin/sh\nexec " + shlex.join(args) + ' -- "$@"\n')
    launcher.chmod(0o500)
    return bundle, state, shims


def stdio(bundle, state, origins, arguments):
    if tuple(arguments) != NATIVE_NPX_ARGS:
        return 2
    patterns, mapping = _origin_rules(origins)
    # Launch the official DevTools server in pipe mode, with Chrome as its
    # child. This second mount namespace omits the entire Antigravity account.
    command = ["/usr/bin/bwrap", "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
               "--die-with-parent", "--ro-bind", "/usr", "/usr", "--dev", "/dev", "--proc", "/proc",
               "--tmpfs", "/tmp", "--dir", "/etc", "--dir", "/run", "--clearenv"]
    for name in ("/bin", "/sbin", "/lib", "/lib64"):
        path = Path(name)
        if path.is_symlink():
            command.extend(("--symlink", os.readlink(path), name))
        elif path.is_dir():
            command.extend(("--ro-bind", name, name))
    for name in ("hosts", "resolv.conf", "nsswitch.conf", "passwd", "group", "ssl", "fonts"):
        path = Path("/etc") / name
        if path.exists():
            command.extend(("--ro-bind", str(path.resolve()), str(path)))
    node = str(bundle / "node")
    command.extend(("--ro-bind", str(bundle), str(bundle), "--bind", str(state), str(state),
                    "--setenv", "HOME", str(state), "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(state),
                    "--", node, str(bundle / MCP_ENTRY), "--headless", "--executablePath", str(bundle / "chrome/chrome"),
                    "--userDataDir", str(state / "profile"), "--no-usage-statistics", "--no-performance-crux",
                    "--chromeArg=--host-resolver-rules=" + mapping, "--allowed-url-pattern", *patterns))
    os.execv(command[0], command)
