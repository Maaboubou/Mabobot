"""左侧导航栏。"""

from __future__ import annotations

import time

from mabowx.core import uia
from mabowx.core.selectors import runtime_selector
from mabowx.core.locks import check_emergency_stop, deadline_after, poll_wait, uilock

from .base import BaseUISubWnd, BaseUIWnd


class NavigationBox(BaseUISubWnd):
    """主窗口左侧导航栏。"""

    _ui_cls_name = "mmui::MainTabBar"

    def __init__(self, root: BaseUIWnd) -> None:
        self.root = root
        self.parent = None
        self.control = None

    def _buttons(self, *, deadline=None):
        if not uia.control_is_live(self.control):
            self.control = uia.find_descendant(
                self.root.control, **runtime_selector(self.root, "navigation.tab_bar"),
                timeout=0, deadline=deadline, search_depth=8, max_nodes=220,
            )
        try:
            return list(self.control.GetChildren()) if self.control is not None else []
        except Exception:
            return []

    def _find_button(self, name: str, *, deadline=None):
        for button in self._buttons(deadline=deadline):
            try:
                if button.ControlTypeName == "ButtonControl" and button.Name == name:
                    return button
            except Exception:
                continue
        return None

    @uilock(budget=2.0)
    def switch_to(self, name: str, *, deadline=None) -> bool:
        """Click a visible navigation tab as soon as its control is available."""
        end = deadline_after(2.0, deadline)
        while time.monotonic() < end:
            button = self._find_button(name, deadline=end)
            if button is not None and time.monotonic() < end:
                check_emergency_stop()
                button.Click(simulateMove=False, waitTime=0)
                if name == "微信":
                    wait_for_list = getattr(self.root, "ensure_session_list_visible", None)
                    if callable(wait_for_list):
                        return wait_for_list(deadline=end)
                return True
            poll_wait(end)
        return False

    def switch_to_chat_page(self, *, deadline=None) -> bool:
        return self.switch_to("微信", deadline=deadline)

    @uilock
    def switch_to_contact_page(self) -> bool:
        return self.switch_to("通讯录")

    @uilock
    def switch_to_favorites_page(self) -> bool:
        return self.switch_to("收藏")

    @uilock
    def switch_to_files_page(self) -> bool:
        return self.switch_to("聊天文件")

    @uilock
    def switch_to_moments_page(self) -> bool:
        return self.switch_to("朋友圈")

    def has_new_message(self) -> bool:
        """判断导航栏是否显示新消息红点/徽标。"""
        for button in self._buttons():
            try:
                for child in uia.iter_descendants(button, max_nodes=30):
                    if child.ClassName == "mmui::XBadge":
                        name = child.Name
                        if name and name.strip():
                            return True
            except Exception:
                continue
        return False
