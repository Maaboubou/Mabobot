"""Host adapter for one scoped Antigravity ACP runner per admitted task."""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

from app.services.antigravity_quota import retry_delay
from app.services import antigravity_storage as storage
from app.services.antigravity_auth import LOGIN_REQUIRED, observe_failure
from app.services.antigravity_input import validate_input
from app.services.antigravity_profiles import BRIDGE_VERSION, PROFILE_PENDING, installation_ref, released, worker_command
from app.services.antigravity_release import PROTOCOL_FAULTS, QUARANTINE_MESSAGE, current_state
from app.services.antigravity_runs import ResourceFence
from app.services.antigravity_workspace import AntigravityWorkspace, artifact_source, workspace_identity
from app.services.engine_process_bridge import ProcessBridge
from app.services.execution_contracts import ExecutionError, canonical, digest


logger = logging.getLogger(__name__)
_NO_PROCESS = ResourceFence(True, False, False, False)
_UNKNOWN_PROCESS = ResourceFence(False, False, False, False)
_NATIVE_FAILURE_MESSAGES = {
    "native_policy_stop": "Antigravity 原生策略终止了本轮任务",
    "native_max_tokens": "Antigravity 达到本轮输出上限",
    "native_max_turn_requests": "Antigravity 达到本轮模型请求上限",
    "native_refusal": "Antigravity 拒绝继续本轮任务",
    "native_denial_unverified": "已确认原生工具被拒绝，根会话结果仍需核对",
}


def _native_browser_origins(text, options):
    if not re.match(r"^/browser(?:\s|$)", text.lstrip(), re.I):
        return []
    if not options.get("native_browser_tools"):
        raise ExecutionError("native_browser_unavailable", "此 Profile 尚未授权独立的 WSL 原生浏览器")
    from app.services.codex_browser_tool import CodexBrowserToolError, PublicUrlGuard

    urls = re.findall(r'https://[^\s<>"]+', text)
    if not 1 <= len(urls) <= 8:
        raise ExecutionError("native_browser_origin", "请在 /browser 消息中包含访问目标的 HTTPS 地址")
    guard, origins = PublicUrlGuard(), set()
    try:
        for url in urls:
            target_url = url.rstrip(".,;:!?)]}，。；！？、）】》")
            validated = urlsplit(target_url)
            if validated.port not in (None, 443) or not re.fullmatch(r"[a-z0-9.-]+", validated.hostname or ""):
                raise ValueError("Invalid HTTPS origin")
            guard.validate_public_url(target_url)
            host = validated.hostname
            addresses = guard.resolve_public_endpoint(host, 443)
            address = next((value for value in addresses if ":" not in value), addresses[0])
            origins.add(f"https://{host}/* {address}")
    except (ValueError, CodexBrowserToolError) as exc:
        raise ExecutionError("native_browser_origin", "WSL 原生浏览器需要可核验且带标准端口的公开 HTTPS 地址") from exc
    return sorted(origins)


def _fence(payload):
    if not isinstance(payload, dict):
        return _UNKNOWN_PROCESS
    return ResourceFence(*(payload.get(key) is True for key in
                           ("scope_empty", "protocol_drained", "close_confirmed", "graceful_exit")))


def _usage(payload):
    if not isinstance(payload, dict):
        return None
    keys = {"inputTokens": "prompt_tokens", "outputTokens": "completion_tokens",
            "cachedReadTokens": "cached_tokens", "totalTokens": "total_tokens"}
    return {key: payload[name] for name, key in keys.items() if type(payload.get(name)) is int} or None


def _rate_limit_details(code, payload):
    if code != "rate_limited":
        return {}
    delay = retry_delay(payload.get("retry_after_seconds"))
    if delay is not None:
        return {"error": f"Antigravity 订阅额度耗尽或服务限流。原生服务建议在收到限流后等待 {delay} 秒。",
                "retry_after_seconds": delay}
    return {"error": "Antigravity 订阅额度耗尽或服务限流，恢复时间未知。"}


def reclaim_run_scope(service, run_id):
    if (service.store.get(run_id)["status"] != "interrupted_unknown" or service.handle(run_id)
            or service.scheduler.is_running(run_id)):
        raise ExecutionError("reconciliation_required", "该任务仍在执行或原生结果已确定")
    runs = service.store.native_runs
    row = runs.recovery_target(run_id)
    if row["released_at"] is not None:
        return runs.status(run_id)
    if not row["runner_boot_id"]:
        raise ExecutionError("scope_unverified", "旧任务缺少运行环境标识，无法自动核对资源")
    _, route = service.store.contracts(run_id)
    options = json.loads(route.candidates[0].profile_config_json)
    command, target = worker_command(managed_browser=options.get("native_browser_tools", False))
    if "antigravity:" + digest(target) != row["account_key"]:
        raise ExecutionError("account_changed", "旧任务使用的 Antigravity 运行目标已变更")
    try:
        bridge = ProcessBridge(command, name="Antigravity", protocol_version=BRIDGE_VERSION)
    except OSError as exc:
        raise ExecutionError("worker_unavailable", "暂时无法检查 Antigravity 运行资源") from exc
    try:
        hello = bridge.request("hello", timeout=10)
        binary = bridge.request("binary", timeout=15)
        if not binary.get("ok") or installation_ref(target, hello, binary) != row["capability_revision"]:
            raise ExecutionError("installation_changed", "请使用该任务原来的 Antigravity 安装核对资源")
        current_boot = hello.get("boot_id")
        if not isinstance(current_boot, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", current_boot):
            raise ExecutionError("scope_unverified", "当前 Antigravity worker 的 Linux 启动标识无效")
        workspace_id = row["workspace_id"] or workspace_identity(row["chat_id"], row["profile_id"], row["purpose"])
        evidence = bridge.request("scope/reclaim", {"lease_id": row["lease_id"], "boot_id": row["runner_boot_id"],
            "workspace_id": workspace_id, "run_id": run_id, "scope_started": bool(row["native_session_id"])}, timeout=25)
    finally:
        bridge.close()
    if not isinstance(evidence, dict):
        raise ExecutionError("scope_unverified", "Antigravity worker 未返回可核对的运行资源证据")
    if evidence.get("scope_empty") is not True:
        if evidence.get("proof") == "launch_in_progress":
            raise ExecutionError("scope_unverified", "旧 Antigravity 启动或资源核对仍在进行，请稍后重新核对", retryable=True)
        raise ExecutionError("scope_unverified", "尚未确认该任务原 scope 已清空")
    expected_proof = "scope_empty" if current_boot == row["runner_boot_id"] else "previous_boot_ended"
    if evidence.get("proof") != expected_proof:
        raise ExecutionError("scope_unverified", "Antigravity scope 证据与当前 Linux 启动标识不一致")
    runs.release_unknown(row["lease_id"], expected_proof, hook_state=evidence.get("hook_state"))
    return runs.status(run_id)


class AntigravityAdapter:
    def __init__(self, candidate, route):
        self.candidate, self.route = candidate, route
        self.lock = threading.Lock()
        self.active = {}
        self.stopped = False

    def start(self):
        self.stopped = False

    def is_alive(self):
        return not self.stopped

    def stop(self):
        self.stopped = True
        with self.lock:
            current = list(self.active.values())
        for bridge, handle in current:
            try:
                handle.cancel()
            except ExecutionError:
                logger.warning("Antigravity stop request could not be confirmed")

    def cancel(self, handle):
        with self.lock:
            active = self.active.get(handle.native_lease_id)
        if active is None:
            return
        bridge, _ = active
        try:
            bridge.request("run/cancel", {"lease_id": handle.native_lease_id}, timeout=4)
        except ExecutionError as exc:
            # During preparation it is possible that no native session exists.
            # The preparing thread rechecks the host cancellation before sending.
            if exc.code != "invalid_request":
                logger.warning("Antigravity cancel transport confirmation unavailable")

    def append(self, handle, text, *, input_id):
        from app.services.execution_service import get_execution_service

        if (not isinstance(input_id, str) or not re.fullmatch(r"[a-f0-9]{64}", input_id)
                or not text.strip() or text.lstrip().startswith("/") or len(text.encode("utf-8")) > 16 * 1024):
            raise ExecutionError("append_invalid", "请发送 16 KiB 以内的纯文本补充，不含起始斜杠命令")
        service = get_execution_service()
        service.require_active(handle.context)
        if cooldown := service.store.pending_native_cooldown(handle.context, self.candidate.account_key):
            raise cooldown.error()
        with self.lock:
            active = self.active.get(handle.native_lease_id)
        if active is None or active[1] is not handle:
            raise ExecutionError("append_closed", "Antigravity 当前没有可补充的原生轮次")
        result = active[0].request("run/steer", {"lease_id": handle.native_lease_id,
            "input_id": input_id, "text": text}, timeout=8)
        if result.get("accepted") is not True:
            raise ExecutionError("append_closed", "补充需要任务仍可写。如有待回答事项，请先完成回答")
        return result

    @staticmethod
    def _session_state(store, request, workspace, target):
        context, candidate = request.context, request.candidate
        key = context.source_chat_id, candidate.engine, candidate.profile_id, context.purpose
        state = store.load_session(*key)
        verification = {
            "workspace_id": workspace.ref.workspace_id,
            "workspace_binding": digest([target, str(workspace.ref.native_path)]),
            "auth_ref": candidate.auth_ref,
            "installation_ref": candidate.capability_revision,
            "permission_revision": context.permission_revision,
            "customization_signature": workspace.ref.customization_revision or request.route.role_signature,
        }
        options = json.loads(candidate.profile_config_json)
        profile_permission_revision = options.get("permission_revision")
        if profile_permission_revision:
            verification["profile_permission_revision"] = profile_permission_revision
        if (state and options.get("workspace_generation") and state.get("auth_ref") != candidate.auth_ref
                and state.get("workspace_id") != workspace.ref.workspace_id):
            return None, verification
        if state and state.get("status") == "needs_reconciliation":
            raise ExecutionError("reconciliation_required", "原 Antigravity 会话仍需核对")
        if state and any(state.get(name) != value for name, value in verification.items()):
            raise ExecutionError("session_binding_changed", "Antigravity 会话的运行环境或权限已变更，需明确开启新会话")
        return state, verification

    def execute(self, request, handle):
        from app.services.engine_adapters import result_for
        from app.services.execution_service import get_execution_service
        service = get_execution_service()
        store = service.store
        candidate, context = request.candidate, request.context
        lease = handle.native_lease_id
        options = json.loads(candidate.profile_config_json)
        stream_fault = threading.Event()
        bridge = None
        attempted_start = False
        start_accepted = False
        dispatched_prompt = False
        teamwork = False
        root = ""
        expected_model = ""
        terminal = False
        session_metadata = None
        scope_fence = None
        exports = []
        host_tools = None

        def callback(event, params):
            if params.get("lease_id") != lease:
                stream_fault.set()
                raise ExecutionError("lease_mismatch", "Antigravity worker event belongs to another lease")
            if event == "update":
                background_ready = False
                try:
                    for item in params["events"]:
                        if item.get("lease_id") != lease:
                            raise ValueError("Invalid event binding")
                        accepted = store.native_runs.accept_event(lease, item["sequence"], item["channel"], item["kind"],
                                                                  item["summary"], phase=item.get("phase"))
                        if accepted and item["channel"] == "host" and item["kind"] == "background_ready":
                            background_ready = True
                except (ValueError, KeyError, ExecutionError):
                    stream_fault.set()
                if background_ready and dispatched_prompt and not stream_fault.is_set():
                    service.scheduler.native_background_ready(context.run_id)
                return None
            if event == "interaction":
                return self.interaction(service, request, handle, params)
            if event == "teamwork_progress" and teamwork and dispatched_prompt and not stream_fault.is_set():
                return {"accepted": service.interactions.report_teamwork_progress(request, handle, params)}
            if event == "mcp" and host_tools is not None and dispatched_prompt:
                return host_tools.dispatch(params)
            raise ExecutionError("callback_unknown", "Unknown Antigravity worker callback")

        def retire(outcome, fence, *, root_stop=None):
            nonlocal terminal
            store.native_runs.retire(lease, outcome, fence, root_stop=root_stop,
                                     expected_model=expected_model,
                                     session_metadata=session_metadata if dispatched_prompt else None)
            terminal = True

        def report_dispatch_fault(code):
            if code == "auth_required":
                revision = store.get(context.run_id)["native_auth_revision"] or 0
                observe_failure(store, candidate.account_key, revision)
            if code in PROTOCOL_FAULTS:
                store.native_runs.report_protocol_fault(lease, code)
            if code == storage.DISK_FULL:
                storage.record(store, context.run_id, code)

        # Transport faults after a possibly dispatched prompt retain the
        # original request and writer evidence for operator reconciliation.
        try:
            if self.stopped:
                raise ExecutionError("runtime_stopped", "Antigravity 运行器已停止")
            validate_input(context, candidate, request.envelope)
            text = json.loads(request.envelope.input_json)
            teamwork = bool(re.match(r"^/teamwork(?:\s|$)", text.lstrip(), re.I))
            browser_origins = _native_browser_origins(text, options)
            command, target = worker_command(managed_browser=options.get("native_browser_tools", False))
            if "antigravity:" + digest(target) != candidate.account_key:
                raise ExecutionError("account_changed", "Antigravity 原登录环境已变更")
            bridge = ProcessBridge(command, name="Antigravity", protocol_version=BRIDGE_VERSION, callback=callback)
            with self.lock:
                self.active[lease] = bridge, handle
            hello = bridge.request("hello", timeout=10)
            binary = bridge.request("binary", timeout=15)
            if not binary.get("ok"):
                raise ExecutionError(binary.get("error_code") or "binary_missing", "Antigravity CLI 不可用")
            if installation_ref(target, hello, binary) != candidate.capability_revision:
                raise ExecutionError("installation_changed", "Antigravity 安装清单已变更，请重新验收")
            if hello.get("terminal_smoke") is True and not released(
                    candidate.capability_revision, state=current_state(store.path), require_terminal=True):
                raise ExecutionError("antigravity_pending", PROFILE_PENDING)
            store.native_runs.register_worker(lease, hello.get("boot_id"))
            workspace = AntigravityWorkspace(bridge, request=request, target=target)
            state, verification = self._session_state(store, request, workspace, target)
            teamwork_key = ""
            if hello.get("teamwork_state") is True:
                teamwork_key = (state or {}).get("teamwork_key", "")
                if teamwork and not teamwork_key:
                    teamwork_key = secrets.token_hex(16)
                if teamwork_key:
                    teamwork = True
                    verification["teamwork_key"] = teamwork_key
            attachments = []
            image_bytes = 0
            assets = json.loads(request.envelope.assets_json)
            if assets:
                from app.services.execution_authority import chat_name
                from app.services.wechat_file_store import get_wechat_file_store
                chat, file_store = chat_name(context), get_wechat_file_store()
                for asset in assets:
                    service.require_active(context)
                    if handle.cancel_requested.is_set():
                        raise ExecutionError("cancelled", "Antigravity 任务已取消")
                    if asset.get("kind") == "wechat_image":
                        from app.core.wechat_manager import WX_BOT_URL
                        from app.services.antigravity_wechat_media import fetch_attachment

                        asset = fetch_attachment(WX_BOT_URL, asset, file_store=file_store, chat_name=chat,
                            delivery_id=context.request_id.removesuffix(":chat"), deadline=context.deadline)
                    staged = workspace.import_attachment(asset, chat_name=chat, file_store=file_store)
                    attachments.append(staged["transfer_id"])
                    if staged["image_mime"]:
                        image_bytes += asset["size"]
            if image_bytes > 4 * 1024 * 1024:
                raise ExecutionError("attachment_limit", "Antigravity 本轮图片总量不能超过 4 MiB")
            service.require_active(context)
            tools = []
            if request.route.tools:
                from app.services.antigravity_tools import AntigravityHostTools, configured_tools
                if set(request.route.tools) - configured_tools(options):
                    raise ExecutionError("permission_denied", "Antigravity 宿主工具清单不匹配")
                host_tools = AntigravityHostTools(service, request, handle)
                if not host_tools.authorize(context):
                    raise ExecutionError("authorization_revoked", "Antigravity 宿主工具授权已撤回")
                tools = list(host_tools.dispatcher.catalog)
            store.native_runs.record_dispatch(lease)
            attempted_start = True
            bound = bridge.request("run/start", {"lease_id": lease, "native_session_id": (state or {}).get("native_session_id", ""),
                "model": candidate.model, "effort": json.loads(candidate.parameters_json).get("reasoning_effort") or "",
                "binary_sha256": binary["binary_sha256"], "mcp_tools": tools,
                "browser_origins": browser_origins,
                "workspace_mode": options.get("workspace_mode", "read_write"),
                **({"teamwork": True} if teamwork else {}),
                **({"teamwork_key": teamwork_key} if teamwork_key else {})},
                timeout=max(1, min(120, context.deadline - time.time() + 20)))
            if not isinstance(bound, dict) or type(bound.get("ok")) is not bool:
                raise ExecutionError("worker_protocol", "Antigravity Worker 未返回原生会话状态")
            if not bound.get("ok"):
                fence = _fence(bound.get("fence"))
                code = bound.get("error_code") or "native_start_failed"
                if not isinstance(code, str):
                    raise ExecutionError("worker_protocol", "Antigravity Worker 未返回有效的启动错误")
                report_dispatch_fault(code)
                retire("failed" if fence.scope_empty else "interrupted_unknown", fence)
                failure = _rate_limit_details(code, bound) or {
                    "error": (storage.PAUSED_MESSAGE if code == storage.DISK_FULL else
                              LOGIN_REQUIRED if code == "auth_required" else QUARANTINE_MESSAGE if code in PROTOCOL_FAULTS
                              else "Antigravity 未能建立原生任务会话")}
                return result_for(request, status="failed" if fence.scope_empty else "interrupted_unknown",
                                  error_code=code, **failure)
            start_accepted = True
            root = bound["native_session_id"]
            expected_model = bound["expected_model"]
            if bound.get("tier") != "g1-pro-tier":
                raise ExecutionError("plan_unverified", "Antigravity 原生会话没有确认 Google AI Pro")
            if image_bytes and bound.get("prompt_capabilities", {}).get("image") is not True:
                raise ExecutionError("image_unsupported", "当前 Antigravity 原生会话不支持图片输入")
            metadata = {**verification, "native_session_id": root, "runtime": workspace.ref.runtime_target}
            store.native_runs.bind_session(lease, root, session_metadata=metadata)
            session_metadata = metadata
            handle.bind(root)
            if host_tools is not None:
                host_tools.bind(root)
            service.require_active(context)
            store.native_runs.record_dispatch(lease, prompt=True)
            dispatched_prompt = True
            answer = bridge.request("run/prompt", {"lease_id": lease, "text": text,
                "attachments": attachments, "deadline": context.deadline}, timeout=max(1, context.deadline - time.time()) + 35)
            if not isinstance(answer, dict) or not isinstance(answer.get("fence"), dict):
                raise ExecutionError("worker_protocol", "Antigravity Worker 未返回运行资源状态")
            scope_fence = _fence(answer["fence"])
            outcome, reply = answer.get("outcome"), answer.get("text")
            code = answer.get("error_code") or ""
            if (not isinstance(outcome, str) or outcome not in {"completed", "failed", "cancelled", "interrupted_unknown"}
                    or not isinstance(reply, str) or not isinstance(code, str)):
                raise ExecutionError("worker_protocol", "Antigravity Worker 未返回有效的任务终态")
            report_dispatch_fault(code)
            if stream_fault.is_set() and code not in PROTOCOL_FAULTS:
                outcome, code = "interrupted_unknown", "lifecycle_unverified"
            root_stop = answer.get("root_stop")
            if isinstance(root_stop, dict) and root_stop.get("conversationId") != root:
                outcome, root_stop = "interrupted_unknown", None
                if code not in PROTOCOL_FAULTS:
                    code = "session_mismatch"
            if code in PROTOCOL_FAULTS:
                outcome = "interrupted_unknown"
            if outcome == "completed":
                selected = answer.get("artifacts", [])
                if selected:
                    store.native_runs.require_completion(lease, scope_fence, root_stop, expected_model)
                remaining = []
                try:
                    if not isinstance(selected, list) or len(selected) > 20:
                        raise ExecutionError("artifact_transfer", "Antigravity 成果清单无效")
                    remaining = [{"source": path} for path in dict.fromkeys(artifact_source(path) for path in selected)]
                except ExecutionError:
                    code = storage.EXPORT_FAILED
                while remaining:
                    service.require_active(context)
                    item = remaining[0]
                    try:
                        exports.append(workspace.export_artifact(item["source"], observed=item))
                    except (ExecutionError, OSError, ValueError, KeyError, TypeError) as exc:
                        code = (storage.DISK_FULL if storage.is_full(exc)
                                or isinstance(exc, ExecutionError) and exc.code == storage.DISK_FULL
                                else storage.EXPORT_FAILED)
                        break
                    remaining.pop(0)
                if code in storage.FAILURES:
                    storage.record(store, context.run_id, code, remaining)
            if outcome == "completed" and not (reply.strip() or exports or code in storage.FAILURES):
                outcome, code = "failed", "empty_output"
            retire(outcome, scope_fence, root_stop=root_stop)
            failure = _rate_limit_details(code, answer) if outcome != "completed" else {}
            return result_for(request, status=outcome, text=reply if outcome == "completed" else "", actual_model=answer.get("actual_model") or "",
                usage=_usage(answer.get("usage")), assets_json=canonical(exports), error_code=code or (outcome if outcome != "completed" else ""),
                **(failure or {"error": (storage.PAUSED_MESSAGE if code in storage.FAILURES else
                                         "" if outcome == "completed" else QUARANTINE_MESSAGE if code in PROTOCOL_FAULTS
                                         else _NATIVE_FAILURE_MESSAGES.get(code, "Antigravity 任务未完成，请查看任务状态"))}))
        except Exception as exc:
            if storage.is_full(exc):
                exc = ExecutionError(storage.DISK_FULL, storage.PAUSED_MESSAGE)
            if not isinstance(exc, ExecutionError):
                logger.exception("Antigravity runtime state could not be processed")
                exc = ExecutionError("interrupted_unknown", "Antigravity 运行状态尚待核对")
            if exc.code in PROTOCOL_FAULTS:
                store.native_runs.report_protocol_fault(lease, exc.code)
                exc = ExecutionError(exc.code, QUARANTINE_MESSAGE)
            if exc.code == storage.DISK_FULL:
                storage.record(store, context.run_id, exc.code)
                exc = ExecutionError(exc.code, storage.PAUSED_MESSAGE)
            outcome = "interrupted_unknown" if dispatched_prompt or (attempted_start and not start_accepted) else "failed"
            if not terminal:
                fence = scope_fence or (_UNKNOWN_PROCESS if attempted_start else _NO_PROCESS)
                if bridge is not None and start_accepted and not dispatched_prompt:
                    try:
                        fence = _fence(bridge.request("run/close", {"lease_id": lease}, timeout=20))
                    except ExecutionError:
                        outcome = "interrupted_unknown"
                try:
                    if not fence.scope_empty:
                        outcome = "interrupted_unknown"
                    retire(outcome, fence)
                except ExecutionError:
                    outcome = "interrupted_unknown"
            return result_for(request, status=outcome, error_code=exc.code, error=str(exc), assets_json=canonical(exports))
        finally:
            with self.lock:
                self.active.pop(lease, None)
            if bridge is not None:
                bridge.close()

    @staticmethod
    def interaction(service, request, handle, params):
        if handle.cancel_requested.is_set():
            return {"outcome": {"outcome": "cancelled"}} if params["kind"] == "permission" else {"action": "cancel"}
        # Durable owner-bound responses are provided by the interaction broker.
        broker = getattr(service, "interactions", None)
        if broker is None:
            return {"outcome": {"outcome": "cancelled"}} if params["kind"] == "permission" else {"action": "cancel"}
        return broker.ask(request, handle, params)
