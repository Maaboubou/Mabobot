"""Host-owned advisor settings and content-free tool receipts."""

from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time

from pydantic import BaseModel, ConfigDict, field_validator
from scripts.file_tools.gemini_reply_options import THINKING_LEVELS

log = logging.getLogger(__name__)
STORE_PATH = Path(os.getenv("CODEX_RUNTIME_STATE_DB") or "data/codex_runtime.db").with_name(
    "assistant_capabilities.sqlite3"
)


class Policy(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    plan: bool = False
    plan_model: str = "gemini-4-neon"

    @field_validator("plan_model")
    @classmethod
    def valid_model(cls, value):
        if value not in THINKING_LEVELS:
            raise ValueError("请选择可用的 Gemini 文本模型")
        return value


@contextmanager
def connection():
    STORE_PATH.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(STORE_PATH, timeout=3)) as db, db:
        db.row_factory = sqlite3.Row
        if db.execute("pragma user_version").fetchone()[0] < 2:
            db.executescript("""
              BEGIN IMMEDIATE;
              CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER,
                  policy TEXT NOT NULL, grants TEXT NOT NULL);
              INSERT OR IGNORE INTO config VALUES(1,0,'{}','[]');
              CREATE TABLE IF NOT EXISTS steps(id INTEGER PRIMARY KEY,run TEXT NOT NULL,
                  stamp REAL NOT NULL,tool TEXT NOT NULL,ok INTEGER,ms INTEGER,metrics TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS steps_run ON steps(run,id);
              UPDATE config SET policy=json_remove(policy,'$.review','$.visual_review','$.review_model'),
                  revision=revision+1 WHERE id=1 AND (json_type(policy,'$.review') IS NOT NULL
                  OR json_type(policy,'$.visual_review') IS NOT NULL OR json_type(policy,'$.review_model') IS NOT NULL);
              PRAGMA user_version=2;
              COMMIT;
            """)
        yield db


def settings():
    with connection() as db:
        row = db.execute("SELECT * FROM config WHERE id=1").fetchone()
        return (
            row["revision"],
            Policy.model_validate_json(row["policy"]),
            frozenset(json.loads(row["grants"])),
        )


def configure(revision, policy, scopes):
    with connection() as db:
        if not db.execute(
            "UPDATE config SET revision=revision+1,policy=?,grants=? WHERE id=1 AND revision=?",
            (policy.model_dump_json(), json.dumps(sorted(set(scopes))), revision),
        ).rowcount:
            raise ValueError("设置已变化，请刷新后再保存")


def metrics(name, result):
    """Do not copy tool arguments, answers, paths, signed URLs, or exception strings."""
    data = result if isinstance(result, dict) else {}
    info = {}
    if name.startswith("history."):
        for k in ("matches", "active_days", "messages", "total"):
            if type(data.get(k)) is int:
                info["archive_count" if k == "messages" else k] = data[k]
        for k in ("first_match", "last_match"):
            if isinstance(data.get(k), str) and re.fullmatch(r"\d{4}-\d\d-\d\dT[0-9:+-]+", data[k]):
                info[k] = data[k]
        if isinstance(data.get("messages"), list):
            info["excerpts"] = sum(
                1 for m in data["messages"] if isinstance(m, dict) and not m.get("already_returned")
            )
        info["truncated"] = bool(data.get("truncated"))
    if name.startswith(("advisor.", "video.", "music.", "media.", "images.")):
        if re.fullmatch(r"[a-zA-Z0-9._ /:-]{1,100}", str(data.get("model") or "")):
            info["model"] = data["model"]
        for k in ("credits", "seconds", "tokens", "duration", "subtitle_lines"):
            if type(data.get(k)) in (int, float) and 0 <= data[k] < 1e12:
                info[k] = data[k]
        if isinstance(data.get("delivery_refs"), list):
            info["files"] = len(data["delivery_refs"])
    if name == "advisor.plan":
        if data.get("reused") is True:
            info["reused"] = True
        if type(data.get("evidence_count")) is int:
            info["evidence_count"] = data["evidence_count"]
    status = data.get("status")
    if status in (
        "pending",
        "paused",
        "unknown",
        "complete",
        "ambiguous_sender",
        "unavailable",
        "no_match",
        "budget_exhausted",
        "query_too_broad",
        "failed",
        "invalid_input",
        "needs_evidence",
        "partial",
        "blocked",
    ):
        info["status"] = status
    return info


def record(context, name, result, success, started):
    if not context or context.component != "assistant" or context.task_type != "chat":
        return
    try:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", name):
            return
        info = metrics(name, result)
        ok = bool(
            success
            and not (isinstance(result, dict) and result.get("error"))
            and info.get("status")
            not in ("failed", "unknown", "unavailable", "paused", "blocked", "query_too_broad")
        )
        with connection() as db:
            db.execute(
                "INSERT INTO steps(run,stamp,tool,ok,ms,metrics) VALUES(?,?,?,?,?,?)",
                (
                    context.run_id,
                    time.time(),
                    name,
                    ok,
                    round((time.monotonic() - started) * 1000),
                    json.dumps(info),
                ),
            )
            db.execute("DELETE FROM steps WHERE id <= (SELECT max(id)-20000 FROM steps)")
    except Exception:
        log.warning("Capability receipt unavailable", exc_info=True)
