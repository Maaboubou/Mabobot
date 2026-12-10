"""Keep a short WinEvent timeline for a failed link-card operation."""

from __future__ import annotations

from collections import deque
from threading import Event, Thread
from time import monotonic, time

from . import win32


_WINDOW_EVENTS = {
    0x0003: "foreground",
    0x0004: "menu_start",
    0x0005: "menu_end",
    0x0006: "menu_popup_start",
    0x0007: "menu_popup_end",
    0x8000: "window_create",
    0x8001: "window_destroy",
    0x8002: "window_show",
    0x8003: "window_hide",
}


def _process_evidence(pid: int) -> dict:
    """Only report identity and Chromium role, never full command lines."""
    details = {"pid": pid}
    try:
        import psutil

        process = psutil.Process(pid)
        details.update(name=process.name(), parent_pid=process.ppid(), created_at_unix_ms=round(process.create_time() * 1000))
        if details["name"].casefold() == "wechatappex.exe":
            role = next((arg[7:] for arg in process.cmdline() if arg.startswith("--type=")), "")
            details["role"] = role if role in {"gpu-process", "renderer", "utility"} else ("other" if role else "browser")
    except Exception as exc:  # A diagnostic must not mask the resolution error or skip cleanup.
        details["probe_error"] = type(exc).__name__
    return details


class LinkWindowTrace:
    def __init__(self, source_hwnd: int | None, baseline_hwnds: set[int], deadline: float):
        self.source_hwnd = source_hwnd
        self.baseline_hwnds = baseline_hwnds
        self.deadline = deadline
        self._events: deque[dict] = deque(maxlen=128)
        self._actions: deque[dict] = deque(maxlen=32)
        self._event_count = self._action_count = 0
        self._ready = Event()
        self._stop = Event()
        self._thread = Thread(target=self._watch, name="wechat-link-window-trace", daemon=True)
        self._tick = None
        self._start_tick = 0
        self._started_at_unix_ms: int | None = None
        self._ranges: list[str] = []
        self._error: str | None = None
        self._ready_before_click = False

    @classmethod
    def start(cls, source_hwnd: int | None, baseline_hwnds: set[int], deadline: float) -> LinkWindowTrace | None:
        if not win32.is_windows():
            return None
        trace = cls(source_hwnd, baseline_hwnds, deadline)
        try:
            trace._thread.start()
            trace._ready_before_click = trace._ready.wait(min(0.05, max(0, deadline - monotonic()))) and bool(trace._ranges)
        except RuntimeError as exc:
            trace._error = str(exc)
        return trace

    def _offset(self, tick: int) -> int:
        # WinEvent and GetTickCount timestamps are both 32-bit system tick values.
        return ((tick - self._start_tick + 0x80000000) & 0xFFFFFFFF) - 0x80000000

    def mark(self, action: str, **details) -> None:
        tick = self._tick
        self._actions.append({"ms": self._offset(tick()) if tick else None, "action": action, **details})
        self._action_count += 1

    def finish(self, *, failed: bool, browser_hwnd: int | None, browser_pid: int | None) -> dict | None:
        self._stop.set()
        # Give the message loop a chance to drain queued events before reporting.
        if self._thread.ident is not None:
            self._thread.join(0.05 if failed else 0)
        if not failed:
            return None
        events = sorted(self._events.copy(), key=lambda event: event["ms"])
        relevant_hwnds = (self.baseline_hwnds | {self.source_hwnd, browser_hwnd}) - {None, 0}
        relevant_hwnds.update(
            event["hwnd"] for event in events
            if event["class"] == "Chrome_WidgetWin_0" or (browser_pid and event["pid"] == browser_pid)
        )
        window_events = [event for event in events if event["event"] == "foreground"
                         or event["hwnd"] in relevant_hwnds]
        pids = {event["pid"] for event in window_events if event["pid"]}
        return {
            "started_at_unix_ms": self._started_at_unix_ms,
            "hooks": list(self._ranges),
            "ready_before_click": self._ready_before_click,
            "collector_error": self._error,
            "collector_finished": not self._thread.is_alive(),
            "events_overwritten": max(0, self._event_count - len(events)),
            "actions_overwritten": max(0, self._action_count - len(self._actions)),
            "source_hwnd": self.source_hwnd,
            "browser_hwnd": browser_hwnd,
            "browser_pid": browser_pid,
            "actions": list(self._actions),
            "window_events": window_events,
            "observed_processes_at_finish": [_process_evidence(pid) for pid in sorted(pids)],
        }

    def _watch(self) -> None:
        import ctypes
        from ctypes import wintypes

        try:
            import pythoncom

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            tick = ctypes.WinDLL("kernel32").GetTickCount
            tick.argtypes, tick.restype = [], wintypes.DWORD
            self._start_tick = tick()
            self._started_at_unix_ms = round(time() * 1000)
            self._tick = tick

            callback_type = ctypes.WINFUNCTYPE(
                None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG,
                wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
            )
            set_hook = user32.SetWinEventHook
            set_hook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, callback_type,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
            set_hook.restype = wintypes.HANDLE
            unhook = user32.UnhookWinEvent
            unhook.argtypes, unhook.restype = [wintypes.HANDLE], wintypes.BOOL
            get_ancestor = user32.GetAncestor
            get_ancestor.argtypes, get_ancestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
            get_pid = user32.GetWindowThreadProcessId
            get_pid.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            get_pid.restype = wintypes.DWORD
            get_class = user32.GetClassNameW
            get_class.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            get_class.restype = ctypes.c_int

            @callback_type
            def on_event(_hook, event, hwnd, object_id, child_id, thread_id, event_tick):
                if not hwnd or (event >= 0x8000 and (object_id != 0 or child_id != 0)):
                    return
                if event >= 0x8000 and get_ancestor(hwnd, 2) not in (None, hwnd):  # GA_ROOT
                    return
                pid = wintypes.DWORD()
                get_pid(hwnd, ctypes.byref(pid))
                name = ctypes.create_unicode_buffer(128)
                get_class(hwnd, name, len(name))
                self._events.append({
                    "ms": self._offset(event_tick), "event": _WINDOW_EVENTS[event], "hwnd": hwnd,
                    "pid": pid.value or None, "tid": thread_id, "class": name.value or None,
                })
                self._event_count += 1

            hooks = []
            errors = []
            try:
                for start, end, name in ((0x0003, 0x0007, "foreground_menu"), (0x8000, 0x8003, "window")):
                    hook = set_hook(start, end, None, on_event, 0, 0, 0)  # WINEVENT_OUTOFCONTEXT
                    if hook:
                        hooks.append(hook)
                        self._ranges.append(name)
                    else:
                        errors.append(f"{name}: {ctypes.get_last_error()}")
                self._error = ", ".join(errors) or None
                self._ready.set()
                if hooks:
                    while monotonic() < self.deadline and not self._stop.wait(0.01):
                        pythoncom.PumpWaitingMessages()
                    pythoncom.PumpWaitingMessages()
            finally:
                for hook in hooks:
                    unhook(hook)
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            self._ready.set()
