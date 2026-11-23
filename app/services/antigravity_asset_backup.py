"""Collect portable workspace bundles and explicitly bind restored files."""
from __future__ import annotations

import base64
from contextlib import ExitStack, closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3

from app.services import antigravity_auth
from app.services.antigravity_profiles import BRIDGE_VERSION, installation_ref, worker_command
from app.services.antigravity_release import guard_installation
from app.services.antigravity_workspace import CHUNK_BYTES, workspace_identity
from app.services.engine_process_bridge import ProcessBridge
from app.services.execution_contracts import ExecutionError, digest


ASSET_ROOT = "data/antigravity-workspace-assets"
MAX_ARCHIVE_BYTES = 132 * 1024 * 1024
MAX_BACKUP_BYTES = 1024 * 1024 * 1024
MAX_WORKSPACES = 128


@contextmanager
def _bridge(command):
    worker = ProcessBridge(command, name="Antigravity", protocol_version=BRIDGE_VERSION)
    try:
        yield worker
    finally:
        worker.close()


def _read_workspace(worker, workspace_id, destination, operation):
    manifest = worker.request("backup/export", {"workspace_id": workspace_id}, timeout=90)
    if manifest.get("exists") is False:
        return False
    size = manifest.get("size")
    if type(size) is not int or not 0 < size <= MAX_ARCHIVE_BYTES or manifest.get("consistency") != "per_file_verified":
        raise ExecutionError("asset_backup_invalid", "Antigravity 工作区导出清单无效")
    checksum, offset = hashlib.sha256(), 0
    with destination.open("xb") as file:
        while offset < size:
            if operation:
                operation.check_cancelled()
            part = worker.request("backup/read", {"offset": offset})
            raw = base64.b64decode(part["data"], validate=True)
            offset += len(raw)
            if (not 0 < len(raw) <= CHUNK_BYTES or offset > size or part.get("offset") != offset
                    or part.get("eof") is not (offset == size)):
                raise ExecutionError("asset_backup_invalid", "Antigravity 工作区分块确认不一致")
            file.write(raw)
            checksum.update(raw)
    if checksum.hexdigest() != manifest.get("sha256"):
        raise ExecutionError("asset_backup_invalid", "Antigravity 工作区导出校验失败")
    return True


def snapshots(db_path, staging, operation=None):
    if not db_path.is_file():
        return {}
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        workspaces = set()
        if "engine_run_leases" in tables:
            columns = {row[1] for row in db.execute("PRAGMA table_info(engine_run_leases)")}
            workspace_column = "workspace_id" if "workspace_id" in columns else "NULL"
            rows = db.execute(f"""SELECT DISTINCT chat_id,profile_id,purpose,account_key,{workspace_column}
                FROM engine_run_leases WHERE engine='antigravity' AND account_key<>''""")
            for chat, profile_id, purpose, account, workspace in rows:
                workspaces.add((workspace or workspace_identity(chat, profile_id, purpose), account))
                if len(workspaces) > MAX_WORKSPACES:
                    raise ExecutionError("asset_backup_limit", "Antigravity 工作区数量超过单次备份上限")
        if "engine_antigravity_workspaces" in tables:
            for row in db.execute("SELECT workspace_id,account_key FROM engine_antigravity_workspaces"):
                workspaces.add(tuple(row))
                if len(workspaces) > MAX_WORKSPACES:
                    raise ExecutionError("asset_backup_limit", "Antigravity 工作区数量超过单次备份上限")
    if not workspaces:
        return {}
    command, target = worker_command()
    account = "antigravity:" + digest(target)
    if any(key != account for _, key in workspaces):
        raise ExecutionError("asset_backup_target", "部分 Antigravity 工作区属于其他 Linux 运行目标")
    staging.mkdir()
    output, total = {}, 0
    for workspace_id, _ in sorted(workspaces):
        destination = staging / (workspace_id + ".zip")
        with _bridge(command) as worker:
            if not _read_workspace(worker, workspace_id, destination, operation):
                continue
        total += destination.stat().st_size
        if total > MAX_BACKUP_BYTES:
            raise ExecutionError("asset_backup_limit", "Antigravity 工作区文件超过 1 GiB 的备份总上限")
        output[destination] = ASSET_ROOT + "/" + destination.name
    return output


def _assigned_chats(config, profile_id):
    return {chat_id for chat_id, chat in config["chats"].items()
            if chat.get("engine") == "antigravity" and chat.get("profiles", {}).get("antigravity") == profile_id}


def _guard_restore(execution, db, profile_id, profile, chat):
    config = execution.config.read(db=db)[1]
    if config["profiles"].get(profile_id) != profile:
        raise ExecutionError("asset_backup_target", "Antigravity Profile 在恢复期间已变更")
    if not profile["runtime_options"].get("owner_chat_id") and chat not in _assigned_chats(config, profile_id):
        raise ExecutionError("asset_backup_target", "目标聊天的 Antigravity Profile 在恢复期间已变更")
    guard_installation(db, profile["runtime_options"]["installation_ref"])
    if antigravity_auth.state_in(db, profile["account_key"])[1]:
        raise ExecutionError("auth_required", antigravity_auth.LOGIN_REQUIRED)


def restore_asset(project_root, execution, *, asset_id, profile_id, chat_id=None):
    if not re.fullmatch(r"[a-f0-9]{64}", asset_id):
        raise ExecutionError("asset_backup_invalid", "Antigravity 工作区备份标识无效")
    _, config = execution.config.read()
    profile = config["profiles"].get(profile_id, {})
    options = profile.get("runtime_options", {})
    if (profile.get("engine") != "antigravity" or profile.get("revoked") or profile.get("retiring")
            or options.get("installation_ref") in {None, "reprobe_required"}):
        raise ExecutionError("asset_backup_target", "请先验证目标 Antigravity Profile")
    owner_chat = options.get("owner_chat_id")
    chats = {f"wechat:{owner_chat}"} if owner_chat else _assigned_chats(config, profile_id)
    chat = f"wechat:{chat_id}" if chat_id is not None else None
    if chat is None and len(chats) == 1:
        chat, = chats
    if chat not in chats:
        raise ExecutionError("asset_backup_target", "请选择已分配该 Antigravity Profile 的目标私聊")
    base = Path(project_root).resolve() / ASSET_ROOT
    path = base / (asset_id + ".zip")
    if path.is_symlink() or base.is_symlink() or not path.is_file() or path.resolve() != path:
        raise ExecutionError("asset_backup_missing", "找不到已恢复的 Antigravity 工作区备份")
    workspace_id = workspace_identity(chat, profile_id, "foreground", options.get("workspace_generation"))
    command, target = worker_command(managed_browser=options.get("native_browser_tools", False))
    if profile.get("account_key") != "antigravity:" + digest(target):
        raise ExecutionError("asset_backup_target", "Antigravity 目标 Profile 与当前 WSL 配置不同")
    with path.open("rb") as file, ExitStack() as worker_scope:
        worker = worker_scope.enter_context(_bridge(command))
        size = os.fstat(file.fileno()).st_size
        if not 0 < size <= MAX_ARCHIVE_BYTES:
            raise ExecutionError("asset_backup_invalid", "Antigravity 工作区文件超过大小限制")
        checksum = hashlib.file_digest(file, "sha256").hexdigest()
        file.seek(0)
        hello = worker.request("hello")
        binary = worker.request("binary")
        if not binary.get("ok") or installation_ref(target, hello, binary) != options["installation_ref"]:
            raise ExecutionError("asset_backup_target", "Antigravity 运行安装已变更，请重新验证")
        worker.request("backup/import", {"workspace_id": workspace_id, "size": size, "sha256": checksum})
        offset = 0
        while raw := file.read(CHUNK_BYTES):
            part = worker.request("backup/write", {"offset": offset, "data": base64.b64encode(raw).decode("ascii")})
            offset += len(raw)
            if offset > size or part.get("offset") != offset:
                raise ExecutionError("asset_backup_invalid", "Antigravity 工作区恢复分块确认不一致")
        if hello.get("backup_prepare") is True:
            prepared = worker.request("backup/prepare", timeout=90)
            if prepared.get("workspace_id") != workspace_id:
                raise ExecutionError("asset_backup_target", "Antigravity 未确认本次恢复的目标工作区")
        with execution.config.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _guard_restore(execution, db, profile_id, profile, chat)
            # Register the authorized destination before the publish RPC. A
            # lost reply must not exclude a successfully imported workspace.
            db.execute("""INSERT INTO engine_antigravity_workspaces VALUES(?,?)
                ON CONFLICT(workspace_id) DO NOTHING""", (workspace_id, profile["account_key"]))
            account, = db.execute("SELECT account_key FROM engine_antigravity_workspaces WHERE workspace_id=?",
                                  (workspace_id,)).fetchone()
            if account != profile["account_key"]:
                raise ExecutionError("asset_backup_target", "Antigravity 工作区已绑定其他运行目标")
        with execution.config.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _guard_restore(execution, db, profile_id, profile, chat)
            try:
                # Serialize the atomic rename with drain and Profile edits.
                return worker.request("backup/publish", timeout=10 if hello.get("backup_prepare") is True else 90)
            except BaseException:
                # Keep the admission fence through shutdown after an uncertain reply.
                worker_scope.close()
                raise
