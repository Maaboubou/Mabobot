"""Discover media previews and track ownership through cleanup and recovery."""

from __future__ import annotations

import os
import time
from typing import Callable

from mabowx.core import uia
from mabowx.core.locks import check_emergency_stop, current_ui_deadline, deadline_after, poll_wait
from mabowx.core.win32 import (
    enum_windows_by_pid, force_foreground, get_foreground_window, get_window_info,
    is_window, post_close_message,
)
from mabowx.logger import wxlog

from .identity import MediaIdentityError
from .media_diagnostics import media_event


def _preview_identity_is_safe(control, hwnd: int, expected_pid: int | None) -> bool:
    """Verify that a control is still the exact preview window we opened."""
    try:
        actual_hwnd = int(getattr(control, "NativeWindowHandle", 0) or 0)
        actual_pid = int(getattr(control, "ProcessId", 0) or 0)
        return bool(
            hwnd
            and actual_hwnd == hwnd
            and str(getattr(control, "ClassName", "") or "")
            == "mmui::PreviewWindow"
            and (not expected_pid or actual_pid == int(expected_pid))
        )
    except Exception:
        return False


def close_preview_window_safely(
    preview,
    expected_pid: int | None = None,
    wait_timeout: float = 2.0,
) -> bool:
    """Close only the captured media preview HWND.

    A targeted ``WM_CLOSE`` is attempted first.  ``Ctrl+W`` is allowed only if
    that exact HWND is still alive, can be rebound with the same class/PID, and
    is confirmed as the foreground window.  This prevents a delayed cleanup
    from ever closing a chat, the main WeChat window, or an unrelated browser.
    """
    try:
        hwnd = int(getattr(preview, "NativeWindowHandle", 0) or 0)
    except Exception:
        return False
    if not _preview_identity_is_safe(preview, hwnd, expected_pid):
        wxlog.warning("引用媒体预览窗口身份校验失败，已取消关闭")
        return False

    info = get_window_info(hwnd)
    if info is None or (expected_pid and info.pid != expected_pid):
        return False
    # UIA exposes mmui::PreviewWindow, while Win32 exposes Qt*WindowIcon.
    # The native class is permitted only after the exact UIA/PID/HWND proof.
    if not info.visible:
        media_event("preview_cleanup", route="already_hidden", hwnd=hwnd, outcome="closed")
        return True
    started = time.monotonic()
    native_posted = post_close_message(hwnd, {info.class_name})
    media_event("preview_cleanup", route="wm_close", hwnd=hwnd,
                native_class=info.class_name, posted=native_posted)
    if native_posted:
        deadline = deadline_after(wait_timeout)
        while time.monotonic() < deadline:
            check_emergency_stop()
            current_info = get_window_info(hwnd)
            if not is_window(hwnd) or (current_info and not current_info.visible):
                media_event("preview_cleanup", route="wm_close", hwnd=hwnd,
                            outcome="closed", close_ms=round((time.monotonic() - started) * 1000))
                return True
            poll_wait(deadline, 0.08)
    if not is_window(hwnd):
        return True

    outer_deadline = current_ui_deadline()
    if outer_deadline is not None and time.monotonic() >= outer_deadline:
        return False

    # WM_CLOSE did not destroy the preview. Rebind and re-check identity before
    # the keyboard fallback; never send Ctrl+W to whichever window is current.
    try:
        current = uia.control_from_handle(hwnd)
    except Exception as exc:
        wxlog.warning(f"引用媒体预览窗口重新绑定失败，已取消 Ctrl+W: {exc}")
        return False
    if not _preview_identity_is_safe(current, hwnd, expected_pid):
        wxlog.warning("引用媒体预览窗口身份已变化，已取消 Ctrl+W")
        return False
    if not force_foreground(hwnd) or get_foreground_window() != hwnd:
        wxlog.warning("引用媒体预览窗口无法确认前台身份，已取消 Ctrl+W")
        return False
    try:
        check_emergency_stop()
        current.SendKeys(
            "{Ctrl}w", waitTime=max(0.0, deadline_after(0.5, outer_deadline) - time.monotonic()),
        )
    except Exception as exc:
        wxlog.warning(f"引用媒体预览窗口 Ctrl+W 关闭失败: {exc}")
        return False

    deadline = deadline_after(max(0.5, wait_timeout))
    while time.monotonic() < deadline:
        check_emergency_stop()
        current_info = get_window_info(hwnd)
        if not is_window(hwnd) or (current_info and not current_info.visible):
            media_event("preview_cleanup", route="ctrl_w", hwnd=hwnd, outcome="closed")
            return True
        poll_wait(deadline, 0.08)
    return not is_window(hwnd)


# The window property outlives the bot, but disappears when Windows destroys
# the preview. A different window that reuses the HWND has no such property.
_owned_media_previews: dict[int, dict] = {}
_preview_property = "Mabobot.MediaPreview.OwnerPid.v1"


def _preview_marker(hwnd, value=None):
    """An OS window property disappears on destruction, even if HWND is reused."""
    try:
        import ctypes
        from ctypes import wintypes
        api = ctypes.windll.user32
        if value is None:
            api.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
            api.GetPropW.restype = wintypes.HANDLE
            return int(api.GetPropW(hwnd, _preview_property) or 0)
        if value == 0:
            api.RemovePropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
            api.RemovePropW.restype = wintypes.HANDLE
            return int(api.RemovePropW(hwnd, _preview_property) or 0)
        api.SetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]
        api.SetPropW.restype = wintypes.BOOL
        return bool(api.SetPropW(hwnd, _preview_property, value))
    except Exception:
        return 0


def _preview_fingerprint(control):
    try:
        return (int(control.NativeWindowHandle), int(control.ProcessId),
                str(control.ClassName), tuple(control.GetRuntimeId()))
    except Exception:
        return None


def _remember_preview(control):
    fingerprint = _preview_fingerprint(control)
    owner_pid = os.getpid()
    if fingerprint and _preview_marker(fingerprint[0], owner_pid):
        _owned_media_previews[fingerprint[0]] = {
            "fingerprint": fingerprint, "active": True, "retry_at": 0.0,
            "owner_pid": owner_pid,
        }


def _owner_has_exited(owner_pid):
    try:
        import psutil
        return not psutil.pid_exists(owner_pid)
    except (ImportError, OSError, OverflowError, ValueError):
        return False


def _release_preview(control, pid):
    hwnd = int(getattr(control, "NativeWindowHandle", 0) or 0)
    lease = _owned_media_previews.get(hwnd)
    if lease and _preview_marker(hwnd) != lease["owner_pid"]:
        _owned_media_previews.pop(hwnd, None)
        return not is_window(hwnd)
    try:
        closed = close_preview_window_safely(control, expected_pid=pid)
    except Exception as exc:
        closed = False
        media_event("preview_cleanup", level="warning", hwnd=hwnd, error=str(exc)[:240])
    if closed:
        _preview_marker(hwnd, 0)
        _owned_media_previews.pop(hwnd, None)
    elif lease:
        lease.update(active=False, retry_at=time.monotonic() + 1)
        media_event("preview_cleanup", level="warning", hwnd=hwnd, outcome="pending_recovery")
    return closed


def _find_media_previews(pid, *, diagnostics=None):
    """Supplement UIA enumeration with HWND rebinding, never native class alone.

    Qt may expose a new preview through ControlFromHandle before it appears in
    the desktop UIA children. Use the same discovery before and after clicking
    so an existing user preview cannot be mistaken for our new window.
    """
    controls = list(uia.find_top_level_controls(
        "mmui::PreviewWindow", pid=pid, max_results=50, diagnostics=diagnostics,
    ))
    seen = set()
    for control in controls:
        try:
            seen.add(int(control.NativeWindowHandle or 0))
        except Exception:
            pass
    if not pid:
        return controls
    try:
        windows = enum_windows_by_pid(pid)
    except Exception:
        return controls
    for info in windows:
        if not info.visible or info.hwnd in seen:
            continue
        try:
            control = uia.control_from_handle(info.hwnd)
            if not _preview_identity_is_safe(control, info.hwnd, pid):
                continue
        except Exception:
            continue
        controls.append(control)
        seen.add(info.hwnd)
        media_event("preview_hwnd_discovered", hwnd=info.hwnd)
    return controls


def _preview_baseline(pid):
    """Recover only a verified preview left by one of our finished operations."""
    controls = _find_media_previews(pid)
    baseline = set()
    owned_busy = False
    seen = set()
    for control in controls:
        hwnd = int(getattr(control, "NativeWindowHandle", 0) or 0)
        if not hwnd:
            continue
        seen.add(hwnd)
        info = get_window_info(hwnd)
        if info is not None and not info.visible:
            continue
        lease = _owned_media_previews.get(hwnd)
        owner_pid = _preview_marker(hwnd)
        if lease and (lease["fingerprint"] != _preview_fingerprint(control)
                      or owner_pid != lease["owner_pid"]):
            _owned_media_previews.pop(hwnd, None)
            lease = None
        elif (lease is None and owner_pid and pid and info and info.pid == pid
              and _preview_identity_is_safe(control, hwnd, pid) and _owner_has_exited(owner_pid)):
            fingerprint = _preview_fingerprint(control)
            if fingerprint:
                lease = _owned_media_previews[hwnd] = {
                    "fingerprint": fingerprint, "active": False, "retry_at": 0.0,
                    "owner_pid": owner_pid,
                }
                media_event("preview_orphan_detected", hwnd=hwnd, owner_pid=owner_pid)
        if lease and not lease["active"]:
            if time.monotonic() >= lease["retry_at"]:
                lease["retry_at"] = time.monotonic() + 5
                if _release_preview(control, pid):
                    media_event("preview_recovered", hwnd=hwnd)
                    continue
                lease["retry_at"] = time.monotonic() + 5
            owned_busy = True
        baseline.add(hwnd)
    for hwnd in list(_owned_media_previews):
        if hwnd not in seen and not is_window(hwnd):
            _owned_media_previews.pop(hwnd, None)
    if baseline:
        code = "preview_cleanup_failed" if owned_busy else "preview_busy_unowned"
        media_event("preview_baseline_rejected", level="warning", baseline_hwnds=sorted(baseline), error_code=code)
        raise MediaIdentityError("图片预览窗口被占用，请关闭预览后重试", code=code)
    return baseline


def _wait_for_media_preview(
    pid: int | None,
    deadline: float,
    retry_click: Callable[[], bool] | None = None,
    retry_after: float = 2.0,
    baseline_hwnds: set[int] | None = None,
    unexpected_browser: Callable[[], bool] | None = None,
):
    """Wait for the preview and optionally repeat one identity-safe click.

    WeChat occasionally accepts a click without creating ``PreviewWindow``.
    A quote caller may therefore supply ``retry_click``; it is invoked at most
    once and is responsible for rebinding and validating the exact quote row.
    Ordinary image/video downloads keep their existing single-click behavior.
    """
    baseline = {int(hwnd or 0) for hwnd in (baseline_hwnds or set()) if int(hwnd or 0)}
    started = time.monotonic()
    polls = 0
    query_errors = 0
    last_query_error = None
    pid_mismatches = 0
    last_candidates = []
    retry_result = "not_attempted" if retry_click else "not_configured"

    def report(outcome):
        media_event(
            "preview_wait", level="info" if outcome == "opened" else "warning",
            outcome=outcome, polls=polls, wait_ms=round((time.monotonic() - started) * 1000),
            budget_ms=round(max(0.0, deadline - started) * 1000),
            baseline_hwnds=sorted(baseline), candidates=last_candidates,
            query_errors=query_errors, last_query_error=last_query_error,
            pid_mismatches=pid_mismatches,
            retry_result=retry_result,
        )

    retry_at = time.monotonic() + max(0.3, retry_after)
    retried = retry_click is None
    # Always poll after a retry click, even if rebinding/clicking consumed the
    # remaining budget. Otherwise a successfully opened preview is orphaned.
    while True:
        check_emergency_stop()
        query_diagnostics = {}
        controls = _find_media_previews(
            pid,
            diagnostics=query_diagnostics,
        )
        polls += 1
        query_errors += query_diagnostics.get("property_errors", 0)
        pid_mismatches += query_diagnostics.get("pid_mismatches", 0)
        if query_diagnostics.get("enumeration_error"):
            query_errors += 1
        if query_diagnostics.get("last_error"):
            last_query_error = query_diagnostics["last_error"]
        last_candidates = []
        new_controls = []
        for control in controls:
            try:
                hwnd = int(getattr(control, "NativeWindowHandle", 0) or 0)
            except Exception as exc:
                last_candidates.append({"rejected": "unreadable_handle", "error": str(exc)[:240]})
                continue
            safe = bool(hwnd and hwnd not in baseline and _preview_identity_is_safe(control, hwnd, pid))
            info = get_window_info(hwnd) if safe else None
            safe = bool(safe and info is not None and info.visible and (not pid or info.pid == pid))
            last_candidates.append({"hwnd": hwnd, "baseline": hwnd in baseline, "identity_safe": safe})
            if safe:
                new_controls.append(control)
        if len(new_controls) == 1:
            _remember_preview(new_controls[0])
            report("opened")
            return new_controls[0]
        if len(new_controls) > 1:
            report("ambiguous")
            raise MediaIdentityError(
                f"点击后同时出现 {len(new_controls)} 个新媒体预览窗口，拒绝猜测"
            )
        if unexpected_browser is not None and unexpected_browser():
            if not retried:
                retry_result = "skipped_unexpected_browser"
            report("unexpected_browser")
            return None
        now = time.monotonic()
        if now >= deadline:
            break
        if not retried and now >= retry_at:
            retried = True
            try:
                if retry_click and retry_click():
                    retry_result = "clicked"
                    wxlog.info("引用媒体预览未出现，已对同一引用消息安全重试一次")
                else:
                    retry_result = "identity_unconfirmed"
                    wxlog.warning("引用媒体预览未出现，且无法重新确认同一引用消息")
            except Exception as exc:
                retry_result = f"{type(exc).__name__}: {exc}"[:240]
                wxlog.warning(f"引用媒体预览安全重试失败: {exc}")
        time.sleep(min(0.3, max(0.0, deadline - time.monotonic())))
    report("timeout")
    return None
