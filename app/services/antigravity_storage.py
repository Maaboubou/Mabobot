"""Pause native admission until the operator checks a storage failure."""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace

from app.services.execution_contracts import ExecutionError, canonical, digest


DISK_FULL = "antigravity_disk_full"
EXPORT_FAILED = "antigravity_export_failed"
STORAGE_PAUSED = "antigravity_storage_paused"
FAILURES = frozenset({DISK_FULL, EXPORT_FAILED})
PAUSED_MESSAGE = "Antigravity 存储或成果导出异常，已暂停新任务。请在原任务详情核对原文件并检查存储。"
_RECOVERY_LOCK = threading.Lock()


def is_full(exc):
    return isinstance(exc, OSError) and (exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
                                        or getattr(exc, "winerror", None) in {39, 112})


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS engine_antigravity_storage (
        run_id TEXT PRIMARY KEY, code TEXT NOT NULL, observed_at REAL NOT NULL,
        remaining_json TEXT NOT NULL, recovered_at REAL, recovery_json TEXT
    )""")


def guard(db, *, check_space=False):
    if db.execute("SELECT 1 FROM engine_antigravity_storage WHERE recovered_at IS NULL LIMIT 1").fetchone():
        raise ExecutionError(STORAGE_PAUSED, PAUSED_MESSAGE)
    if check_space:
        db_path = db.execute("PRAGMA database_list").fetchone()[2]
        folders = [Path(db_path).parent,
                   Path(os.getenv("MABOBOT_ANTIGRAVITY_HOST_STAGING") or "data/antigravity-staging").absolute()]
        for folder in folders:
            while not folder.exists() and folder != folder.parent:
                folder = folder.parent
            if shutil.disk_usage(folder).free == 0:
                raise ExecutionError(STORAGE_PAUSED, "Antigravity 宿主存储空间不足，释放空间后再提交任务。")


def record(store, run_id, code, remaining=()):
    with store.connect() as db:
        record_in(db, run_id, code, remaining)


def record_in(db, run_id, code, remaining=()):
    if code not in FAILURES:
        raise ValueError("Invalid Antigravity storage failure")
    db.execute("""INSERT INTO engine_antigravity_storage VALUES(?,?,?,?,NULL,NULL)
        ON CONFLICT(run_id) DO NOTHING""", (run_id, code, time.time(), canonical(remaining)))


def status(store, run_id=None):
    with store.connect() as db:
        if run_id is None:
            return [dict(row) for row in db.execute("""SELECT run_id,code,observed_at
                FROM engine_antigravity_storage WHERE recovered_at IS NULL ORDER BY observed_at""")]
        row = db.execute("""SELECT code,observed_at,remaining_json,recovered_at,recovery_json
            FROM engine_antigravity_storage WHERE run_id=?""", (run_id,)).fetchone()
    if row is None:
        return None
    remaining = json.loads(row["remaining_json"])
    paused = row["recovered_at"] is None
    return {"code": row["code"], "paused": paused,
            "pending_files": len(remaining) if paused else 0, "recovered_at": row["recovered_at"],
            "files": json.loads(row["recovery_json"] or "[]")}


def download(store, run_id, transfer):
    from app.services.antigravity_workspace import _check_export_path, host_export_root

    report = status(store, run_id)
    match = (next((item for item in report["files"] if item.get("transfer") == transfer), None)
             if report and not report["paused"] and re.fullmatch(r"[a-f0-9]{32}", transfer) else None)
    if not match or Path(match["name"]).name != match["name"]:
        raise ExecutionError("artifact_missing", "找不到已核对的成果副本")
    path = (host_export_root(run_id) / transfer / match["name"]).absolute()
    _check_export_path(path)
    try:
        with path.open("rb") as stream:
            if (os.fstat(stream.fileno()).st_size != match["size"]
                    or hashlib.file_digest(stream, "sha256").hexdigest() != match["sha256"]):
                raise ExecutionError("artifact_changed", "成果副本已变更")
    except OSError as exc:
        raise ExecutionError("artifact_missing", "找不到已核对的成果副本") from exc
    return path


def _require_quiescent(db, run_id):
    if db.execute("""SELECT 1 FROM engine_run_leases WHERE released_at IS NULL
        AND (run_id=? OR workspace_id=(SELECT workspace_id FROM engine_run_leases WHERE run_id=?)) LIMIT 1""",
        (run_id, run_id)).fetchone():
        raise ExecutionError("antigravity_storage_busy", "请等待原工作区的 Antigravity 运行资源释放后再核对成果")


def _verify_host_write(folder):
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder) as handle:
            handle.write(b"mabobot-storage-check")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise ExecutionError(DISK_FULL if is_full(exc) else EXPORT_FAILED,
                             "Windows 成果目录或宿主账本目录仍无法写入") from exc


def recover(service, run_id):
    """Verify and collect only the original selected files and leave delivery frozen."""
    if not _RECOVERY_LOCK.acquire(blocking=False):
        raise ExecutionError("antigravity_storage_busy", "正在核对另一项 Antigravity 存储故障")
    try:
        return _recover(service, run_id)
    finally:
        _RECOVERY_LOCK.release()


def _recover(service, run_id):
    from app.services.antigravity_profiles import BRIDGE_VERSION, installation_ref, worker_command
    from app.services.antigravity_workspace import AntigravityWorkspace, cleanup_pending_exports, host_export_root
    from app.services.engine_process_bridge import ProcessBridge
    from app.services.execution_store import TERMINAL

    store = service.store
    if service.handle(run_id) or service.scheduler.is_running(run_id):
        raise ExecutionError("antigravity_storage_busy", "该任务仍在执行")
    context, route = store.contracts(run_id)
    candidate = route.candidates[0]
    with store.connect() as db:
        db.execute("BEGIN")
        failure = db.execute("SELECT * FROM engine_antigravity_storage WHERE run_id=?", (run_id,)).fetchone()
        if not failure:
            raise ExecutionError("antigravity_storage_missing", "没有需要核对的 Antigravity 存储故障")
        if failure["recovered_at"] is not None:
            return status(store, run_id)
        if db.execute("SELECT status FROM engine_runs WHERE run_id=?", (run_id,)).fetchone()[0] not in TERMINAL:
            raise ExecutionError("antigravity_storage_busy", "该任务尚未结算")
        _require_quiescent(db, run_id)
    remaining = json.loads(failure["remaining_json"])
    exports = host_export_root(run_id)
    try:
        cleanup_pending_exports(exports)
    except OSError as exc:
        raise ExecutionError(EXPORT_FAILED, "暂存残片无法安全清理，请检查 Windows 成果目录") from exc
    _verify_host_write(exports.parent.parent)
    _verify_host_write(Path(store.path).resolve().parent)
    options = json.loads(candidate.profile_config_json)
    command, target = worker_command(managed_browser=options.get("native_browser_tools", False))
    if candidate.account_key != "antigravity:" + digest(target):
        raise ExecutionError("account_changed", "核对成果必须使用原任务的 WSL 运行目标")
    try:
        bridge = ProcessBridge(command, name="Antigravity", protocol_version=BRIDGE_VERSION)
    except OSError as exc:
        raise ExecutionError("worker_unavailable", "暂时无法连接 Antigravity 成果工作区") from exc
    files = []
    original = store.last_result(run_id)
    for asset in json.loads(original.assets_json) if original else ():
        path = Path(asset["path"]).absolute()
        if path.parent.parent == exports.absolute() and re.fullmatch(r"[a-f0-9]{32}", path.parent.name):
            files.append({"name": asset["name"], "state": "retained", "transfer": path.parent.name,
                          "size": asset["size"], "sha256": asset["sha256"]})
    try:
        hello, binary = bridge.request("hello"), bridge.request("binary")
        if not binary.get("ok") or installation_ref(target, hello, binary) != candidate.capability_revision:
            raise ExecutionError("installation_changed", "核对成果需要使用原任务的 Antigravity 安装")
        if bridge.request("storage/check").get("writable") is not True:
            raise ExecutionError(DISK_FULL, "WSL 工作区仍无法写入")
        if remaining:
            expected_workspace = store.native_runs.status(run_id)
            if not expected_workspace or not expected_workspace["writer_released"]:
                raise ExecutionError("workspace_conflict", "原始成果工作区无法核对")
            try:
                workspace = AntigravityWorkspace(bridge, request=SimpleNamespace(context=context, candidate=candidate),
                                                 target=target, inspect=True)
            except ExecutionError as exc:
                if exc.code != "artifact_missing":
                    raise
                workspace = None
            if workspace and expected_workspace["workspace_id"] != workspace.ref.workspace_id:
                raise ExecutionError("workspace_conflict", "原始成果工作区无法核对")
            for item in remaining:
                source = item["source"]
                name = Path(source).name
                if workspace is None:
                    files.append({"name": name, "state": "missing"})
                    continue
                transfer = digest([run_id, source])[:32]
                try:
                    output = workspace.export_artifact(source, expected=item.get("manifest"),
                                                       transfer=transfer)
                except ExecutionError as exc:
                    if exc.code not in {"artifact_missing", "artifact_changed"}:
                        raise
                    files.append({"name": name, "state": "missing" if exc.code == "artifact_missing" else "changed"})
                except OSError as exc:
                    raise ExecutionError(DISK_FULL if is_full(exc) else EXPORT_FAILED,
                                         "宿主暂存目录无法保存原始成果") from exc
                else:
                    files.append({"name": output["name"], "state": "recovered", "transfer": transfer, "size": output["size"],
                                  "sha256": output["sha256"]})
    finally:
        bridge.close()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _require_quiescent(db, run_id)
        db.execute("""UPDATE engine_antigravity_storage SET recovered_at=?,recovery_json=?
            WHERE run_id=? AND recovered_at IS NULL""", (time.time(), canonical(files), run_id))
    return status(store, run_id)
