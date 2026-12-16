"""Keep a separator across listener restarts only while both WeChat windows live."""

from __future__ import annotations

import ctypes
import hashlib
import secrets
import time
from ctypes import wintypes
from datetime import datetime
from functools import lru_cache

from mabowx.core.win32 import get_window_info
from mabowx.logger import wxlog

from .anchors import _has_distinct_anchor_content

_SESSION = "Mabobot.SourceTime.Session.v1"
_STAMP = "Mabobot.SourceTime.Separator.v1"
_PROOF = "Mabobot.SourceTime.Tail.v1"
_MAX_AGE = 600
_FORMAT = "%Y-%m-%d %H:%M:%S"


@lru_cache(maxsize=1)
def _properties():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user.GetPropW.restype = wintypes.HANDLE
    user.SetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]
    user.SetPropW.restype = wintypes.BOOL
    user.RemovePropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user.RemovePropW.restype = wintypes.HANDLE
    return user


def _scope(box, *, create):
    window = box.root
    hwnd = getattr(window, "HWND", None)
    main = getattr(getattr(window, "root", None), "HWND", None)
    pid = getattr(window, "_binding_pid", None)
    if not hwnd or not main or not pid or hwnd != box._cache_hwnd:
        return None
    chat = box._cache_chat_name
    info = get_window_info(hwnd)
    owner = get_window_info(main)
    if (not chat or not info or not owner or info.pid != pid or owner.pid != pid
            or info.title != chat or info.class_name != window._binding_class):
        return None
    api = _properties()
    session = api.GetPropW(main, _SESSION)
    if not session and create:
        session = secrets.randbits(31) or 1
        if not api.SetPropW(main, _SESSION, session):
            return None
    if session:
        return hwnd, (session, pid, main, hwnd, chat, box.group_chat_id)
    return None


def tail_proof(scope, stamp, rows):
    # UIA RuntimeIds are recyclable. Bind them to adjacent row contents and
    # require at least one meaningful label, never just media placeholders.
    if len(rows) != 2 or any(not rid or rid.startswith("rect:") for rid, _ in rows):
        return None
    if rows[0][0] == rows[1][0] or rows[0][1] == rows[1][1]:
        return None
    if not any(_has_distinct_anchor_content(sig) for _, sig in rows):
        return None
    data = repr((scope, stamp, tuple(rows))).encode("utf-8")
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "big") & 0x7fffffffffffffff


def matches(scope, stamp, proof, snapshot, now):
    """Require one unambiguous overlap and the original, unextended separator age."""
    if not proof or not 0 <= now - stamp <= _MAX_AGE:
        return False
    return sum(tail_proof(scope, stamp, pair) == proof for pair in zip(snapshot, snapshot[1:])) == 1


def remember(box):
    if not box._last_raw_time:
        return
    try:
        stamp = int(datetime.strptime(box._last_time, _FORMAT).timestamp()) if box._last_time else 0
        fresh = 0 <= time.time() - stamp <= _MAX_AGE
        binding = _scope(box, create=fresh)
        if not binding:
            return
        hwnd, scope = binding
        api = _properties()
        # Never carry a previous clock across an invalid or stale separator.
        if not fresh:
            api.RemovePropW(hwnd, _PROOF)
            api.RemovePropW(hwnd, _STAMP)
            return
        proof = tail_proof(scope, stamp, box._visible_control_snapshot[-2:])
        # The digest includes the timestamp, so a torn update cannot match.
        if api.SetPropW(hwnd, _STAMP, stamp) and proof:
            api.SetPropW(hwnd, _PROOF, proof)
    except (OSError, ValueError, OverflowError, AttributeError, ctypes.ArgumentError):
        wxlog.debug("监听时间缓存写入失败", exc_info=True)


def restore(box):
    try:
        binding = _scope(box, create=False)
        if not binding:
            return False
        hwnd, scope = binding
        api = _properties()
        stamp = api.GetPropW(hwnd, _STAMP) or 0
        proof = api.GetPropW(hwnd, _PROOF)
        if not matches(scope, stamp, proof, box._visible_control_snapshot, time.time()):
            return False
        stamp_time = datetime.fromtimestamp(stamp)
        box._last_time = stamp_time.strftime(_FORMAT)
        box._last_raw_time = stamp_time.strftime("%H:%M")
        return True
    except (OSError, ValueError, OverflowError, AttributeError, ctypes.ArgumentError):
        wxlog.debug("监听时间缓存读取失败", exc_info=True)
        return False
