"""Authenticate the dedicated WeChat listener's inbound message payload."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time


KEY_ENV = "MABOBOT_WECHAT_INGRESS_KEY"
TIME_HEADER = "X-Mabobot-WeChat-Time"
SIGNATURE_HEADER = "X-Mabobot-WeChat-Signature"
MAX_CLOCK_SKEW = 60
_process_key = b""


def _signature(key, timestamp, payload):
    message = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    frame = f"mabobot.wechat.ingress.v1\n{timestamp}\n{message}".encode("utf-8")
    return hmac.new(key, frame, hashlib.sha256).hexdigest()


def load_process_key():
    global _process_key
    value = os.environ.pop(KEY_ENV, "")
    if len(value) >= 32:
        _process_key = value.encode("utf-8")


def sign_message(payload, *, now=None):
    key = _process_key
    if not key:
        return {}
    timestamp = str(int(time.time() if now is None else now))
    return {TIME_HEADER: timestamp, SIGNATURE_HEADER: _signature(key, timestamp, payload)}


def authenticate_message(payload, headers, *, now=None):
    key = _process_key
    timestamp = headers.get(TIME_HEADER, "")
    signature = headers.get(SIGNATURE_HEADER, "")
    if not key or len(timestamp) != 10 or not timestamp.isascii() or not timestamp.isdecimal() or len(signature) != 64:
        return False
    if abs((time.time() if now is None else now) - int(timestamp)) > MAX_CLOCK_SKEW:
        return False
    try:
        return hmac.compare_digest(signature, _signature(key, timestamp, payload))
    except (TypeError, ValueError, UnicodeError, OverflowError):
        return False
