"""Discover an existing Antigravity installation on Windows' WSL2 targets."""
from __future__ import annotations

from functools import lru_cache
import json
import re
import subprocess

from app.services.execution_contracts import ExecutionError
from app.services.wsl_probe_guard import run_guarded_wsl_command


def _decode(output):
    if output.startswith((b"\xff\xfe", b"\xfe\xff")):
        return output.decode("utf-16", errors="replace")
    return output.decode("utf-16-le" if b"\x00" in output else "utf-8", errors="replace")


def _run(command, timeout):
    try:
        return run_guarded_wsl_command(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExecutionError("wsl_unavailable", "无法连接 WSL，请确认 Windows 上的 WSL 正常运行") from exc


@lru_cache(maxsize=8)
def discover(wsl, installer, distribution, user, worker, binary):
    listing = _run([wsl, "--list", "--verbose"], 10)
    targets = []
    if listing.returncode == 0:
        for line in _decode(listing.stdout).splitlines():
            line = line.strip()
            is_default = line.startswith("*")
            columns = re.split(r"\s{2,}", line[1:].strip() if is_default else line)
            if len(columns) != 3 or columns[-1] != "2":
                continue
            name = columns[0]
            if (distribution and name.casefold() != distribution.casefold()
                    or not distribution and name.casefold() in {"docker-desktop", "docker-desktop-data"}):
                continue
            targets.append((not is_default, name))
    if not targets:
        raise ExecutionError("target_required", "找不到可用的 WSL2 发行版，请检查 Windows 的 WSL 安装")

    for _, name in sorted(targets):
        command = [wsl, "--distribution", name]
        if user:
            command += ["--user", user]
        result = _run([*command, "--exec", "/usr/bin/python3", "-B", installer, "locate",
                       f"--worker={worker}", f"--binary={binary}"], 25)
        if result.returncode != 0:
            continue
        try:
            location = json.loads(_decode(result.stdout))
            selected_user = location["user"]
            if selected_user and selected_user != "root" and (not user or selected_user == user):
                return name, selected_user, location["worker"], location["binary"]
        except (ValueError, TypeError, KeyError):
            continue
    raise ExecutionError("target_required", "在 WSL2 的普通用户环境中找不到可用的 agy 和 Antigravity Worker，请检查安装")
