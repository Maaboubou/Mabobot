"""WeChatAppEx 浏览器窗口的探测与绑定。"""

from __future__ import annotations

import time

from mabowx.core import uia, win32
from mabowx.core.locks import EmergencyStopError
from mabowx.logger import wxlog

from ..base import BaseUISubWnd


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
    def _browser_windows(cls) -> list[win32.WindowInfo] | None:
        try:
            import win32gui

            # This runs between thumbnail validation and click. Include hidden
            # windows, but look up process names only for matching HWNDs.
            windows = []
            hwnd = 0
            while hwnd := win32gui.FindWindowEx(0, hwnd, cls._ui_cls_name, None):
                info = cls.browser_window_info(hwnd)
                if info is not None:
                    windows.append(info)
            return windows
        except Exception as exc:
            wxlog.debug(f"采集链接浏览器窗口失败: {exc}")
            return None

    @classmethod
    def browser_window_states(cls) -> dict[int, tuple[bool, str]] | None:
        """记录 WeChatAppEx 顶层浏览器窗口的可见状态和标题。"""
        windows = cls._browser_windows()
        if windows is None:
            return None
        return {window.hwnd: (window.visible, window.title) for window in windows}

    @classmethod
    def browser_hwnds(cls) -> set[int] | None:
        """记录点击前已有的浏览器 HWND，包括目前隐藏的窗口。"""
        states = cls.browser_window_states()
        return None if states is None else set(states)

    @classmethod
    def browser_window_info(cls, hwnd: int | None) -> win32.WindowInfo | None:
        """校验一个 HWND 当前是否属于 WeChatAppEx 浏览器。"""
        if hwnd:
            info = win32.get_window_info(hwnd)
            if (info is not None and info.class_name == cls._ui_cls_name
                    and str(win32.get_process_name(info.pid) or "").casefold() == "wechatappex.exe"):
                return info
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
        baseline_visible_hwnds: set[int] | None = None, baseline_titles: dict[int, str] | None = None,
        preferred_hwnd: int | None = None, trace_id: str = "",
    ) -> None:
        if baseline_hwnds is None and baseline_visible_hwnds is not None:
            baseline_hwnds = baseline_visible_hwnds
        self._init_window_state(baseline_hwnds, baseline_visible_hwnds, baseline_titles, preferred_hwnd, trace_id)
        self.control = self._find(timeout)

    def _init_window_state(self, baseline_hwnds, baseline_visible_hwnds, baseline_titles, preferred_hwnd, trace_id):
        self.root = None
        self.parent = None
        self._hwnd = self._pid = self._attempt = 0
        self._more_button = None
        self.find_error: str | None = None
        self._baseline_hwnds = baseline_hwnds
        self._baseline_visible_hwnds = baseline_hwnds if baseline_visible_hwnds is None else baseline_visible_hwnds
        self._baseline_titles = baseline_titles
        self._new_windows: dict[int, int] = {}
        self._preferred_hwnd = preferred_hwnd
        self._trace_id = trace_id
        self.control = None

    def _has_reused_tab_evidence(self, hwnd: int, title: str | None) -> bool:
        return hwnd == self._preferred_hwnd or (
            self._baseline_titles is not None and title is not None and hwnd in self._baseline_titles
            and title != self._baseline_titles[hwnd]
        )

    @staticmethod
    def _elapsed_ms(started: float) -> float:
        return round((time.monotonic() - started) * 1000, 1)

    def _log_step(self, step: str, attempt: int, *, debug=False, **fields) -> None:
        details = dict(trace_id=self._trace_id, attempt=attempt, hwnd=self._hwnd, **fields)
        log = wxlog.debug if debug else wxlog.info
        log(f"链接浏览器 {step}: {details}", extra={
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
            wxlog.debug(
                "链接浏览器 UIA 节点已失效: %s", exc,
                extra={"event": "wechat.link.browser.uia_stale",
                       "win32_error_code": getattr(exc, "hresult", exc.args[0] if exc.args else None)},
            )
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
        button = dict(control_type="ButtonControl", class_name="AppMenuButton", max_nodes=5000)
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
        baseline_visible = self._baseline_visible_hwnds

        def from_handle(hwnd):
            if not hwnd or time.monotonic() >= deadline:
                return
            try:
                info = self.browser_window_info(hwnd)
                if info is not None:
                    yield info.hwnd, info.pid, info.visible, info.title, None
            except Exception as exc:
                wxlog.debug(f"链接浏览器 HWND 读取失败: hwnd={hwnd} error={exc}")

        yield from from_handle(self._preferred_hwnd)
        if baseline_visible is None or foreground not in baseline_visible:
            yield from from_handle(foreground)
        if baseline_visible is not None and time.monotonic() < deadline:
            windows = self._browser_windows() or []

            def binding_priority(window):
                return window.hwnd in baseline_visible, not self._has_reused_tab_evidence(window.hwnd, window.title)

            for window in sorted(windows, key=binding_priority):
                yield window.hwnd, window.pid, window.visible, window.title, None
            if foreground in baseline_visible:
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
                        yield hwnd, pid, not getattr(control, "IsOffscreen", False), None, control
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
            for hwnd, pid, visible, title, control in self._browser_candidates(foreground, scan_desktop, deadline):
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
                owned = self._baseline_visible_hwnds is not None and hwnd not in self._baseline_visible_hwnds
                reused = self._baseline_visible_hwnds is not None and not owned
                if owned:
                    self._new_windows[hwnd] = pid
                reuse_evidence = reused and self._has_reused_tab_evidence(hwnd, title)
                if reused and hwnd != foreground and not reuse_evidence:
                    detail["reject_reason"] = "baseline_background"
                    continue
                if reused and orphan is not None and hwnd != self._preferred_hwnd:
                    detail["reject_reason"] = "new_window_detected"
                    continue
                if reused and not reuse_evidence and self._baseline_titles is not None:
                    detail["reject_reason"] = "baseline_unchanged"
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
                elif owned:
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

    def _owned_native_browser(self):
        info = self.browser_window_info(self._hwnd)
        if info is None or info.hwnd != self._hwnd or not info.visible or info.pid != self._pid:
            return None
        if self._baseline_visible_hwnds is not None and self._hwnd in self._baseline_visible_hwnds:
            if not self._has_reused_tab_evidence(info.hwnd, info.title):
                return None
        return info

    def _native_identity_snapshot(self) -> dict:
        """在身份检查失败后读取原 HWND，避免再次访问失效的 UIA 控件。"""
        info = win32.get_window_info(self._hwnd) if self._hwnd else None
        baseline = self._baseline_visible_hwnds
        return {
            "expected_pid": self._pid,
            "preferred_hwnd": self._preferred_hwnd,
            "visible_at_baseline": self._hwnd in baseline if baseline is not None else None,
            "window": None if info is None else {
                "hwnd": info.hwnd,
                "pid": info.pid,
                "class_name": info.class_name,
                "visible": info.visible,
            },
        }

    def _control_is_stale(self):
        try:
            if self.control is None or not self.control.Exists(0):
                return True
            # A property read can fail on an element whose Exists probe just passed.
            identity = self.control.NativeWindowHandle, self.control.ProcessId, self.control.ClassName
            return not all(identity)
        except Exception as exc:
            return self._is_stale_element(exc)

    def _rebind_control(self, deadline):
        if self._owned_native_browser() is None:
            return False
        try:
            control = uia.control_from_handle(self._hwnd)
            if not self._control_identity_is_safe(control, self._hwnd, self._pid):
                return False
            self.control = control
            self._more_button, _ = self._find_more(control, deadline)
            return self._owned_native_browser() is not None
        except EmergencyStopError:
            raise
        except Exception as exc:
            wxlog.debug(f"链接浏览器控件重绑失败: hwnd={self._hwnd} error={exc}")
            return False

    def _identity_is_safe(self) -> bool:
        """确认仍是构造时捕获的同一个微信内置浏览器顶层窗口。"""
        return self._control_identity_is_safe(self.control, self._hwnd, self._pid)

    def _control_identity_is_safe(self, control, hwnd: int, pid: int) -> bool:
        try:
            return (
                bool(hwnd and pid and control is not None and control.Exists(0))
                and int(control.NativeWindowHandle or 0) == hwnd
                and int(control.ProcessId or 0) == pid
                and control.ClassName == self._ui_cls_name
                and str(win32.get_process_name(pid) or "").casefold() == "wechatappex.exe"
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
