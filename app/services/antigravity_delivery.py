"""Durable request binding and receipts at the WeChat transport boundary."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from app.services.execution_contracts import ExecutionError, digest
from app.utils.wechat_ingress_auth import authenticate_message


DATABASE_ENV = "MABOBOT_WECHAT_DELIVERY_RECEIPTS"
DEFAULT_DATABASE = "data/wechat-delivery-receipts.sqlite3"
TEXT_PART_CHARS = 2000


def reply_parts(text):
    return [text[offset:offset + TEXT_PART_CHARS] for offset in range(0, len(text), TEXT_PART_CHARS)]


class DeliveryReceiptError(RuntimeError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _path():
    return Path(os.environ.get(DATABASE_ENV) or DEFAULT_DATABASE)


def _write_connection():
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS antigravity_delivery_receipts(
            kind TEXT NOT NULL, request_id TEXT PRIMARY KEY, chat_hash TEXT NOT NULL, payload_hash TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('sending','sent','uncertain')),
            created REAL NOT NULL, updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS wechat_file_delivery_outcomes(
            request_id TEXT PRIMARY KEY, receipt TEXT NOT NULL
        )""")
    except BaseException:
        db.close()
        raise
    return db


def _claim(kind, request_id, chat_hash, payload_hash):
    with closing(_write_connection()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT kind,chat_hash,payload_hash,status FROM antigravity_delivery_receipts
            WHERE request_id=?""", (request_id,)).fetchone()
        if row is not None:
            if row[:3] != (kind, chat_hash, payload_hash):
                raise DeliveryReceiptError("Antigravity delivery request is already bound", 409)
            if kind in {"file", "local_file"}:
                outcome = db.execute("SELECT receipt FROM wechat_file_delivery_outcomes WHERE request_id=?",
                                     (request_id,)).fetchone()
                return {**json.loads(outcome[0]), "replayed": True} if outcome else {
                    "success": False, "state": "uncertain", "error_code": "send_unconfirmed",
                    "message": "Original file delivery is unconfirmed",
                }
            if row[3] == "sending":
                raise DeliveryReceiptError("Original Antigravity delivery is still unconfirmed", 503)
            return row[3]
        now = time.time()
        db.execute("INSERT INTO antigravity_delivery_receipts VALUES(?,?,?,?,'sending',?,?)",
                   (kind, request_id, chat_hash, payload_hash, now, now))
    return None


def send(kind, data, headers, *, request_id, chat, content, perform):
    """Claim an authenticated request before any UI action. A lost commit is uncertain."""
    if "purpose" not in data:
        return None
    if data["purpose"] != f"antigravity-{kind}-send" or not authenticate_message(data, headers):
        raise DeliveryReceiptError("Signed Antigravity delivery required", 403)
    if not isinstance(chat, str) or not chat or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise DeliveryReceiptError("Invalid Antigravity delivery ID or chat", 400)
    return _submit(kind, request_id, chat, content, perform)


def send_local_files(request_id, chat, content, perform):
    return _submit("local_file", request_id, chat, content, perform) if request_id else perform()


def _submit(kind, request_id, chat, content, perform):
    try:
        status = _claim(kind, request_id, digest(chat), digest(content))
    except (sqlite3.Error, OSError) as exc:
        raise DeliveryReceiptError("Antigravity delivery ledger unavailable", 503) from exc
    if status:
        return status if isinstance(status, dict) else {
            "success": status == "sent", "error": "Original Antigravity delivery is uncertain"}
    result = perform()
    try:
        with closing(_write_connection()) as db, db:
            db.execute("""UPDATE antigravity_delivery_receipts SET status=?,updated=?
                WHERE kind=? AND request_id=? AND status='sending'""",
                ("sent" if result["success"] else "uncertain", time.time(), kind, request_id))
            if kind in {"file", "local_file"}:
                db.execute("INSERT INTO wechat_file_delivery_outcomes VALUES (?,?)",
                           (request_id, json.dumps({key: result[key] for key in (
                               "success", "state", "error_code", "send_unconfirmed", "confirmed_items",
                               "message", "request_id", "submitted_items",
                           ) if key in result}, ensure_ascii=False)))
    except (sqlite3.Error, OSError) as exc:
        raise DeliveryReceiptError("Antigravity delivery could not be confirmed in its ledger", 503) from exc
    return result


def file_outcome(request_id, chat):
    path = _path()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        ledger = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wechat_file_delivery_outcomes'").fetchone()
        if ledger is None:
            return None
        row = db.execute("""SELECT receipt FROM wechat_file_delivery_outcomes
            JOIN antigravity_delivery_receipts USING(request_id)
            WHERE request_id=? AND kind='file' AND chat_hash=?""", (request_id, digest(chat))).fetchone()
    return json.loads(row[0]) if row else None


def confirmed(kind, request_id, chat):
    path = _path()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        row = db.execute("""SELECT kind,chat_hash,status FROM antigravity_delivery_receipts
            WHERE request_id=?""", (request_id,)).fetchone()
    return row == (kind, digest(chat), "sent") if row is not None else None


def reconcile(task_store, service, run_id, check_receipt):
    """Check existing final outbox rows without claiming a new delivery."""
    run = service.store.get(run_id)
    result = service.store.last_result(run_id)
    if (run["status"] != "completed" or not result or result.engine != "antigravity" or result.status != "completed"
            or run["cancel_requested"] or run["delivery_status"] in {"blocked", "not_required"}):
        raise ExecutionError("delivery_unavailable", "该任务的微信交付无法通过回执核对")

    with task_store.connect() as db:
        task = db.execute("SELECT id,chat,status FROM assistant_tasks WHERE engine_run_id=?", (run_id,)).fetchone()
        if task is None or task["status"] not in {"interrupted", "delivery_failed", "completed", "failed"}:
            raise ExecutionError("delivery_unavailable", "该任务尚未完成交付或找不到原出站记录")
        outbox = db.execute("""SELECT id,method,payload,status FROM assistant_outbox
            WHERE task_id=? AND method IN ('send_message','send_files') ORDER BY created,rowid""",
            (task["id"],)).fetchall()
    expected_parts = reply_parts(result.text)
    expected_files = len(json.loads(result.assets_json))
    if not outbox or not (expected_parts or expected_files):
        raise ExecutionError("delivery_unavailable", "没有可以核对的原微信发送请求")

    checked = set()
    text_parts, sent_files = [], 0
    for item in outbox:
        payload = json.loads(item["payload"])
        args = payload["args"]
        if len(args) < 2 or args[0] != task["chat"] or payload["kwargs"].get("request_id") != item["id"]:
            raise ExecutionError("delivery_identity", "原微信发送请求与任务的聊天绑定不一致")
        if item["method"] == "send_message":
            text_parts.append(args[1])
            kind = "text"
        else:
            if not isinstance(args[1], list) or len(args[1]) != 1:
                raise ExecutionError("delivery_identity", "原微信文件发送批次无法核对")
            sent_files += 1
            kind = "file"
        if item["status"] == "uncertain" and check_receipt(task["chat"], item["id"], kind):
            checked.add(item["id"])

    if text_parts != expected_parts[:len(text_parts)] or sent_files > expected_files:
        raise ExecutionError("delivery_identity", "原微信发送队列与任务结果不一致")
    with task_store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("UPDATE assistant_outbox SET status='sent',error=NULL WHERE task_id=? AND id=? AND status='uncertain'",
                       ((task["id"], identifier) for identifier in checked))
        counts = dict(db.execute("""SELECT status,COUNT(*) FROM assistant_outbox
            WHERE task_id=? AND method IN ('send_message','send_files') GROUP BY status""", (task["id"],)))

    expected_count = len(expected_parts) + expected_files
    confirmed_count = counts.get("sent", 0)
    delivery = ("sent" if confirmed_count == expected_count else
                "uncertain" if counts.get("uncertain") or counts.get("sending") else
                "partial" if confirmed_count else run["delivery_status"])
    with service.store.connect() as db:
        changed = db.execute("""UPDATE engine_runs SET delivery_status=?,updated=?
            WHERE run_id=? AND status='completed' AND cancel_requested=0
            AND delivery_status IN ('pending','sending','failed','partial','uncertain')""",
            (delivery, time.time(), run_id)).rowcount
    if (changed or run["delivery_status"] == "sent") and delivery == "sent":
        task_store.update(task["id"], status="completed", error=None)
    return {"delivery_status": service.store.get(run_id)["delivery_status"], "confirmed_parts": confirmed_count,
            "expected_parts": expected_count}
