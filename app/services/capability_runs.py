"""Read-only, chat-scoped projections of execution, delivery and billing receipts."""

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3

from app.services import capability_center as center
from app.services.execution_store import execution_db_path


def reader(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return closing(db)


def label(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/ -]{1,100}", value) else None


def load_steps(db, records):
    ids = list(records)
    marks = ",".join("?" for _ in ids)
    with center.connection() as steps:
        for row in steps.execute(f"SELECT * FROM steps WHERE run IN ({marks}) ORDER BY id", ids):
            records[row["run"]]["steps"].append(
                dict(tool=row["tool"], ok=bool(row["ok"]), ms=row["ms"], **json.loads(row["metrics"]))
            )
    for row in db.execute(
        f"""SELECT run_id,status,json_extract(result_json,'$.engine') engine,
        json_extract(result_json,'$.actual_model') model,json_extract(result_json,'$.error_code') error,
        CASE WHEN json_valid(json_extract(result_json,'$.assets_json')) THEN json_array_length(json_extract(result_json,'$.assets_json')) END files
        FROM engine_attempts WHERE run_id IN ({marks}) ORDER BY candidate_index""",
        ids,
    ):
        records[row["run_id"]]["attempts"].append(
            dict(
                engine=label(row["engine"]),
                model=label(row["model"]),
                error=label(row["error"]),
                status=row["status"],
                files=row["files"],
            )
        )
    missing = [k for k, v in records.items() if not v["steps"]]
    if not missing or not db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_job_events'").fetchone():
        return
    marks = ",".join("?" for _ in missing)
    for row in db.execute(
        f"""SELECT request_id,json_extract(job_json,'$.execution_run_id') run
            FROM codex_jobs WHERE run IN ({marks}) ORDER BY started_at""",
        missing,
    ):
        for event in db.execute(
            """SELECT event_type,json_extract(event_json,'$.namespace') ns,
            json_extract(event_json,'$.tool') tool,json_extract(event_json,'$.duration_ms') ms
            FROM codex_job_events WHERE request_id=? AND event_type IN
            ('dynamic_tool_completed','dynamic_tool_failed') ORDER BY id""",
            (row["request_id"],),
        ):
            name = event["tool"] or ""
            tool = label(name if "." in name else f"{event['ns']}.{name}")
            if tool:
                records[row["run"]]["steps"].append(
                    dict(
                        tool=tool,
                        ok=event["event_type"] == "dynamic_tool_completed",
                        ms=event["ms"],
                        legacy=True,
                    )
                )


def load_usage(records):
    path = Path("data/llm_usage_v2.sqlite3")
    if not path.is_file():
        return
    start = datetime.fromtimestamp(min(r["created"] for r in records.values()) - 60).astimezone().isoformat()
    with reader(path) as db:
        for row in db.execute(
            """SELECT logical_id,task,payload FROM usage_request WHERE recorded_at>=?
                       AND task LIKE 'assistant.%' ORDER BY recorded_at""",
            (start,),
        ):
            data = json.loads(row["payload"])
            run = data.get("reply_turn_id") or row["logical_id"]
            if run not in records:
                continue
            pricing = data.get("pricing") or {}
            tokens = (data.get("usage") or {}).get("total_tokens")
            amount = str(pricing.get("amount"))
            records[run]["usage"].append(
                dict(
                    model=label(data.get("model")),
                    task=label(row["task"]),
                    tokens=tokens if type(tokens) is int else None,
                    pricing=label(pricing.get("status")),
                    currency=label(pricing.get("currency")),
                    ok=bool(data.get("success")),
                    amount=float(amount) if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", amount) else None,
                )
            )


def recent(chat_ids):
    if not chat_ids or not Path(execution_db_path()).is_file():
        return []
    scopes = {f"wechat:{i}": i for i in chat_ids}
    records = {}
    with reader(execution_db_path()) as db:
        db.execute("BEGIN")
        for row in db.execute(
            f"""SELECT run_id, task_id, created, updated, status, delivery_status,
            json_extract(context_json,'$.source_chat_id') chat FROM engine_runs WHERE
            status!='skipped' AND json_extract(context_json,'$.component')='assistant'
            AND json_extract(context_json,'$.source_kind')='chat'
            AND json_extract(context_json,'$.task_type')='chat'
            AND json_extract(context_json,'$.purpose')='foreground'
            AND chat IN ({",".join("?" for _ in scopes)}) ORDER BY updated DESC LIMIT 60""",
            list(scopes),
        ):
            records[row["run_id"]] = dict(
                task=row["task_id"],
                chat=scopes[row["chat"]],
                created=row["created"],
                updated=row["updated"],
                status=row["status"],
                delivery=row["delivery_status"],
                steps=[],
                attempts=[],
                usage=[],
            )
        if not records:
            return []
        load_steps(db, records)
    load_usage(records)
    tasks = {}
    for rec in records.values():
        key = (rec["chat"], rec.pop("task"))
        task = tasks.setdefault(key, {**rec, "runs": 0, "steps": [], "attempts": [], "usage": []})
        task["runs"] += 1
        task["created"] = min(task["created"], rec["created"])
        for k in ("steps", "attempts", "usage"):
            task[k][:0] = rec[k]
    return list(tasks.values())[:30]
