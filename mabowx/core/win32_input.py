"""Window activation and mouse input targeted at a specific HWND."""

from __future__ import annotations

import time
from contextlib import contextmanager

from .locks import EmergencyStopError, check_emergency_stop, current_ui_deadline
from .win32_platform import _require_win32, is_windows


@contextmanager
def attached_thread_input(current_tid: int, target_tid: int):
    """Keep a successful input-queue attachment scoped to the caller."""
    if not target_tid or current_tid == target_tid:
        yield
        return

    _, _, _, win32process = _require_win32()
    attached = False
    try:
        try:
            win32process.AttachThreadInput(current_tid, target_tid, True)
            attached = True
        except Exception:
            # Foreground activation can still succeed without attachment.
            pass
        yield
    finally:
        if attached:
            win32process.AttachThreadInput(current_tid, target_tid, False)


def force_foreground(hwnd: int) -> bool:
    """尽力把窗口切换到前台。

    直接 SetForegroundWindow 可能被 Windows 拒绝；先 AttachThreadInput
    再 BringWindowToTop / SetForegroundWindow 可提高成功率。
    """
    check_emergency_stop()
    if not is_windows():
        return False
    win32api, win32con, win32gui, win32process = _require_win32()
    if not win32gui.IsWindow(hwnd):
        return False
    try:
        foreground = win32gui.GetForegroundWindow()
        current_thread = win32api.GetCurrentThreadId()
        foreground_thread = win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        with attached_thread_input(current_thread, foreground_thread):
            check_emergency_stop()
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            check_emergency_stop()
            win32gui.BringWindowToTop(hwnd)
            check_emergency_stop()
            win32gui.SetForegroundWindow(hwnd)
        return win32gui.GetForegroundWindow() == hwnd
    except EmergencyStopError:
        raise
    except Exception:
        return False


def post_right_click(hwnd: int, screen_x: int, screen_y: int) -> bool:
    """向指定窗口同步定向投递右键，避免命中重叠窗口或延迟漂移。

    微信的多个独立聊天窗口常完全重叠。全局鼠标事件即使使用目标消息的
    屏幕坐标，也可能点到最上层的另一个聊天。这里先严格确认点位位于
    ``hwnd``，再转成客户区坐标，并让移动/按下/抬起消息在返回前完成
    窗口过程处理；不移动真实鼠标，也不切换用户当前的前台窗口。
    """
    check_emergency_stop()
    if not is_windows():
        return False
    try:
        win32api, win32con, win32gui, _ = _require_win32()
        if not hwnd or not win32gui.IsWindow(hwnd):
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        x = int(screen_x)
        y = int(screen_y)
        if x < int(left) or x >= int(right) or y < int(top) or y >= int(bottom):
            return False
        client_x, client_y = win32gui.ScreenToClient(hwnd, (x, y))
        lparam = win32api.MAKELONG(int(client_x), int(client_y))
        flags = win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK
        messages = (
            (win32con.WM_MOUSEMOVE, 0, lparam),
            (win32con.WM_RBUTTONDOWN, win32con.MK_RBUTTON, lparam),
            (win32con.WM_RBUTTONUP, 0, lparam),
            # SendMessage-ing RBUTTONUP does not make Windows synthesize the
            # WM_CONTEXTMENU that a physical right-click normally produces.
            # Qt's chat window opens its XMenu from this final message.
            (win32con.WM_CONTEXTMENU, int(hwnd), win32api.MAKELONG(x, y)),
        )
        for message, wparam, message_lparam in messages:
            check_emergency_stop()
            result = win32gui.SendMessageTimeout(
                hwnd,
                message,
                wparam,
                message_lparam,
                flags,
                500,
            )
            if not result or not result[0]:
                return False
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False


def post_middle_click(hwnd: int, screen_x: int, screen_y: int) -> bool:
    """向指定窗口的指定屏幕坐标同步定向投递一次中键点击。"""

    check_emergency_stop()
    if not is_windows():
        return False
    try:
        win32api, win32con, win32gui, _ = _require_win32()
        if not hwnd or not win32gui.IsWindow(hwnd):
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        x = int(screen_x)
        y = int(screen_y)
        if x < int(left) or x >= int(right) or y < int(top) or y >= int(bottom):
            return False
        client_x, client_y = win32gui.ScreenToClient(hwnd, (x, y))
        lparam = win32api.MAKELONG(int(client_x), int(client_y))
        flags = win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK
        messages = (
            (win32con.WM_MOUSEMOVE, 0),
            (win32con.WM_MBUTTONDOWN, win32con.MK_MBUTTON),
            (win32con.WM_MBUTTONUP, 0),
        )
        for message, wparam in messages:
            check_emergency_stop()
            result = win32gui.SendMessageTimeout(
                hwnd,
                message,
                wparam,
                lparam,
                flags,
                500,
            )
            if not result or not result[0]:
                return False
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False


def post_double_click(hwnd: int, screen_x: int, screen_y: int) -> bool:
    """向指定窗口的指定屏幕坐标同步定向投递一次左键双击。"""

    check_emergency_stop()
    if not is_windows():
        return False
    try:
        win32api, win32con, win32gui, _ = _require_win32()
        if not hwnd or not win32gui.IsWindow(hwnd):
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        x = int(screen_x)
        y = int(screen_y)
        if x < int(left) or x >= int(right) or y < int(top) or y >= int(bottom):
            return False
        client_x, client_y = win32gui.ScreenToClient(hwnd, (x, y))
        lparam = win32api.MAKELONG(int(client_x), int(client_y))
        flags = win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK
        messages = (
            (win32con.WM_MOUSEMOVE, 0),
            (win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON),
            (win32con.WM_LBUTTONUP, 0),
            (win32con.WM_LBUTTONDBLCLK, win32con.MK_LBUTTON),
            (win32con.WM_LBUTTONUP, 0),
        )
        for message, wparam in messages:
            check_emergency_stop()
            result = win32gui.SendMessageTimeout(
                hwnd,
                message,
                wparam,
                lparam,
                flags,
                500,
            )
            if not result or not result[0]:
                return False
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False


def scroll_window(hwnd: int, rect, wheel_times: int) -> bool:
    """Send individual wheel detents to this window without moving the mouse.

    WM_MOUSEWHEEL uses screen coordinates. A zero window-procedure result is
    valid; success here means delivery, and callers must verify page movement.
    """
    check_emergency_stop()
    if not is_windows() or not wheel_times or abs(wheel_times) > 100:
        return False
    try:
        win32api, win32con, win32gui, _ = _require_win32()
        if not hwnd or not win32gui.IsWindow(hwnd):
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        left, top = max(left, rect.left), max(top, rect.top)
        right, bottom = min(right, rect.right), min(bottom, rect.bottom)
        if right - left < 4 or bottom - top < 4:
            return False
        point = (int((left + right) // 2), int((top + bottom) // 2))
        # WeChat 4.1.12 moves one step per event even when delta is 480.
        # Multiplying delta silently made a 32-page search cover only about
        # 1,600 px. Preserve wheel_times as an actual count of detents.
        delta = 120 if wheel_times > 0 else -120
        deadline = current_ui_deadline()
        for _ in range(abs(wheel_times)):
            check_emergency_stop()
            wait_ms = min(500, int((deadline - time.monotonic()) * 1000)) if deadline is not None else 500
            if wait_ms <= 0:
                return False
            win32gui.SendMessageTimeout(
                hwnd, win32con.WM_MOUSEWHEEL, (delta & 0xffff) << 16,
                win32api.MAKELONG(*point),
                win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK, wait_ms,
            )
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False


def post_left_click(hwnd: int, screen_x: int, screen_y: int) -> bool:
    """向指定窗口的指定屏幕坐标同步定向投递一次左键点击。"""

    check_emergency_stop()
    if not is_windows():
        return False
    try:
        win32api, win32con, win32gui, _ = _require_win32()
        if not hwnd or not win32gui.IsWindow(hwnd):
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        x = int(screen_x)
        y = int(screen_y)
        if x < int(left) or x >= int(right) or y < int(top) or y >= int(bottom):
            return False
        client_x, client_y = win32gui.ScreenToClient(hwnd, (x, y))
        lparam = win32api.MAKELONG(int(client_x), int(client_y))
        flags = win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK
        messages = (
            (win32con.WM_MOUSEMOVE, 0),
            (win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON),
            (win32con.WM_LBUTTONUP, 0),
        )
        for message, wparam in messages:
            check_emergency_stop()
            result = win32gui.SendMessageTimeout(
                hwnd,
                message,
                wparam,
                lparam,
                flags,
                500,
            )
            if not result or not result[0]:
                return False
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False
