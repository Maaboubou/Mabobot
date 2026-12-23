"""Host orchestration shared by the assistant, plugins and scheduled runs."""
from __future__ import annotations

from dataclasses import asdict, replace
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.services import antigravity_quota
from app.services.execution_contracts import (
    ExecutionError, ExecutionRequest, ExecutionResult, InputEnvelope, RouteSnapshot, canonical, execution_context,
)
from app.services.execution_runtime import AccountScheduler, RunHandle, RuntimeRegistry
from app.services.execution_store import ExecutionStore, execution_db_path
from app.services.engine_routing import EngineConfigService


logger = logging.getLogger(__name__)


def sync_route_codex_local_auth(route: RouteSnapshot) -> None:
    """Best-effort refresh before admission pins the candidate Profiles."""
    profile_ids = dict.fromkeys(candidate.profile_id for candidate in route.candidates
                               if candidate.engine == "codex" and candidate.profile_id)
    for profile_id in profile_ids:
        try:
            from app.services.codex_profile_service import get_codex_profile_service
            get_codex_profile_service().ensure_local_auth_synced(profile_id, defer_while_in_use=True)
        except Exception as exc:
            logger.warning("Codex local auth sync failed for Profile %s (%s)", profile_id, type(exc).__name__)


class ExecutionService:
    def __init__(self, store, *, authorize, adapter_factory, config=None, telemetry=None):
        from app.services.antigravity_interactions import InteractionBroker
        self.store = store
        self.interactions = InteractionBroker(self)
        self.config = config or EngineConfigService(store)
        self.authorize = authorize
        self.adapter_factory = adapter_factory
        self.telemetry = telemetry
        self.registry = RuntimeRegistry(durable_pins=store.pinned)
        self.scheduler = AccountScheduler(active_check=self.require_active,
                                          pending_check=self.store.pending_native_cooldown)
        self._handles, self._lock = {}, threading.RLock()
        self._maintenance_stop = threading.Event()
        self._maintenance_thread = threading.Thread(target=self._maintain, name="engine-reaper", daemon=True)
        self._maintenance_thread.start()
        self._recovery_workers = None

    def recover(self):
        from app.services.engine_deployment import recovery_pending
        if recovery_pending():
            return []
        self.store.finish_unused_admissions(expired_before=time.time())
        resumable = self.store.recover(self.authorize)
        if resumable:
            self._recovery_workers = ThreadPoolExecutor(2, thread_name_prefix="engine-recovery")
            for run_id in resumable:
                row = self.store.get(run_id)
                envelope = InputEnvelope(**json.loads(row["input_json"]))
                self._recovery_workers.submit(self.execute, run_id, envelope)
        return resumable

    def _maintain(self):
        next_reap = time.monotonic() + 30
        while not self._maintenance_stop.wait(1):
            # In-process cancel() signals RunHandle immediately. Reconcile external
            # changes (other processes, schedule cancellation, revoked access) here.
            with self._lock:
                active = tuple(self._handles.values())
            for handle in active:
                if handle.cancel_requested.is_set():
                    continue
                try:
                    self.require_active(handle.context)
                    if handle.schedule_cancelled and handle.schedule_cancelled():
                        raise ExecutionError("cancelled", "Scheduled run was cancelled")
                except Exception:
                    if self.handle(handle.context.run_id) is handle:
                        try:
                            handle.cancel()
                        except Exception:
                            logger.exception("Could not cancel engine run %s", handle.context.run_id)
            if time.monotonic() < next_reap:
                continue
            next_reap = time.monotonic() + 30
            try:
                self.store.finish_unused_admissions(expired_before=time.time())
                idle = max(30, int(os.getenv("ENGINE_IDLE_SECONDS", "300")))
                self.registry.reap(idle_seconds=idle)
                from app.services import codex_profile_service
                if codex_profile_service._runtime_registry is not None:
                    codex_profile_service._runtime_registry.reap_idle(idle_seconds=idle)
            except Exception:
                logger.exception("Runtime idle reaping failed")

    def require_running(self, context):
        from app.services.engine_deployment import require_dispatch
        require_dispatch()
        self.store.require_active(context.run_id)

    def require_active(self, context):
        self.require_running(context)
        if not self.authorize(context):
            self.store.cancel(context.run_id)
            raise ExecutionError("authorization_revoked", "Current host authorization no longer permits this task")

    def admit(self, context, route):
        from app.services.engine_deployment import require_dispatch
        require_dispatch()
        if not self.authorize(context):
            raise ExecutionError("permission_denied", "Task source or delivery is not authorized")
        if any(candidate.engine == "antigravity" for candidate in route.candidates):
            from app.services.antigravity_input import OWNER_SOURCE
            if (context.source_kind != OWNER_SOURCE or not context.input_origin
                    or len(route.candidates) != 1 or route.max_attempts != 1 or route.mode != "tools"):
                raise ExecutionError("owner_required", "Antigravity requires one frozen owner-interactive attempt")
        sync_route_codex_local_auth(route)
        return self.store.admit(context, route)

    def execute(self, run_id, envelope, *, emit_telemetry=True):
        context, route = self.store.contracts(run_id)
        self.store.bind_input(run_id, envelope)
        row = self.store.get(run_id)
        if row["status"] in {"completed", "skipped", "failed", "cancelled"}:
            result = self.store.last_result(run_id)
            if result is not None:
                return result
        last = None
        for index, candidate in enumerate(route.candidates[:route.max_attempts]):
            attempt_started = time.monotonic()
            self.require_active(context)
            attempt_id = uuid.uuid5(uuid.NAMESPACE_URL, run_id + ":" + str(index)).hex
            native = candidate.engine == "antigravity"
            dispatched = None if native else self.store.dispatch(run_id, index, attempt_id)
            if dispatched is not None and not dispatched["new"]:
                if dispatched.get("result_json"):
                    last = ExecutionResult(**json.loads(dispatched["result_json"]))
                    if last.status == "failed" and index + 1 < min(len(route.candidates), route.max_attempts):
                        continue
                    return last
                raise ExecutionError("reconciliation_required", "This attempt was already dispatched; inspect its original result")
            request = ExecutionRequest(context, route, envelope, attempt_id, index)
            adapter_used = []
            try:
                self.config.check_candidate(candidate, route.mode)
                key = candidate.engine, candidate.profile_id, candidate.generation
                _, current_config = self.config.read()
                current_generation = str(current_config["profiles"].get(candidate.profile_id, {}).get("generation", candidate.generation))
                self.registry.register(*key, lambda c=candidate, r=route: self.adapter_factory(c, r),
                    current=current_generation == candidate.generation)
                def run():
                    nonlocal dispatched
                    self.require_active(context)
                    if native:
                        self.config.check_candidate(candidate, route.mode)
                        dispatched = self.store.dispatch(run_id, index, attempt_id)
                        if not dispatched["new"]:
                            return None
                    with self.registry.acquire(key) as lease:
                        adapter = lease.runtime
                        adapter_used.append(adapter)
                        native_lease_id = self.store.native_runs.acquire(request) if native else ""
                        handle = RunHandle(context, attempt_id, lease.generation,
                            persist_cancel=self.store.cancel, cancel=adapter.cancel,
                            append=getattr(adapter, "append", None), native_lease_id=native_lease_id)
                        from app.assistant.task_supervisor import current_task
                        assistant_task = current_task()
                        if assistant_task is not None and context.component == "assistant" and not context.depth:
                            if candidate.engine == "antigravity":
                                handle.interaction_notice = getattr(assistant_task, "interaction_notice", None)
                            assistant_task.bind_execution(handle)
                        from app.services.schedule_context import current_schedule_context
                        schedule = current_schedule_context()
                        handle.schedule_cancelled = schedule.cancelled if schedule else None
                        with self._lock:
                            self._handles[run_id] = handle
                        try:
                            with execution_context(context):
                                result = adapter.execute(request, handle)
                            result = self._validate_result(request, result)
                            if result.error_code == "rate_limited":
                                if native:
                                    antigravity_quota.record(self.store, candidate.account_key, result.retry_after_seconds,
                                                             attempt_id=request.attempt_id)
                                else:
                                    self.scheduler.backoff(candidate.account_key, result.retry_after_seconds or 30)
                            return result
                        finally:
                            # Adapters return only after native execution and their
                            # tools drain; unknown adapters must quarantine sessions.
                            handle.complete(None)
                            if not handle.wait(5):
                                raise ExecutionError("interrupted_unknown", "Native execution ended before tools drained")
                            with self._lock:
                                self._handles.pop(run_id, None)
                last = self.scheduler.submit(context, candidate.account_key, run,
                    priority=100 if context.purpose == "foreground" else 20).result()
                retryable = last is not None and route.mode == "direct" and last.status == "failed" and last.error_code in {
                    "invalid_json", "schema_invalid", "output_truncated", "capability_unavailable", "model_missing"}
            except ExecutionError as exc:
                status = "cancelled" if exc.code == "cancelled" else "interrupted_unknown" if exc.code in {
                    "interrupted_unknown", "reconciliation_required"} else "failed"
                last = self._failure(request, status, exc.code, str(exc))
                retryable = exc.retryable
                if exc.code == "rate_limited" and not native:
                    self.scheduler.backoff(candidate.account_key, 30)
            except Exception:
                # A transport exception after the dispatch boundary proves neither
                # a failure nor absence of tool side effects. No blind fallback.
                last = self._failure(request, "interrupted_unknown", "transport_unknown", "Engine disconnected; result requires reconciliation")
                logger.exception(
                    "Engine attempt outcome unknown (run_id=%s attempt_id=%s engine=%s "
                    "profile_id=%s model=%s mode=%s component=%s task_type=%s)",
                    run_id, attempt_id, candidate.engine, candidate.profile_id, candidate.model,
                    route.mode, context.component, context.task_type,
                    extra={
                        "event": "engine.attempt.outcome_unknown",
                        "request_id": context.request_id,
                        "outcome": last.status,
                        "error_code": last.error_code,
                    },
                )
                retryable = False
            if native and dispatched is not None and not dispatched["new"]:
                if dispatched.get("result_json"):
                    return ExecutionResult(**json.loads(dispatched["result_json"]))
                raise ExecutionError("reconciliation_required", "This attempt was already dispatched; inspect its original result")
            final = not retryable or index + 1 >= min(len(route.candidates), route.max_attempts)
            if not self.authorize(context):
                self.store.cancel(run_id)
                final = True
            if native and dispatched is None:
                if last.status == "interrupted_unknown":
                    last = self._failure(request, "failed", "dispatch_not_started", "Antigravity 未启动，任务没有派发")
                prior = self.store.finish_undispatched_native(last)
                if prior is not None:
                    if prior.get("result_json"):
                        return ExecutionResult(**json.loads(prior["result_json"]))
                    raise ExecutionError("reconciliation_required", "This attempt was already dispatched; inspect its original result")
            else:
                self.store.finish_attempt(last, final=final)
            if self.telemetry and emit_telemetry:
                try:
                    self.telemetry(context, route, candidate, last, time.monotonic() - attempt_started)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("Engine attempt telemetry failed")
            if adapter_used and route.mode == "direct" and last.status != "interrupted_unknown":
                acknowledge = getattr(adapter_used[0], "acknowledge", None)
                if acknowledge:
                    try:
                        acknowledge(attempt_id)
                    except Exception:
                        # Durable host result remains authoritative if ack is lost.
                        pass
            self.registry.reap()
            if final:
                return last
        return last

    @staticmethod
    def _failure(request, status, code, message):
        c, ctx = request.candidate, request.context
        return ExecutionResult(ctx.task_id, ctx.run_id, request.attempt_id, status,
            target_model=c.model, engine=c.engine, profile_id=c.profile_id, channel=c.channel,
            error_code=code, error=message)

    def _validate_result(self, request, result):
        if (result.task_id, result.run_id, result.attempt_id, result.engine, result.profile_id) != (
                request.context.task_id, request.context.run_id, request.attempt_id,
                request.candidate.engine, request.candidate.profile_id):
            raise ExecutionError("result_identity", "Engine returned a result for a different task")
        if request.candidate.engine == "antigravity" and result.status in {"completed", "cancelled"}:
            native = self.store.native_runs.status(request.context.run_id) or {}
            if (native.get("phase") != result.status or not native.get("writer_released")
                    or result.status == "completed" and native.get("evidence", {}).get("actual_model") != result.actual_model):
                return replace(result, status="interrupted_unknown", error_code="completion_unverified",
                               error="Antigravity 原生任务或运行资源尚待核对")
        target_model = request.candidate.model
        if request.candidate.engine == 'api':
            for prefix in ('openai/', 'deepseek/', 'xai/'):
                if target_model.startswith(prefix):
                    target_model = target_model[len(prefix):]
                    break
        if (request.candidate.engine != "antigravity" and result.actual_model and result.actual_model != target_model
                and not re.fullmatch(re.escape(target_model) + r"-[0-9]{4}-[0-9]{2}-[0-9]{2}", result.actual_model)):
            return replace(result, status="failed", error_code="model_mismatch", error="Engine used a different model")
        if result.status != "completed":
            return result
        contract = json.loads(request.route.output_contract_json)
        if contract:
            try:
                structured = json.loads(result.text)
            except (ValueError, TypeError):
                return replace(result, status="failed", error_code="invalid_json", error="Model output is not valid JSON")
            if contract.get("type") == "json_object" and not isinstance(structured, dict):
                return replace(result, status="failed", error_code="invalid_json", error="Model output is not a JSON object")
            if contract.get("schema"):
                from jsonschema import validate, ValidationError
                try:
                    validate(structured, contract["schema"])
                except ValidationError:
                    return replace(result, status="failed", error_code="schema_invalid", error="Model output does not satisfy the output contract")
            skipped = isinstance(structured, dict) and contract.get("skip_field") and structured.get(contract["skip_field"]) is False
            result = replace(result, structured_json=canonical(structured), status="skipped" if skipped else "completed")
        return result

    def cancel(self, run_id):
        self.store.cancel(run_id)
        self.scheduler.notify()
        self.interactions.cancel_run(run_id)
        with self._lock:
            handles = [h for key, h in self._handles.items() if key == run_id or h.context.parent_run_id == run_id]
        for handle in handles:
            handle.cancel()

    def handle(self, run_id):
        with self._lock:
            return self._handles.get(run_id)

    def cancel_profile(self, profile_id):
        with self.store.connect() as db:
            rows = db.execute("SELECT run_id,route_json FROM engine_runs WHERE status IN ('queued','preparing','running','waiting_child')").fetchall()
        for row in rows:
            snapshot = json.loads(row["route_json"])
            image_policy = json.loads(snapshot.get("image_policy_json", "{}"))
            if any(c["profile_id"] == profile_id for c in snapshot["candidates"]) or image_policy.get("native_profile_id") == profile_id:
                self.cancel(row["run_id"])

    def cancel_chat(self, chat):
        from app.services.execution_authority import chat_name
        with self.store.connect() as db:
            rows = db.execute("SELECT run_id FROM engine_runs WHERE status IN ('queued','preparing','running','waiting_child')").fetchall()
        for row in rows:
            context, _ = self.store.contracts(row["run_id"])
            if context.source_chat_id == chat or chat_name(context) == chat:
                self.cancel(context.run_id)

    def status(self):
        return {"scheduler": self.scheduler.status(), "runtimes": self.registry.status(), "runs": self.store.recent()}

    def close(self):
        self._maintenance_stop.set()
        self._maintenance_thread.join(timeout=2)
        with self._lock:
            handles = list(self._handles.values())
        for handle in handles:
            try:
                handle.cancel()
            except Exception:
                pass
        self.interactions.close()
        self.registry.shutdown()
        self.scheduler.close()
        if self._recovery_workers is not None:
            self._recovery_workers.shutdown(wait=True, cancel_futures=True)
        self.registry.reap(idle_seconds=0)


_service = None
_service_lock = threading.Lock()


def get_execution_service():
    global _service
    with _service_lock:
        if _service is None:
            from app.services.engine_adapters import create_adapter
            from app.services.execution_authority import authorize_context
            from app.services.engine_telemetry import record_attempt
            store = ExecutionStore(execution_db_path())
            _service = ExecutionService(store, authorize=authorize_context, adapter_factory=create_adapter, telemetry=record_attempt)
        return _service
