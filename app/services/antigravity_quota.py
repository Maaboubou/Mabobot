"""Persist the shared native account's retry window across host restarts."""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from time import time

from app.services.execution_contracts import ExecutionError


DEFAULT_BACKOFF = 30
MAX_RETRY_AFTER = 7 * 24 * 60 * 60


def retry_delay(value):
    return value if type(value) is int and 0 < value <= MAX_RETRY_AFTER else None


@dataclass(frozen=True)
class Cooldown:
    retry_at: float
    provider_hint: bool

    def public(self):
        return {"retry_at": self.retry_at if self.provider_hint else None}

    def message(self):
        if self.provider_hint:
            seconds = max(1, ceil(self.retry_at - time()))
            return f"Antigravity 同账号正在退避。按原生服务的等待提示，建议再等约 {seconds} 秒。"
        return "Antigravity 同账号正在退避，原生服务的恢复时间未知。"

    def error(self):
        return ExecutionError("native_account_cooldown", self.message())


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS engine_antigravity_cooldowns (
        account_key TEXT PRIMARY KEY, retry_at REAL NOT NULL, provider_hint INTEGER NOT NULL
    )""")


def record_in(db, account_key, retry_after_seconds):
    delay = retry_delay(retry_after_seconds)
    db.execute("""INSERT INTO engine_antigravity_cooldowns VALUES(?,?,?)
        ON CONFLICT(account_key) DO UPDATE SET retry_at=excluded.retry_at,provider_hint=excluded.provider_hint
        WHERE excluded.retry_at > engine_antigravity_cooldowns.retry_at
        OR (excluded.retry_at = engine_antigravity_cooldowns.retry_at AND excluded.provider_hint=1)""",
        (account_key, time() + (delay or DEFAULT_BACKOFF), delay is not None))


def record(store, account_key, retry_after_seconds, *, attempt_id=None):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if attempt_id is not None and db.execute("""SELECT 1 FROM engine_run_leases l
                JOIN engine_native_events e USING(lease_id)
                WHERE l.attempt_id=? AND l.account_key=? AND e.channel='acp' AND e.kind='rate_limited'""",
                (attempt_id, account_key)).fetchone():
            return
        record_in(db, account_key, retry_after_seconds)


def active_in(db, account_key):
    row = db.execute("""SELECT retry_at,provider_hint FROM engine_antigravity_cooldowns
        WHERE account_key=? AND retry_at>?""", (account_key, time())).fetchone()
    return Cooldown(row[0], bool(row[1])) if row is not None else None


def active(store, account_key):
    with store.connect() as db:
        return active_in(db, account_key)


def guard_dispatch(db, account_key):
    if cooldown := active_in(db, account_key):
        raise cooldown.error()
