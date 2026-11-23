"""Durable session writers and terminal evidence for Antigravity attempts."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict, dataclass
import json
import re
import time
import uuid

from app.services.antigravity_auth import guard_dispatch
from app.services import antigravity_quota, antigravity_release, antigravity_storage
from app.services.antigravity_input import SCHEDULE_PURPOSE
from app.services.antigravity_workspace import workspace_identity
from app.services.execution_contracts import ExecutionError, ExecutionResult, RouteSnapshot, TaskContext, canonical


_PHASES = {
    "preparing": {"active", "cancelling", "failed", "interrupted_unknown"},
    "active": {"background", "waiting_input", "quiescing", "cancelling", "failed", "interrupted_unknown"},
    "background": {"active", "waiting_input", "quiescing", "cancelling", "failed", "interrupted_unknown"},
    "waiting_input": {"active", "background", "quiescing", "cancelling", "failed", "interrupted_unknown"},
    "quiescing": {"active", "background", "waiting_input", "closing", "cancelling", "interrupted_unknown"},
    "closing": {"completed", "failed", "interrupted_unknown"},
    "cancelling": {"cancelled", "interrupted_unknown"},
    "interrupted_unknown": set(),
    "failed": set(),
    "completed": set(),
    "cancelled": set(),
}

# Record each dispatch before sending its RPC. Rows from older hosts have no
# dispatch evidence and remain subject to ordinary reconciliation.
_BEFORE_START, _START_DISPATCHED, _PROMPT_DISPATCHED = range(3)


@dataclass(frozen=True)
class ResourceFence:
    scope_empty: bool
    protocol_drained: bool
    close_confirmed: bool
    graceful_exit: bool

    @property
    def verified(self):
        return self.scope_empty and self.protocol_drained and self.close_confirmed and self.graceful_exit


class AntigravityRunStore:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def initialize(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS engine_run_leases (
                lease_id TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, attempt_id TEXT NOT NULL UNIQUE,
                chat_id TEXT NOT NULL, engine TEXT NOT NULL, profile_id TEXT NOT NULL, purpose TEXT NOT NULL,
                account_key TEXT NOT NULL, auth_ref TEXT NOT NULL, generation TEXT NOT NULL,
                capability_revision TEXT NOT NULL, permission_revision TEXT NOT NULL,
                deadline REAL NOT NULL, phase TEXT NOT NULL, native_session_id TEXT,
                acquired_at REAL NOT NULL, updated_at REAL NOT NULL, released_at REAL,
                evidence_json TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS engine_run_leases_one_writer
                ON engine_run_leases(chat_id,engine,profile_id,purpose) WHERE released_at IS NULL;
            CREATE INDEX IF NOT EXISTS engine_run_leases_profile_evidence
                ON engine_run_leases(profile_id,generation,auth_ref,capability_revision,updated_at);
            CREATE TABLE IF NOT EXISTS engine_native_events (
                lease_id TEXT NOT NULL, sequence INTEGER NOT NULL, channel TEXT NOT NULL,
                kind TEXT NOT NULL, summary_json TEXT NOT NULL, received_at REAL NOT NULL,
                PRIMARY KEY(lease_id,sequence)
            );
            CREATE TABLE IF NOT EXISTS engine_antigravity_workspaces (
                workspace_id TEXT PRIMARY KEY, account_key TEXT NOT NULL
            );
        """)
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(engine_run_leases)")}
        if "runner_boot_id" not in columns:
            db.execute("ALTER TABLE engine_run_leases ADD COLUMN runner_boot_id TEXT")
        if "session_binding_json" not in columns:
            db.execute("ALTER TABLE engine_run_leases ADD COLUMN session_binding_json TEXT")
        if "dispatch_stage" not in columns:
            db.execute("ALTER TABLE engine_run_leases ADD COLUMN dispatch_stage INTEGER")
        if "workspace_id" not in columns:
            db.execute("ALTER TABLE engine_run_leases ADD COLUMN workspace_id TEXT")

    def acquire(self, request):
        from app.services.antigravity_input import OWNER_SOURCE
        context, candidate = request.context, request.candidate
        if candidate.engine != "antigravity" or context.source_kind != OWNER_SOURCE:
            raise ExecutionError("owner_required", "Native session writers require a verified owner context")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            run = self.store.require_active(context.run_id, db=db)
            if (TaskContext(**json.loads(run["context_json"])) != context
                    or RouteSnapshot.from_dict(json.loads(run["route_json"])) != request.route
                    or run["input_hash"] != request.envelope.sha256):
                raise ExecutionError("lease_identity", "Native writer does not match the original frozen request")
            attempt = db.execute("SELECT candidate_index,status FROM engine_attempts WHERE run_id=? AND attempt_id=?",
                                 (context.run_id, request.attempt_id)).fetchone()
            if not attempt or attempt["candidate_index"] != request.candidate_index or attempt["status"] != "running":
                raise ExecutionError("attempt_conflict", "Native session must belong to its running attempt")
            previous = db.execute("""SELECT run_id FROM engine_run_leases WHERE released_at IS NULL AND
                chat_id=? AND engine=? AND profile_id=? AND purpose=?""",
                (context.source_chat_id, candidate.engine, candidate.profile_id, context.purpose)).fetchone()
            if previous:
                raise ExecutionError("session_writer_busy", "等待原会话释放，或核对原任务的运行资源")
            now, lease_id = time.time(), uuid.uuid4().hex
            workspace = workspace_identity(context.source_chat_id, candidate.profile_id, context.purpose,
                                           json.loads(candidate.profile_config_json).get("workspace_generation"))
            db.execute("""INSERT INTO engine_run_leases
                (lease_id,run_id,attempt_id,chat_id,engine,profile_id,purpose,account_key,auth_ref,
                 generation,capability_revision,permission_revision,deadline,phase,acquired_at,updated_at,dispatch_stage,workspace_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'preparing',?,?,?,?)""",
                (lease_id, context.run_id, request.attempt_id, context.source_chat_id, candidate.engine,
                 candidate.profile_id, context.purpose, candidate.account_key, candidate.auth_ref,
                 candidate.generation, candidate.capability_revision, context.permission_revision,
                 context.deadline, now, now, _BEFORE_START, workspace))
        return lease_id

    @staticmethod
    def _row(db, lease_id):
        row = db.execute("SELECT * FROM engine_run_leases WHERE lease_id=?", (lease_id,)).fetchone()
        if not row:
            raise ExecutionError("lease_missing", "Native session writer is no longer available")
        return row

    def register_worker(self, lease_id, boot_id):
        if not isinstance(boot_id, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", boot_id):
            raise ExecutionError("worker_identity", "Antigravity worker 的 Linux 启动标识无效")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, lease_id)
            self.store.require_active(row["run_id"], db=db)
            if row["phase"] != "preparing" or row["runner_boot_id"]:
                raise ExecutionError("lease_identity", "Antigravity 运行器绑定已固定")
            db.execute("UPDATE engine_run_leases SET runner_boot_id=? WHERE lease_id=?", (boot_id, lease_id))

    def record_dispatch(self, lease_id, *, prompt=False):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, lease_id)
            run = self.store.require_active(row["run_id"], db=db)
            antigravity_release.guard_unblocked(db, row["capability_revision"])
            antigravity_storage.guard(db, check_space=True)
            guard_dispatch(db, run, row["account_key"])
            antigravity_quota.guard_dispatch(db, row["account_key"])
            expected_stage = _START_DISPATCHED if prompt else _BEFORE_START
            expected_phase = "active" if prompt else "preparing"
            if (row["dispatch_stage"] != expected_stage or row["phase"] != expected_phase
                    or row["released_at"] is not None or not row["runner_boot_id"]
                    or (prompt and not row["native_session_id"])):
                raise ExecutionError("lease_identity", "Antigravity 原生派发与当前运行阶段不匹配")
            stage = _PROMPT_DISPATCHED if prompt else _START_DISPATCHED
            db.execute("UPDATE engine_run_leases SET dispatch_stage=?,updated_at=? WHERE lease_id=?",
                       (stage, time.time(), lease_id))

    def report_protocol_fault(self, lease_id, code):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, lease_id)
            if row["released_at"] is None:
                antigravity_release.record_fault_in(db, row, code)

    def bind_session(self, lease_id, native_session_id, *, session_metadata=None):
        if not isinstance(native_session_id, str) or not native_session_id or len(native_session_id) > 200:
            raise ValueError("Invalid native session ID")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, lease_id)
            self.store.require_active(row["run_id"], db=db)
            if row["phase"] != "preparing" or row["native_session_id"]:
                raise ExecutionError("session_conflict", "The native session binding is immutable")
            if session_metadata is not None and session_metadata.get("native_session_id") != native_session_id:
                raise ExecutionError("session_conflict", "Antigravity 会话绑定不一致")
            db.execute("""UPDATE engine_run_leases SET native_session_id=?,session_binding_json=?,phase='active',updated_at=?
                WHERE lease_id=?""", (native_session_id, canonical(session_metadata), time.time(), lease_id))

    def accept_event(self, lease_id, sequence, channel, kind, summary, *, phase=None):
        if channel not in {"acp", "hook", "mcp", "host"} or type(sequence) is not int or sequence < 1:
            raise ValueError("Invalid native event identity")
        if channel == "acp" and kind in {"elicitation_url_accepted", "elicitation_completed"}:
            legacy_completion = kind == "elicitation_completed" and summary == {}
            if not legacy_completion and (not isinstance(summary, dict) or set(summary) != {"request_id"}
                    or not isinstance(summary["request_id"], str) or not re.fullmatch(r"[0-9]{1,12}", summary["request_id"])):
                raise ValueError("Invalid Antigravity URL event")
        encoded = canonical(summary)
        if len(encoded.encode("utf-8")) > 4096 or len(kind) > 80:
            raise ValueError("Native event summary is too large")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, lease_id)
            previous = db.execute("""SELECT sequence,channel,kind,summary_json FROM engine_native_events
                WHERE lease_id=? ORDER BY sequence DESC LIMIT 1""", (lease_id,)).fetchone()
            if previous and sequence <= previous["sequence"]:
                existing = db.execute("""SELECT channel,kind,summary_json FROM engine_native_events
                    WHERE lease_id=? AND sequence=?""", (lease_id, sequence)).fetchone()
                if existing and tuple(existing) == (channel, kind, encoded):
                    return False
                raise ExecutionError("event_order", "Native event sequence was reused or reordered")
            if row["released_at"] is not None or row["phase"] in {"interrupted_unknown", "failed", "completed", "cancelled"}:
                raise ExecutionError("lease_closed", "The native session writer has been closed")
            if phase is not None and phase != row["phase"] and phase not in _PHASES[row["phase"]]:
                raise ExecutionError("phase_conflict", "The proposed native run phase is no longer available")
            if phase in {"completed", "cancelled", "failed", "interrupted_unknown"}:
                raise ExecutionError("fence_required", "Terminal native state requires resource evidence")
            if channel == "acp" and kind == "rate_limited":
                if (row["dispatch_stage"] not in {_START_DISPATCHED, _PROMPT_DISPATCHED}
                        or not isinstance(summary, dict) or set(summary) != {"retry_after_seconds"}):
                    raise ValueError("Invalid Antigravity quota event")
                delay = summary["retry_after_seconds"]
                if delay is not None and antigravity_quota.retry_delay(delay) is None:
                    raise ValueError("Invalid Antigravity retry delay")
                antigravity_quota.record_in(db, row["account_key"], delay)
            if channel in {"acp", "hook"} and kind == "protocol_fault":
                faults = ({"hook_protocol", "hook_missing"} if channel == "hook"
                          else {"protocol_version", "protocol_error", "session_capability"})
                stages = {_PROMPT_DISPATCHED} if channel == "hook" else {_START_DISPATCHED, _PROMPT_DISPATCHED}
                if (row["dispatch_stage"] not in stages or not isinstance(summary, dict) or set(summary) != {"code"}
                        or not isinstance(summary["code"], str) or summary["code"] not in faults):
                    raise ValueError("Invalid Antigravity protocol fault event")
                antigravity_release.record_fault_in(db, row, summary["code"])
            if channel == "acp" and kind == "storage_fault":
                if (row["dispatch_stage"] not in {_START_DISPATCHED, _PROMPT_DISPATCHED}
                        or summary != {"code": antigravity_storage.DISK_FULL}):
                    raise ValueError("Invalid Antigravity storage fault event")
                antigravity_storage.record_in(db, row["run_id"], antigravity_storage.DISK_FULL)
            now = time.time()
            db.execute("INSERT INTO engine_native_events VALUES(?,?,?,?,?,?)",
                       (lease_id, sequence, channel, kind, encoded, now))
            db.execute("UPDATE engine_run_leases SET phase=?,updated_at=? WHERE lease_id=?",
                       (phase or row["phase"], now, lease_id))
        return True

    @staticmethod
    def _normal_prompt_evidence(db, lease_id):
        events = db.execute("""SELECT kind,summary_json FROM engine_native_events WHERE lease_id=? AND
            ((channel='host' AND kind='steer_submitted') OR
             (channel='acp' AND kind IN ('prompt_returned','steer_returned','steer_rejected','steer_unknown')))
            ORDER BY sequence""", (lease_id,))
        prompt_returned = False
        pending_steer = None
        for event in events:
            kind, data = event["kind"], json.loads(event["summary_json"])
            if not isinstance(data, dict):
                return False
            if kind == "prompt_returned":
                if prompt_returned or data.get("reason") != "end_turn":
                    return False
                prompt_returned = True
                continue
            identifier = data.get("input_ref")
            if kind == "steer_submitted":
                if pending_steer or not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{64}", identifier):
                    return False
                pending_steer = identifier
            elif (not pending_steer or pending_steer != identifier or kind == "steer_unknown"
                  or (kind == "steer_returned" and data.get("reason") != "end_turn")):
                return False
            else:
                pending_steer = None
        return prompt_returned and pending_steer is None

    @staticmethod
    def latest_root_boundary(db, lease_id):
        return db.execute("""SELECT sequence,kind,summary_json FROM engine_native_events WHERE lease_id=? AND (
            (channel='hook' AND (kind IN ('stop','invocation','invalid_stop') OR
                (kind IN ('tool_policy','child_invocation','child_tool_policy')
                    AND json_extract(summary_json, '$.invalidates_idle')=1))) OR
            (channel='host' AND kind IN ('prompt_sent','steer_submitted')))
            ORDER BY sequence DESC LIMIT 1""", (lease_id,)).fetchone()

    def require_completion(self, lease_id, fence, root_stop, expected_model, *, db=None):
        with (self.store.connect() if db is None else nullcontext(db)) as db:
            row = self._row(db, lease_id)
            observed = self.latest_root_boundary(db, lease_id)
            stop = json.loads(observed["summary_json"]) if observed and observed["kind"] == "stop" else {}
            # The pinned ACP package reports NO_TOOL_CALL for a normal root Stop.
            if not (fence.verified and row["phase"] == "closing" and row["released_at"] is None
                    and row["native_session_id"] and isinstance(root_stop, dict)
                    and root_stop.get("conversationId") == row["native_session_id"]
                    and root_stop.get("fullyIdle") is True and root_stop.get("error") is False
                    and root_stop.get("terminationReason") == "NO_TOOL_CALL"
                    and type(root_stop.get("executionNum")) is int and root_stop["executionNum"] >= 0
                    and isinstance(stop, dict) and stop.get("fully_idle") is True and stop.get("error") is False
                    and stop.get("reason") == "NO_TOOL_CALL" and stop.get("execution") == root_stop["executionNum"]
                    and expected_model and root_stop.get("modelName") == expected_model
                    and self._normal_prompt_evidence(db, lease_id)):
                raise ExecutionError("fence_required", "The root native run and resources are not confirmed closed")

    def retire(self, lease_id, phase, fence, *, root_stop=None, expected_model="", session_metadata=None):
        if phase not in {"completed", "cancelled", "failed", "interrupted_unknown"}:
            raise ValueError("Invalid native terminal state")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, lease_id)
            if row["released_at"] is not None:
                raise ExecutionError("lease_closed", "The native session writer has already been released")
            if phase == "completed":
                self.require_completion(lease_id, fence, root_stop, expected_model, db=db)
            if phase == "cancelled" and not fence.verified:
                raise ExecutionError("fence_required", "Native cancellation cleanup is not confirmed")
            if phase == "failed" and not fence.scope_empty:
                raise ExecutionError("fence_required", "Failed native run still has unverified resources")
            if phase not in _PHASES[row["phase"]] and not (phase == row["phase"] == "interrupted_unknown"):
                raise ExecutionError("phase_conflict", "Native outcome is inconsistent with its last recorded phase")
            evidence = {"scope_empty": fence.scope_empty, "protocol_drained": fence.protocol_drained,
                        "close_confirmed": fence.close_confirmed, "graceful_exit": fence.graceful_exit}
            if root_stop:
                evidence["root_stop"] = {key: root_stop.get(key) for key in ("fullyIdle", "terminationReason", "executionNum")}
                evidence["actual_model"] = root_stop.get("modelName")
            if session_metadata is not None:
                self._save_session(db, row, session_metadata, phase)
            now = time.time()
            # A force-stopped scope can release its writer without asserting
            # what the interrupted model or tool already did.
            db.execute("""UPDATE engine_run_leases SET phase=?,updated_at=?,released_at=?,evidence_json=?
                WHERE lease_id=?""", (phase, now, now if fence.scope_empty else None, canonical(evidence), lease_id))

    @staticmethod
    def _save_session(db, row, metadata, phase):
        if not row["native_session_id"] or metadata.get("native_session_id") != row["native_session_id"]:
            raise ExecutionError("session_conflict", "Cannot save a different native session")
        key = row["chat_id"], row["engine"], row["profile_id"], row["purpose"]
        state = {**metadata, "last_run_id": row["run_id"],
                 "status": "needs_reconciliation" if phase == "interrupted_unknown" else "ready"}
        db.execute("""INSERT INTO engine_sessions VALUES(?,?,?,?,?)
            ON CONFLICT(chat_id,engine,profile_id,purpose) DO UPDATE SET state_json=excluded.state_json""",
            (*key, canonical(state)))

    def status(self, run_id):
        with self.store.connect() as db:
            row = db.execute("""SELECT l.lease_id,l.chat_id,l.profile_id,l.purpose,l.workspace_id,l.phase,l.updated_at,
                l.released_at,l.evidence_json,s.state_json
                FROM engine_run_leases l LEFT JOIN engine_sessions s ON s.chat_id=l.chat_id AND s.engine=l.engine
                AND s.profile_id=l.profile_id AND s.purpose=l.purpose WHERE l.run_id=?""", (run_id,)).fetchone()
            if not row:
                return None
            latest_stop = None
            awaiting_root_stop = False
            if row["phase"] == "background":
                boundary = self.latest_root_boundary(db, row["lease_id"])
                if boundary and boundary["kind"] == "stop":
                    latest_stop = json.loads(boundary["summary_json"])
                else:
                    awaiting_root_stop = bool(db.execute("""SELECT 1 FROM engine_native_events
                        WHERE lease_id=? AND channel='acp' AND kind='prompt_returned'
                        AND json_extract(summary_json, '$.reason')='end_turn' LIMIT 1""", (row["lease_id"],)).fetchone())
            supplemental = db.execute("""SELECT kind,summary_json FROM engine_native_events WHERE lease_id=?
                AND kind IN ('steer_submitted','steer_returned','steer_rejected','steer_unknown')
                ORDER BY sequence DESC LIMIT 1""", (row["lease_id"],)).fetchone()
            commands = db.execute("""SELECT summary_json FROM engine_native_events WHERE lease_id=?
                AND kind='available_commands_update' ORDER BY sequence DESC LIMIT 1""", (row["lease_id"],)).fetchone()
            context_usage = db.execute("""SELECT summary_json FROM engine_native_events WHERE lease_id=?
                AND channel='acp' AND kind='usage_update' AND summary_json != '{}' ORDER BY sequence DESC LIMIT 1""",
                (row["lease_id"],)).fetchone()
            child_events = db.execute("""SELECT kind,summary_json FROM engine_native_events WHERE lease_id=?
                AND kind IN ('child_invocation','child_tool_policy','child_stop') ORDER BY sequence DESC LIMIT 128""",
                (row["lease_id"],)).fetchall()
            url_steps = db.execute("""WITH accepted AS (
                    SELECT json_extract(summary_json, '$.request_id') AS request_id, min(sequence) AS sequence
                    FROM engine_native_events WHERE lease_id=? AND channel='acp' AND kind='elicitation_url_accepted'
                    GROUP BY request_id
                ) SELECT i.id, EXISTS(SELECT 1 FROM engine_native_events done
                    WHERE done.lease_id=i.lease_id AND done.channel='acp' AND done.kind='elicitation_completed'
                    AND done.sequence>accepted.sequence
                    AND json_extract(done.summary_json, '$.request_id')=i.native_request_id) AS completed
                FROM engine_interactions i JOIN accepted ON accepted.request_id=i.native_request_id
                WHERE i.lease_id=? AND i.kind='url' AND i.state='consumed'
                ORDER BY i.created_at LIMIT 128""", (row["lease_id"], row["lease_id"])).fetchall()
        children = {}
        for event in child_events:
            summary = json.loads(event["summary_json"])
            if not isinstance(summary, dict):
                continue
            observed = summary.get("observed_child")
            if not isinstance(observed, str) or not re.fullmatch(r"[a-f0-9]{16}", observed):
                continue
            if event["kind"] == "child_stop":
                if observed not in children:
                    state = "error" if summary.get("error") is True else (
                        "idle" if summary.get("fully_idle") is True else "busy")
                    children[observed] = {"id": observed, "observation": state}
                model = summary.get("actual_model")
                if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9_./:-]{1,128}", model):
                    children[observed].setdefault("actual_model", model)
            elif event["kind"] == "child_invocation":
                children.setdefault(observed, {"id": observed, "observation": "invoked"})
            elif observed not in children:
                children[observed] = {"id": observed, "observation": "tool_denied" if summary.get("denied") is True else "tool",
                                      "tool": summary.get("tool", "")}
        session = json.loads(row["state_json"] or "{}")
        usage = json.loads(context_usage["summary_json"]) if context_usage else {}
        usage = ({key: usage[key] for key in ("size", "used")}
                 if isinstance(usage, dict) and all(type(usage.get(key)) is int and 0 <= usage[key] < 2 ** 53
                                                     for key in ("size", "used")) else None)
        return {"phase": row["phase"], "updated_at": row["updated_at"],
                "awaiting_root_stop": awaiting_root_stop and all(step["completed"] for step in url_steps),
                "root_reported_background": isinstance(latest_stop, dict) and latest_stop.get("fully_idle") is False
                    and latest_stop.get("error") is False and latest_stop.get("reason") == "NO_TOOL_CALL",
                "writer_released": row["released_at"] is not None, "evidence": json.loads(row["evidence_json"] or "{}"),
                "workspace_id": row["workspace_id"] or workspace_identity(row["chat_id"], row["profile_id"], row["purpose"]),
                "observed_commands": json.loads(commands["summary_json"]).get("names", []) if commands else [],
                "context_usage": usage,
                "observed_children": list(children.values()),
                "url_steps": [{"id": step["id"], "completed": bool(step["completed"])} for step in url_steps],
                "latest_supplement": {"status": supplemental["kind"], **json.loads(supplemental["summary_json"])}
                    if supplemental else None,
                "reset_from_run_id": session.get("last_run_id") if session.get("status") == "ready"
                    and row["released_at"] is not None and not row["purpose"].startswith(SCHEDULE_PURPOSE) else None,
                "session_resolution_pending": session.get("status") == "needs_reconciliation" and session.get("last_run_id") == run_id}

    def recovery_target(self, run_id):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM engine_run_leases WHERE run_id=?", (run_id,)).fetchone()
            if not row or row["phase"] != "interrupted_unknown":
                raise ExecutionError("reconciliation_required", "仅可核对原生结果未知的任务")
            return dict(row)

    @staticmethod
    def finish_without_prompt(db, run, attempt_id):
        candidate = RouteSnapshot.from_dict(json.loads(run["route_json"])).candidates[0]
        status = "cancelled" if run["cancel_requested"] else "failed"
        now = time.time()
        result = ExecutionResult(run["task_id"], run["run_id"], attempt_id, status,
            target_model=candidate.model, engine=candidate.engine, profile_id=candidate.profile_id,
            channel=candidate.channel, error_code="native_prompt_not_sent",
            error="已确认 Antigravity 尚未发送原生 prompt。请按需重新提交任务。")
        db.execute("UPDATE engine_attempts SET status=?,result_json=? WHERE attempt_id=?",
                   (status, canonical(asdict(result)), attempt_id))
        db.execute("UPDATE engine_runs SET status=?,delivery_status=?,updated=? WHERE run_id=?",
                   (status, "blocked" if status == "cancelled" else "not_required", now, run["run_id"]))
        db.execute("UPDATE engine_config_pins SET released=1 WHERE run_id=?", (run["run_id"],))
        return status, now

    def _close_before_prompt(self, db, row, evidence):
        run = db.execute("SELECT * FROM engine_runs WHERE run_id=?", (row["run_id"],)).fetchone()
        status, now = self.finish_without_prompt(db, run, row["attempt_id"])
        db.execute("""UPDATE engine_run_leases SET phase=?,released_at=COALESCE(released_at,?),updated_at=?,
            evidence_json=? WHERE lease_id=?""",
                   (status, now, now, canonical(evidence), row["lease_id"]))

    def recover_unprompted(self, db):
        rows = db.execute("""SELECT l.* FROM engine_run_leases l JOIN engine_attempts a USING(attempt_id)
            WHERE l.engine='antigravity' AND a.status IN ('running','interrupted_unknown') AND a.result_json IS NULL
            AND ((l.dispatch_stage=? AND l.native_session_id IS NULL)
                 OR (l.dispatch_stage=? AND l.released_at IS NOT NULL))""", (_BEFORE_START, _START_DISPATCHED)).fetchall()
        for row in rows:
            evidence = json.loads(row["evidence_json"] or "{}")
            if row["dispatch_stage"] == _BEFORE_START:
                evidence.update(scope_empty=True, scope_recovery="start_not_dispatched")
            self._close_before_prompt(db, row, evidence)

    def release_unknown(self, lease_id, proof, *, hook_state=None):
        if proof not in {"scope_empty", "previous_boot_ended"}:
            raise ExecutionError("scope_unverified", "旧 Antigravity scope 尚未确认停止")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, lease_id)
            if row["phase"] != "interrupted_unknown":
                raise ExecutionError("phase_conflict", "原生任务状态已变化")
            if row["released_at"] is not None:
                return
            evidence = json.loads(row["evidence_json"] or "{}")
            evidence.update(scope_empty=True, scope_recovery=proof)
            if hook_state in {"removed", "retained", "absent"}:
                evidence["hook_recovery"] = hook_state
            if row["dispatch_stage"] == _START_DISPATCHED:
                self._close_before_prompt(db, row, evidence)
                return
            session = json.loads(row["session_binding_json"] or "null")
            if session is not None:
                self._save_session(db, row, session, row["phase"])
            now = time.time()
            db.execute("UPDATE engine_run_leases SET released_at=?,updated_at=?,evidence_json=? WHERE lease_id=?",
                       (now, now, canonical(evidence), lease_id))
            db.execute("UPDATE engine_config_pins SET released=1 WHERE run_id=?", (row["run_id"],))

    def resolve_session(self, run_id, choice):
        if choice not in {"continue", "new_session"}:
            raise ValueError("Invalid native session recovery choice")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engine_run_leases WHERE run_id=?", (run_id,)).fetchone()
            if not row or row["phase"] != "interrupted_unknown" or row["released_at"] is None:
                raise ExecutionError("scope_unverified", "请先确认旧 Antigravity 运行资源已释放")
            key = row["chat_id"], row["engine"], row["profile_id"], row["purpose"]
            previous = db.execute("""SELECT state_json FROM engine_sessions WHERE
                chat_id=? AND engine=? AND profile_id=? AND purpose=?""", key).fetchone()
            state = json.loads(previous[0]) if previous else {}
            active = db.execute("""SELECT 1 FROM engine_run_leases WHERE released_at IS NULL AND
                chat_id=? AND engine=? AND profile_id=? AND purpose=?""", key).fetchone()
            if active or state.get("status") != "needs_reconciliation" or state.get("last_run_id") != run_id:
                raise ExecutionError("session_conflict", "该任务不再对应待核对的 Antigravity 会话")
            if choice == "continue":
                if not state.get("native_session_id"):
                    raise ExecutionError("session_conflict", "缺少可恢复的 Antigravity 原生会话")
                db.execute("UPDATE engine_sessions SET state_json=? WHERE chat_id=? AND engine=? AND profile_id=? AND purpose=?",
                           (canonical({**state, "status": "ready"}), *key))
            else:
                db.execute("DELETE FROM engine_sessions WHERE chat_id=? AND engine=? AND profile_id=? AND purpose=?", key)
            evidence = json.loads(row["evidence_json"] or "{}")
            evidence["session_resolution"] = choice
            db.execute("UPDATE engine_run_leases SET updated_at=?,evidence_json=? WHERE run_id=?",
                       (time.time(), canonical(evidence), run_id))

    def reset_session(self, run_id, expected_last_run):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engine_run_leases WHERE run_id=?", (run_id,)).fetchone()
            if not row or row["released_at"] is None or row["purpose"].startswith(SCHEDULE_PURPOSE):
                raise ExecutionError("session_conflict", "该任务当前无法开启新的原生会话")
            key = row["chat_id"], row["engine"], row["profile_id"], row["purpose"]
            active = db.execute("""SELECT 1 FROM engine_run_leases WHERE released_at IS NULL AND
                chat_id=? AND engine=? AND profile_id=? AND purpose=?""", key).fetchone()
            previous = db.execute("""SELECT state_json FROM engine_sessions WHERE
                chat_id=? AND engine=? AND profile_id=? AND purpose=?""", key).fetchone()
            state = json.loads(previous[0]) if previous else {}
            if active or state.get("status") != "ready" or state.get("last_run_id") != expected_last_run:
                raise ExecutionError("session_conflict", "原生会话已变化，请重新打开任务详情")
            db.execute("DELETE FROM engine_sessions WHERE chat_id=? AND engine=? AND profile_id=? AND purpose=?", key)
            evidence = json.loads(row["evidence_json"] or "{}")
            evidence["session_reset"] = expected_last_run
            db.execute("UPDATE engine_run_leases SET updated_at=?,evidence_json=? WHERE run_id=?",
                       (time.time(), canonical(evidence), run_id))
