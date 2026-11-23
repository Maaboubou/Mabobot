"""Stage and verify a pinned Antigravity CLI and worker on the Linux filesystem."""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from zipfile import BadZipFile

from antigravity_acp import ACPError
from antigravity_browser import stage_bundle
from antigravity_customizations import stage as stage_customizations
from antigravity_review import review_revision, stage_review
from antigravity_worker import PROTOCOL_VERSION, WORKER_MODULES, binary_details, worker_revision


LEGACY_MODULES = ("acp", "lifecycle", "mcp", "native", "rpc", "sandbox", "workspace", "worker")


def release_root(value):
    path = Path(value).absolute()
    if (path.anchor != "/" or ".." in path.parts or path.is_relative_to("/mnt") or path == Path("/")
            or any(item.is_symlink() for item in (path, *path.parents))):
        raise ValueError("Antigravity release directory must be on the Linux filesystem with no symlinks")
    return path


def require_local_release(path):
    filesystem = subprocess.run(["/usr/bin/stat", "-f", "-c", "%T", "--", str(path)], capture_output=True,
                                text=True, timeout=5, check=True).stdout.strip()
    if filesystem not in {"btrfs", "ext2/ext3", "xfs", "zfs", "overlayfs", "tmpfs"}:
        raise ValueError("Antigravity release directory is not on a supported local Linux filesystem")


def release_id(manifest):
    pin = [manifest["cli_version"], manifest["binary_sha256"], manifest["protocol_version"], manifest["worker_revision"]]
    return hashlib.sha256(json.dumps(pin, separators=(",", ":")).encode()).hexdigest()


def verify(path):
    path = release_root(path)
    record = path / "release.json"
    if record.is_symlink() or not record.is_file() or record.stat().st_size > 16 * 1024:
        raise ValueError("Incomplete or redirected Antigravity installation")
    require_local_release(path)
    manifest = json.loads(record.read_text(encoding="utf-8"))
    if (not isinstance(manifest, dict) or manifest.get("format_version") not in {1, 2}
            or manifest.get("protocol_version") != PROTOCOL_VERSION):
        raise ValueError("Antigravity manifest format is unsupported")
    legacy = tuple(name for name in LEGACY_MODULES if name not in {"mcp", "sandbox"}
                   or (path / f"antigravity_{name}.py").is_file())
    modules = manifest.get("worker_modules", legacy if manifest["format_version"] == 1 else ())
    if (not isinstance(modules, (list, tuple)) or not 1 <= len(modules) <= 32 or "worker" not in modules
            or not all(isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,30}", name) for name in modules)
            or len(set(modules)) != len(modules)):
        raise ValueError("Invalid Antigravity worker manifest")
    files = (path / "agy", *(path / f"antigravity_{name}.py" for name in modules))
    if any(item.is_symlink() or not item.is_file() or item.stat().st_mode & 0o222 for item in files):
        raise ValueError("Incomplete or writable Antigravity installation")
    if path.name != release_id(manifest):
        raise ValueError("Antigravity release identity did not match")
    version = manifest.get("cli_version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid Antigravity CLI version in the installation manifest")
    if worker_revision(path, modules) != manifest["worker_revision"]:
        raise ValueError("Antigravity installation content differs from its manifest")
    if review_revision(path) != manifest.get("teamwork_review_revision", ""):
        raise ValueError("Teamwork review dependencies differ from the release manifest")
    binary_details(str(path / "agy"), expected_sha256=manifest["binary_sha256"], expected_version=version)
    return {**manifest, "path": str(path), "binary": str(path / "agy"),
            "worker": str(path / "antigravity_worker.py")}


def locate(worker, binary):
    import pwd

    user = pwd.getpwuid(os.geteuid())
    if user.pw_uid == 0:
        raise ValueError("Antigravity requires a non-root Linux user")
    home = Path(user.pw_dir)
    if not worker:
        installed = Path("/opt/mabobot-ai/antigravity/antigravity_worker.py")
        if installed.is_file():
            worker = str(installed)
        else:
            releases = home / ".local/share/mabobot-ai/antigravity/releases"
            candidates = [entry for entry in releases.glob("*/release.json")
                          if re.fullmatch(r"[a-f0-9]{64}", entry.parent.name)
                          and entry.is_file() and not entry.is_symlink()]
            for record in sorted(candidates, key=lambda entry: (entry.stat().st_mtime_ns, entry.parent.name), reverse=True):
                try:
                    report = verify(record.parent)
                except (ACPError, ValueError, OSError, KeyError, subprocess.SubprocessError, BadZipFile):
                    continue
                worker = report["worker"]
                binary = binary or report["binary"]
                break
    if not worker or not Path(worker).is_file():
        raise ValueError("Cannot find the Antigravity Worker")
    executable = shutil.which(binary or "agy")
    if executable is None and binary in {"", "agy"}:
        executable = shutil.which(str(home / ".local/bin/agy"))
    if executable is None or Path(executable).resolve().is_relative_to("/mnt"):
        raise ValueError("Cannot find a native Antigravity CLI for this Linux user")
    return {"user": user.pw_name, "worker": worker, "binary": str(Path(executable).resolve())}


def stage(binary, expected_sha256, root, *, teamwork_review_wheels=None):
    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise ValueError("An independently checked lowercase SHA-256 digest is required")
    binary, version, actual_sha256 = binary_details(binary, expected_sha256=expected_sha256)
    sources = Path(__file__).resolve().parent
    root = release_root(root)
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    require_local_release(root)
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=root) as temporary:
        payload = Path(temporary) / "payload"
        payload.mkdir()
        for name in WORKER_MODULES:
            filename = f"antigravity_{name}.py"
            shutil.copyfile(sources / filename, payload / filename)
            (payload / filename).chmod(0o444)
        if teamwork_review_wheels is not None:
            stage_review(payload, teamwork_review_wheels)
        manifest = {"format_version": 2, "cli_version": version, "binary_sha256": actual_sha256,
                    "protocol_version": PROTOCOL_VERSION, "worker_revision": worker_revision(payload),
                    "worker_modules": list(WORKER_MODULES)}
        if review := review_revision(payload):
            manifest["teamwork_review_revision"] = review
        target = root / release_id(manifest)
        if target.exists():
            return verify(target)
        payload = payload.rename(payload.with_name(target.name))
        shutil.copyfile(binary, payload / "agy")
        (payload / "agy").chmod(0o555)
        record = payload / "release.json"
        record.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        record.chmod(0o444)
        verify(payload)
        try:
            payload.rename(target)
        except OSError as exc:
            if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
        else:
            target.chmod(0o555)
    return verify(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    prepare = actions.add_parser("stage")
    prepare.add_argument("--binary", default="agy")
    prepare.add_argument("--sha256", required=True)
    prepare.add_argument("--root", type=Path, required=True)
    prepare.add_argument("--teamwork-review-wheels", type=Path, help="Directory containing the two pinned PDF wheels")
    inspect = actions.add_parser("verify")
    inspect.add_argument("release", type=Path)
    search = actions.add_parser("locate")
    search.add_argument("--worker", default="")
    search.add_argument("--binary", default="")
    browser = actions.add_parser("stage-browser")
    browser.add_argument("--node", type=Path, required=True)
    browser.add_argument("--chrome-dir", type=Path, required=True)
    browser.add_argument("--package", type=Path, required=True)
    browser.add_argument("--root", type=Path, required=True)
    actions.add_parser("install-browser")
    customization = actions.add_parser("stage-customizations")
    customization.add_argument("--workspace-root", type=Path, required=True)
    customization.add_argument("--workspace-id", required=True)
    customization.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "stage-browser":
            path, pin = stage_bundle(args.root, node=args.node, chrome_dir=args.chrome_dir, package=args.package)
            report = {"browser_bundle": str(path), "browser_revision": pin}
        elif args.action == "install-browser":
            from install_antigravity_browser import install
            path, pin = install()
            report = {"browser_bundle": str(path), "browser_revision": pin}
        elif args.action == "stage-customizations":
            report = stage_customizations(args.workspace_root, args.workspace_id, args.source)
        elif args.action == "stage":
            report = stage(args.binary, args.sha256, args.root, teamwork_review_wheels=args.teamwork_review_wheels)
        elif args.action == "locate":
            report = locate(args.worker, args.binary)
        else:
            report = verify(args.release)
    except (ACPError, ValueError, OSError, KeyError, subprocess.SubprocessError, BadZipFile) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
