"""Account for each Gemini final-reply attempt in the existing LLM console."""
from datetime import datetime
import logging
from uuid import uuid4

from app.services.llm_pricing import normalize_usage, price_usage, raw_usage
from app.services.llm_usage_context import resolve_usage_subject

logger = logging.getLogger(__name__)
CALL_TYPE = "gemini_final_reply"
ERRORS = {
    "invalid_request": "Gemini API 拒绝了请求参数",
    "unauthorized": "Gemini API Key 认证失败",
    "permission_denied": "Gemini API 项目权限不足",
    "model_not_found": "Gemini API 模型不可用",
    "timeout": "Gemini 调用超时",
    "rate_limited": "Gemini API 限流或额度不足",
    "connection_error": "Gemini 服务连接失败",
    "invalid_response": "Gemini 回复未通过微信输出校验",
    "incomplete_response": "Gemini 未返回完整回复",
    "upstream_error": "Gemini 调用失败",
}


def record(request, *, prompt, text, model, source, label, logical_id, result, duration, error_code, system_instruction="", billing_mode="auto", reply_turn_id=None, call_type=CALL_TYPE):
    from app.services.llm_manager import get_llm_manager

    request_id = uuid4().hex
    cli = source == "agy_cli"
    actual = result.get("model") or model
    raw = raw_usage(result.get("usage"))
    provider = "antigravity" if cli else "gemini"
    usage = normalize_usage(raw, provider) if raw else {}
    if "cached_tokens" in usage and usage.get("prompt_tokens") and usage["cached_tokens"] <= usage["prompt_tokens"]:
        usage["cache_miss_tokens"] = usage["prompt_tokens"] - usage["cached_tokens"]
        usage["cache_hit_rate"] = round(usage["cached_tokens"] / usage["prompt_tokens"], 6)
    subject = {"chat_name": request.chat_name}
    if cli:
        pricing = {"amount": None, "currency": None, "status": "unknown", "reason": "subscription_usage",
                   "snapshot": {"source": "google_ai_pro"}}
    else:
        from app.utils.network_env import get_litellm
        litellm = get_litellm()
        from importlib.metadata import version

        pricing = price_usage({"provider": "gemini", "model": f"gemini/{actual}",
                               "api_base": "https://generativelanguage.googleapis.com/v1beta",
                               "billing_mode": billing_mode},
                              actual, usage, at=datetime.now().astimezone(), catalog=litellm.model_cost,
                              catalog_version=version("litellm"))
        if billing_mode != "free":
            if (result.get("grounding_enabled")
                    and "google_search_fee_included" not in pricing.get("notes", [])
                    and usage.get("google_search_queries") is None):
                pricing.setdefault("notes", []).append("google_search_fee_excluded")
            if pricing["status"] == "estimated":
                pricing.setdefault("notes", []).append("standard_paid_rate")

    manager = get_llm_manager()
    try:
        manager.usage_service.record(task=f"assistant.{call_type}", subject=resolve_usage_subject(subject),
            model=actual, success=not error_code, usage=usage, raw=raw, duration=duration, pricing=pricing,
            request_id=request_id, logical_id=logical_id, provider_request_id=result.get("response_id"),
            connection={"id": label, "provider": provider, "source": source}, scope="request",
            reply_turn_id=reply_turn_id)
    except Exception:
        logger.warning("Could not record Gemini reply usage")
    try:
        recorded_messages = (
            [{"role": "system", "content": system_instruction}, {"role": "user", "content": prompt}]
            if isinstance(system_instruction, str) and system_instruction.strip()
            else [{"role": "user", "content": prompt}]
        )
        manager._record_call_history("assistant", call_type, model, recorded_messages, text,
            duration, actual, usage.get("total_tokens"), not error_code, error=("策划结果未通过校验" if call_type == "advisor_plan" and error_code == "invalid_response"
                else ERRORS.get(error_code, "Gemini 调用失败" if error_code else "")),
            token_usage=usage, metadata={**subject, "role_name": getattr(request, "role_name", ""), "trace_id": request_id,
                "history_mode": getattr(request, "history_mode", "summary"), "_usage_capture": getattr(request, "usage_capture", None),
                "engine": provider, "profile_id": label, "pricing": pricing})
    except Exception:
        logger.warning("Could not record Gemini reply call history")
