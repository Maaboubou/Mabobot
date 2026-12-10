"""Extract Gemini diagnostics for logs in both the app and the WSL helper."""

import json
import re


MAX_ERROR_BODY_BYTES = 32 * 1024
_ERROR_FIELDS = {
    "error", "errors", "code", "status", "type", "message", "details", "reason", "domain", "@type",
    "metadata", "service", "method", "quota_limit", "quota_metric", "quota_limit_value", "retryDelay",
    "fieldViolations", "violations", "field", "description", "quotaMetric", "quotaId", "quotaValue",
    "finishReason", "finishMessage", "blockReason", "blockReasonMessage", "promptFeedback",
}
_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:\-]{1,200}")
_CREDENTIAL = re.compile(
    r"(?i)(\b(?:api[_ -]?key|x-goog-api-key|authorization|access[_-]?token|refresh[_-]?token|password|secret)"
    r"[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)[^\s\"',;}&\]]+"
    r"|\b(?:AIza[0-9A-Za-z_-]{20,}|AQ\.[0-9A-Za-z._-]{16,})\b"
    r"|\bbearer\s+[0-9A-Za-z._~+/=-]{6,}"
)
_URL = re.compile(r"https?://[^\s<>\"'()]+", re.IGNORECASE)
_MEDIA_DATA = re.compile(r"(?:data:[^\s,\"']+;base64,)?[A-Za-z0-9+/_-]{128,}={0,2}")


def gemini_error_details(payload, *, http_status=None, headers=None, private=()):
    """Keep provider error fields, excluding request inputs, output and raw response bodies."""
    private_text = sorted({text for value in private if isinstance(value, str) and value
                           for text in (value, json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(value)[1:-1])},
                          key=len, reverse=True)

    def strip_private(value):
        for secret in private_text:
            value = value.replace(secret, "[redacted]")
        return value

    def clean(value, depth=0):
        if depth > 6:
            return None
        if isinstance(value, dict):
            return {key: clean(item, depth + 1) for key, item in value.items() if key in _ERROR_FIELDS}
        if isinstance(value, list):
            return [clean(item, depth + 1) for item in value[:8]]
        if isinstance(value, str):
            value = _URL.sub(lambda match: re.split(r"[?#]", match[0], maxsplit=1)[0]
                             if "@" not in match[0].split("/", 3)[2] else "[redacted URL]", strip_private(value))
            value = _CREDENTIAL.sub(lambda match: (match[1] or "") + "[redacted]", value)
            value = _MEDIA_DATA.sub("[redacted media]", value)
            return value if len(value) <= 2048 else value[:2048] + "…"
        return value if type(value) in (int, float, bool) else None

    def request_id(value):
        return value if isinstance(value, str) and _REQUEST_ID.fullmatch(value) and clean(value) == value else None

    body = payload if isinstance(payload, dict) else {}
    candidate = body.get("candidates")
    error = {key: item for key, item in body.items() if key in _ERROR_FIELDS and key != "status"}
    if isinstance(candidate, list) and candidate and isinstance(candidate[0], dict):
        error.update({key: candidate[0][key] for key in ("finishReason", "finishMessage") if key in candidate[0]})
    details = {
        "http_status": http_status if type(http_status) is int else None,
        "provider_status": clean(body.get("status")) if isinstance(body.get("status"), str) else None,
        "provider_request_id": request_id(body.get("id") or body.get("responseId")),
        "provider_http_request_id": request_id(headers.get("x-goog-request-id") or headers.get("x-request-id")) if headers else None,
        "provider_error": clean(error),
    }
    return {key: value for key, value in details.items() if value is not None and value != {}}
