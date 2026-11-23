"""Start and stop reviewed WSL services outside the Antigravity worker."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time

from antigravity_acp import ACPError
from antigravity_native import boot_id
from antigravity_sandbox import namespace_base


def _private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Managed service records require an owned private Linux directory")


def _service_directory(root, service_id):
    if not re.fullmatch(r"[a-f0-9]{32}", service_id):
        raise ValueError("Invalid managed service identity")
    _private_directory(root)
    path = root / service_id
    _private_directory(path)
    return path


def _control_command(*args, timeout=15):
    runtime = Path("/run/user") / str(os.getuid())
    if not (runtime / "bus").is_socket():
        raise ValueError("The WSL Linux user must have an active systemd manager")
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": str(runtime),
           "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime / 'bus'}"}
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout, check=False)


def _scope_events(group, unit):
    path = Path(group)
    if not path.is_relative_to("/user.slice") or path.name != unit or ".." in path.parts:
        raise ValueError("The managed service cgroup could not be identified")
    return Path("/sys/fs/cgroup") / path.relative_to("/") / "cgroup.events"


def _unit_state(service_id):
    unit = f"mabobot-agy-managed-{service_id}.service"
    result = _control_command("/usr/bin/systemctl", "--user", "show",
                              "--property=LoadState,ActiveState,Transient,Description,ControlGroup", unit)
    properties = dict(row.split("=", 1) for row in result.stdout.splitlines() if "=" in row)
    if properties.get("LoadState") == "not-found":
        return "inactive", "", unit
    if (result.returncode or properties.get("LoadState") != "loaded" or properties.get("Transient") != "yes"
            or properties.get("Description") != f"Mabobot managed service {service_id}"):
        raise ValueError("The independent managed service could not be verified")
    return properties["ActiveState"], properties.get("ControlGroup", ""), unit


def _report(directory, *, stop=False):
    service_id = directory.name
    record = json.loads((directory / "service.json").read_text(encoding="utf-8"))
    report = {"id": service_id, "deadline": record["deadline"]}
    if record["boot_id"] != boot_id():
        return {**report, "status": "released", "reason": "linux_restarted"}
    state, group, unit = _unit_state(service_id)
    group = group or record.get("control_group", "")
    events = _scope_events(group, unit) if group else None
    if stop and state not in {"inactive", "failed"}:
        stopped = _control_command("/usr/bin/systemctl", "--user", "stop", unit)
        state, _, _ = _unit_state(service_id)
        if stopped.returncode and state not in {"inactive", "failed"}:
            raise ValueError("The managed service could not be stopped")
    if state in {"inactive", "failed"}:
        try:
            populated = events is not None and "populated 0" not in events.read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            populated = False
        return {**report, "status": "unconfirmed" if populated else "released"}
    return {**report, "status": state}


def _write_record(directory, record):
    temporary = directory / ".service.json"
    with temporary.open("x", encoding="utf-8") as file:
        json.dump(record, file)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(directory / "service.json")


def _copy_executable(source, destination, sha256):
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("Managed service executable is not a regular file")
        with destination.open("xb") as installed:
            shutil.copyfileobj(file, installed)
    with destination.open("rb") as installed:
        if hashlib.file_digest(installed, "sha256").hexdigest() != sha256:
            raise ValueError("Managed service executable does not match the reviewed SHA-256")
    destination.chmod(0o500)


def _start(root, source, sha256, seconds, arguments, *, network):
    if not re.fullmatch(r"[a-f0-9]{64}", sha256) or not 0 < seconds < 2**63 // 10**6:
        raise ValueError("A reviewed SHA-256 and a positive systemd runtime limit are required")
    command = namespace_base()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_directory(root)
    service_id = secrets.token_hex(16)
    directory = root / service_id
    directory.mkdir(mode=0o700)
    executable = directory / "entrypoint"
    state = directory / "state"
    try:
        _copy_executable(source, executable, sha256)
        state.mkdir(mode=0o700)
        record = {"boot_id": boot_id(), "deadline": time.time() + seconds, "sha256": sha256}
        _write_record(directory, record)
    except (ValueError, OSError):
        shutil.rmtree(directory)
        raise
    if not network:
        command.append("--unshare-net")
    command.extend(("--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/data",
                    "--ro-bind", str(executable), "/app/service", "--bind", str(state), "/data",
                    "--chdir", "/data", "--", "/app/service", *arguments))
    try:
        launched = _control_command(
            "/usr/bin/systemd-run", "--user", "--quiet", "--collect",
            "--service-type=exec", f"--unit=mabobot-agy-managed-{service_id}.service",
            f"--description=Mabobot managed service {service_id}", f"--property=RuntimeMaxSec={seconds}s",
            "--property=TimeoutStopSec=8s", "--property=KillMode=control-group", "--property=Restart=no",
            "--property=NoNewPrivileges=yes", "--property=UMask=0077", "--",
            *(argument.replace("$", "$$") for argument in command),
        )
        if launched.returncode:
            raise ValueError("systemd could not start the reviewed executable")
        _, group, unit = _unit_state(service_id)
        if group:
            _scope_events(group, unit)
            _write_record(directory, {**record, "control_group": group})
        return _report(directory)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Managed service {service_id} requires status or stop verification. {exc}") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share/mabobot-ai/antigravity/services")
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("--executable", type=Path, required=True)
    start.add_argument("--sha256", required=True)
    start.add_argument("--seconds", type=int, required=True)
    start.add_argument("--network", action="store_true", help="Allow the reviewed service to use the WSL network")
    start.add_argument("--arg", action="append", default=[], help="Pass a literal argument to the reviewed executable")
    actions.add_parser("status").add_argument("id")
    actions.add_parser("stop").add_argument("id")
    args = parser.parse_args()
    try:
        root = args.root.absolute()
        if (sys.platform != "linux" or os.getuid() == 0 or root == Path("/") or ".." in root.parts
                or root.is_relative_to("/mnt") or any(path.is_symlink() for path in (root, *root.parents))):
            raise ValueError("Managed services require a non-root Linux operator and a private Linux service directory")
        if args.action == "start":
            result = _start(root, args.executable, args.sha256, args.seconds, args.arg, network=args.network)
        else:
            result = _report(_service_directory(root, args.id), stop=args.action == "stop")
    except (ACPError, ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
