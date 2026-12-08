"""Independent chat windows and the WeChat login window."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from mabowx.core import uia
from mabowx.core.locks import check_emergency_stop
from mabowx.core.win32 import get_process_path, get_window_info, is_window
from mabowx.logger import wxlog

from .base import BaseUIWnd
from .chatbox import ChatBox
from .chatbox_parts.controls import is_chatroom_control, iter_chat_title_labels

if TYPE_CHECKING:
    from .main import WeChatMainWnd


def is_wechat_qt_window_class(class_name: str) -> bool:
    """Match Qt's versioned top-level class used by WeChat 4.x."""
    value = str(class_name or "")
    return value.startswith("Qt") and value.endswith("QWindowIcon")


class WeChatSubWnd(BaseUIWnd):
    """独立聊天窗口。"""

    _ui_cls_name = "mmui::ChatSingleWindow"
    _owned_control = uia.ThreadLocalField()
    _control_revision = 0

    @property
    def control(self):
        bound = self._owned_control
        if bound is not None and bound[0] == self._control_revision:
            return bound[1]
        if not self.HWND:
            return None
        info = get_window_info(self.HWND)
        if (info is None or info.pid != self._binding_pid or info.title != self._binding_title
                or not is_wechat_qt_window_class(info.class_name)):
            return None
        control = uia.control_from_handle(self.HWND)
        if control is not None:
            self._owned_control = (self._control_revision, control)
        return control

    @control.setter
    def control(self, value):
        self._control_revision += 1
        self._owned_control = (self._control_revision, value)

    def __init__(
        self,
        control=None,
        root: WeChatMainWnd | None = None,
        expected_who: str | None = None,
        expected_hwnd: int | None = None,
    ) -> None:
        self.root = root
        self._expected_who = str(expected_who or "").strip()
        self.HWND = int(expected_hwnd or 0) or None
        self.resize_enabled = bool(getattr(root, "resize_enabled", True))
        self._auto_resize_done = False
        self._chatbox_lock = threading.Lock()
        self.control = control
        self._sync_hwnd()
        info = get_window_info(self.HWND) if self.HWND else None
        self._binding_pid = info.pid if info is not None else self.pid
        self._binding_title = info.title if info is not None else self._expected_who
        self._binding_class = info.class_name if info is not None else None

    def exists(self, wait: float = 0.0) -> bool:
        """同时校验 UIA 对象和真实顶层 HWND。

        微信窗口关闭后的短时间内，UIA ``Exists()`` 仍可能返回 True；若
        只信 UIA，监听器会把已经消失的窗口误判为健康并发生假重绑。
        """
        if not super().exists(wait):
            return False
        self._sync_hwnd()
        if not self.HWND or not is_window(self.HWND):
            return False

        return self._matches_window_identity()

    def poll_exists(self) -> bool:
        if self.HWND:
            return self._matches_window_identity()
        return self.exists()

    def _matches_window_identity(self) -> bool:
        # HWND 会被 Windows 复用；仅检查 IsWindow 会把复用后的其他微信
        # 窗口误认成旧聊天窗口，继而让监听线程形成“窗口健康、回调失效”的
        # 假状态。这里用一次轻量 Win32 直查核对完整身份。
        info = get_window_info(self.HWND)
        if info is None:
            return False
        expected_pid = int(getattr(self.root, "pid", 0) or self.pid or 0)
        expected_title = self.who
        if expected_pid and info.pid != expected_pid:
            return False
        if not is_wechat_qt_window_class(info.class_name) or not info.visible:
            return False
        if expected_title and info.title != expected_title:
            return False
        return True

    def show(self) -> None:
        super().show()
        dismiss = getattr(self.root, "dismiss_update_window", None)
        now = time.monotonic()
        if callable(dismiss) and now - getattr(self.root, "_subwindow_update_check_at", float("-inf")) >= 2.0:
            self.root._subwindow_update_check_at = now
            dismiss()

    def auto_resize(self, force: bool = False) -> None:
        """独立窗口出现后拉大，默认只执行一次。"""
        if not self.resize_enabled:
            return
        if self._auto_resize_done and not force:
            return
        super().auto_resize()
        self._auto_resize_done = True

    @property
    def who(self) -> str:
        # An exact Win32 title match is authoritative.  Generic Qt UIA roots
        # may report ``Weixin`` or another container name instead of the chat.
        if self._expected_who:
            return self._expected_who
        try:
            name = str(self.control.Name or "")
            resolved = name.splitlines()[0].strip() if name else ""
            return resolved
        except Exception:
            return ""

    def get_chatbox(self):
        """获取独立窗口聊天页 ChatBox（每个子窗口实例缓存一个）。"""
        binding = self.HWND, self._control_revision
        with self._chatbox_lock:
            box = getattr(self, "_chatbox", None)
            if box is None or binding != self._chatbox_binding:
                box = ChatBox(self)
                self._chatbox = box
                self._chatbox_binding = binding
            return box

    def chat_info(self) -> dict[str, object]:
        """读取当前独立窗口聊天信息。"""
        control = self.control
        if control is None or not self.exists():
            self._chat_info_cache = None
            return {"chat_name": self.who, "exists": False}
        chat_name = self.who
        key = (self.HWND, chat_name, self._control_revision)
        is_chatroom = is_chatroom_control(control)
        cached = getattr(self, "_chat_info_cache", None)
        if (cached is not None and cached[0] == key
                and (not is_chatroom or cached[1]["chat_type"] == "group")):
            return cached[1].copy()
        result: dict[str, object] = {
            "chat_name": chat_name,
            "exists": True,
            "pid": self.pid,
            "hwnd": self.HWND,
        }
        found_name = False
        for label, value in iter_chat_title_labels(control):
            if label.endswith("current_chat_name_label"):
                result["chat_name"] = value
                found_name = True
            else:
                result["chat_count"] = value
            if found_name and "chat_count" in result:
                break
        result["chat_type"] = "group" if is_chatroom or result.get("chat_count") else "user"
        if self.HWND and chat_name and (result["chat_type"] == "group" or found_name):
            self._chat_info_cache = (key, result.copy())
        return result

    def close(self) -> None:
        if self.control is None or not self.exists():
            return
        try:
            check_emergency_stop()
            self.control.SendKeys("{Esc}", waitTime=0.5)
        except Exception:
            pass


class WeChatLoginWnd(BaseUIWnd):
    """微信登录窗口。"""

    _ui_cls_name = "mmui::LoginWindow"
    _ui_name = "微信"

    def __init__(self, debug: bool = False) -> None:
        self.debug = debug
        wxlog.set_debug(debug)
        self.control = uia.find_top_level_control(self._ui_cls_name, timeout=3.0)
        if self.control is not None:
            self._sync_hwnd()

    @property
    def path(self) -> str | None:
        return self._app_path()

    @staticmethod
    def _app_path() -> str | None:
        from .main import _iter_wechat_processes

        """定位微信可执行文件。"""
        env_progfiles = os.environ.get("ProgramFiles", r"C:\Program Files")
        env_progfiles_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates = [
            r"D:\Weixin\Weixin.exe",
            Path(env_progfiles) / "Tencent" / "Weixin" / "Weixin.exe",
            Path(env_progfiles_x86) / "Tencent" / "WeChat" / "WeChat.exe",
            Path(env_progfiles) / "Tencent" / "WeChat" / "WeChat.exe",
        ]
        for proc in _iter_wechat_processes():
            exe = get_process_path(proc.pid)
            if exe and Path(exe).exists():
                return exe
        for candidate in candidates:
            path = Path(candidate)
            if path.exists():
                return str(path)
        return None

    def open(self, wait: float = 5.0) -> "WeChatLoginWnd":
        """启动微信并等待登录窗口出现。"""
        if self.exists():
            return self
        exe = self._app_path()
        if not exe:
            raise RuntimeError("未找到微信安装路径")
        os.startfile(exe)  # type: ignore[attr-defined]
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            self.control = uia.find_top_level_control(self._ui_cls_name, timeout=1.0)
            if self.control is not None:
                self._sync_hwnd()
                return self
            time.sleep(0.3)
        raise RuntimeError("等待微信登录窗口超时")

    def reopen(self) -> "WeChatLoginWnd":
        self.shutdown()
        time.sleep(1.0)
        return self.open()

    def shutdown(self) -> None:
        from .main import kill_wechat_processes

        kill_wechat_processes()
        self.control = None
        self.HWND = None

    def login(self) -> bool:
        """点击登录/进入微信按钮。

        注意：仅在登录窗口存在时调用；需要用户在微信中已完成扫码。
        """
        if not self.exists():
            return False
        for name in ("进入微信", "登录"):
            button = uia.find_descendant(
                self.control, control_type="ButtonControl", name=name, timeout=1.0
            )
            if button is not None and button.IsEnabled:
                check_emergency_stop()
                button.Click(waitTime=1.0)
                return True
        return False
