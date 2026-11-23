"""Durable native login state and dispatch fences for a WSL account."""
from __future__ import annotations

from app.services.execution_contracts import ExecutionError


LOGIN_REQUIRED = "请在配置的 WSL 用户下运行 agy acp --login，然后在 AI 中心检查原生登录。"
LOGIN_CHANGED = "Antigravity 原生登录已重新核对，请重新提交这条任务。"


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS engine_antigravity_auth (
        account_key TEXT PRIMARY KEY, revision INTEGER NOT NULL, blocked INTEGER NOT NULL
    )""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(engine_runs)")}
    if "native_auth_revision" not in columns:
        db.execute("ALTER TABLE engine_runs ADD COLUMN native_auth_revision INTEGER")


def state_in(db, account_key):
    row = db.execute("SELECT revision,blocked FROM engine_antigravity_auth WHERE account_key=?", (account_key,)).fetchone()
    return (row[0], bool(row[1])) if row is not None else (0, False)


def state(store, account_key):
    with store.connect() as db:
        return state_in(db, account_key)


def observe_failure(store, account_key, expected_revision):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        revision, blocked = state_in(db, account_key)
        if revision != expected_revision and not blocked:
            return
        db.execute("""INSERT INTO engine_antigravity_auth VALUES(?,1,1)
            ON CONFLICT(account_key) DO UPDATE SET revision=revision+1,blocked=1""", (account_key,))


def verified_login(report):
    mode = (report.get("config_options") or {}).get("mode", {})
    return (report.get("ok") is True and type(report.get("acp_version")) is int and report["acp_version"] == 1
            and report.get("authentication") == "native_session_ready" and report.get("auth_method") == "oauth-personal"
            and mode.get("current") == "default" and (report.get("tier") or {}).get("id") == "g1-pro-tier"
            and report.get("extra_credits") is not True and report.get("managed_credits_enabled") is False
            and all(report.get(key) is True for key in ("close_confirmed", "graceful_exit", "scope_empty")))


def clear_verified(store, account_key, revision, installation_ref):
    from app.services.antigravity_release import state_in as release_state_in

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        active = release_state_in(db).active
        if active and active["installation_ref"] != installation_ref:
            return
        db.execute("""UPDATE engine_antigravity_auth SET revision=revision+1,blocked=0
            WHERE account_key=? AND revision=? AND blocked=1""", (account_key, revision))


def guard_dispatch(db, run, account_key):
    revision, blocked = state_in(db, account_key)
    if blocked:
        raise ExecutionError("auth_required", LOGIN_REQUIRED)
    if (run["native_auth_revision"] or 0) != revision:
        raise ExecutionError("native_login_changed", LOGIN_CHANGED)
