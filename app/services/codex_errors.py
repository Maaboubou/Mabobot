"""Operator diagnostics for Codex. Never forward these messages to WeChat."""
import re

from app.services.codex_direct import _is_rpc_auth_error, _sanitize_rpc_error_message


class CodexLoginRequired(ValueError):
    error_code = "authentication_failed"


def check_login(profile):
    if profile and profile.get("auth_type") == "chatgpt" and profile.get("auth_configured") is False:
        raise CodexLoginRequired("Codex Profile 尚未完成登录，请重新登录")


def safe_detail(value):
    text = re.sub(r"""(?i)(\b(?:password|passwd|secret|auth[_-]?token|token|cookie)\b["']?\s*[:=]\s*).*""",
                  r"\1[redacted]", str(value or ""))
    return _sanitize_rpc_error_message(text, max_len=1000)


def rpc_detail(error):
    # Keep structured provider codes when the top-level message is generic.
    fields = [error.get(key) for key in ("message", "code", "codexErrorInfo", "additionalDetails")]
    data = error.get("data")
    if isinstance(data, dict):
        fields.extend(data.get(key) for key in ("message", "code", "statusCode"))
    return safe_detail(" · ".join(str(field) for field in fields if field) or "Codex turn failed")


def diagnose(value):
    raw = safe_detail(value)
    if re.search(r"refresh[_ -]token[_ -](?:reused|expired|revoked|invalid)|could not be refreshed|"
                 r"(?:failed to refresh|error refreshing) (?:the |your )?(?:access |auth )?token|"
                 r"token refresh failed|刷新令牌失效", raw, re.I):
        code, label = "authentication_failed", "Codex 登录凭证刷新失败，请重新登录"
    elif _is_rpc_auth_error("account/read", raw) or re.search(
            r"token (?:has been |was )?invalidated|auth(?:entication)?[_ ]required|authentication[_ ]failed|requires? (?:a )?login|please (?:log|sign) in|"
            r"尚未完成登录|未登录|登录(?:凭据|凭证|状态)?(?:已)?(?:过期|失效)|需要重新登录", raw, re.I):
        code, label = "authentication_failed", "Codex 登录认证失败，请检查登录状态"
    elif re.search(r"usageLimitExceeded|usage[_ ]limit[_ ](?:reached|exceeded)|hit your usage limit|insufficient_quota|"
                   r"quota[_ ]exceeded|out of credits", raw, re.I):
        code, label = "quota_exceeded", "Codex 可用额度已耗尽"
    elif re.search(r"\b429\b|rate[_ ]limit(?:ed|[_ ]exceeded)|too many requests", raw, re.I):
        code, label = "rate_limited", "Codex 请求过于频繁，请稍后重试"
    else:
        return "", raw
    return code, f"{label}（{raw}）"
