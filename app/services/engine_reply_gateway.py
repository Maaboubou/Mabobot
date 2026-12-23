"""Engine-neutral assistant boundary, retaining the Codex-only compatibility API."""
from __future__ import annotations

import copy
from dataclasses import asdict, replace
import json
import time

from app.services.assistant_reply_gateway import CodexReplyGateway, CodexReplyResult, AssistantReplyError
from app.services import gemini_final_reply
from app.services.engine_routing import background_chat_engine
from app.services.execution_contracts import ExecutionError, InputEnvelope, canonical, digest


def assistant_engine(chat_id):
    from app.services.engine_calls import routing_enabled
    if not routing_enabled():
        return "codex"
    from app.services.execution_service import get_execution_service
    _, config = get_execution_service().config.read()
    override = config["chats"].get("wechat:" + str(chat_id), {}).get("engine", "inherit")
    return config["default_engine"] if override == "inherit" else override


def legacy_reply_profile(configured_profile, *, chat_id=None):
    from app.services.engine_calls import routing_enabled
    if routing_enabled():
        # Keep inheritance unresolved until admission freezes the selected
        # Profile. The historic field name can now carry either engine.
        return str(configured_profile or "")
    if chat_id is None:
        from app.services.execution_authority import current_admission_source
        source = current_admission_source()
        chat_id = source.chat_id if source else None
    if chat_id is not None and assistant_engine(chat_id) == "opencode":
        return str(configured_profile or "")
    from app.services.codex_profile_service import CodexProfileService
    return CodexProfileService.resolve_assistant_profile_id(configured_profile)


def _assistant_selection(config, source, native_profile_id, chat_id):
    chat = config["chats"].get(chat_id, {})
    if source.engine != "follow":
        engine = source.engine
    elif source.source_kind == "scheduled":
        engine = background_chat_engine(chat)
    else:
        engine = chat.get("engine", "inherit")
    if engine == "inherit":
        engine = config["default_engine"]
    explicit = source.profile_id or native_profile_id
    profile = config["profiles"].get(explicit)
    return chat, engine, explicit, profile


def _antigravity_chat_selected(chat, profile_id, options):
    return options.get("owner_chat_id") is not None or (
        chat.get("engine") == "antigravity" and chat.get("profiles", {}).get("antigravity") == profile_id)


def selects_antigravity(native_profile_id):
    from app.services.antigravity_input import owner_reference
    from app.services.engine_calls import routing_enabled
    from app.services.execution_authority import current_admission_source
    from app.services.execution_service import get_execution_service

    source = current_admission_source()
    if source is None or source.wechat_input is None or not routing_enabled():
        return False
    _, config = get_execution_service().config.read()
    chat, engine, explicit, profile = _assistant_selection(config, source, native_profile_id, f"wechat:{source.chat_id}")
    profile_id = explicit
    if not profile_id and engine == "antigravity":
        profile_id = chat.get("profiles", {}).get(engine)
        profile = config["profiles"].get(profile_id)
    if not profile or profile["engine"] != "antigravity":
        return False
    options = profile["runtime_options"]
    return _antigravity_chat_selected(chat, profile_id, options) and bool(owner_reference(source, options))


def begin_assistant_task(*, role_signature="", native_profile_id="", timeout=600, delivery=True, native_only=False):
    from app.services.engine_calls import routing_enabled, _admissions
    if not routing_enabled():
        return None
    from app.services.execution_service import get_execution_service
    from app.services.execution_authority import make_context, current_admission_source
    from app.services.engine_tools import allowed_tools
    service = get_execution_service()
    admissions = _admissions.get()
    if admissions is not None and ("assistant", "chat") in admissions:
        return admissions[("assistant", "chat")]
    context = make_context("assistant", "chat", timeout=timeout, delivery=delivery)
    revision, config = service.config.read()
    source = current_admission_source()
    chat, engine, explicit_profile, profile = _assistant_selection(config, source, native_profile_id, context.source_chat_id)
    if source.source_kind == "scheduled" and (engine == "antigravity" or profile and profile["engine"] == "antigravity"):
        raise AssistantReplyError("宿主计划任务仅支持 Codex 或 OpenCode Profile")
    if explicit_profile:
        if native_only and (not profile or profile["engine"] != "antigravity"):
            return None
        if not profile or profile["engine"] == "codex":
            from app.services.ai_profile_service import register_codex_profile
            register_codex_profile(service, explicit_profile)
            revision, config = service.config.read()
        profile = config["profiles"][explicit_profile]
        if source.engine not in {"follow", profile["engine"]}:
            raise AssistantReplyError("指定的 Profile 与执行引擎不一致")
        engine = profile["engine"]
    profile_id = explicit_profile or chat.get("profiles", {}).get(engine) or config["defaults"].get(engine)
    profile = config["profiles"].get(profile_id)
    if native_only and engine != "antigravity":
        return None
    if not profile:
        raise AssistantReplyError("所选聊天引擎尚未配置可用 Profile")
    if engine == "antigravity":
        from app.services.antigravity_input import grant
        from app.services.antigravity_tools import configured_tools
        options = profile.get("runtime_options", {})
        if not _antigravity_chat_selected(chat, profile_id, options):
            raise ExecutionError("owner_required", "请先在该微信私聊的聊天设置中选择 Antigravity Profile")
        context = grant(source, context, options)
        model = {"kind": "subscription", "model": profile["model"]}
        if profile.get("reasoning_effort"):
            model["reasoning_effort"] = profile["reasoning_effort"]
        route = service.config.resolve(chat_id=context.source_chat_id, component="assistant", task_type="chat",
            models={"assistant_default": model}, mapping={"primary": "assistant_default", "mode": "tools"},
            tools=sorted(configured_tools(options)),
            revision=revision, engine_override=engine, profile_override=profile_id)
        run_id, _ = service.admit(context, route)
        if admissions is not None:
            admissions[("assistant", "chat")] = run_id
        return run_id

    if callable(role_signature):
        role_signature = role_signature()
    models = {"assistant_default": {"kind": "subscription", "model": profile["model"],
                                   "reasoning_effort": profile.get("reasoning_effort") or "high"}}
    # Frozen image account comes from the original image choice, not engine.
    from app.services.image_generation_config import resolve_policy
    from app.services.image_generation_facade import freeze_image_policy
    from app.services.execution_authority import chat_name
    image_profile = chat.get("image_profile_id") or (native_profile_id if engine == "codex" else "")
    if not image_profile:
        from app.services.codex_profile_service import CodexProfileService
        image_profile = CodexProfileService.default_profile_id()
    image_policy = freeze_image_policy(resolve_policy(chat_name=chat_name(context)), native_profile_id=image_profile)
    route = service.config.resolve(chat_id=context.source_chat_id, component="assistant", task_type="chat",
        models=models, mapping={"primary": "assistant_default", "mode": "tools"},
        tools=allowed_tools(context, engine=engine), role_signature=role_signature, image_policy=image_policy, revision=revision,
        engine_override=engine, profile_override=profile_id)
    # Existing explicit Codex Profile bindings still win when no engine-chat
    # override exists. This does not affect ordinary API/plugin cards.
    if route.candidates[0].profile_id != profile_id:
        candidate = replace(route.candidates[0], profile_id=profile_id, generation=str(profile["generation"]),
                            auth_ref=profile["auth_ref"], account_key=profile["account_key"])
        route = replace(route, candidates=(candidate,))
    if engine == "codex":
        # Existing Codex tool calls keep their validated legacy contract. This
        # is not a declaration that Codex meets strict direct-generation rules.
        route = replace(route, mode="legacy")
    run_id, _ = service.admit(context, route)
    if admissions is not None:
        admissions[("assistant", "chat")] = run_id
    return run_id


def transfer_assistant_admission(run_id):
    """Give a detached assistant task responsibility for its unused reservation."""
    from app.services.engine_calls import _admissions

    admissions = _admissions.get()
    key = ("assistant", "chat")
    if admissions is not None and admissions.get(key) == run_id:
        del admissions[key]


def _build_codex_fallback_payload(*, model, profile_id, chat_name, system_instruction, user_prompt, schema, timeout):
    payload = {
        "messages": [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": user_prompt},
        ],
        "output_schema": schema,
        "timeout": max(1, int(timeout)),
        "codex_text_only": True,
        "codex_disable_dynamic_tools": True,
        "codex_web_search": "disabled",
        "codex_online_research": False,
        "codex_sandbox": "read-only",
        "codex_isolated_workdir": True,
        "mabobot_history_enabled": False,
        "mabobot_allow_image_input": False,
        "codex_source_chat_name": chat_name,
        "reasoning_effort": "low",
    }
    if model:
        payload["model"] = model
    if profile_id:
        payload["codex_runtime_profile"] = profile_id
    return payload


def _extract_codex_fallback_text(response):
    if not isinstance(response, dict):
        return ""
    message = ((response.get("choices") or [{}])[0].get("message") or {})
    return str(message.get("content") or "").strip()


def _routed_codex_fallback(service, route, request):
    from app.services.execution_runtime import RuntimeRegistry
    if not isinstance(getattr(service, "runtimes", None), RuntimeRegistry):
        return None
    candidates = getattr(route, "candidates", None) or ()
    if not candidates or getattr(candidates[0], "engine", "") != "codex":
        return None
    candidate = candidates[0]
    key = (candidate.engine, candidate.profile_id, candidate.generation)

    def _run(*, system_instruction, user_prompt, schema, timeout):
        with service.runtimes.acquire(key) as lease:
            adapter = lease.runtime
            adapter._start_agent()
            payload = _build_codex_fallback_payload(
                model=candidate.model,
                profile_id=candidate.profile_id,
                chat_name=request.chat_name,
                system_instruction=system_instruction,
                user_prompt=user_prompt,
                schema=schema,
                timeout=timeout,
            )
            response = adapter.runtime.run(payload, profile_name="batch", allow_exec_fallback=False)
            return _extract_codex_fallback_text(response)

    return _run


class AssistantReplyGateway(CodexReplyGateway):
    def _legacy_codex_fallback(self, request, result):
        from app.services.agent_runtime import CodexAgentRuntime
        runtime = self._runtime
        profile_id = request.codex_profile_id
        model = result.model
        if runtime is None:
            try:
                runtime, profile = self._resolve_runtime(request)
                if not model and isinstance(profile, dict):
                    model = str(profile.get("model") or "")
            except Exception:
                return None
        if not isinstance(runtime, CodexAgentRuntime):
            return None

        def _run(*, system_instruction, user_prompt, schema, timeout):
            payload = _build_codex_fallback_payload(
                model=model,
                profile_id=profile_id,
                chat_name=request.chat_name,
                system_instruction=system_instruction,
                user_prompt=user_prompt,
                schema=schema,
                timeout=timeout,
            )
            response = runtime.run(payload, profile_name="batch", allow_exec_fallback=False)
            return _extract_codex_fallback_text(response)

        return _run

    def _legacy_reply(self, request):
        config = gemini_final_reply.selected(request)
        if not config:
            return super().reply(request)
        result = super().reply(gemini_final_reply.execution_request(request))
        codex_fallback = self._legacy_codex_fallback(request, result)
        reply = gemini_final_reply.compose(
            config,
            request,
            result.text,
            result.attachments,
            result.raw_response.get("codex_job_id"),
            codex_fallback=codex_fallback,
        )
        text = reply.text
        raw = {**result.raw_response, "choices": [{"message": {"content": text}}]}
        from app.assistant.task_supervisor import current_task
        task = current_task(request.chat_name)
        if task:
            task.completed_result({**raw, "attachments": result.attachments, "gemini_final": True})
        return replace(result, text=text, raw_response=raw, at_users=reply.at_users)

    def reply(self, request):
        from app.services.engine_calls import routing_enabled
        if not routing_enabled():
            return self._legacy_reply(request)
        from app.services.execution_service import get_execution_service
        from app.services.execution_authority import current_admission_source
        source = current_admission_source()
        if source is None:
            # The old Codex-specific programmatic gateway keeps its original
            # semantics until its caller supplies a trusted admission source.
            return self._legacy_reply(request)
        started = time.monotonic()
        rules = "\n\n".join(str(m.get("content") or "") for m in request.messages if m.get("role") in {"system", "developer"})
        run_id = begin_assistant_task(role_signature=digest([request.role_name, rules]),
            native_profile_id=request.codex_profile_id, timeout=request.timeout_seconds or 600,
            delivery=request.reply_delivery)
        # A route can first become available inside the reply gateway. Link
        # before validation or dispatch, including runs that will be skipped.
        from app.assistant.task_supervisor import current_task
        task = current_task()
        if task is not None and task.chat == request.chat_name and source.source_kind != "scheduled":
            task.link_admission(run_id)
        service = get_execution_service()
        mention_delivery = request.reply_delivery and (
            request.usage_call_type == "scheduled"
            or (request.usage_call_type == "chat" and request.is_group_chat)
        )
        engine = ""
        route = None
        author = gemini_final_reply.selected(request)
        if request.input_files or mention_delivery or author:
            _, route = service.store.contracts(run_id)
            engine = route.candidates[0].engine
        author_request = request
        if engine != "codex":
            author = None
        if author:
            request = gemini_final_reply.execution_request(request)
            rules = "\n\n".join(str(m.get("content") or "") for m in request.messages if m.get("role") in {"system", "developer"})
        data = [copy.deepcopy(m) for m in request.messages if m.get("role") not in {"system", "developer"}]
        if request.input_files:
            # Text-only OpenCode evidence must not silently discard attachments.
            if engine == "opencode":
                raise AssistantReplyError("此 OpenCode Profile 的图片输入尚未验证")
        # Preserve multimodal and history settings across the durable routing
        # boundary. Inline image parts are not file assets.
        reply_options = {
            # Native base composition identifies the persona by message name.
            # Keep structured instructions alongside the engine-neutral text.
            "instruction_messages": [copy.deepcopy(m) for m in request.messages
                                     if m.get("role") in {"system", "developer"}],
            "mabobot_allow_image_input": request.allow_image_input,
            "mabobot_history_enabled": request.history_enabled,
            "mabobot_history_request_id": request.history_request_id,
            "mabobot_history_max_calls": request.history_max_calls,
            "mabobot_history_max_bytes": request.history_max_bytes,
            "mabobot_incremental_context": request.incremental_context,
            "mabobot_fresh_context": request.fresh_context,
        }
        if author:
            reply_options["mabobot_execution_handoff"] = True
        reasoning_summary = str(request.reasoning_summary or "").strip().lower()
        if reasoning_summary in {"none", "auto", "concise", "detailed"}:
            reply_options["codex_reasoning_summary"] = reasoning_summary
        if request.output_schema is not None:
            reply_options["output_schema"] = request.output_schema
        from app.services.codex_mention_tool import INSTRUCTIONS, MentionPlan, mention_context, normalize_members
        mention_plan = None
        if mention_delivery and engine == "codex" and not request.execution_handoff:
            destination = request.delivery_chat_name or request.chat_name
            mention_plan = MentionPlan(request.chat_name, normalize_members(request.initial_at_users),
                                       delivery_chat=destination)
            reply_options["instruction_messages"].append({"role": "system", "content":
                INSTRUCTIONS + "\n本轮回复的实际接收聊天：" + destination + "。@ 成员应属于这个接收聊天。"})
        with mention_context(mention_plan):
            envelope = InputEnvelope(rules, canonical(data), canonical(list(request.input_files)),
                reply_options_json=canonical(reply_options))
            result = service.execute(run_id, envelope)
            if task and getattr(getattr(task, "engine_handle", None), "creation_wait", None):
                from app.services.creation.continuation import continue_creation
                run_id, result = continue_creation(service, task, run_id, envelope, result)
        if result.status not in {"completed", "skipped"} or service.store.get(run_id)["cancel_requested"]:
            raise AssistantReplyError(result.error or "本轮任务已取消或未完成", error_code=result.error_code)
        assets = json.loads(result.assets_json)
        codex_fallback = _routed_codex_fallback(service, route, author_request) if author else None
        authored_reply = (
            gemini_final_reply.compose(
                author,
                author_request,
                result.text,
                assets,
                result.codex_job_id,
                codex_fallback=codex_fallback,
                reply_turn_id=run_id,
            )
            if author
            else None
        )
        text = authored_reply.text if authored_reply is not None else result.text
        handle = getattr(task, "engine_handle", None)
        delivery = getattr(handle, "creation_delivery", None)
        if delivery is not None and handle.context.run_id == run_id:
            text = delivery.reply(text, bool(author_request.output_schema))
        raw = {"execution": asdict(result), "model": result.actual_model, "usage": json.loads(result.usage_json),
               "_mabobot_files": assets, "choices": [{"message": {"content": text}}]}
        if task:
            task.completed_result({**raw, "attachments": assets, "gemini_final": True} if author else raw)
        if isinstance(request.usage_capture, list):
            request.usage_capture.append(raw)
        if authored_reply is not None:
            at_users = authored_reply.at_users
        elif mention_plan is not None and result.engine == "codex":
            at_users = mention_plan.users
        else:
            at_users = tuple(json.loads(result.structured_json).get("at_users", ())) if result.structured_json.startswith("{") else ()
        return CodexReplyResult(text, assets, json.loads(result.usage_json) or {}, result.actual_model,
            result.engine, time.monotonic() - started, raw, at_users)


def execute_owner_reply(run_id):
    from app.services.antigravity_input import envelope
    from app.services.antigravity_storage import FAILURES
    from app.services.execution_authority import current_admission_source
    from app.services.execution_service import get_execution_service
    service = get_execution_service()
    context, route = service.store.contracts(run_id)
    candidate = route.candidates[0]
    if candidate.engine != "antigravity":
        raise ExecutionError("route_conflict", "此任务的执行引擎不是 Antigravity")
    frozen_input = envelope(current_admission_source(), context, json.loads(candidate.profile_config_json))
    result = service.execute(run_id, frozen_input)
    if result.status != "completed" or result.error_code in FAILURES or service.store.get(run_id)["cancel_requested"]:
        raise AssistantReplyError(result.error or "Antigravity 任务未完成", error_code=result.error_code)
    return result
