"""微信通用对话框与更新提示。"""

from __future__ import annotations

import time

from mabowx.core import uia, win32
from mabowx.core.locks import check_emergency_stop, deadline_after, poll_wait, uilock
from mabowx.logger import wxlog
from mabowx.param import WxResponse

from ..base import BaseUIWnd
from .popup_base import DIALOG_CLASSES, PopupWindow, _resolve_popup_pid, close_overlay, find_button, matches_popup


class UpdateWindow(PopupWindow):
    """WeChat's process-wide update modal.

    The dialog can make ordinary UIA clicks return successfully while WeChat
    silently ignores the requested chat operation.  Dismiss it by verified
    screen coordinates and confirm the dedicated HWND is gone.
    """

    _ui_cls_name = "mmui::UpdateWindow"

    def __init__(self, parent: BaseUIWnd, timeout: float = 0.2, *, deadline=None) -> None:
        self.root = parent
        self.parent = parent
        self.control = None
        self.HWND = None
        candidates = uia.find_top_level_controls(
            class_name=self._ui_cls_name,
            pid=getattr(parent, "pid", None),
            max_results=3, deadline=deadline_after(timeout, deadline),
        )
        if candidates:
            self.control = candidates[0]
            self._sync_hwnd()

    @uilock
    def ignore(self, timeout: float = 2.0, *, deadline=None) -> bool:
        """Choose "ignore this update" and verify the modal really closed."""
        if self.control is None or not self.exists():
            return True
        deadline = deadline_after(timeout, deadline)
        point = None

        def report(reason: str) -> None:
            try:
                foreground = win32.get_foreground_window()
                cursor = win32.get_cursor_position()
                hit = win32.get_root_window_at_point(*point) if point else None
            except Exception:
                foreground = cursor = hit = None
            wxlog.warning(
                f"微信更新弹窗关闭失败: {reason}; hwnd={self.HWND} "
                f"foreground={foreground} point={point} hit={hit} cursor={cursor}"
            )

        # 必须激活弹窗本身。激活被模态窗口阻塞的聊天窗口不能保证
        # 随后的全局坐标点击落在更新弹窗上。
        try:
            self._sync_hwnd()
            if not self.HWND:
                report("弹窗没有窗口句柄")
                return False
            if win32.get_foreground_window() != self.HWND:
                win32.force_foreground(self.HWND)
            if win32.get_foreground_window() != self.HWND:
                report("弹窗未能切到前台，取消点击")
                return False
        except Exception as exc:
            report(f"激活弹窗异常: {exc}")
            return False

        # 激活后重新读取按钮，避免使用窗口移动前的坐标。
        button = find_button(
            self.control, ("忽略本次更新", "Ignore This Update", "Ignore this update"),
            timeout=min(max(timeout, 0.1), 1.0), deadline=deadline, search_depth=8,
        )
        if button is None:
            report("未找到忽略按钮")
            return False
        try:
            if not button.IsEnabled or button.IsOffscreen:
                report("忽略按钮不可用或不在屏幕内")
                return False
            rect = button.BoundingRectangle
            left, top, right, bottom = (
                int(rect.left),
                int(rect.top),
                int(rect.right),
                int(rect.bottom),
            )
            if right <= left or bottom <= top:
                report("忽略按钮坐标无效")
                return False
            point = ((left + right) // 2, (top + bottom) // 2)
            if (
                win32.get_foreground_window() != self.HWND
                or win32.get_root_window_at_point(*point) != self.HWND
            ):
                report("按钮被遮挡或前台已变化，取消点击")
                return False
            if time.monotonic() >= deadline:
                return False
            uia.click_screen(*point, wait=0)
        except Exception as exc:
            report(f"点击异常: {exc}")
            return False

        while time.monotonic() < deadline:
            if self.HWND and not win32.is_window(self.HWND):
                wxlog.info("已忽略微信本次更新提示")
                return True
            if not self.exists():
                wxlog.info("已忽略微信本次更新提示")
                return True
            poll_wait(deadline)
        report("已发送忽略按钮点击，但弹窗仍存在")
        return False


class WeChatDialog(PopupWindow):
    """通用微信对话框。"""

    _dialog_classes = DIALOG_CLASSES

    def __init__(
        self, parent: BaseUIWnd, wait: float = 3.0, *,
        pid: int | None = None, owner_hwnd: int | None = None,
    ) -> None:
        self.root = parent
        self.parent = parent
        self._owner_hwnd = int(
            owner_hwnd or getattr(parent, "HWND", 0) or getattr(getattr(parent, "root", None), "HWND", 0) or 0
        )
        self._target_pid = _resolve_popup_pid(parent, pid, self._owner_hwnd)
        self._wait = wait
        self._cached_control = None

    @property
    def control(self):
        """动态查找当前可见对话框。"""
        if self._cached_control is not None and self._cached_control.Exists(0):
            return self._cached_control
        self._cached_control = self._find()
        return self._cached_control

    def _find(self):
        deadline = time.monotonic() + self._wait
        pid, owner = self._target_pid, self._owner_hwnd
        while time.monotonic() < deadline:
            for class_name in self._dialog_classes:
                if self.parent is not None and self.parent.exists():
                    control = uia.find_descendant(
                        self.parent.control, class_name=class_name, timeout=0.5,
                    )
                    if matches_popup(control, pid):
                        return control
                if pid and owner:
                    matches = [control for control in uia.find_top_level_controls(class_name, pid=pid)
                               if matches_popup(control, pid, owner_hwnd=owner)]
                    if len(matches) == 1:
                        return matches[0]
            time.sleep(0.2)
        return None

    def __enter__(self):
        self._cached_control = self.control
        return self

    def __exit__(self, *exc):
        close_overlay(self)

    def close(self) -> bool:
        control = self._cached_control
        if control is None or not control.Exists(0) or getattr(control, "IsOffscreen", False):
            return True
        hwnd = int(control.NativeWindowHandle or 0)
        pid, owner = self._target_pid, self._owner_hwnd
        if not pid or not matches_popup(control, pid, classes=self._dialog_classes):
            return False
        if hwnd and hwnd != owner:
            if owner and matches_popup(control, pid, owner_hwnd=owner):
                return self._close_hwnd(hwnd, self._dialog_classes)
            return False
        # An embedded dialog can share the chat's HWND. Use its own cancel
        # button so that an Esc cannot close the chat window.
        cancel = find_button(control, ("取消", "Cancel"), timeout=0)
        if cancel is None:
            return False
        check_emergency_stop()
        cancel.Click(simulateMove=False, waitTime=0.2)
        return not control.Exists(0) or bool(getattr(control, "IsOffscreen", False))

    def exists(self, wait: float = 0.0) -> bool:
        control = self.control
        return bool(control is not None and control.Exists(wait))

    def get_all_text(self) -> list[str]:
        """收集对话框内所有可读文本。"""
        if not self.exists():
            return []
        result: list[str] = []
        stack = [self.control]
        while stack:
            current = stack.pop()
            try:
                if current.ControlTypeName in ("TextControl", "EditControl", "ButtonControl"):
                    name = current.Name
                    if name:
                        result.append(str(name))
            except Exception:
                pass
            try:
                children = current.GetChildren()
            except Exception:
                children = []
            stack.extend(reversed(children))
        return result

    @uilock
    def click_button(self, text: str, move: bool = True) -> WxResponse:
        """点击对话框内指定文本的按钮。"""
        if not self.exists():
            return WxResponse.failure("对话框不存在")
        control = uia.find_descendant(
            self.control,
            control_type="ButtonControl",
            name=text,
            timeout=self._wait,
        )
        if control is None:
            return WxResponse.failure(f"未找到按钮：{text}")
        try:
            check_emergency_stop()
            control.Click(simulateMove=move, waitTime=0.5)
            return WxResponse.success()
        except Exception as exc:
            return WxResponse.error(f"点击按钮失败: {exc}")
