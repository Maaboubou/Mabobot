"""WeChatAppEx 浏览器窗口的探测与绑定。"""

from __future__ import annotations

import time

from mabowx.core import uia, win32
from mabowx.logger import wxlog

from ..base import BaseUISubWnd
from .popup_base import close_overlay


class BrowserWindow(BaseUISubWnd):
    """发现、绑定和校验 WeChatAppEx 浏览器窗口。"""

    _ui_cls_name = "Chrome_WidgetWin_0"
    _ui_name = "微信"

    @staticmethod
    def _native_windows():
        import psutil

        pids = [
            int(process.info["pid"])
            for process in psutil.process_iter(attrs=["pid", "name"])
            if str(process.info.get("name") or "").casefold() == "wechatappex.exe"
        ]
        return pids, [window for pid in pids for window in win32.enum_windows_by_pid(pid)]

    @classmethod
    def browser_hwnds(cls) -> set[int] | None:
        """记录点击前已有的浏览器 HWND，包括目前隐藏的窗口。"""
        try:
            _, windows = cls._native_windows()
            return {window.hwnd for window in windows if window.class_name == cls._ui_cls_name}
        except Exception as exc:
            wxlog.debug(f"采集链接浏览器 HWND 基线失败: {exc}")
            return None

    @classmethod
    def native_window_snapshot(cls) -> dict:
        """失败时列出 WeChatAppEx 顶层窗口，省略网页标题。"""
        try:
            pids, windows = cls._native_windows()
            return {
                "process_count": len(pids),
                "window_count": len(windows),
                "visible_window_count": sum(window.visible for window in windows),
                "windows": [
                    {
                        "hwnd": window.hwnd,
                        "pid": window.pid,
                        "class_name": window.class_name,
                        "visible": window.visible,
                        "title_is_wechat": window.title == "微信",
                        "rect": window.rect,
                    }
                    for window in windows[:12]
                ],
            }
        except Exception as exc:
            return {"probe_error": f"{type(exc).__name__}: {exc}"[:160]}

    def __init__(
        self, timeout: float = 10.0, *, baseline_hwnds: set[int] | None = None,
        preferred_hwnd: int | None = None, trace_id: str = "",
    ) -> None:
        self.root = None
        self.parent = None
        self._hwnd = self._pid = self._attempt = 0
        self._more_button = None
        self.find_error: str | None = None
        self._baseline_hwnds = baseline_hwnds
        self._new_windows: dict[int, int] = {}
        self._preferred_hwnd = preferred_hwnd
        self._trace_id = trace_id
        self.control = None
        try:
            self.control = self._find(timeout)
        except BaseException:
            if self._baseline_hwnds is not None:
                close_overlay(self, max_tabs=0)
            raise

    @staticmethod
    def _elapsed_ms(started: float) -> float:
        return round((time.monotonic() - started) * 1000, 1)

    def _log_step(self, step: str, attempt: int, **fields) -> None:
        details = dict(trace_id=self._trace_id, attempt=attempt, hwnd=self._hwnd, **fields)
        wxlog.info(f"链接浏览器 {step}: {details}", extra={
            "event": f"wechat.link.browser.{step}", **details,
        })

    @staticmethod
    def _is_stale_element(exc: Exception) -> bool:
        code = getattr(exc, "hresult", exc.args[0] if exc.args else None)
        return code in (-2147220991, -2147417848)

    @staticmethod
    def _foreground_hwnd() -> int | None:
        try:
            return win32.get_foreground_window()
        except (OSError, RuntimeError):
            return None

    @classmethod
    def _find_shallow(cls, root, matches, deadline: float):
        if time.monotonic() >= deadline:
            return None
        try:
            return uia.find_shallow_descendant(
                root, matches, max_depth=12, max_nodes=256, skip_document=True, deadline=deadline,
            )
        except AttributeError as exc:
            if exc.obj is root and exc.name == "GetChildren":
                return None
            raise
        except Exception as exc:
            if not cls._is_stale_element(exc):
                raise
            wxlog.debug(f"链接浏览器 UIA 节点已失效: {exc}")
            return None

    def _find_native(self, root, deadline: float, timeout: float, depth: int, **criteria):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            return uia.find_descendant(root, timeout=min(timeout, remaining), search_depth=depth,
                                       deadline=deadline, **criteria)
        except AttributeError as exc:
            if exc.obj is root and exc.name == "Control":
                return None  # A GetChildren-only control has no native selector factory.
            raise
        except Exception as exc:
            if not isinstance(exc, RuntimeError) and not self._is_stale_element(exc):
                raise
            return None

    def _find_more(self, control, deadline: float):
        button = dict(control_type="ButtonControl", class_name="AppMenuButton")
        has_native_selector = hasattr(control, "ButtonControl") or hasattr(control, "Control")
        if has_native_selector:
            more = self._find_native(control, deadline, 0.4, 0xFFFFFFFF, name="更多", **button)
            if more is not None:
                return more, "native_deep"
        more = self._find_shallow(
            control,
            lambda node: getattr(node, "ControlTypeName", None) == "ButtonControl"
            and getattr(node, "ClassName", None) == "AppMenuButton" and getattr(node, "Name", None) == "更多",
            deadline,
        )
        if more is not None:
            return more, "python_shallow"
        if has_native_selector:
            more = self._find_native(control, deadline, 0.4, 0xFFFFFFFF, **button)
            if more is not None:
                return more, "native_class"
        return None, None

    def _bind_candidate(self, control, deadline: float, attempt: int, detail: dict) -> bool:
        try:
            if (control is None or int(control.NativeWindowHandle or 0) != detail["hwnd"]
                    or int(control.ProcessId or 0) != detail["pid"]
                    or control.ClassName != self._ui_cls_name):
                detail["reject_reason"] = "control_identity_mismatch"
                return False
            started = time.monotonic()
            more, strategy = self._find_more(control, deadline)
        except Exception as exc:
            detail.update(reject_reason="control_read_failed", probe_error=str(exc)[:160])
            return False
        if more is None:
            detail["reject_reason"] = "more_button_missing"
            return False
        detail["more_found"] = True
        self._hwnd, self._pid = detail["hwnd"], detail["pid"]
        self._more_button = more
        self.control = control
        self._log_step("found", attempt, more_strategy=strategy, more_lookup_ms=self._elapsed_ms(started))
        return True

    def _browser_candidates(self, foreground, scan_desktop, deadline):
        """Yield AppEx browser identities in click priority order, connecting UIA lazily."""
        baseline = self._baseline_hwnds

        def from_handle(hwnd):
            if not hwnd or time.monotonic() >= deadline:
                return
            try:
                info = win32.get_window_info(hwnd)
                if (info and info.class_name == self._ui_cls_name
                        and str(win32.get_process_name(info.pid) or "").casefold() == "wechatappex.exe"):
                    yield info.hwnd, info.pid, info.visible, None
            except Exception as exc:
                wxlog.debug(f"链接浏览器 HWND 读取失败: hwnd={hwnd} error={exc}")

        yield from from_handle(self._preferred_hwnd)
        if baseline is None or foreground not in baseline:
            yield from from_handle(foreground)
        if baseline is not None and time.monotonic() < deadline:
            try:
                _, windows = self._native_windows()
            except Exception as exc:
                wxlog.debug(f"链接浏览器 Win32 枚举失败: {exc}")
                windows = []
            for window in sorted(windows, key=lambda w: w.hwnd in baseline):
                if window.class_name == self._ui_cls_name:
                    yield window.hwnd, window.pid, window.visible, None
            if foreground in baseline:
                yield from from_handle(foreground)

        if scan_desktop and time.monotonic() < deadline:
            try:
                controls = uia.find_top_level_controls(
                    class_name=self._ui_cls_name, name=self._ui_name, max_results=20,
                )
            except Exception as exc:
                if not isinstance(exc, RuntimeError) and not self._is_stale_element(exc):
                    raise
                wxlog.debug(f"链接浏览器 UIA 顶层窗口枚举失败: {exc}")
                return
            for control in controls:
                try:
                    hwnd, pid = int(control.NativeWindowHandle or 0), int(control.ProcessId or 0)
                    if hwnd and pid and str(win32.get_process_name(pid) or "").casefold() == "wechatappex.exe":
                        yield hwnd, pid, not getattr(control, "IsOffscreen", False), control
                except Exception as exc:
                    wxlog.debug(f"链接浏览器 UIA 顶层窗口读取失败: {exc}")

    def _find(self, timeout: float):
        deadline = time.monotonic() + timeout
        attempt = 0
        next_desktop_scan = time.monotonic()
        observed = {}
        orphan = None
        detected = False
        while time.monotonic() < deadline:
            attempt += 1
            foreground = self._foreground_hwnd()
            scan_desktop = time.monotonic() >= next_desktop_scan
            tried = set()
            for hwnd, pid, visible, control in self._browser_candidates(foreground, scan_desktop, deadline):
                if hwnd in tried:
                    continue
                in_baseline = None if self._baseline_hwnds is None else hwnd in self._baseline_hwnds
                detail = observed[hwnd] = dict(
                    hwnd=hwnd, pid=pid, visible=visible, in_baseline=in_baseline,
                    is_foreground=hwnd == foreground, reject_reason=None, more_found=False,
                )
                tried.add(hwnd)
                if not visible:
                    detail["reject_reason"] = "hidden"
                    continue
                if in_baseline is False:
                    self._new_windows[hwnd] = pid
                if in_baseline and hwnd not in (foreground, self._preferred_hwnd):
                    detail["reject_reason"] = "baseline_background"
                    continue
                if in_baseline and orphan is not None and hwnd != self._preferred_hwnd:
                    detail["reject_reason"] = "new_window_detected"
                    continue
                detected = True
                if time.monotonic() >= deadline:
                    detail["reject_reason"] = "deadline"
                    break
                if control is None:
                    try:
                        control = uia.control_from_handle(hwnd)
                    except Exception as exc:
                        detail["probe_error"] = str(exc)[:160]
                    if control is None:
                        detail["reject_reason"] = "control_unavailable"
                        tried.discard(hwnd)  # The desktop scan may still supply a control.
                        continue
                if self._bind_candidate(control, deadline, attempt, detail):
                    return control
                if detail["reject_reason"] != "more_button_missing":
                    tried.discard(hwnd)
                elif in_baseline is False:
                    if orphan is None or hwnd in (orphan[0], self._preferred_hwnd):
                        orphan = hwnd, pid, control
                        self._hwnd, self._pid, self.control = orphan
            if scan_desktop:
                next_desktop_scan = time.monotonic() + 0.25
            time.sleep(min(0.08, max(0.0, deadline - time.monotonic())))

        self.find_error = "more_button_missing" if detected else "browser_not_detected"
        control = None
        if orphan is not None:
            self._hwnd, self._pid, control = orphan
        self._log_step(
            "not_found", attempt, outcome="timeout", error_code=self.find_error,
            observed=list(observed.values()), native_windows=self.native_window_snapshot(),
            foreground=self._foreground_hwnd(),
        )
        return control

    def exists(self, wait: float = 0.0) -> bool:
        try:
            return bool(self.control is not None and self.control.Exists(wait))
        except Exception as exc:
            if not self._is_stale_element(exc):
                raise
            return False

    def _identity_is_safe(self) -> bool:
        """确认仍是构造时捕获的同一个微信内置浏览器顶层窗口。"""
        try:
            return (
                bool(self._hwnd and self._pid) and self.exists()
                and int(self.control.NativeWindowHandle or 0) == self._hwnd
                and int(self.control.ProcessId or 0) == self._pid
                and self.control.ClassName == self._ui_cls_name
                and str(win32.get_process_name(self._pid) or "").casefold() == "wechatappex.exe"
            )
        except Exception:
            return False

    @classmethod
    def _control_point(cls, control) -> tuple[int, int] | None:
        if control is None:
            return None
        try:
            if (not control.Exists(0) or getattr(control, "IsOffscreen", False)
                    or not getattr(control, "IsEnabled", True)):
                return None
            rect = control.BoundingRectangle
            if rect.right > rect.left and rect.bottom > rect.top:
                return int((rect.left + rect.right) // 2), int((rect.top + rect.bottom) // 2)
        except Exception as exc:
            if not cls._is_stale_element(exc):
                raise
        return None
