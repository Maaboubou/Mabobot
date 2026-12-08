"""弹窗定位、身份校验与安全清理。"""

from __future__ import annotations

import time
from contextlib import contextmanager

from mabowx.core import uia, win32
from mabowx.logger import wxlog
from mabowx.param import WxResponse

from ..base import BaseUISubWnd


DIALOG_CLASSES = ("mmui::XDialog", "mmui::WeUIDialog", "#32770")


class PopupWindow(BaseUISubWnd):
    """Shared checks for popups with a dedicated native window."""

    @staticmethod
    def _close_hwnd(hwnd: int, classes, timeout: float = 0.6) -> bool:
        return win32.post_close_message(hwnd, classes) and wait_popup_closed(hwnd, timeout)


def popup_roots(parent, *, levels: int = 2):
    """Walk the immediate host and its enclosing WeChat windows."""
    seen = set()
    for _ in range(levels):
        if parent is None or id(parent) in seen:
            break
        seen.add(id(parent))
        if parent.exists():
            yield parent
        parent = getattr(parent, "root", None)


def matches_popup(control, pid: int | None, *, classes=(), owner_hwnd: int = 0) -> bool:
    """Match a UIA control to the source PID, popup class and native owner."""
    if control is None or (pid and int(control.ProcessId or 0) != pid):
        return False
    if classes and control.ClassName not in classes:
        return False
    if owner_hwnd:
        hwnd = int(control.NativeWindowHandle or 0)
        return bool(hwnd and hwnd != owner_hwnd and win32.get_window_owner(hwnd) == owner_hwnd)
    return True


def anchor_distance_squared(rect, anchor: tuple[int, int]) -> int:
    x, y = anchor
    dx = max(int(rect.left) - x, 0, x - int(rect.right))
    dy = max(int(rect.top) - y, 0, y - int(rect.bottom))
    return dx * dx + dy * dy


def dpi_pixels(dips: int, hwnd: int) -> float:
    return dips * win32.get_window_dpi_scale(hwnd)


def find_button(root, names: tuple[str, ...], *, timeout: float, deadline=None, **criteria):
    """Try translated labels within one shared lookup budget."""
    return uia.find_descendant(
        root, control_type="ButtonControl", name=names, timeout=timeout,
        deadline=deadline, **criteria,
    )


def close_overlay(overlay, **kwargs) -> None:
    """Report failed cleanup without hiding the operation's original exception."""
    try:
        status = overlay.close(**kwargs)
        if status is False or isinstance(status, WxResponse) and not status.is_success:
            wxlog.warning(f"浮层关闭未确认: {type(overlay).__name__} {status}")
    except Exception as exc:
        wxlog.warning(f"浮层清理失败: {type(overlay).__name__}: {exc}")


@contextmanager
def managed_overlay(overlay):
    try:
        yield overlay
    finally:
        close_overlay(overlay)


def wait_popup_closed(hwnd: int, timeout: float = 0.6) -> bool:
    deadline = time.monotonic() + timeout
    while win32.is_window(hwnd):
        if not win32.is_window_visible(hwnd):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.025)
    return True


def _resolve_popup_pid(parent, pid: int | None, owner_hwnd: int | None) -> int | None:
    return (
        pid
        or (win32.window_pid(owner_hwnd) if owner_hwnd else None)
        or getattr(parent, "pid", None)
        or getattr(getattr(parent, "root", None), "pid", None)
    )
