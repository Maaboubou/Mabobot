"""微信联系人选择窗口。"""

from __future__ import annotations

import time

from mabowx.core import uia, win32
from mabowx.core.clipboard import set_text
from mabowx.core.locks import check_emergency_stop, uilock
from mabowx.logger import wxlog
from mabowx.param import WxResponse

from ..base import BaseUIWnd
from .popup_base import (
    DIALOG_CLASSES, PopupWindow, _resolve_popup_pid, close_overlay, matches_popup,
    popup_roots, wait_popup_closed,
)


class SelectContactWnd(PopupWindow):
    """转发/群聊等场景下的联系人选择窗口。"""

    _ui_cls_name = "mmui::SessionPickerWindow"

    def __init__(
        self, parent: BaseUIWnd, timeout: float = 2.0, *, previous_hwnds=(),
        pid: int | None = None, owner_hwnd: int | None = None,
    ) -> None:
        self.root = parent
        self.parent = parent
        self._owner_hwnd = int(owner_hwnd or 0)
        self._target_pid = _resolve_popup_pid(parent, pid, self._owner_hwnd or getattr(parent, "HWND", 0))
        self.previous_hwnds = previous_hwnds
        self.control = self._find(timeout)
        self._search_edit = None
        self._leave_edit = None
        self._confirm_btn = None
        self._cancel_btn = None
        try:
            self._cache_controls()
        except BaseException:
            close_overlay(self)
            raise

    def _find(self, timeout: float):
        pid = self._target_pid
        if not pid:
            return None

        def eligible(control):
            return (matches_popup(control, pid, owner_hwnd=self._owner_hwnd)
                    and control.NativeWindowHandle not in self.previous_hwnds
                    and control.NativeWindowHandle)

        for root in popup_roots(self.parent):
            control = uia.find_descendant(
                root.control,
                control_type="WindowControl",
                class_name=self._ui_cls_name,
                timeout=min(timeout, 1.0),
            )
            if eligible(control):
                return control
        deadline = time.monotonic() + timeout
        while True:
            matches = [c for c in uia.find_top_level_controls(self._ui_cls_name, pid=pid) if eligible(c)]
            if matches:
                return matches[0] if len(matches) == 1 else None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    @staticmethod
    def window_baseline(parent, *, pid: int | None = None, owner_hwnd: int | None = None):
        pid = _resolve_popup_pid(parent, pid, owner_hwnd or getattr(parent, "HWND", 0))
        if not pid:
            raise RuntimeError("无法确认联系人选择窗口的来源进程")
        return {w.hwnd for w in win32.enum_windows_by_pid(pid)}

    def _cache_controls(self) -> None:
        if self.control is None:
            return
        self._search_edit = uia.find_descendant(
            self.control,
            control_type="EditControl",
            class_name="mmui::XValidatorTextEdit",
            timeout=1.0,
        )
        self._leave_edit = uia.find_descendant(
            self.control,
            control_type="EditControl",
            class_name="mmui::ChatInputField",
            timeout=1.0,
        )
        self._confirm_btn = uia.find_descendant(
            self.control,
            control_type="ButtonControl",
            class_name="mmui::XOutlineButton",
            automation_id="confirm_btn",
            timeout=1.0,
        )
        self._cancel_btn = uia.find_descendant(
            self.control,
            control_type="ButtonControl",
            class_name="mmui::XOutlineButton",
            automation_id="cancel_btn",
            timeout=1.0,
        )

    def _center(self, control):
        try:
            rect = control.BoundingRectangle
            return int(rect.left + (rect.right - rect.left) // 2), int(rect.top + (rect.bottom - rect.top) // 2)
        except Exception:
            return None

    def search(self, keyword: str, interval: float = 0.1) -> WxResponse:
        edit = self._search_edit
        if edit is None and self.control is not None:
            self._cache_controls()
            edit = self._search_edit
        if edit is None:
            return WxResponse.failure("未找到联系人搜索框")
        point = self._center(edit)
        if point is None:
            return WxResponse.failure("无法定位联系人搜索框")
        uia.click_screen(point[0], point[1], wait=0.4)
        check_emergency_stop()
        edit.SendKeys("{Ctrl}a", waitTime=0.2)
        check_emergency_stop()
        edit.SendKeys(keyword, interval=interval, waitTime=0.5)
        return WxResponse.success()

    def select(self, target: str, timeout: float = 3.0) -> WxResponse:
        """在搜索结果中勾选目标联系人/群。"""
        if self.control is None:
            return WxResponse.failure("选择联系人窗口不存在")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            checkboxes = uia.find_controls(
                self.control,
                control_type="CheckBoxControl",
                class_name="mmui::SearchContactCellView",
                name=target,
                max_results=2,
            )
            if len(checkboxes) > 1:
                return WxResponse.failure(f"同名联系人不唯一：{target}")
            if checkboxes:
                check_emergency_stop()
                checkboxes[0].Click(simulateMove=False, waitTime=0.4)
                return WxResponse.success()
            time.sleep(0.2)
        return WxResponse.failure(f"未找到联系人：{target}")

    def add_message(self, content: str) -> WxResponse:
        """填写“给朋友留言”。"""
        if not content:
            return WxResponse.success()
        edit = self._leave_edit
        if edit is None and self.control is not None:
            self._cache_controls()
            edit = self._leave_edit
        if edit is None:
            return WxResponse.failure("未找到留言输入框")
        try:
            edit.GetValuePattern().SetValue(content)
            return WxResponse.success()
        except Exception:
            pass
        set_text(content)
        point = self._center(edit)
        if point is None:
            return WxResponse.failure("无法定位留言输入框")
        uia.click_screen(point[0], point[1], wait=0.3)
        check_emergency_stop()
        edit.SendKeys("{Ctrl}v", waitTime=0.5)
        return WxResponse.success()

    @uilock
    def confirm(self) -> WxResponse:
        """勾选联系人后，点击“发送”按钮。

        用户确认：选中至少一个对象后发送按钮才会从灰色变为绿色可点。
        复用初始化时缓存的按钮，点击后等待原窗口实际关闭。
        """
        if self.control is None or not self.exists():
            return WxResponse.failure("选择联系人窗口不存在")
        button = self._confirm_btn
        if button is None and self.control is not None:
            self._cache_controls()
            button = self._confirm_btn
        if button is None:
            return WxResponse.failure("未找到发送按钮")
        # 勾选后稍等按钮状态刷新，再按缓存坐标点击。
        time.sleep(0.6)
        try:
            if not button.IsEnabled:
                return WxResponse.failure("联系人发送按钮未启用")
            hwnd = int(self.control.NativeWindowHandle or 0)
            check_emergency_stop()
            button.Click(simulateMove=False, waitTime=0.2)
            deadline = time.monotonic() + 3.0
            while (win32.is_window(hwnd) if hwnd else self.control.Exists(0)):
                if time.monotonic() >= deadline:
                    return WxResponse.failure("联系人选择窗口未关闭")
                time.sleep(0.05)
            return WxResponse.success()
        except Exception as exc:
            return WxResponse.failure(f"无法确认联系人转发: {exc}")

    def close(self) -> bool:
        """Cancel and verify the exact picker has disappeared."""
        control = self.control
        if control is None:
            return True
        hwnd = int(control.NativeWindowHandle or 0)
        if not hwnd or hwnd in self.previous_hwnds or hwnd in {self._owner_hwnd, getattr(self.parent, "HWND", None)}:
            return False
        if wait_popup_closed(hwnd, timeout=0):
            return True
        if not self._target_pid or not matches_popup(
            control, self._target_pid, classes=(self._ui_cls_name,), owner_hwnd=self._owner_hwnd,
        ):
            return False
        try:
            if self._cancel_btn is not None and win32.get_foreground_window() == hwnd:
                check_emergency_stop()
                self._cancel_btn.Click(simulateMove=False, waitTime=0.2)
                if wait_popup_closed(hwnd, timeout=0.2):
                    return True
        except Exception as exc:
            wxlog.debug(f"点击联系人选择窗口取消按钮失败: {exc}")
        if not matches_popup(
            control, self._target_pid, classes=(self._ui_cls_name,), owner_hwnd=self._owner_hwnd,
        ) or int(control.NativeWindowHandle or 0) != hwnd:
            return False
        return self._close_hwnd(hwnd, (self._ui_cls_name, *DIALOG_CLASSES))
