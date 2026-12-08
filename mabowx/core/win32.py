"""Win32 窗口与进程辅助函数。

非 Windows 平台可以导入本模块，但调用 Windows 专有函数会抛出 RuntimeError。
"""

from __future__ import annotations

import os
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Callable, Iterable

from .com import com_apartment as com_apartment
from .locks import EmergencyStopError, check_emergency_stop, current_ui_deadline
from .win32_input import (
    attached_thread_input, force_foreground, post_double_click, post_left_click,
    post_middle_click, post_right_click, scroll_window,
)
from .win32_platform import _require_win32, is_windows

try:
    import psutil
except ImportError:  # pragma: no cover - Linux 纯逻辑测试环境可能未安装
    psutil = None  # type: ignore[assignment]


def get_window_dpi_scale(hwnd: int | None) -> float:
    """Return physical pixels per logical pixel for this window."""
    if not is_windows():
        return 1.0
    import ctypes

    user32 = ctypes.windll.user32
    if hwnd:
        try:
            dpi = user32.GetDpiForWindow(ctypes.c_void_p(int(hwnd)))
            if dpi > 0:
                return max(1.0, min(4.0, dpi / 96.0))
        except (AttributeError, OSError, TypeError, ValueError):
            pass
    try:
        return max(1.0, min(4.0, user32.GetDpiForSystem() / 96.0))
    except (AttributeError, OSError):
        return 1.0


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    title: str
    class_name: str
    visible: bool
    rect: tuple[int, int, int, int]

    @property
    def width(self) -> int:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> int:
        return self.rect[3] - self.rect[1]


def enum_windows_by_pid(pid: int) -> list[WindowInfo]:
    """枚举指定进程的所有顶层窗口。"""
    _, _, win32gui, win32process = _require_win32()
    result: list[WindowInfo] = []

    def _callback(hwnd: int, _param: object) -> bool:
        try:
            _, found_pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return True
        if found_pid != pid:
            return True
        try:
            result.append(_window_info(hwnd, pid))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(_callback, None)
    return result


def enum_visible_windows_by_title(titles: frozenset[str]) -> list[WindowInfo]:
    """Read metadata only for visible top-level windows with an exact title."""
    if not is_windows():
        return []
    _, _, win32gui, win32process = _require_win32()
    result: list[WindowInfo] = []

    def _callback(hwnd: int, _param: object) -> bool:
        try:
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd) in titles:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                result.append(_window_info(hwnd, pid))
        except Exception:
            # A window may disappear while EnumWindows is visiting it.
            pass
        return True

    win32gui.EnumWindows(_callback, None)
    return result


def _window_info(hwnd: int, pid: int) -> WindowInfo:
    _, _, win32gui, _ = _require_win32()
    title = win32gui.GetWindowText(hwnd)
    class_name = win32gui.GetClassName(hwnd)
    visible = bool(win32gui.IsWindowVisible(hwnd))
    rect = win32gui.GetWindowRect(hwnd)
    return WindowInfo(int(hwnd), int(pid), title or "", class_name, visible, tuple(rect))


def get_window_info(hwnd: int) -> WindowInfo | None:
    """读取指定 HWND 的当前顶层窗口身份。

    ``IsWindow`` 只能说明句柄此刻仍被某个窗口占用；窗口关闭后 Windows
    可能很快复用同一个数值。监听窗口缓存因此还必须核对 PID、标题和窗口
    类，不能把被其他窗口复用的 HWND 当成原聊天仍然存活。
    """
    if not is_windows():
        return None
    try:
        _, _, win32gui, win32process = _require_win32()
        if not win32gui.IsWindow(hwnd):
            return None
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return _window_info(int(hwnd), int(pid))
    except Exception:
        return None


def get_window_geometry(hwnd: int) -> dict[str, object]:
    """Return current/restore geometry, including Qt's -32000 failure state."""
    from .window_health import (
        is_offscreen_sentinel_rect,
        is_unrecoverable_offscreen_window,
    )

    result: dict[str, object] = {
        "visible": False,
        "iconic": False,
        "show_cmd": 0,
        "window_rect": {},
        "normal_rect": {},
        "offscreen_sentinel": False,
        "normal_offscreen_sentinel": False,
        "unrecoverable_offscreen": False,
    }
    if not is_windows() or not hwnd:
        return result
    try:
        _, _, win32gui, _ = _require_win32()
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        placement = win32gui.GetWindowPlacement(hwnd)
        normal = placement[4]
        window_rect = {
            "left": int(left),
            "top": int(top),
            "right": int(right),
            "bottom": int(bottom),
        }
        normal_rect = {
            "left": int(normal[0]),
            "top": int(normal[1]),
            "right": int(normal[2]),
            "bottom": int(normal[3]),
        }
        iconic = bool(win32gui.IsIconic(hwnd))
        result.update({
            "visible": bool(win32gui.IsWindowVisible(hwnd)),
            "iconic": iconic,
            "show_cmd": int(placement[1]),
            "window_rect": window_rect,
            "normal_rect": normal_rect,
            "offscreen_sentinel": is_offscreen_sentinel_rect(window_rect),
            "normal_offscreen_sentinel": is_offscreen_sentinel_rect(normal_rect),
            "unrecoverable_offscreen": is_unrecoverable_offscreen_window(
                window_rect=window_rect,
                normal_rect=normal_rect,
                iconic=iconic,
            ),
        })
    except Exception as exc:
        result["error"] = str(exc)
    return result


def is_hung_window(hwnd: int) -> bool:
    if not is_windows() or not hwnd:
        return False
    try:
        import ctypes

        return bool(ctypes.windll.user32.IsHungAppWindow(int(hwnd)))
    except Exception:
        return False


def restore_minimized_window(hwnd: int, *, timeout: float = 0.75) -> bool:
    """Request SW_RESTORE without waiting on the target thread's window procedure."""
    check_emergency_stop()
    from .window_health import is_usable_window_rect

    expected = get_window_info(hwnd)
    if expected is None:
        return False
    identity = (expected.pid, expected.class_name, expected.title)
    deadline = time.monotonic() + timeout
    try:
        from ctypes import c_void_p, windll

        _, win32con, win32gui, _ = _require_win32()
        if win32gui.IsIconic(hwnd) and not windll.user32.ShowWindowAsync(c_void_p(hwnd), win32con.SW_RESTORE):
            return False
        while True:
            check_emergency_stop()
            current = get_window_info(hwnd)
            if current is None or (current.pid, current.class_name, current.title) != identity:
                return False
            geometry = get_window_geometry(hwnd)
            if current.visible and not geometry["iconic"] and is_usable_window_rect(geometry["window_rect"]):
                left, top, right, bottom = win32gui.GetClientRect(hwnd)
                if right > left and bottom > top:
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.05, remaining))
    except EmergencyStopError:
        raise
    except Exception:
        return False


def restore_window_no_activate(hwnd: int, rect: dict[str, int]) -> bool:
    """Restore one exact HWND without stealing foreground focus."""
    check_emergency_stop()
    if not is_windows() or not hwnd:
        return False
    try:
        _, win32con, win32gui, _ = _require_win32()
        if not win32gui.IsWindow(hwnd):
            return False
        placement = win32gui.GetWindowPlacement(hwnd)
        normal = (
            int(rect["left"]),
            int(rect["top"]),
            int(rect["right"]),
            int(rect["bottom"]),
        )
        win32gui.SetWindowPlacement(
            hwnd,
            (0, win32con.SW_SHOWNOACTIVATE, placement[2], placement[3], normal),
        )
        width = normal[2] - normal[0]
        height = normal[3] - normal[1]
        flags = (
            win32con.SWP_NOZORDER
            | win32con.SWP_NOACTIVATE
            | win32con.SWP_SHOWWINDOW
            | win32con.SWP_NOOWNERZORDER
        )
        win32gui.SetWindowPos(
            hwnd,
            0,
            normal[0],
            normal[1],
            width,
            height,
            flags,
        )
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False


def find_window_for_process(
    pid: int,
    class_name: str | None = None,
    title: str | None = None,
    visible: bool | None = True,
) -> WindowInfo | None:
    """在指定进程的顶层窗口中查找匹配窗口。

    匹配策略：优先可见 + class/title 完全匹配；其次可见；最后任意。
    """
    wins = enum_windows_by_pid(pid)
    if not wins:
        return None
    if visible is not None:
        wins = [w for w in wins if w.visible == visible]
        if not wins and visible:
            wins = enum_windows_by_pid(pid)

    def score(w: WindowInfo) -> int:
        value = 0
        if class_name and w.class_name == class_name:
            value += 10
        if title and w.title == title:
            value += 5
        value += w.width * w.height
        return value

    return max(wins, key=score)


def window_pid(hwnd: int) -> int | None:
    if hwnd and is_windows():
        try:
            thread_id, pid = _require_win32()[3].GetWindowThreadProcessId(hwnd)
            return pid if thread_id and pid else None
        except Exception:
            pass
    return None


def is_window(hwnd: int) -> bool:
    """判断 HWND 是否仍然有效。"""
    if not is_windows():
        return False
    try:
        _, _, win32gui, _ = _require_win32()
        return bool(win32gui.IsWindow(hwnd))
    except Exception:
        return False


def is_window_visible(hwnd: int) -> bool:
    if not is_windows():
        return False
    try:
        _, _, win32gui, _ = _require_win32()
        return bool(win32gui.IsWindowVisible(hwnd))
    except Exception:
        return False


def get_foreground_window() -> int | None:
    _, _, win32gui, _ = _require_win32()
    hwnd = win32gui.GetForegroundWindow()
    return int(hwnd) if hwnd else None


def get_root_window_at_point(x: int, y: int) -> int | None:
    """返回屏幕点位实际命中的顶层窗口，保留弹窗自身而非其 owner。"""
    _, _, win32gui, _ = _require_win32()
    hwnd = win32gui.WindowFromPoint((int(x), int(y)))
    root = win32gui.GetAncestor(hwnd, 2) if hwnd else 0  # GA_ROOT
    return int(root) if root else None


def get_hit_test_at_point(x: int, y: int) -> dict[str, object]:
    """限时读取点击点的原生窗口和非客户区命中码，不发送鼠标输入。"""
    win32api, win32con, win32gui, _ = _require_win32()
    hwnd = int(win32gui.WindowFromPoint((int(x), int(y))) or 0)
    if not hwnd:
        return {"hwnd": None, "hit_test": None}
    result = win32gui.SendMessageTimeout(
        hwnd,
        win32con.WM_NCHITTEST,
        0,
        win32api.MAKELONG(int(x), int(y)),
        win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK,
        100,
    )
    return {
        "hwnd": hwnd,
        "class_name": win32gui.GetClassName(hwnd),
        "hit_test": int(result[1]) if result and result[0] else None,
    }


def get_cursor_position() -> tuple[int, int]:
    _, _, win32gui, _ = _require_win32()
    return win32gui.GetCursorPos()


def get_window_owner(hwnd: int) -> int | None:
    """Return the exact top-level owner of a popup window, if any."""

    if not is_windows() or not hwnd:
        return None
    try:
        _, win32con, win32gui, _ = _require_win32()
        if not win32gui.IsWindow(hwnd):
            return None
        owner = win32gui.GetWindow(int(hwnd), win32con.GW_OWNER)
        return int(owner) if owner else None
    except Exception:
        return None


def set_foreground_window(hwnd: int) -> bool:
    """请求前台窗口，并尽力通过 ShowWindow 绕过焦点限制。"""
    check_emergency_stop()
    _, win32con, win32gui, _ = _require_win32()
    if not win32gui.IsWindow(hwnd):
        return False
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
    except Exception:
        pass
    check_emergency_stop()
    return bool(win32gui.SetForegroundWindow(hwnd))


def show_window(hwnd: int, cmd: int | None = None) -> bool:
    check_emergency_stop()
    _, win32con, win32gui, _ = _require_win32()
    if not win32gui.IsWindow(hwnd):
        return False
    return bool(win32gui.ShowWindow(hwnd, cmd if cmd is not None else win32con.SW_SHOW))


def can_post_close(hwnd: int, allowed_class_names: Iterable[str]) -> bool:
    """判断能否安全地向 hwnd 发送 WM_CLOSE。

    UIA 子控件的 NativeWindowHandle 经常返回其所属顶层窗口的 HWND；
    若不校验，弹窗关闭兜底可能误把微信主窗口一起关掉。

    只有同时满足以下条件才允许：
    - hwnd 存在且是顶层窗口（GetParent == 0）
    - 窗口类名在显式允许列表里

    ``mmui::MainWindow`` / ``mmui::ChatSingleWindow`` 永远不会被允许。
    """
    if not hwnd or not is_windows():
        return False
    try:
        _, _, win32gui, _ = _require_win32()
        if not win32gui.IsWindow(hwnd):
            return False
        # 有父窗口说明该 HWND 只是子控件，WM_CLOSE 可能冒泡到顶层窗口。
        if win32gui.GetParent(hwnd):
            return False
        class_name = win32gui.GetClassName(hwnd)
        allowed = {str(name) for name in allowed_class_names}
        return class_name in allowed
    except Exception:
        return False


def post_close_message(hwnd: int, allowed_class_names: Iterable[str]) -> bool:
    """安全地给弹窗 HWND 发送 WM_CLOSE；不允许的窗口返回 False。"""
    check_emergency_stop()
    if not can_post_close(hwnd, allowed_class_names):
        return False
    try:
        import win32con

        _, _, win32gui, _ = _require_win32()
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False


def move_window(hwnd: int, x: int, y: int, width: int, height: int, repaint: bool = True) -> bool:
    check_emergency_stop()
    _, _, win32gui, _ = _require_win32()
    if not win32gui.IsWindow(hwnd):
        return False
    return bool(win32gui.MoveWindow(hwnd, x, y, width, height, repaint))


def set_window_pos(
    hwnd: int,
    *,
    x: int = 0,
    y: int = 0,
    width: int | None = None,
    height: int | None = None,
    flags: int | None = None,
) -> bool:
    check_emergency_stop()
    _, win32con, win32gui, _ = _require_win32()
    if not win32gui.IsWindow(hwnd):
        return False
    if width is None or height is None:
        rect = win32gui.GetWindowRect(hwnd)
        width = width if width is not None else rect[2] - rect[0]
        height = height if height is not None else rect[3] - rect[1]
    if flags is None:
        flags = win32con.SWP_NOZORDER
    return bool(win32gui.SetWindowPos(hwnd, 0, x, y, width, height, flags))


@contextmanager
def _window_capture_dc(hwnd, gui):
    handle = gui.GetWindowDC(hwnd)
    if not handle:
        raise OSError("GetWindowDC 失败")
    try:
        yield handle
    finally:
        gui.ReleaseDC(hwnd, handle)


def _capture_gdi():
    import ctypes
    from ctypes import wintypes

    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    gdi.CreateCompatibleBitmap.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int)
    gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi.GetDIBits.argtypes = (wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                             wintypes.LPVOID, wintypes.LPVOID, wintypes.UINT)
    gdi.GetDIBits.restype = ctypes.c_int
    return gdi


@contextmanager
def _capture_bitmap(source_dc, width, height, gui, gdi):
    with ExitStack() as resources:
        bitmap = gdi.CreateCompatibleBitmap(source_dc, width, height)
        if not bitmap:
            raise OSError("CreateCompatibleBitmap 失败")
        resources.callback(gui.DeleteObject, bitmap)
        dc = gui.CreateCompatibleDC(source_dc)
        if not dc:
            raise OSError("CreateCompatibleDC 失败")
        resources.callback(gui.DeleteDC, dc)
        yield dc, bitmap


@contextmanager
def _selected_bitmap(gui, dc, bitmap):
    previous = gui.SelectObject(dc, bitmap)
    if not previous or previous == -1:
        raise OSError("SelectObject 失败")
    try:
        yield
    finally:
        gui.SelectObject(dc, previous)


def _capture_bitmap_pixels(gdi, dc, bitmap, width, height):
    import ctypes
    import struct
    from PIL import Image

    # BITMAPINFOHEADER with negative height requests top-down BGRX rows.
    pixels = ctypes.create_string_buffer(width * height * 4)
    info = ctypes.create_string_buffer(struct.pack(
        "<IiiHHIIiiII", 40, width, -height, 1, 32, 0, len(pixels), 0, 0, 0, 0,
    ))
    if gdi.GetDIBits(dc, bitmap, 0, height, pixels, info, 0) != height:
        raise OSError("GetDIBits 未读取完整截图")
    return Image.frombytes("RGB", (width, height), pixels, "raw", "BGRX", 0, 1)


def _crop_capture(source_dc, save_dc, source_size, bbox, gui, con, gdi):
    source_x, source_y, width, height = bbox
    window_width, window_height = source_size
    with _capture_bitmap(source_dc, width, height, gui, gdi) as (region_dc, region):
        with _selected_bitmap(gui, region_dc, region):
            gui.PatBlt(region_dc, 0, 0, width, height, con.BLACKNESS)
            x, y = max(0, source_x), max(0, source_y)
            w = min(window_width, source_x + width) - x
            h = min(window_height, source_y + height) - y
            if w > 0 and h > 0:
                gui.BitBlt(region_dc, x - source_x, y - source_y, w, h, save_dc, x, y, con.SRCCOPY)
        return _capture_bitmap_pixels(gdi, source_dc, region, width, height)


def capture_window_rect(hwnd: int, bbox: tuple[int, int, int, int], *, require_print=False):
    """抓取指定窗口矩形区域，返回 PIL RGB Image。

    使用 PrintWindow(PW_RENDERFULLCONTENT) 从窗口 DC 截图，即使窗口
    被部分遮挡也能拿到正确内容；这比 ImageGrab 更适合消息方向判断。

    必须先按完整窗口尺寸绘制，再裁剪 bbox。实测微信 Qt 窗口在
    PrintWindow 绘制时不遵守调用方的 viewport 偏移；直接向小尺寸
    bitmap 绘制会得到窗口顶部，而不是指定的消息行。身份校验和
    点击坐标都依赖截图位置正确。小区域先在 GDI 内裁剪，再读取像素。
    """
    if not is_windows():
        raise RuntimeError("mabowx 截图功能只能在 Windows 上使用")
    import ctypes

    import win32con
    import win32gui

    left, top, right, bottom = (int(v) for v in bbox)
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        raise ValueError(f"无效截图区域: {bbox}")

    win_left, win_top, win_right, win_bottom = win32gui.GetWindowRect(hwnd)
    window_width = win_right - win_left
    window_height = win_bottom - win_top
    if window_width <= 0 or window_height <= 0:
        raise RuntimeError(f"窗口尺寸无效: hwnd={hwnd}")

    # bbox 是屏幕绝对坐标，PrintWindow 使用窗口相对坐标。
    source_x = left - win_left
    source_y = top - win_top

    gdi = _capture_gdi()
    with _window_capture_dc(hwnd, win32gui) as window_dc:
        with _capture_bitmap(window_dc, window_width, window_height, win32gui, gdi) as (save_dc, bitmap):
            with _selected_bitmap(win32gui, save_dc, bitmap):
                win32gui.PatBlt(save_dc, 0, 0, window_width, window_height, win32con.BLACKNESS)
                saved_dc = win32gui.SaveDC(save_dc)
                if not saved_dc:
                    raise OSError("SaveDC 失败")
                try:
                    result = ctypes.windll.user32.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(save_dc), 2)
                finally:
                    win32gui.RestoreDC(save_dc, saved_dc)
                if not result and require_print:
                    raise OSError("PrintWindow 未返回可靠的窗口画面")
                if not result:
                    x, y = max(0, source_x), max(0, source_y)
                    w = min(window_width, source_x + width) - x
                    h = min(window_height, source_y + height) - y
                    if w > 0 and h > 0:
                        win32gui.BitBlt(save_dc, x, y, w, h, window_dc, x, y, win32con.SRCCOPY)
                # Copy small regions in GDI before transferring pixels to Python.
                if width * height < window_width * window_height:
                    return _crop_capture(window_dc, save_dc, (window_width, window_height),
                                         (source_x, source_y, width, height), win32gui, win32con, gdi)

            image = _capture_bitmap_pixels(gdi, window_dc, bitmap, window_width, window_height)
            return image.crop((source_x, source_y, source_x + width, source_y + height))


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    _, _, win32gui, _ = _require_win32()
    return tuple(win32gui.GetWindowRect(hwnd))


def get_monitor_info() -> list[dict[str, object]]:
    """返回显示器信息列表，每项含 Position 和 Size。"""
    win32api, _, _, _ = _require_win32()
    result: list[dict[str, object]] = []

    for monitor, _dc, _rect in win32api.EnumDisplayMonitors():
        try:
            info = win32api.GetMonitorInfo(monitor)
        except Exception:
            continue
        rect = info["Monitor"]
        work = info.get("Work") or rect
        result.append(
            {
                "Position": (rect[0], rect[1]),
                "Size": (rect[2] - rect[0], rect[3] - rect[1]),
                "Width": rect[2] - rect[0],
                "Height": rect[3] - rect[1],
                "WorkPosition": (work[0], work[1]),
                "WorkSize": (work[2] - work[0], work[3] - work[1]),
                "WorkWidth": work[2] - work[0],
                "WorkHeight": work[3] - work[1],
                "Device": info.get("Device", ""),
            }
        )
    return result


def _require_psutil():
    if psutil is None:
        raise RuntimeError("psutil 未安装，无法执行进程操作")
    return psutil


def get_process_path(pid: int) -> str | None:
    """获取进程可执行文件完整路径。"""
    try:
        return _require_psutil().Process(pid).exe() or None
    except Exception:
        return None


def get_process_name(pid: int) -> str | None:
    """获取进程名。"""
    try:
        return _require_psutil().Process(pid).name() or None
    except Exception:
        return None


def get_version_by_path(path: str) -> str | None:
    """读取 Windows 文件的 FileVersion。"""
    if not is_windows():
        return None
    try:
        import win32api

        info = win32api.GetFileVersionInfo(path, "\\")
        ms = info["FileVersionMS"]
        ls = info["FileVersionLS"]
        return f"{win32api.HIWORD(ms)}.{win32api.LOWORD(ms)}.{win32api.HIWORD(ls)}.{win32api.LOWORD(ls)}"
    except Exception:
        return None


def kill_process_tree(pid: int, wait_seconds: float = 3.0) -> bool:
    """终止进程及其子进程。"""
    try:
        psutil_mod = _require_psutil()
        parent = psutil_mod.Process(pid)
        children = parent.children(recursive=True)
        for child in children:
            try:
                child.terminate()
            except Exception:
                pass
        parent.terminate()
        _, alive = psutil_mod.wait_procs([parent, *children], timeout=wait_seconds)
        for proc in alive:
            try:
                proc.kill()
            except Exception:
                pass
        return True
    except Exception:
        return False


def wait_for_window(
    predicate: Callable[[], WindowInfo | None],
    timeout: float = 5.0,
    interval: float = 0.2,
) -> WindowInfo | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        win = predicate()
        if win is not None:
            return win
        time.sleep(interval)
    return None
