"""Windows thread-owned global hotkey registration."""

from __future__ import annotations

import ctypes
import logging
import os
import threading
from ctypes import wintypes

DEFAULT_HOTKEY = "Ctrl+Alt+F12"
_MODIFIERS = {"Ctrl": 2, "Alt": 1, "Shift": 4, "Win": 8}
_KEYS = {
    **{chr(i): i for i in range(ord("A"), ord("Z") + 1)},
    **{str(i): ord(str(i)) for i in range(10)},
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
    "Pause": 0x13, "Escape": 0x1B, "Space": 0x20, "Home": 0x24, "End": 0x23,
    "Insert": 0x2D, "Delete": 0x2E, "PageUp": 0x21, "PageDown": 0x22,
}
_NAMES = {name.casefold(): name for name in (*_MODIFIERS, *_KEYS)}
_NAMES.update(control="Ctrl", meta="Win", windows="Win", esc="Escape")


def normalize_hotkey(spec: str) -> str:
    if not isinstance(spec, str):
        raise ValueError("快捷键必须是字符串")
    if not spec.strip():
        return ""
    names = [_NAMES.get(part.strip().casefold()) for part in spec.split("+")]
    if None in names or len(names) != len(set(names)):
        raise ValueError("快捷键含有未知或重复的按键")
    keys = [key for key in names if key in _KEYS]
    if len(keys) != 1:
        raise ValueError("快捷键需要一个主键")
    mods = [key for key in _MODIFIERS if key in names]
    if not mods and (len(keys[0]) == 1 or keys[0] == "Space"):
        raise ValueError("字母、数字或空格需要搭配修饰键")
    return "+".join([*mods, keys[0]])


def parse_hotkey(spec: str) -> tuple[int, int]:
    normalized = normalize_hotkey(spec)
    if not normalized:
        return 0, 0
    *mods, key = normalized.split("+")
    return sum(_MODIFIERS[mod] for mod in mods), _KEYS[key]


class _Message(ctypes.Structure):
    _fields_ = [*wintypes.MSG._fields_, ("lPrivate", wintypes.DWORD)]


class _WindowsBackend:
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012

    def __init__(self):
        self.api = ctypes.WinDLL("user32", use_last_error=True)
        self.thread_id = 0

    def register(self, mods, key):
        # Create the thread queue before publishing readiness to stop().
        self.message = _Message()
        self.api.PeekMessageW(ctypes.byref(self.message), None, 0, 0, 0)
        self.thread_id = threading.get_native_id()
        if not self.api.RegisterHotKey(None, 1, mods | 0x4000, key):
            raise ctypes.WinError(ctypes.get_last_error())

    def listen(self, callback):
        while True:
            result = self.api.GetMessageW(ctypes.byref(self.message), None, 0, 0)
            if result == 0:
                return
            if result < 0:
                raise ctypes.WinError(ctypes.get_last_error())
            if self.message.message == self.WM_HOTKEY and self.message.wParam == 1:
                callback()

    def wake(self):
        if not self.api.PostThreadMessageW(self.thread_id, self.WM_QUIT, 0, 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def unregister(self):
        self.api.UnregisterHotKey(None, 1)


class GlobalHotkeyManager:
    def __init__(self, callback, hotkey_spec=DEFAULT_HOTKEY, *, backend=None, on_registration=None):
        self._callback = callback
        self._on_registration = on_registration
        self._spec = normalize_hotkey(hotkey_spec)
        self._backend = backend
        if backend is None and os.name == "nt":
            self._backend = _WindowsBackend()
        self._lock = threading.RLock()
        self._thread = None
        self._registered = False
        self._error = ""

    def status(self):
        with self._lock:
            return {"hotkey": self._spec, "registered": self._registered, "error": self._error}

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self.status()
            self._error = ""
            if self._spec and self._backend is None:
                self._error = "仅 Windows 支持全局快捷键"
            elif self._spec:
                ready = threading.Event()
                self._thread = threading.Thread(target=self._run, args=(ready,),
                                                daemon=True, name="launcher-hotkey")
                self._thread.start()
                ready.wait()
            return self.status()

    def _report_registration(self, registered, error="", win32_error_code=None):
        if self._on_registration is not None:
            try:
                self._on_registration(self._spec, registered, error, win32_error_code)
            except Exception:
                logging.getLogger(__name__).exception("记录全局快捷键注册结果失败")

    def _run(self, ready):
        try:
            try:
                self._backend.register(*parse_hotkey(self._spec))
            except Exception as exc:
                self._error = f"快捷键不可用：{exc}"
                self._report_registration(False, self._error, getattr(exc, "winerror", None))
                logging.getLogger(__name__).warning("%s", self._error)
                return
            self._registered = True
            self._report_registration(True, win32_error_code=0)
            ready.set()
            self._backend.listen(self._callback)
        except Exception as exc:
            self._error = f"快捷键不可用：{exc}"
            logging.getLogger(__name__).warning("%s", self._error)
        finally:
            try:
                if self._registered:
                    self._backend.unregister()
            finally:
                self._registered = False
                ready.set()

    def stop(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                if self._registered:
                    self._backend.wake()
                self._thread.join()
            self._thread = None

    def update(self, hotkey_spec):
        spec = normalize_hotkey(hotkey_spec)
        with self._lock:
            if spec != self._spec:
                self.stop()
                self._spec = spec
            return self.start()
