"""Install the isolated browser in the selected Linux account."""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import NamedTemporaryFile

from app.services.execution_contracts import ExecutionError, digest
from app.utils.subprocess_utils import hidden_process_kwargs


def _receipt(target):
    return Path("data/antigravity-browser") / f"{digest(target)}.json"


def _bundle(value):
    path = PurePosixPath(value)
    if (not path.is_absolute() or path.is_relative_to("/mnt") or ".." in path.parts
            or not re.fullmatch(r"[a-f0-9]{64}", path.name)):
        raise ValueError("Invalid Linux browser bundle path")
    return str(path)


def installed_bundle(target):
    try:
        return _bundle(_receipt(target).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return ""


def install():
    from app.services.antigravity_profiles import ENGINE, PROJECT_WORKER, linux_launcher
    from app.services.antigravity_release import current_state
    from app.services.engine_deployment import require_engine
    from app.services.file_tools_runtime import _as_wsl_path

    require_engine(ENGINE)
    if os.getenv("MABOBOT_ANTIGRAVITY_NATIVE_BROWSER_BUNDLE", "").strip():
        raise ExecutionError("browser_override", "当前服务已指定浏览器运行包路径，请检查该路径后重新检测。")
    active = current_state().active
    prefix, target = linux_launcher(release=active["directory"] if active else None)
    script = PROJECT_WORKER.with_name("install_antigravity.py")
    if target[0] == "wsl":
        script = _as_wsl_path(script)
    try:
        result = subprocess.run([*prefix, str(script), "install-browser"], stdin=subprocess.DEVNULL,
                                capture_output=True, encoding="utf-8", errors="replace", timeout=300,
                                **hidden_process_kwargs())
    except subprocess.TimeoutExpired as exc:
        raise ExecutionError("browser_install_timeout", "浏览器安装超时。请在当前窗口重试。") from exc
    except OSError as exc:
        raise ExecutionError("browser_install_failed", "无法启动 Linux 浏览器安装程序。") from exc
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        message = detail[-1] if detail else "Linux 安装程序未返回结果"
        raise ExecutionError("browser_install_failed", f"浏览器安装失败。{message[:300]}")
    try:
        report = json.loads(result.stdout)
        bundle = _bundle(report["browser_bundle"])
        if PurePosixPath(bundle).name != report["browser_revision"]:
            raise ValueError("Browser bundle fingerprint mismatch")
    except (ValueError, TypeError, KeyError) as exc:
        raise ExecutionError("browser_install_failed", "安装程序未返回可验证的浏览器运行包。") from exc
    path = _receipt(target)
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(bundle + "\n")
        os.replace(temporary, path)
    except OSError as exc:
        raise ExecutionError("browser_install_failed", "浏览器已安装，写入 Mabobot 配置失败。请重试。") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"installed": True}
