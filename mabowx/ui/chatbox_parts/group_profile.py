"""Read group information and safely close the profile sidebar."""

from __future__ import annotations

import time

from mabowx.core import uia
from mabowx.core.locks import check_emergency_stop, uilock
from mabowx.core.win32 import force_foreground, get_foreground_window

from ..component import close_overlay, managed_overlay


class ChatMoreInfoWnd:
    """群资料面板。

    群昵称读取是微信 UI 适配能力，必须由 mabowx 自己完成。宿主程序只
    读取字符串，不需要替换类、遍历 UIA 控件或拦截写入方法。
    """

    _more_button_aid = (
        "content_view.top_content_view.title_h_view.right_v_view."
        "right_content_h_view.right_content_v_view.right_ui_.more_button"
    )
    _panel_class_name = "mmui::ChatRoomMemberInfoView"

    def __init__(self, parent=None) -> None:
        self.parent = parent
        self.root = getattr(parent, "control", None)
        self.panel = None
        self.more_button = None
        self._opened_by_us = False
        try:
            self._open()
        except BaseException:
            close_overlay(self)
            raise

    def _find_open_panel(self, timeout: float = 0.3):
        if self.root is None:
            return None
        try:
            return uia.find_native_descendant(self.root, class_name=self._panel_class_name)
        except AttributeError:
            return uia.find_descendant(self.root, class_name=self._panel_class_name, timeout=timeout)

    def _focus_target(self) -> int:
        hwnd = int(getattr(self.root, "NativeWindowHandle", 0) or 0)
        if not hwnd:
            raise RuntimeError("群昵称读取缺少目标窗口句柄")
        if get_foreground_window() != hwnd:
            force_foreground(hwnd)
        if get_foreground_window() != hwnd:
            raise RuntimeError("群昵称读取未能取得目标窗口焦点")
        return hwnd

    def _find_more_button(self):
        try:
            button = uia.find_native_descendant(self.root, automation_id=self._more_button_aid)
            if button and button.ControlTypeName == "ButtonControl" and button.Name == "聊天信息":
                return button
            return None
        except AttributeError:
            pass
        return uia.find_descendant(
            self.root, control_type="ButtonControl", name="聊天信息",
            automation_id=self._more_button_aid, timeout=0,
        )

    def _click_more(self, more) -> bool:
        self._focus_target()
        import win32gui
        hwnd = int(self.root.NativeWindowHandle)
        rect = more.BoundingRectangle
        point = (int((rect.left + rect.right) // 2), int((rect.top + rect.bottom) // 2))
        hit = win32gui.WindowFromPoint(point)
        if int(win32gui.GetAncestor(hit, 2) or hit) != hwnd:
            raise RuntimeError("聊天信息按钮被其他窗口遮挡")
        uia.click_screen(*point, wait=0.05)
        return True

    def _wait_panel(self, timeout: float):
        deadline = time.monotonic() + timeout
        while True:
            check_emergency_stop()
            panel = self._find_open_panel(timeout=0)
            if panel is not None or time.monotonic() >= deadline:
                return panel
            time.sleep(0.025)

    def _open(self) -> None:
        if self.root is None:
            return
        self._focus_target()
        existing = self._find_open_panel(timeout=0)
        if existing is not None:
            self.panel = existing
            return
        # Poll actual UI state instead of fixed sleeps. Recover once after
        # restoring the same window; check for late opening before clicking again.
        for attempt in range(2):
            check_emergency_stop()
            if attempt:
                show = getattr(self.parent, "show", None)
                if callable(show):
                    show()
                hwnd = int(getattr(self.parent, "HWND", 0) or 0)
                if hwnd:
                    self.root = uia.control_from_handle(hwnd)
                existing = self._find_open_panel(timeout=0)
                if existing is not None:
                    self.panel = existing
                    self._opened_by_us = True
                    return
            more = self._find_more_button()
            if more is None:
                continue
            self.more_button = more
            try:
                self._opened_by_us = True
                self._click_more(more)
            except RuntimeError:
                if attempt:
                    raise
                continue
            panel = self._wait_panel(0.4 if not attempt else 1.2)
            if panel is not None:
                self.panel = panel
                self._opened_by_us = True
                return
        raise RuntimeError("聊天信息侧栏未打开（点击及同窗口恢复均未成功）")

    @staticmethod
    def _control_identity(control) -> tuple:
        try:
            runtime_id = tuple(int(value) for value in control.GetRuntimeId())
        except Exception:
            runtime_id = ()
        if runtime_id:
            return ("runtime", *runtime_id)
        try:
            rect = control.BoundingRectangle
            rectangle = (
                int(rect.left),
                int(rect.top),
                int(rect.right),
                int(rect.bottom),
            )
        except Exception:
            rectangle = ()
        try:
            return (
                "properties",
                str(getattr(control, "Name", "") or ""),
                str(getattr(control, "ClassName", "") or ""),
                str(getattr(control, "AutomationId", "") or ""),
                rectangle,
            )
        except Exception:
            return ("object", id(control))

    def get_item_control(self, item: str, *, max_tabs: int = 64):
        """Find a virtualized chat-info row using keyboard focus traversal.

        WeChat 4.1 renders the settings below the member grid, but those rows
        are not children of the exposed UIA tree.  They become real controls
        only while Tab moves focus through the side panel.  This is the same
        navigation used by the former application-side compatibility patch, now owned
        by mabowx and bounded to this exact chat window.
        """
        if self.root is None or self.panel is None:
            return None
        try:
            expected_hwnd = int(getattr(self.root, "NativeWindowHandle", 0) or 0)
        except Exception:
            expected_hwnd = 0
        try:
            check_emergency_stop()
            self.root.SetFocus()
        except Exception:
            try:
                check_emergency_stop()
                self.panel.SetFocus()
            except Exception:
                return None

        seen: set[tuple] = set()
        for _ in range(max(1, int(max_tabs))):
            check_emergency_stop()
            if expected_hwnd and get_foreground_window() != expected_hwnd:
                raise RuntimeError("群昵称读取期间目标窗口失去焦点")
            try:
                check_emergency_stop()
                self.root.SendKeys("{Tab}", waitTime=0.03)
                control = uia.get_focused_control()
            except Exception:
                continue
            if control is None:
                continue
            identity = self._control_identity(control)
            if identity in seen:
                break
            seen.add(identity)
            try:
                top = control.GetTopLevelControl()
                top_hwnd = int(getattr(top, "NativeWindowHandle", 0) or 0)
                if expected_hwnd and top_hwnd != expected_hwnd:
                    break
                name = str(getattr(control, "Name", "") or "").strip()
                control_type = str(
                    getattr(control, "ControlTypeName", "") or ""
                )
            except Exception:
                continue
            if name == item and control_type == "ButtonControl":
                return control
        return None

    def close(self) -> bool:
        """Close only the side panel opened by this instance.

        Never send Esc to the chat root: when panel opening failed, Esc closes
        the detached listener window itself.
        """
        if not self._opened_by_us or self.root is None:
            return True
        panel = self._find_open_panel(timeout=0)
        if panel is None:
            self._opened_by_us = False
            return True
        try:
            self._focus_target()
            more = self._find_more_button()
            if more is None:
                return False
            self._click_more(more)
        except Exception:
            return False
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            check_emergency_stop()
            if self._find_open_panel(timeout=0) is None:
                self._opened_by_us = False
                self.panel = None
                return True
            time.sleep(0.05)
        return False

    @staticmethod
    def _text_values(control, *, max_nodes: int = 80) -> list[str]:
        ignored = {"我在本群的昵称", "编辑", "进入", "返回"}
        result: list[str] = []
        for candidate in (control, *list(uia.iter_descendants(control, max_nodes=max_nodes))):
            try:
                name = str(getattr(candidate, "Name", "") or "").strip()
                control_type = str(
                    getattr(candidate, "ControlTypeName", "") or ""
                )
                class_name = str(getattr(candidate, "ClassName", "") or "")
            except Exception:
                continue
            if (
                name
                and name not in ignored
                and len(name) <= 64
                and (
                    control_type in {"TextControl", "EditControl"}
                    or class_name == "mmui::XTextView"
                )
                and name not in result
            ):
                result.append(name)
        return result

    def _nickname_setting_candidates(self) -> list[str]:
        """Read only the setting row labelled ``我在本群的昵称``."""
        if self.root is None:
            return []
        hwnd = self._focus_target()
        label = self.get_item_control("我在本群的昵称")
        if label is None:
            # Compatibility fallback for builds that expose the row normally.
            label = uia.find_descendant(
                self.root,
                control_type="ButtonControl",
                name="我在本群的昵称",
                timeout=0.5,
            )
        if label is None:
            return []

        if get_foreground_window() != hwnd:
            raise RuntimeError("群昵称读取期间目标窗口失去焦点")
        # Only values inside the exact nickname row are evidence. Walking up
        # to the panel can mistake a group name or member name for our nickname.
        return self._text_values(label)

    def get_my_nickname(self) -> str:
        candidates = self._nickname_setting_candidates()
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise RuntimeError(f"群昵称设置值不唯一: {candidates!r}")
        raise RuntimeError("未读取到“我在本群的昵称”")


class _GroupProfileMixin:
    @uilock
    def get_group_my_nickname(self) -> str:
        """从群资料面板只读返回当前账号的群昵称。"""
        with managed_overlay(ChatMoreInfoWnd(self.root)) as wnd:
            return wnd.get_my_nickname()
