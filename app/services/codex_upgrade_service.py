"""Managed Codex CLI update checks and rolling activation."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing
from copy import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional

from app.services.agent_runtime import CodexAgentRuntime, get_agent_runtime
from app.services.file_tools_runtime import (
    get_codex_bin_selection,
    get_file_tools_runtime,
    persist_wsl_codex_bin,
    refresh_file_tools_runtime,
)
from app.utils.subprocess_utils import hidden_process_kwargs
from scripts.file_tools.probe_runtime import _inspect_codex_write_access


logger = logging.getLogger(__name__)

_VERSION_PATTERN = re.compile(r"(?<!\d)(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)(?!\d)")
_STABLE_VERSION_PATTERN = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_VERSION_CHECK_FORMAT = 1
_CHECK_LEASE_SECONDS = 180
_BEIJING = timezone(timedelta(hours=8))

# Expand HOME on the execution host. A linked package directory could direct
# an otherwise user-local installation back into the old system prefix.
_MIGRATE_NPM = """
prefix="$HOME/.local"
if [[ $EUID == 0 || $HOME != /* ]]; then
    echo '请使用普通用户迁移 Codex' >&2
    exit 1
fi
for suffix in "" /bin /lib /lib/node_modules /lib/node_modules/@openai /lib/node_modules/@openai/codex; do
    if [[ -L "$prefix$suffix" ]]; then
        echo "迁移路径含符号链接，请先检查 $prefix$suffix" >&2
        exit 1
    fi
done
umask 077
mkdir -p "$prefix/bin" "$prefix/lib" &&
command npm install -g --prefix "$prefix" {package} --no-audit --no-fund
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def _daily_check_slot(timestamp: float) -> float:
    """Most recent 08:00 in Beijing, independent of the server's timezone."""
    now = datetime.fromtimestamp(timestamp, _BEIJING)
    slot = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    return slot.timestamp()


def _version_number(value: Any) -> str:
    match = _VERSION_PATTERN.search(str(value or ""))
    return match.group(1) if match else ""


def _version_key(value: Any) -> tuple:
    version = _version_number(value)
    base, _, suffix = version.partition("-")
    parts = tuple(int(part) for part in base.split(".")) if base else (0, 0, 0)
    return (*parts, 0 if suffix else 1, suffix)


def _positive_timeout(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(120, value)


class CodexUpgradeError(RuntimeError):
    pass


def _is_permission_error(message: str) -> bool:
    return bool(re.search(r"\b(?:eacces|eperm|permission denied)\b", message, re.I))


def _command_error(result: subprocess.CompletedProcess) -> CodexUpgradeError:
    detail = (result.stderr or result.stdout or "command failed").strip()
    # npm often prints the code and path *before* a long stack trace.
    if _is_permission_error(detail):
        path = re.search(r"^npm (?:error|err!)\s+path\s+(.+)$", detail, re.I | re.M)
        if not path:
            path = re.search(r"""['"](/[^'"]+|[A-Za-z]:[\\/][^'"]+)['"]""", detail)
        return CodexUpgradeError(f"Permission denied: {path[1].strip() if path else ''}")
    return CodexUpgradeError(detail[-1500:])


def _permission_message(error: str, installation: Dict[str, Any]) -> str:
    target = re.search(r"""(?:permission denied:\s*|\bpath\s+|['"])(/[^'"\n]+|[A-Za-z]:[\\/][^'"\n]+)""", error, re.I)
    location = target[1].strip() if target else installation.get("npm_prefix") or installation.get("executable")
    if installation.get("upgrade_mode") == "migrate_user_local":
        location = target[1].strip() if target else "~/.local"
        return f"迁移失败，当前用户无权写入 {location}。请检查用户目录和 npm 缓存的权限，原安装未改动。"
    if installation.get("method") == "npm" and (os.name != "nt" or str(location).startswith("/")):
        return (f"当前用户无权写入 {location}。请重新检测权限，或在终端执行 "
                'mkdir -p ~/.local/bin ~/.local/lib && npm install -g --prefix "$HOME/.local" @openai/codex')
    return f"当前用户无权写入 {location}。请使用原安装方式手动更新。"


def _npm_stable_version(stdout: str) -> str:
    # Login shells may prepend MOTD/nvm output. npm's scalar --json result
    # occupies the final nonempty line; never search arbitrary text for digits.
    lines = stdout.strip().splitlines()
    try:
        value = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        value = None
    if not isinstance(value, str) or not _STABLE_VERSION_PATTERN.fullmatch(value):
        raise CodexUpgradeError("无法识别最新 Codex 版本：npm 未返回有效的稳定版 JSON 字符串")
    return value


class CodexUpgradeService:
    """Install the latest global Codex and let the runtime switch pools safely."""

    def __init__(
        self,
        *,
        runtime: Optional[CodexAgentRuntime] = None,
        database_path: Optional[Path] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.runtime = runtime or get_agent_runtime()
        configured = database_path or os.getenv("CODEX_RUNTIME_STATE_DB") or "data/codex_runtime.db"
        self.database_path = Path(configured)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._clock = clock or time.time
        self._worker: Optional[threading.Thread] = None
        self._operation: Optional[Dict[str, Any]] = None
        self._available_version = ""
        self._checked_at = ""
        self._install_cache: Optional[Dict[str, Any]] = None
        self._install_cache_at = 0.0
        self._initialize_store()
        self._load_state()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path), timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def _initialize_store(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS codex_upgrade_operations (
                    operation_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    operation_json TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS codex_upgrade_state (
                    state_key TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS codex_update_checks (
                    state_key TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_until REAL NOT NULL DEFAULT 0
                )"""
            )
            initial = {
                "check_state": "idle", "check_error": None,
                "last_attempt_at": None, "last_error_at": None,
                "next_check_at": _check_time(_daily_check_slot(self._clock())),
                "last_scheduled_slot": 0,
            }
            connection.execute(
                "INSERT OR IGNORE INTO codex_update_checks (state_key, state_json) VALUES ('daily', ?)",
                (json.dumps(initial),),
            )

    def _load_state(self) -> None:
        with closing(self._connect()) as connection, connection:
            state_row = connection.execute(
                "SELECT state_json FROM codex_upgrade_state WHERE state_key = 'current'"
            ).fetchone()
            operation_row = connection.execute(
                """
                SELECT operation_json FROM codex_upgrade_operations
                ORDER BY updated_at DESC LIMIT 1
                """
            ).fetchone()
        if state_row:
            try:
                state = json.loads(state_row["state_json"])
                # Older checks could persist a version extracted from a shell
                # banner. Require a fresh check before trusting those caches.
                if (
                    state.get("version_check_format") == _VERSION_CHECK_FORMAT
                    and isinstance(state.get("available_version"), str)
                    and _STABLE_VERSION_PATTERN.fullmatch(state["available_version"])
                ):
                    self._available_version = state["available_version"]
                    self._checked_at = str(state.get("checked_at") or "")
            except (TypeError, json.JSONDecodeError):
                pass
        if operation_row:
            try:
                operation = json.loads(operation_row["operation_json"])
            except (TypeError, json.JSONDecodeError):
                operation = None
            if isinstance(operation, dict):
                if operation.get("status") in {"queued", "running"}:
                    operation["status"] = "failed"
                    operation["stage"] = "interrupted"
                    operation["message"] = "Web 服务重启，更新任务已中止"
                    operation["finished_at"] = _now_iso()
                    self._persist_operation(operation)
                self._operation = operation

    def _persist_operation(self, operation: Dict[str, Any]) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO codex_upgrade_operations
                    (operation_id, kind, status, operation_json, started_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(operation_id) DO UPDATE SET
                    status = excluded.status,
                    operation_json = excluded.operation_json,
                    updated_at = excluded.updated_at
                """,
                (
                    operation["operation_id"],
                    operation["kind"],
                    operation["status"],
                    json.dumps(operation, ensure_ascii=False, separators=(",", ":"), default=str),
                    float(operation.get("started_at_epoch") or time.time()),
                    time.time(),
                ),
            )

    def _command(self, args: List[str]) -> List[str]:
        if not self.runtime.probe.use_wsl:
            if os.name == "nt" and args[0] == "npm":
                return ["npm.cmd", *args[1:]]
            return args
        return [
            "wsl.exe",
            "bash",
            "-lic",
            " ".join(shlex.quote(str(arg)) for arg in args),
        ]

    def _run(self, args: List[str], *, timeout: int = 60) -> subprocess.CompletedProcess:
        return self._execute(self._command(args), timeout)

    def _run_fixed_shell(self, script: str, *, timeout: int = 600) -> subprocess.CompletedProcess:
        command = ["wsl.exe", "bash", "-lic", script] if self.runtime.probe.use_wsl else ["bash", "-lc", script]
        return self._execute(command, timeout)

    def _execute(self, command: List[str], timeout: int) -> subprocess.CompletedProcess:
        result = subprocess.run(
            command,
            cwd=self.runtime.workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **hidden_process_kwargs(),
        )
        if result.returncode != 0:
            raise _command_error(result)
        return result

    def detect_installation(self, *, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            if (
                not force
                and self._install_cache is not None
                and time.monotonic() - self._install_cache_at < 30
            ):
                return dict(self._install_cache)
        status = self.runtime.status()
        identity = status.get("compatibility") or {}
        version = str(identity.get("version") or status.get("active_version") or "")
        executable = str(identity.get("executable") or self.runtime.probe.codex_bin)
        realpath = str(identity.get("realpath") or executable)
        use_wsl = self.runtime.probe.use_wsl
        access = {}
        local_prefix = None
        try:
            if use_wsl:
                snapshot = get_file_tools_runtime(
                    use_wsl=True,
                    codex_bin=executable,
                    force=force,
                )
                resolved = snapshot.get("codex") if isinstance(snapshot.get("codex"), dict) else {}
                executable = str(resolved.get("path") or executable)
                realpath = str(resolved.get("realpath") or realpath)
                if not snapshot.get("stale") and resolved.get("available", True):
                    access = resolved
                if snapshot.get("home"):
                    local_prefix = str(PurePosixPath(snapshot["home"]) / ".local")
            elif executable:
                launcher = Path(shutil.which(executable) or executable).expanduser()
                if not launcher.is_absolute():
                    launcher = Path(self.runtime.workdir) / launcher
                executable = str(launcher)
                binary = launcher.resolve()
                if os.name == "nt" and launcher.name.lower() in {"codex.cmd", "codex.ps1"}:
                    script = launcher.parent / "node_modules/@openai/codex/bin/codex.js"
                    if script.is_file():
                        binary = script.resolve()
                realpath = str(binary)
                if launcher.is_file():
                    access = _inspect_codex_write_access(launcher, binary)
                if os.name == "posix":
                    local_prefix = str(Path.home() / ".local")
        except Exception:
            logger.debug("Unable to resolve Codex installation path", exc_info=True)

        # A freshly started management process may know the selected WSL path
        # before an App Server pool has reported its active identity. Ask that
        # exact executable for its version so update controls do not disappear.
        if not _version_number(version) and executable:
            try:
                version_result = self._run([executable, "--version"], timeout=30)
                version_lines = str(version_result.stdout or "").strip().splitlines()
                if version_lines:
                    version = version_lines[-1].strip()
            except Exception:
                logger.debug("Unable to read Codex CLI version directly", exc_info=True)

        normalized = realpath.replace("\\", "/").lower()
        if "/node_modules/@openai/codex/" in normalized:
            method = "npm"
            label = "npm 全局安装"
            rollback_supported = True
        elif "/homebrew/" in normalized or "/cellar/" in normalized:
            method = "homebrew"
            label = "Homebrew"
            rollback_supported = False
        else:
            method = "standalone"
            label = "官方安装器"
            rollback_supported = False
        writable = access.get("writable") is True
        reason = access.get("writable_reason") or ""
        prefix = access.get("npm_prefix")
        mode = "manual_required"
        if "writable" not in access:
            reason = "无法确认 Codex 安装目录权限，请重新检测"
        elif not use_wsl and os.name == "nt" and method != "npm":
            reason = "Windows 原生安装请通过原安装器更新"
        elif writable:
            mode = "in_place"
        elif method == "npm" and (use_wsl or os.name == "posix") and (not prefix or prefix != local_prefix):
            mode = "migrate_user_local"
        info = {
            "method": method,
            "method_label": label,
            "executable": executable,
            "realpath": realpath,
            "version": version,
            "version_number": _version_number(version),
            "rollback_supported": rollback_supported and mode == "in_place",
            "writable": writable,
            "writable_reason": reason,
            "npm_prefix": prefix,
            "upgrade_mode": mode,
        }
        with self._lock:
            self._install_cache = dict(info)
            self._install_cache_at = time.monotonic()
        return info

    def invalidate_installation_cache(self) -> None:
        with self._lock:
            self._install_cache = None
            self._install_cache_at = 0.0

    def _read_check_state(self) -> Dict[str, Any]:
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM codex_update_checks WHERE state_key = 'daily'").fetchone()
        return {**json.loads(row["state_json"]), "lease_owner": row["lease_owner"], "lease_until": row["lease_until"]}

    def _claim_check(self, *, scheduled: bool) -> tuple[str, Dict[str, Any]]:
        now = self._clock()
        slot = _daily_check_slot(now)
        with self._lock:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT * FROM codex_update_checks WHERE state_key = 'daily'").fetchone()
                state = json.loads(row["state_json"])
                if scheduled and float(state.get("last_scheduled_slot") or 0) >= slot:
                    return "skip", state
                if row["lease_owner"] and row["lease_until"] > now:
                    return ("skip" if scheduled else "join"), {**state, "lease_owner": row["lease_owner"]}
                owner = uuid.uuid4().hex
                state.update(
                    check_state="checking", check_error=None,
                    last_attempt_at=_check_time(now),
                    next_check_at=_check_time(slot + 86400),
                )
                connection.execute(
                    "UPDATE codex_update_checks SET state_json = ?, lease_owner = ?, lease_until = ? WHERE state_key = 'daily'",
                    (json.dumps(state), owner, now + _CHECK_LEASE_SECONDS),
                )
        return "claimed", {**state, "lease_owner": owner, "slot": slot}

    def _finish_check(self, owner: str, slot: float, *, result=None, error: Optional[str] = None) -> None:
        with self._lock, closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM codex_update_checks WHERE state_key = 'daily'").fetchone()
            if row["lease_owner"] != owner:
                raise CodexUpgradeError("版本检查已超时，请重试")
            state = json.loads(row["state_json"])
            # A first-launch/manual check already in flight at 08:00 serves
            # that daily slot too; do not immediately repeat the same query.
            slot = max(slot, _daily_check_slot(self._clock()))
            state.update(
                check_state="failed" if error else "succeeded",
                check_error=error,
                last_error_at=_check_time(self._clock()) if error else None,
                last_scheduled_slot=slot,
                next_check_at=_check_time(slot + 86400),
                result=result,
            )
            if result is not None:
                payload = {
                    "version_check_format": _VERSION_CHECK_FORMAT,
                    "available_version": result["available_version"],
                    "checked_at": result["checked_at"],
                }
                connection.execute(
                    """INSERT INTO codex_upgrade_state (state_key, state_json, updated_at)
                    VALUES ('current', ?, ?) ON CONFLICT(state_key) DO UPDATE SET
                    state_json = excluded.state_json, updated_at = excluded.updated_at""",
                    (json.dumps(payload), self._clock()),
                )
                self._available_version = result["available_version"]
                self._checked_at = result["checked_at"]
            connection.execute(
                "UPDATE codex_update_checks SET state_json = ?, lease_owner = '', lease_until = 0 WHERE state_key = 'daily'",
                (json.dumps(state),),
            )

    def _join_check(self, owner: str) -> Dict[str, Any]:
        deadline = time.monotonic() + _CHECK_LEASE_SECONDS
        while time.monotonic() < deadline:
            state = self._read_check_state()
            if state["lease_owner"] != owner:
                if state.get("check_state") == "failed":
                    raise CodexUpgradeError(state.get("check_error") or "版本检查失败")
                result = state.get("result")
                if result:
                    with self._lock:
                        self._available_version = result["available_version"]
                        self._checked_at = result["checked_at"]
                    return dict(result)
                raise CodexUpgradeError("版本检查已中断，请重试")
            if state["lease_until"] <= self._clock():
                break
            time.sleep(0.05)
        raise CodexUpgradeError("版本检查已超时，请重试")

    def check_latest(
        self, *, allow_during_update: bool = False, scheduled: bool = False,
        installation: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        from app.services.engine_deployment import enabled_engines
        if "codex" not in enabled_engines():
            if scheduled:
                return None
            raise CodexUpgradeError("此部署未启用 Codex")
        with self._lock:
            # The updater itself is allowed to check; timer/manual checks must
            # not race with an installation or its compatibility validation.
            running = bool(self._worker and self._worker.is_alive())
            if running and not allow_during_update:
                if scheduled:
                    return None
                raise CodexUpgradeError("Codex 更新正在进行，请稍后检查版本")
            action, state = self._claim_check(scheduled=scheduled)
        if action == "skip":
            return None
        if action == "join":
            return self._join_check(state["lease_owner"])
        try:
            installation = installation or self.detect_installation(force=True)
            response = self._run(["npm", "view", "@openai/codex", "version", "--json"], timeout=45)
            available = _npm_stable_version(response.stdout or "")
            current = installation.get("version_number") or ""
            result = {
                "installed_version": current,
                "available_version": available,
                "update_available": bool(current and _version_key(available) > _version_key(current)),
                "checked_at": _check_time(self._clock()),
                "installation": installation,
            }
        except Exception as exc:
            error = str(exc)[:1500] or type(exc).__name__
            self._finish_check(state["lease_owner"], state["slot"], error=error)
            raise CodexUpgradeError(error) from exc
        self._finish_check(state["lease_owner"], state["slot"], result=result)
        return result

    def check_metadata(self) -> Dict[str, Any]:
        state = self._read_check_state()
        if state.get("check_state") == "checking" and state["lease_until"] <= self._clock():
            slot = _daily_check_slot(self._clock())
            next_check = slot + 86400 if float(state.get("last_scheduled_slot") or 0) >= slot else self._clock()
            state.update(
                check_state="failed",
                check_error="上次版本检查已超时或中断，可重试",
                last_error_at=_check_time(state["lease_until"]),
                next_check_at=_check_time(next_check),
            )
        # Read the successful cache too so another web worker's check becomes
        # visible without each worker making its own upstream request.
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT state_json FROM codex_upgrade_state WHERE state_key = 'current'").fetchone()
        if row:
            cached = json.loads(row["state_json"])
            available = cached.get("available_version")
            if cached.get("version_check_format") == _VERSION_CHECK_FORMAT and isinstance(available, str) and _STABLE_VERSION_PATTERN.fullmatch(available):
                with self._lock:
                    self._available_version = available
                    self._checked_at = str(cached.get("checked_at") or "")
        return {
            key: state.get(key)
            for key in ("check_state", "check_error", "last_attempt_at", "last_error_at", "next_check_at")
        } | {
            "last_success_at": self._checked_at or None,
            "check_schedule_timezone": "Asia/Shanghai",
            "check_schedule_time": "08:00",
        }

    def _set_stage(self, stage: str, progress: int, message: str) -> None:
        with self._lock:
            if not self._operation:
                return
            self._operation.update(
                {
                    "status": "running",
                    "stage": stage,
                    "progress": max(0, min(int(progress), 100)),
                    "message": message,
                    "updated_at": _now_iso(),
                }
            )
            log = {"at": self._operation["updated_at"], "stage": stage, "message": message}
            self._operation.setdefault("logs", []).append(log)
            self._operation["logs"] = self._operation["logs"][-30:]
            self._persist_operation(self._operation)

    def _install(self, installation: Dict[str, Any], target: str) -> None:
        method = installation.get("method")
        if target != "latest" and not _VERSION_PATTERN.fullmatch(str(target)):
            raise CodexUpgradeError("无效的 Codex 版本")
        if method == "npm":
            package = f"@openai/codex@{target}"
            timeout = _positive_timeout("CODEX_UPGRADE_TIMEOUT_SECONDS", 600)
            if installation.get("upgrade_mode") == "migrate_user_local":
                script = _MIGRATE_NPM.format(package=shlex.quote(package))
                if self.runtime.probe.use_wsl:
                    self._run_fixed_shell(script, timeout=timeout)
                else:
                    self._run(["bash", "-c", script], timeout=timeout)
                return
            prefix = installation.get("npm_prefix")
            location = ["--prefix", prefix] if prefix else []
            self._run(
                ["npm", "install", "-g", *location, package, "--no-audit", "--no-fund"],
                timeout=timeout,
            )
            return
        if method == "homebrew":
            if target != "latest":
                raise CodexUpgradeError("Homebrew 安装暂不支持自动回退")
            self._run(["brew", "upgrade", "codex"], timeout=600)
            return
        if target != "latest":
            raise CodexUpgradeError("官方安装器暂不支持自动回退")
        self._run_fixed_shell(
            "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
            timeout=_positive_timeout("CODEX_UPGRADE_TIMEOUT_SECONDS", 600),
        )

    def _rollback_install(self, installation: Dict[str, Any], previous_version: str) -> None:
        if not previous_version or not installation.get("rollback_supported"):
            raise CodexUpgradeError("当前安装方式没有可用的自动回退版本")
        self._set_stage("rollback", 75, f"恢复 Codex {previous_version}")
        self._install(installation, previous_version)
        self.invalidate_installation_cache()

    def _migration_target(self) -> str:
        snapshot = refresh_file_tools_runtime(
            use_wsl=self.runtime.probe.use_wsl, codex_bin="~/.local/bin/codex",
        )
        candidate = snapshot.get("codex") or {}
        prefix = PurePosixPath(snapshot.get("home") or "") / ".local"
        if (snapshot.get("stale") or not prefix.is_absolute() or not candidate.get("available")
                or candidate.get("path") != str(prefix / "bin/codex")
                or candidate.get("npm_prefix") != str(prefix) or not candidate.get("writable")):
            raise CodexUpgradeError("未在 ~/.local/bin/codex 检测到可管理的 npm 安装，未切换路径")
        return candidate["path"]

    def _activate(self, target_version: str, candidate: str = "") -> None:
        self._set_stage("protocol", 60, "验证版本与 App Server 协议")
        probe = self.runtime.probe
        if candidate:
            # Leave the live selection untouched while probing a new executable.
            probe = copy(probe)
            probe.codex_bin = candidate
        identity = probe.probe()
        if not identity.compatible:
            raise CodexUpgradeError("; ".join(identity.errors) or "协议验证失败")
        if _version_number(identity.version) != target_version:
            raise CodexUpgradeError(f"安装后版本不一致：期望 {target_version}，实际 {identity.version}")

        self._set_stage("activate", 78, "启动候选进程池")
        if candidate:
            # switch_codex_bin forces a refresh and restores the old selection on failure.
            if not self.runtime.switch_codex_bin(candidate):
                raise CodexUpgradeError(self.runtime.status().get("last_error") or "新路径未接管运行时")
        else:
            self.runtime.refresh(force=True)
        status = self.runtime.status()
        if not status.get("running"):
            raise CodexUpgradeError(str(status.get("last_error") or "候选进程池未就绪"))
        if _version_number(status.get("active_version")) != target_version:
            raise CodexUpgradeError("候选版本未接管运行时")
        self._set_stage("verify", 92, "确认双池与稳定协议")
        pools = status.get("pools") or {}
        for name in ("interactive", "batch"):
            workers = pools.get(name, {}).get("workers")
            if not workers or not all(worker.get("running") for worker in workers):
                raise CodexUpgradeError("交互池或批处理池未就绪")

    def _run_operation(self, *, rollback_only: bool = False) -> None:
        operation = self._operation or {}
        self.runtime.set_maintenance(True)
        installation: Dict[str, Any] = {}
        previous_version = ""
        migrating = False
        candidate = ""
        install_attempted = False
        try:
            self._set_stage("inspect", 5, "读取当前安装信息")
            installation = self.detect_installation(force=True)
            mode = installation.get("upgrade_mode", "in_place")
            migrating = mode == "migrate_user_local"
            previous_version = str(installation.get("version_number") or "")
            operation.update(install_method=installation.get("method"), previous_version=previous_version,
                             upgrade_mode=mode)
            if mode == "manual_required":
                reason = installation.get("writable_reason") or "无法直接更新当前安装"
                raise CodexUpgradeError(f"{reason}。请使用原安装方式手动更新。")

            if rollback_only:
                target_version = str(operation.get("target_version") or "")
                self._rollback_install(installation, target_version)
            else:
                self._set_stage("check", 15, "检查最新稳定版本")
                latest = self.check_latest(allow_during_update=True, installation=installation)
                target_version = str(latest["available_version"])
                if not latest.get("update_available"):
                    if not migrating:
                        self._complete_operation("succeeded", "当前版本已不低于最新稳定版", previous_version)
                        return
                    # A read-only installation can be migrated at the same version.
                    target_version = previous_version or target_version
                operation["target_version"] = target_version
                if migrating:
                    self._set_stage("migrate", 35, f"将 Codex {target_version} 安装到 ~/.local")
                else:
                    self._set_stage("install", 35, f"安装 Codex {target_version}")
                install_attempted = True
                install_target = target_version if installation.get("method") == "npm" else "latest"
                self._install(installation, install_target)
                if migrating:
                    candidate = self._migration_target()

            self._activate(target_version, candidate)
            message = f"已恢复 Codex {target_version}" if rollback_only else f"Codex {target_version} 已接管运行时"
            if migrating:
                use_wsl = self.runtime.probe.use_wsl
                selection = get_codex_bin_selection(use_wsl=use_wsl)
                if use_wsl and selection["source"] == "setting":
                    persist_wsl_codex_bin(candidate)
                message = f"已迁移到 {candidate}，Codex {target_version} 已接管运行时。"
                if selection["source"] == "environment":
                    key = "CODEX_PROXY_WSL_BIN" if use_wsl else "CODEX_PROXY_BIN"
                    message += f"请移除或更新 .env 或系统环境中的 {key}，避免重启后使用旧路径。"
                if installation.get("npm_prefix") == "/usr/local":
                    message += ("若终端仍使用旧副本，确认系统 npm 前缀为 /usr/local 后，"
                                "可按需执行 sudo npm uninstall -g @openai/codex 清理旧副本。")
            self._complete_operation("rolled_back" if rollback_only else "succeeded", message, target_version)
        except Exception as exc:
            error = str(exc)
            denied = isinstance(exc, PermissionError) or _is_permission_error(error)
            if denied:
                error = _permission_message(error, installation)
            restored_version = ""
            try:
                if migrating and candidate and self.runtime.probe.codex_bin == candidate:
                    if not self.runtime.switch_codex_bin(installation["executable"]):
                        raise CodexUpgradeError("无法切回原运行时路径，请检查 Codex 运行状态")
                if not denied and not rollback_only and install_attempted and previous_version:
                    if migrating:
                        # Never repair the old system package. A failed preflight
                        # has not established a usable user prefix to roll back.
                        if candidate and previous_version != operation.get("target_version"):
                            self._install(installation, previous_version)
                            error += f"。用户目录副本已回退至 {previous_version}"
                    elif installation.get("rollback_supported"):
                        self._rollback_install(installation, previous_version)
                        self._activate(previous_version)
                        restored_version = previous_version
                        error += f"。已恢复 {previous_version}"
            except Exception as rollback_exc:
                error += f"。自动恢复失败，{rollback_exc}"
            self._complete_operation("failed", error, restored_version)
            logger.exception("Codex update operation failed")
        finally:
            self.invalidate_installation_cache()
            self.runtime.set_maintenance(False)

    def _complete_operation(self, status: str, message: str, installed_version: str) -> None:
        with self._lock:
            if not self._operation:
                return
            self._operation.update(
                {
                    "status": status,
                    "stage": "complete" if status in {"succeeded", "rolled_back"} else "failed",
                    "progress": 100,
                    "message": message,
                    "installed_version": installed_version,
                    "finished_at": _now_iso(),
                    "updated_at": _now_iso(),
                }
            )
            self._persist_operation(self._operation)

    def _start(self, *, kind: str, target_version: str = "") -> Dict[str, Any]:
        from app.services.engine_deployment import enabled_engines
        if "codex" not in enabled_engines():
            raise CodexUpgradeError("此部署未启用 Codex")
        with self._lock:
            if self._worker and self._worker.is_alive():
                raise CodexUpgradeError("已有 Codex 更新任务正在运行")
            now = _now_iso()
            self._operation = {
                "operation_id": uuid.uuid4().hex,
                "kind": kind,
                "status": "queued",
                "stage": "queued",
                "progress": 0,
                "message": "等待执行",
                "started_at": now,
                "started_at_epoch": time.time(),
                "updated_at": now,
                "target_version": target_version,
                "logs": [],
            }
            self._persist_operation(self._operation)
            self._worker = threading.Thread(
                target=self._run_operation,
                kwargs={"rollback_only": kind == "rollback"},
                name=f"codex-{kind}",
                daemon=True,
            )
            self._worker.start()
            return dict(self._operation)

    def start_update(self) -> Dict[str, Any]:
        return self._start(kind="update")

    def start_rollback(self) -> Dict[str, Any]:
        installation = self.detect_installation()
        if not installation.get("rollback_supported"):
            raise CodexUpgradeError("当前安装不支持原地回退")
        current = str(installation.get("version_number") or "")
        previous = self._find_rollback_version(current)
        if not previous:
            raise CodexUpgradeError("没有可回退的 Codex 版本")
        return self._start(kind="rollback", target_version=previous)

    def _find_rollback_version(self, current_version: str) -> str:
        with self._lock:
            previous = ""
            if (
                self._operation
                and self._operation.get("status") == "succeeded"
                and _version_number(self._operation.get("installed_version")) == current_version
            ):
                previous = str(self._operation.get("previous_version") or "")
            if not previous:
                with closing(self._connect()) as connection, connection:
                    rows = connection.execute(
                        """
                        SELECT operation_json FROM codex_upgrade_operations
                        WHERE status = 'succeeded' ORDER BY updated_at DESC LIMIT 5
                        """
                    ).fetchall()
                for row in rows:
                    try:
                        payload = json.loads(row["operation_json"])
                    except (TypeError, json.JSONDecodeError):
                        continue
                    installed = _version_number(payload.get("installed_version"))
                    candidate = str(payload.get("previous_version") or "")
                    if installed == current_version and candidate and candidate != current_version:
                        previous = candidate
                        break
        return previous

    def status(self, *, force: bool = False) -> Dict[str, Any]:
        check = self.check_metadata()
        installation = self.detect_installation(force=force)
        current = str(installation.get("version_number") or "")
        available = self._available_version
        with self._lock:
            operation = dict(self._operation) if self._operation else None
            running = bool(self._worker and self._worker.is_alive())
        rollback_version = self._find_rollback_version(current)
        return {
            **check,
            "installation": installation,
            "installed_version": current,
            "available_version": available,
            "update_available": bool(
                current and available and _version_key(available) > _version_key(current)
            ),
            "checked_at": self._checked_at or None,
            "operation_running": running,
            "operation": operation,
            "rollback_version": rollback_version or None,
            "rollback_available": bool(
                rollback_version
                and installation.get("rollback_supported")
                and rollback_version != current
            ),
        }


_service_lock = threading.Lock()
_service: Optional[CodexUpgradeService] = None


def get_codex_upgrade_service() -> CodexUpgradeService:
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = CodexUpgradeService()
    return _service
