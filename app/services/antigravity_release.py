"""Operator-controlled Antigravity admission drain and installation switch."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import time

from app.services.execution_contracts import ExecutionError, canonical


DRAINING_MESSAGE = "Antigravity 正在排空以准备切换安装，暂时暂停接收新任务"
QUARANTINE_MESSAGE = "此 Antigravity 安装的协议或 Hook 校验失败，已暂停派发。请切换到已验收的安装后重新提交。"
PROTOCOL_FAULTS = frozenset({
    "worker_protocol", "protocol_version", "protocol_error", "session_capability",
    "hook_protocol", "hook_missing",
})


@dataclass(frozen=True)
class ReleaseState:
    revision: int = 0
    draining: bool = False
    active: dict | None = None
    previous: dict | None = None
    quarantined: dict = field(default_factory=dict)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS antigravity_release_control (
        singleton INTEGER PRIMARY KEY CHECK (singleton=1), revision INTEGER NOT NULL,
        draining INTEGER NOT NULL CHECK (draining IN (0,1)),
        active_json TEXT NOT NULL, previous_json TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS antigravity_release_faults (
        installation_ref TEXT PRIMARY KEY, code TEXT NOT NULL, run_id TEXT NOT NULL,
        observed_at REAL NOT NULL
    )""")


def state_in(db):
    try:
        faults = {ref: {"code": code, "run_id": run_id, "observed_at": observed_at}
                  for ref, code, run_id, observed_at in db.execute(
                      "SELECT installation_ref,code,run_id,observed_at FROM antigravity_release_faults")}
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: antigravity_release_faults":
            raise
        faults = {}
    row = db.execute("""SELECT revision,draining,active_json,previous_json
                        FROM antigravity_release_control WHERE singleton=1""").fetchone()
    return (ReleaseState(row[0], bool(row[1]), json.loads(row[2]), json.loads(row[3]), faults)
            if row else ReleaseState(quarantined=faults))


def current_state(path=None):
    if path is None:
        from app.services.execution_store import execution_db_path
        path = execution_db_path()
    path = Path(path)
    if not path.is_file():
        return ReleaseState()
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            return state_in(db)
    except sqlite3.OperationalError as exc:
        if str(exc) == "no such table: antigravity_release_control":
            return ReleaseState()
        raise ExecutionError("antigravity_release_invalid", "无法读取 Antigravity 安装状态") from exc
    except (sqlite3.DatabaseError, ValueError) as exc:
        raise ExecutionError("antigravity_release_invalid", "无法读取 Antigravity 安装状态") from exc


def guard_installation(db, installation_ref):
    state = state_in(db)
    if installation_ref in state.quarantined:
        raise ExecutionError("antigravity_installation_blocked", QUARANTINE_MESSAGE)
    if state.draining:
        raise ExecutionError("antigravity_draining", DRAINING_MESSAGE, retryable=True)
    if state.active and installation_ref != state.active["installation_ref"]:
        raise ExecutionError("installation_changed", "Antigravity 安装已切换，请重新检查 Profile")


def guard_unblocked(db, installation_ref):
    if db.execute("SELECT 1 FROM antigravity_release_faults WHERE installation_ref=?",
                  (installation_ref,)).fetchone():
        raise ExecutionError("antigravity_installation_blocked", QUARANTINE_MESSAGE)


def record_fault_in(db, lease, code):
    ref = lease["capability_revision"]
    if code not in PROTOCOL_FAULTS or not re.fullmatch(r"[a-f0-9]{64}", ref):
        return
    db.execute("""INSERT OR IGNORE INTO antigravity_release_faults
        (installation_ref,code,run_id,observed_at) VALUES(?,?,?,?)""",
        (ref, code, lease["run_id"], time.time()))


def _pending_runs(db):
    return [row[0] for row in db.execute("""
        SELECT r.run_id FROM engine_config_pins p JOIN engine_runs r ON r.run_id=p.run_id
        WHERE p.engine='antigravity' AND r.status IN ('queued','preparing','running')
        UNION
        SELECT run_id FROM engine_run_leases WHERE released_at IS NULL
        ORDER BY run_id
    """)]


def _write(db, old, *, draining, active, previous):
    db.execute("""INSERT INTO antigravity_release_control VALUES(1,?,?,?,?)
        ON CONFLICT(singleton) DO UPDATE SET revision=excluded.revision, draining=excluded.draining,
        active_json=excluded.active_json, previous_json=excluded.previous_json""",
        (old.revision + 1, int(draining), canonical(active), canonical(previous)))


def set_draining(store, enabled):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = state_in(db)
        if old.draining != enabled:
            _write(db, old, draining=enabled, active=old.active, previous=old.previous)


def status(store):
    with store.connect() as db:
        db.execute("BEGIN")
        storage_faults = [dict(row) for row in db.execute("""SELECT run_id,code,observed_at
            FROM engine_antigravity_storage WHERE recovered_at IS NULL ORDER BY observed_at""")]
        return {**asdict(state_in(db)), "pending_runs": _pending_runs(db), "storage_faults": storage_faults}


def _switch(store, candidate, *, expected_revision):
    from app.services.antigravity_storage import guard

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = state_in(db)
        if not old.draining or old.revision != expected_revision:
            raise ExecutionError("antigravity_release_conflict", "安装切换需要当前排空状态，且期间不能变更")
        guard_unblocked(db, candidate["installation_ref"])
        guard(db)
        if _pending_runs(db):
            raise ExecutionError("antigravity_release_busy", "仍有 Antigravity 待发任务或未释放的原生运行")
        if old.active != candidate:
            _write(db, old, draining=True, active=candidate, previous=old.active)


def release_directory(value):
    directory = PurePosixPath(value)
    if (directory.anchor != "/" or directory.is_relative_to("/mnt") or ".." in directory.parts
            or not re.fullmatch(r"[a-f0-9]{64}", directory.name)):
        raise ValueError("Release must be an absolute Linux path ending in the staged installation ID")
    return str(directory)


def _probe_release(directory, *, terminal_smoke=False, managed_browser=False):
    from app.services.antigravity_auth import verified_login
    from app.services.antigravity_profiles import (
        PROJECT_WORKER, _probe, linux_launcher, verified_terminal_workspace, worker_command,
    )

    prefix, target = linux_launcher(release=directory)
    installer = str(PROJECT_WORKER.with_name("install_antigravity.py"))
    if target[0] == "wsl":
        # Use wslpath on the configured distribution, with no interactive shell.
        translated = subprocess.run([*prefix[:-2], "/usr/bin/wslpath", "-a", installer],
                                    capture_output=True, text=True, timeout=10, check=True)
        installer = str(PurePosixPath(translated.stdout.strip()))
        if not PurePosixPath(installer).is_absolute():
            raise ValueError("Could not locate the trusted installer in WSL")
    subprocess.run([*prefix, installer, "verify", directory], capture_output=True, text=True, timeout=35, check=True)
    command, target = worker_command(release=directory, managed_browser=managed_browser)
    report = _probe(command, target, terminal_smoke=True) if terminal_smoke else _probe(command, target)
    if terminal_smoke and not report["ok"]:
        return report
    if not report["ok"]:
        raise ExecutionError(report.get("error_code", "doctor_failed"), report.get("error", "Antigravity 探测失败"))
    if managed_browser and not report.get("native_browser_installed"):
        raise ExecutionError("native_browser_unavailable", "请先在 Profile 窗口安装并验证 WSL 浏览器")
    if not verified_login(report):
        raise ExecutionError("antigravity_release_unverified", "候选安装必须确认个人 OAuth、Google AI Pro、受管模式及 ACP 资源关闭")
    if terminal_smoke and not verified_terminal_workspace(report.get("terminal_workspace"), report.get("installation_ref")):
        raise ExecutionError("antigravity_release_unverified", "候选安装未返回完整的原生终端验收证据")
    return report


def activate(store, directory=None, receipt=None, *, rollback=False, managed_browser=False):
    from app.services.antigravity_profiles import read_acceptance

    snapshot = status(store)
    if not snapshot["draining"]:
        raise ExecutionError("antigravity_release_conflict", "请先暂停接收新的 Antigravity 任务")
    if snapshot["pending_runs"]:
        raise ExecutionError("antigravity_release_busy", "仍有 Antigravity 待发任务或未释放的原生运行")
    if rollback:
        candidate = snapshot["previous"]
        if candidate is None:
            raise ExecutionError("antigravity_release_missing", "尚无已验收的上一个受管安装")
    else:
        expected = read_acceptance(receipt)
        if expected is None:
            raise ExecutionError("antigravity_release_unverified", "缺少有效的本机 Antigravity 安装验收记录")
        candidate = {"directory": release_directory(directory), "installation_ref": expected}
        if managed_browser:
            candidate["managed_browser"] = True
    if candidate["installation_ref"] in snapshot["quarantined"]:
        raise ExecutionError("antigravity_installation_blocked", QUARANTINE_MESSAGE)
    report = (_probe_release(candidate["directory"], managed_browser=True) if candidate.get("managed_browser")
              else _probe_release(candidate["directory"]))
    if report.get("installation_ref") != candidate["installation_ref"]:
        raise ExecutionError("antigravity_release_unverified", "验收记录与候选安装的实际指纹不一致")
    if (not rollback and report.get("terminal_smoke_required") is True
            and read_acceptance(receipt, require_terminal=True) != candidate["installation_ref"]):
        raise ExecutionError("antigravity_release_unverified", "候选安装缺少匹配且通过的原生终端验收记录")
    _switch(store, candidate, expected_revision=snapshot["revision"])
    return status(store)


def main():
    from dotenv import load_dotenv
    from app.services.execution_store import ExecutionStore, execution_db_path

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=execution_db_path(), help="Mabobot host execution database")
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("status", "drain", "resume", "rollback"):
        commands.add_parser(name)
    probe = commands.add_parser("probe")
    probe.add_argument("--release", required=True, help="Verified Linux staged release directory")
    probe.add_argument("--terminal-smoke", action="store_true", help="Run an explicit terminal check using the native account")
    probe.add_argument("--with-browser", action="store_true", help="Verify the page-installed browser with the release")
    switch = commands.add_parser("activate")
    switch.add_argument("--release", required=True, help="Verified Linux staged release directory")
    switch.add_argument("--receipt", type=Path, required=True, help="Absolute host acceptance file")
    switch.add_argument("--with-browser", action="store_true", help="Activate the release verified with the page-installed browser")
    arguments = parser.parse_args()
    try:
        if arguments.action == "probe":
            report = _probe_release(release_directory(arguments.release), terminal_smoke=arguments.terminal_smoke,
                                    managed_browser=arguments.with_browser)
            print(json.dumps(report, ensure_ascii=False))
            if not report["ok"]:
                raise SystemExit(1)
            return
        if not Path(arguments.db).is_file():
            raise ValueError(f"Mabobot execution database does not exist: {arguments.db}")
        # Keep the activation probe and the operator's database selection aligned.
        os.environ["ENGINE_EXECUTION_DB"] = str(Path(arguments.db).resolve())
        store = ExecutionStore(arguments.db)
        if arguments.action == "activate":
            value = activate(store, arguments.release, arguments.receipt, managed_browser=arguments.with_browser)
        elif arguments.action == "rollback":
            value = activate(store, rollback=True)
        else:
            if arguments.action != "status":
                set_draining(store, arguments.action == "drain")
            value = status(store)
    except subprocess.CalledProcessError as exc:
        parser.exit(1, (exc.stderr or "WSL 安装完整性检查失败").strip() + "\n")
    except (ExecutionError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(value, ensure_ascii=False))


if __name__ == "__main__":
    main()
