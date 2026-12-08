"""Dashboard task projections, bounded execution logs and per-run controls."""
from datetime import datetime
import json
import logging

from fastapi import APIRouter, HTTPException, Request

logger = logging.getLogger(__name__)
router = APIRouter()

ACTIVE = {"queued", "preparing", "running", "background", "network_wait", "delivering", "cancelling", "waiting_child"}
STATUS = {
    "queued": "排队中", "preparing": "准备中", "running": "执行中", "background": "后台执行中",
    "network_wait": "等待网络", "delivering": "正在交付", "cancelling": "正在取消",
    "completed": "已完成", "failed": "执行失败", "cancelled": "已取消", "skipped": "已跳过",
    "interrupted": "已中断", "timeout": "已超时", "missed": "错过执行时间",
    "blocked": "执行受阻", "role_blocked": "角色受限", "delivery_failed": "交付失败",
    "delivery_blocked": "交付受阻", "no_change": "未发现变化", "waiting_child": "等待子任务",
    "waiting_input": "等待输入", "active": "执行中", "quiescing": "等待工具结束", "closing": "正在收尾",
}
ENGINES = {"codex": "Codex", "opencode": "OpenCode", "antigravity": "Antigravity"}
AI_CENTER = {"label": "查看 AI 运行中心", "tab": "codex", "path": "/ai-center"}
SCHEDULES = {"label": "查看定时任务", "tab": "schedules", "path": "/scheduled-tasks"}
OPERATIONS = {"label": "查看后台操作", "tab": "settings", "section": "operations", "path": "/system/operations"}


def event_time(value):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            stamp = datetime.fromtimestamp(value)
        else:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if stamp.tzinfo:
                stamp = stamp.astimezone()
        return stamp.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _item(source, key, status, title, started, updated, *, action=AI_CENTER, detail=None,
          stage=None, chat=None, engine=None, model=None, progress=None, meta=None, cancellable=True):
    status = {"starting": "preparing", "succeeded": "completed", "interrupted_unknown": "interrupted"}.get(status, status)
    active = status in ACTIVE
    at = event_time(updated) or event_time(started)
    level = "running" if active else "info"
    if status in {"failed", "delivery_failed", "timeout"}:
        level = "error"
    elif status in {"cancelled", "interrupted", "missed", "blocked", "role_blocked", "delivery_blocked"}:
        level = "warning"
    elif status == "completed":
        level = "success"
    meta = {k: v for k, v in (meta or {}).items() if v is not None and v != ""}
    stage = stage or STATUS.get(status, status)
    return {
        "id": f"{source}:{key}", "source": source, "kind": "codex" if source in {"codex", "engine"} else "task",
        "active": active, "status": status, "level": level, "title": title,
        "detail": detail or ("" if status == "skipped" else stage),
        "stage": stage, "chat_name": chat, "at": at, "started_at": event_time(started),
        "started_epoch": started if isinstance(started, (int, float)) else None,
        "duration_seconds": max(0, round(updated - started, 2)) if not active and
            isinstance(started, (int, float)) and isinstance(updated, (int, float)) else None,
        "engine": engine, "model": model, "progress": progress, "meta": meta, "action": action,
        "can_cancel": bool(active and cancellable and status != "cancelling" and not meta.get("cancel_requested")),
    }


def _window(db, table, columns, statuses, order, joins=""):
    # Identifiers are module constants. The history limit must never apply to active rows.
    params = ",".join("?" for _ in statuses)
    return db.execute(f"""SELECT {columns} FROM {table} r {joins}
        WHERE r.status IN ({params}) OR r.rowid IN (SELECT rowid FROM {table}
        WHERE status NOT IN ({params}) ORDER BY {order} DESC LIMIT 20)""", (*statuses, *statuses)).fetchall()


def _operations():
    from app.services.runtime_operations import get_runtime_operation_service
    for row in get_runtime_operation_service().timeline_rows():
        try:
            details = json.loads(row["details_json"] or "{}")
        except (TypeError, ValueError):
            details = {}
        if not isinstance(details, dict):
            details = {}
        meta = {key: details.get(key) for key in ("trace_id", "plugin_name", "source_language", "target_languages")}
        is_plugin = row["kind"] == "plugin"
        detail = row["error"] or row["message"]
        if is_plugin:
            detail = row["message"] or detail
        item = _item("operation", row["operation_id"], row["status"], row["title"],
                     row["started_at"] or row["created_at"], row["ended_at"] or row["updated_at"],
                     action=OPERATIONS, detail=detail, stage=row["message"], chat=details.get("chat_name"),
                     progress=row["progress"], meta={**meta, "operation_id": row["operation_id"], "owner": row["owner"]})
        if is_plugin:
            item["kind"] = "plugin"
        yield item


def _engines():
    from app.api.endpoints.ai_jobs import project_run, label_chats
    from app.services.execution_service import get_execution_service
    store = get_execution_service().store
    jobs = []
    with store.connect() as db:
        rows = _window(db, "engine_runs", """
            r.run_id,r.status,r.context_json,r.route_json,r.delivery_status,r.cancel_requested,r.created,r.updated,
            a.candidate_index,a.result_json,l.phase""", ("queued", "preparing", "running", "waiting_child"), "updated",
            joins="""LEFT JOIN engine_attempts a ON a.attempt_id=(
                SELECT attempt_id FROM engine_attempts WHERE run_id=r.run_id ORDER BY candidate_index DESC LIMIT 1)
                LEFT JOIN engine_run_leases l ON l.run_id=r.run_id""")
        for row in rows:
            try:
                job = project_run(row, row if row["candidate_index"] is not None else None)
                if job["engine"] == "antigravity" and row["phase"] and job["status"] in ACTIVE:
                    job["stage"] = STATUS.get(row["phase"], row["phase"])
                ctx = json.loads(row["context_json"])
                # Scheduled admissions use <occurrence id>:<task type> (possibly with an extra business key).
                if ctx.get("source_kind") == "scheduled" or ctx.get("component") in {"scheduled", "scheduled_task"}:
                    job["scheduled_run_id"] = ctx.get("scheduled_run_id") or ctx.get("request_id", "").partition(":")[0]
                job["legacy_assistant_chat"] = (job["task_type"] == "assistant.chat" and bool(ctx.get("source_chat_id"))
                                                and ctx.get("source_kind", "chat") == "chat")
                job.update(cancel_requested=bool(row["cancel_requested"]), updated=row["updated"])
                jobs.append(job)
            except (KeyError, IndexError, TypeError, ValueError):
                logger.debug("无法投影引擎执行 %s", row["run_id"], exc_info=True)
    try:
        label_chats(jobs)
    except Exception:
        logger.debug("无法解析引擎聊天名称", exc_info=True)
    for job in jobs:
        key = job["execution_run_id"]
        item = _item("engine", key, job["status"], f"{ENGINES.get(job['engine'], job['engine'])} 任务",
                    job["started_at"], job["updated"], engine=job["engine"], model=job["model"],
                    chat=job["chat_name"], detail=job.get("error"), stage=job.get("stage"), meta={
                        "execution_run_id": key, "total_tokens": job["total_tokens"],
                        "cancel_requested": job["cancel_requested"], "scheduled_run_id": job.get("scheduled_run_id"),
                    })
        if job["legacy_assistant_chat"] and not item["active"]:
            item["_updated_epoch"] = job["updated"]
        yield item


def _codex():
    from app.services.codex_job_manager import codex_job_manager
    # A job finishing between reads should be represented by the newer, terminal record.
    jobs = {row["request_id"]: row for row in codex_job_manager.list_active()}
    jobs.update((row["request_id"], row) for row in codex_job_manager.list_recent(limit=15))
    for key, job in jobs.items():
        status = job.get("status") or "running"
        if status not in STATUS and status not in {"starting", "succeeded"}:
            status = "running"
        stage = job.get("current_item_summary") or job.get("progress_event") or job.get("current_item_type")
        meta = {k: job.get(k) for k in ("execution_run_id", "assistant_task_id", "scheduled_run_id",
                                          "thread_id", "turn_id", "progress_event",
                                          "current_item_type", "current_item_summary", "total_tokens")}
        yield _item("codex", key, status, "Codex 任务", job.get("started_at"),
                    job.get("ended_at") or job.get("progress_at") or job.get("updated_at"),
                    engine="codex", model=job.get("model"), chat=job.get("chat_name"), stage=stage,
                    detail=job.get("error"), meta={**meta, "native_request_id": key})


def _supervisor():
    from app.assistant.runtime import get_assistant_runtime
    return get_assistant_runtime().task_supervisor


def _assistants():
    supervisor = _supervisor()
    if supervisor is None:
        return
    with supervisor.store.connect() as db:
        rows = _window(db, "assistant_tasks", "id,chat,status,created,updated,error,thread_id,turn_id,"
                       "COALESCE(engine_run_id,execution_run_id) AS linked,cancel_requested",
                       ("queued", "running", "background", "network_wait", "delivering"), "updated")
    for row in rows:
        status = row["status"]
        title = {"running": "正在回复", "completed": "回复完成"}.get(status, STATUS.get(status, status))
        item = _item("assistant", row["id"], status, f"微信助手 · {title}", row["created"], row["updated"],
                    chat=row["chat"], detail=row["error"], cancellable=status != "delivering", meta={
                        "task_id": row["id"], "execution_run_id": row["linked"], "thread_id": row["thread_id"],
                        "turn_id": row["turn_id"], "cancel_requested": bool(row["cancel_requested"]),
                    })
        if not row["linked"] and not item["active"]:
            item["_updated_epoch"] = row["updated"]
        yield item


def _schedules():
    from app.services.scheduled_tasks import get_scheduled_tasks
    from app.api.endpoints.ai_jobs import label_chats
    with get_scheduled_tasks().db() as db:
        rows = _window(db, "scheduled_runs", "id,task_id,status,created,started,finished,error,thread_id,turn_id,"
                       "cancel_requested,result IS NULL AS can_stop,json_extract(definition,'$.title') AS title,"
                       "json_extract(definition,'$.chat_name') AS chat,json_extract(definition,'$.chat_id') AS chat_id",
                       ("queued", "running"), "finished")
    names = [{"chat_id": f"wechat:{row['chat_id']}"} for row in rows if row["chat_id"] and not row["chat"]]
    try:
        label_chats(names)
    except Exception:
        logger.debug("无法解析定时任务聊天名称", exc_info=True)
    chats = {row["chat_id"]: row.get("chat_name") for row in names}
    for row in rows:
        yield _item("scheduled", row["id"], row["status"], f"定时任务 · {row['title'] or '未命名'}",
                    row["started"] or row["created"], row["finished"], action=SCHEDULES, detail=row["error"],
                    chat=row["chat"] or chats.get(f"wechat:{row['chat_id']}"), cancellable=row["can_stop"], meta={
                        "task_id": row["task_id"], "scheduled_run_id": row["id"], "thread_id": row["thread_id"],
                        "turn_id": row["turn_id"], "cancel_requested": bool(row["cancel_requested"]),
                    })


def _collect(reader):
    rows = []
    try:
        rows.extend(reader())
    except Exception:
        logger.debug("Dashboard 任务源不可用 %s", reader.__name__, exc_info=True)
    return rows


def _merge(owner, execution):
    # The owner controls lifecycle, timestamps and cancellation. The selected
    # execution provides the current diagnostics, including its exact log IDs.
    if owner["source"] != "engine":
        owner["engine"] = execution["engine"]
    owner["model"] = owner["model"] or execution["model"]
    owner["chat_name"] = owner["chat_name"] or execution["chat_name"]
    if (execution["active"] and owner["active"]) or execution["meta"].get("progress_event"):
        owner["stage"] = execution["stage"]
    if owner["source"] == "engine" and execution["chat_name"]:
        owner["chat_name"] = execution["chat_name"]
    # A native attempt may report usage before the engine commits its result.
    if not owner["detail"] and execution["detail"]:
        owner["detail"] = execution["detail"]
    owner["meta"] = {**execution["meta"], **owner["meta"]}
    if execution["meta"].get("total_tokens") is not None:
        owner["meta"]["total_tokens"] = execution["meta"]["total_tokens"]


def _most_relevant(items):
    return sorted(items, key=lambda i: (i["active"], i["at"] or ""), reverse=True)


def collect_tasks():
    engines = {item["meta"]["execution_run_id"]: item for item in _collect(_engines)}
    independent = []
    for job in _most_relevant(_collect(_codex)):
        engine = engines.get(job["meta"].get("execution_run_id"))
        if engine is None:
            independent.append(job)
        elif not engine["meta"].get("native_request_id"):
            _merge(engine, job)

    owners = _collect(_assistants) + _collect(_schedules)
    assistants = {i["meta"]["task_id"]: i for i in owners if i["source"] == "assistant"}
    schedules = {i["meta"]["scheduled_run_id"]: i for i in owners if i["source"] == "scheduled"}
    by_run = {i["meta"]["execution_run_id"]: i for i in owners if i["meta"].get("execution_run_id")}
    by_turn = {(i["meta"]["thread_id"], i["meta"]["turn_id"]): i for i in owners
               if i["meta"].get("thread_id") and i["meta"].get("turn_id")}
    enriched = set()
    unmatched = []
    for item in _most_relevant([*engines.values(), *independent]):
        meta = item["meta"]
        owner = (by_run.get(meta.get("execution_run_id")) or assistants.get(meta.get("assistant_task_id"))
                 or schedules.get(meta.get("scheduled_run_id"))
                 or schedules.get(meta.get("execution_run_id"))
                 or by_turn.get((meta.get("thread_id"), meta.get("turn_id"))))
        if owner is None:
            unmatched.append(item)
        elif owner["id"] not in enriched:
            _merge(owner, item)
            enriched.add(owner["id"])
    # Reserve exact matches first. Historic assistant chat runs sometimes
    # finished before either the execution ID or the native turn was recorded.
    candidates = []
    for item in unmatched:
        if "_updated_epoch" not in item or not item["chat_name"]:
            continue
        for owner in assistants.values():
            if ("_updated_epoch" not in owner or owner["id"] in enriched
                    or owner["chat_name"] != item["chat_name"] or owner["status"] != item["status"]):
                continue
            distance = abs(owner["_updated_epoch"] - item["_updated_epoch"])
            if distance <= 5:
                candidates.append((distance, owner["id"], item["id"], owner, item))
    consumed = set()
    for _, owner_id, item_id, owner, item in sorted(candidates, key=lambda pair: pair[:3]):
        if owner_id not in enriched and item_id not in consumed:
            _merge(owner, item)
            enriched.add(owner_id)
            consumed.add(item_id)

    owners.extend(item for item in unmatched if item["id"] not in consumed)
    for item in owners:
        item.pop("_updated_epoch", None)
    return owners + _collect(_operations)


def _log(at, text, detail=None):
    return {"at": event_time(at), "text": text, "detail": detail or ""}


def _status_text(status):
    return STATUS.get(status, status)


def _engine_log(key):
    from app.services.execution_service import get_execution_service
    with get_execution_service().store.connect() as db:
        run = db.execute("SELECT status,created,updated FROM engine_runs WHERE run_id=?", (key,)).fetchone()
        if not run:
            raise HTTPException(404, "执行记录不存在")
        entries = [_log(run["created"], "引擎已接单")]
        for row in db.execute("SELECT candidate_index,dispatched,status FROM engine_attempts WHERE run_id=?", (key,)):
            entries.append(_log(row["dispatched"], f"候选引擎 {row['candidate_index'] + 1} 开始执行"))
        for row in db.execute("SELECT kind,status,updated FROM engine_operations WHERE run_id=? ORDER BY updated DESC LIMIT 80", (key,)):
            entries.append(_log(row["updated"], row["kind"], _status_text(row["status"])))
        for row in db.execute("""SELECT received_at,kind,channel FROM engine_native_events WHERE lease_id=(
                SELECT lease_id FROM engine_run_leases WHERE run_id=?) ORDER BY sequence DESC LIMIT 80""", (key,)):
            entries.append(_log(row["received_at"], row["kind"], row["channel"]))
        entries.append(_log(run["updated"], _status_text(run["status"])))
    return run["status"], entries


def _assistant_log(key):
    tasks = _supervisor()
    if tasks is None:
        raise HTTPException(503, "微信助手暂不可用")
    with tasks.store.connect() as db:
        row = db.execute("SELECT created,updated,status,error FROM assistant_tasks WHERE id=?", (key,)).fetchone()
        if not row:
            raise HTTPException(404, "助手任务不存在")
        entries = [_log(row["created"], "助手任务已创建"), _log(row["updated"], _status_text(row["status"]), row["error"])]
        for delivery in db.execute("SELECT method,status,created,error FROM assistant_outbox WHERE task_id=? "
                                   "ORDER BY rowid DESC LIMIT 80", (key,)):
            entries.append(_log(delivery["created"], delivery["method"], delivery["error"] or delivery["status"]))
    return row["status"], entries


def _scheduled_log(key):
    from app.services.scheduled_tasks import get_scheduled_tasks
    with get_scheduled_tasks().db() as db:
        row = db.execute("SELECT created,started,finished,status,error FROM scheduled_runs WHERE id=?", (key,)).fetchone()
        if not row:
            raise HTTPException(404, "定时执行不存在")
        entries = [_log(row["created"], "定时任务已入队")]
        if row["started"]:
            entries.append(_log(row["started"], "调度器开始执行"))
        for attempt in db.execute("SELECT created,category,error FROM scheduled_attempts WHERE run_id=? "
                                  "ORDER BY attempt DESC LIMIT 80", (key,)):
            entries.append(_log(attempt["created"], attempt["category"], attempt["error"]))
        for delivery in db.execute("SELECT created,kind,status,error FROM scheduled_deliveries WHERE run_id=? "
                                   "ORDER BY created DESC LIMIT 80", (key,)):
            entries.append(_log(delivery["created"], f"交付 · {delivery['kind']}", delivery["error"] or delivery["status"]))
        if row["finished"]:
            entries.append(_log(row["finished"], _status_text(row["status"]), row["error"]))
    return row["status"], entries


@router.get("/tasks/{source}/{key}/log")
def task_log(source: str, key: str):
    if source == "engine":
        status, entries = _engine_log(key)
    elif source == "assistant":
        status, entries = _assistant_log(key)
    elif source == "scheduled":
        status, entries = _scheduled_log(key)
    elif source == "operation":
        from app.services.runtime_operations import get_runtime_operation_service
        service = get_runtime_operation_service()
        row = service.get(key)
        if not row:
            raise HTTPException(404, "后台操作不存在")
        status = row["status"]
        entries = [_log(e["created_at"], e["type"], e["details"].get("message") or e["details"].get("error"))
                   for e in service.events(key)]
    elif source == "codex":
        from app.services.codex_job_manager import codex_job_manager
        row = codex_job_manager.get_record(key)
        if not row:
            raise HTTPException(404, "Codex 任务不存在")
        status = row["status"]
        entries = [_log(e.get("created_at"), e.get("type"), e.get("summary") or e.get("message"))
                   for e in codex_job_manager.list_events(key)]
    else:
        raise HTTPException(404, "未知的任务来源")
    entries.sort(key=lambda e: e["at"] or "")
    return {"status": status, "events": entries[-100:]}


@router.post("/tasks/scheduled/{key}/cancel")
def cancel_scheduled(key: str):
    from app.services.scheduled_tasks import get_scheduled_tasks, ScheduleConflict
    try:
        return get_scheduled_tasks().cancel_run(key)
    except ScheduleConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/tasks/assistant/{key}/cancel")
def cancel_assistant(key: str, request: Request):
    from app.api.endpoints.terminal import require_terminal_access
    tasks = _supervisor()
    if tasks is None:
        raise HTTPException(503, "微信助手暂不可用")
    try:
        return tasks.request_cancel(key, lambda: require_terminal_access(request, mutation=True, local_only=True))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
