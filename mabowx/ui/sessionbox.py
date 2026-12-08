"""会话列表与会话搜索切换。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from mabowx.core import uia
from mabowx.core.clipboard import set_text
from mabowx.core.selectors import runtime_selector
from mabowx.core.locks import (
    EmergencyStopError, check_emergency_stop, deadline_after, poll_wait, uilock,
)
from mabowx.core.win32 import post_left_click, post_double_click
from mabowx.logger import wxlog
from mabowx.param import WxParam, WxResponse

from .base import BaseUISubWnd, BaseUIWnd
from .component import Menu, managed_overlay


def _first_line(text: str | None) -> str:
    if not text:
        return ""
    return text.splitlines()[0].strip()


@dataclass
class SessionInfo:
    name: str
    full_name: str
    automation_id: str
    control: Any


class SessionElement:
    """会话列表中的一项。"""

    def __init__(self, control, session_box: "SessionBox") -> None:
        self.control = control
        self.session_box = session_box

    def __repr__(self) -> str:
        return f"<mabowx SessionElement({self.name!r})>"

    @property
    def name(self) -> str:
        try:
            return _first_line(self.control.Name)
        except Exception:
            return ""

    @property
    def full_name(self) -> str:
        try:
            return str(self.control.Name)
        except Exception:
            return ""

    @property
    def automation_id(self) -> str:
        try:
            return str(self.control.AutomationId)
        except Exception:
            return ""

    def info(self) -> SessionInfo:
        return SessionInfo(self.name, self.full_name, self.automation_id, self.control)

    @uilock
    def roll_into_view(self) -> bool:
        try:
            pattern = self.control.GetScrollItemPattern()
            check_emergency_stop()
            return bool(pattern.ScrollIntoView())
        except Exception:
            return False

    @uilock
    def click(self) -> None:
        check_emergency_stop()
        self.control.Click(simulateMove=False, waitTime=0)

    @uilock
    def double_click(self) -> None:
        check_emergency_stop()
        self.control.DoubleClick(simulateMove=False, waitTime=0.6)

    @uilock
    def right_click(self) -> None:
        check_emergency_stop()
        self.control.RightClick(simulateMove=False, waitTime=0.2)

    @uilock
    def select_option(self, option: str) -> WxResponse:
        """右键本会话并选择菜单项。

        会话位置已经稳定后才调用；右键菜单通常在几百毫秒内出现，因此
        这里用短间隔轮询，菜单一出现立刻选择，不再固定等待。
        """
        self.right_click()
        deadline = time.monotonic() + WxParam.SEARCH_CHAT_TIMEOUT
        last_response = WxResponse.failure("右键菜单未出现")
        while time.monotonic() < deadline:
            menu = Menu(self.session_box, timeout=0.1)
            if menu.exists():
                with managed_overlay(menu):
                    wxlog.log_control("会话右键菜单已出现", menu.control, level="debug")
                    response = menu.select(option)
                    if response.is_success:
                        wxlog.info(f"会话右键菜单选择成功: {option!r}")
                    return response
            time.sleep(0.04)
        wxlog.warning(f"会话右键菜单选择失败: {option!r} last={last_response.to_dict()}")
        return last_response


class SearchResultElement:
    """搜索弹层中的一项结果。"""

    def __init__(self, control) -> None:
        self.control = control

    def __repr__(self) -> str:
        return f"<mabowx SearchResultElement({self.name!r})>"

    @property
    def name(self) -> str:
        try:
            return str(self.control.Name)
        except Exception:
            return ""

    @property
    def class_name(self) -> str:
        try:
            return str(self.control.ClassName)
        except Exception:
            return ""

    @property
    def automation_id(self) -> str:
        try:
            return str(self.control.AutomationId)
        except Exception:
            return ""

    def get_all_text(self) -> list[str]:
        texts: list[str] = []
        for child in uia.iter_descendants(self.control, max_nodes=50):
            try:
                if child.ControlTypeName in ("TextControl", "ListItemControl", "ButtonControl"):
                    name = child.Name
                    if name:
                        texts.append(str(name))
            except Exception:
                continue
        return texts

    @uilock
    def click(self) -> None:
        try:
            rect = self.control.BoundingRectangle
            if rect.right - rect.left <= 0 or rect.bottom - rect.top <= 0:
                raise RuntimeError("搜索结果控件不可见")
        except Exception:
            raise RuntimeError("搜索结果控件不可见")
        check_emergency_stop()
        self.control.Click(simulateMove=False, waitTime=0)


class SessionBox(BaseUISubWnd):
    """会话列表容器。"""

    _ui_cls_name = "mmui::ChatSessionList"

    def __init__(self, root: BaseUIWnd) -> None:
        self.root = root
        self.parent = None
        self.control = None
        self._list = None
        self._search_edit = None
        self.init()

    def init(self, *, deadline=None) -> None:
        root = getattr(self.root, "control", None)
        if root is None:
            return
        self.control = uia.find_descendant(
            root, **runtime_selector(self.root, "session.container"),
            timeout=0, deadline=deadline, search_depth=20, max_nodes=500,
        )
        if self.control is not None:
            self._list = uia.find_descendant(
                self.control, **runtime_selector(self.root, "session.list"),
                timeout=0, deadline=deadline, search_depth=6, max_nodes=120,
            )

    def refresh(self, *, deadline=None) -> None:
        """Discard stale UIA handles and rediscover the current session list."""
        self.control = self._list = self._search_edit = None
        self.init(deadline=deadline)

    @property
    def list_control(self):
        return self._get_list_control()

    def _get_list_control(self, *, deadline=None):
        if not uia.control_is_live(self._list) or getattr(self._list, "IsOffscreen", False):
            self.init(deadline=deadline)
        return self._list

    def _search_field(self, *, deadline=None):
        if not uia.control_is_live(self._search_edit):
            group = uia.find_descendant(
                self.root.control, **runtime_selector(self.root, "search.input_group"),
                timeout=0, deadline=deadline, search_depth=20, max_nodes=500,
            )
            self._search_edit = (uia.find_descendant(
                group, **runtime_selector(self.root, "search.input"),
                timeout=0, deadline=deadline, search_depth=5, max_nodes=60,
            ) if group is not None else None)
        return self._search_edit

    # ------------------------------------------------------------------
    # 会话列表
    # ------------------------------------------------------------------

    @uilock
    def get_session(self, *, deadline=None) -> list[SessionElement]:
        """获取当前可见会话列表。"""
        control = self._get_list_control(deadline=deadline)
        try:
            return [SessionElement(child, self) for child in control.GetChildren()] if control is not None else []
        except Exception:
            return []

    @uilock
    def go_top(self, *, deadline=None) -> bool:
        """Focus the list without clicking a row, then request its top."""
        control = self._get_list_control(deadline=deadline)
        if control is None:
            return False
        try:
            check_emergency_stop()
            control.SetFocus()
            check_emergency_stop()
            control.SendKeys("{Home}", waitTime=0)
            return True
        except EmergencyStopError:
            raise
        except Exception:
            check_emergency_stop()
            control.WheelUp(wheelTimes=10, interval=0, waitTime=0)
            return True

    @uilock
    def roll_up(self, wheel_times: int = 3) -> None:
        control = self.list_control
        if control is not None:
            check_emergency_stop()
            control.WheelUp(wheelTimes=wheel_times, interval=0, waitTime=0)

    @uilock
    def roll_down(self, wheel_times: int = 3, *, deadline=None) -> None:
        control = self._get_list_control(deadline=deadline)
        if control is not None and (deadline is None or time.monotonic() < deadline):
            check_emergency_stop()
            control.WheelDown(wheelTimes=wheel_times, interval=0, waitTime=0)

    def _find_session_in_list(
        self, who: str, exact: bool = True, *, max_scrolls: int | None = None, deadline=None,
    ) -> SessionElement | None:
        deadline = deadline_after(WxParam.CHAT_SWITCH_TIMEOUT, deadline)
        max_scrolls = WxParam.SESSION_SCROLL_MAX_ROUNDS if max_scrolls is None else max_scrolls

        def position(items):
            return tuple((item.automation_id, item.name, self._control_rect(item.control))
                         for item in items[:1] + items[-1:])

        items = self.get_session(deadline=deadline)
        for step in range(max_scrolls + 1):
            if time.monotonic() >= deadline:
                break
            match = self._match_session(items, who, exact)
            if match is not None:
                return match
            before = position(items)
            if step == max_scrolls or not before:
                break
            self.roll_down(deadline=deadline)
            settle = deadline_after(0.25, deadline)
            while time.monotonic() < settle:
                items = self.get_session(deadline=settle)
                after = position(items)
                if after and after != before:
                    break
                poll_wait(settle)
            else:
                break
        return None

    @staticmethod
    def _match_session(items, who: str, exact: bool) -> SessionElement | None:
        expected_auto_id = f"session_item_{who}"
        for item in items:
            if item.automation_id == expected_auto_id:
                return item
            name = item.name
            if (exact and name == who) or (not exact and (who in name or who in item.automation_id)):
                return item
        return None

    def _find_visible_session(self, who: str, exact: bool = True) -> SessionElement | None:
        return self._match_session(self.get_session(), who, exact)

    @staticmethod
    def _control_rect(control) -> tuple[int, int, int, int] | None:
        try:
            rect = control.BoundingRectangle
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            return None

    def _wait_visible_session(
        self,
        who: str,
        timeout: float = 15.0,
        stable_readings: int = 2,
        poll_interval: float = 0.15,
    ) -> SessionElement | None:
        """等待会话列表把目标显示出来，并且位置已经稳定。

        搜索并点击精确结果后，微信会把目标会话滑到列表顶部；这个滑动
        是动画过程。如果刚看到目标就右键，点击坐标可能落在旧位置上，
        导致第一次打开独立窗口失败。因此必须连续多次读到相同矩形后才
        返回。
        """
        deadline = time.monotonic() + timeout
        last_rect: tuple[int, int, int, int] | None = None
        stable_count = 0
        last_count = -1
        while time.monotonic() < deadline:
            # 搜索弹层必须已经关闭，否则右键可能点到弹层而不是会话项。
            if self._search_popover(timeout=0.2):
                self._close_search_popover()

            sessions = self.get_session()
            if len(sessions) != last_count:
                last_count = len(sessions)
                wxlog.debug(f"等待会话列表稳定 {who!r}: visible_count={last_count}")

            item = self._find_visible_session(who, exact=True)
            if item is None:
                stable_count = 0
                last_rect = None
                time.sleep(poll_interval)
                continue

            rect = self._control_rect(item.control)
            if rect is None:
                stable_count = 0
                last_rect = None
            elif rect == last_rect:
                stable_count += 1
            else:
                stable_count = 1
                last_rect = rect

            if stable_count >= stable_readings:
                wxlog.info(
                    f"会话列表已定位并稳定: {who!r} rect={rect} "
                    f"stable={stable_count}/{stable_readings}"
                )
                return item
            time.sleep(poll_interval)

        wxlog.warning(f"等待会话列表稳定超时: {who!r} stable={stable_count} rect={last_rect}")
        return None

    def _clear_search_state(self, *, deadline=None) -> None:
        self._close_search_popover(deadline=deadline)

    def _switch_chat_by_session(self, who: str, exact: bool = True, *, deadline=None) -> WxResponse:
        deadline = deadline_after(WxParam.CHAT_SWITCH_TIMEOUT, deadline)
        self._clear_search_state(deadline=deadline)
        self.go_top(deadline=deadline)
        item = self._find_session_in_list(who, exact=exact, deadline=deadline)
        if item is None or time.monotonic() >= deadline:
            return WxResponse.failure(f"未找到会话：{who}")
        item.click()
        if self._wait_chat_ready(expected=who, exact=exact, deadline=deadline):
            return WxResponse.success()
        return WxResponse.failure("会话点击后聊天页未就绪")

    # ------------------------------------------------------------------
    # 搜索切换
    # ------------------------------------------------------------------

    def _ui_search_content(self, keyword: str, *, deadline=None) -> bool:
        edit = self._search_field(deadline=deadline)
        if edit is None or (deadline is not None and time.monotonic() >= deadline):
            return False
        check_emergency_stop()
        edit.Click(simulateMove=False, waitTime=0)
        check_emergency_stop()
        edit.SendKeys("{Ctrl}a", waitTime=0)
        check_emergency_stop()
        try:
            set_text(keyword)
        except Exception as exc:
            wxlog.debug(f"设置会话搜索剪贴板失败: {exc}")
            return False
        check_emergency_stop()
        if deadline is not None and time.monotonic() >= deadline:
            return False
        edit.SendKeys("{Ctrl}v", waitTime=0)
        return True

    def _search_popover(self, timeout: float = 2.0, *, deadline=None):
        """Search the main window and then same-process top-level popovers."""
        deadline = deadline_after(min(0.15, timeout), deadline) if timeout > 0 else deadline
        root = getattr(self.root, "control", None)
        result = uia.find_controls(
            root, class_name="mmui::SearchContentPopover", max_results=5, search_depth=20,
            max_nodes=500, deadline=deadline, prune=self._prune_lists,
        )
        if not result and (deadline is None or time.monotonic() < deadline):
            try:
                result = uia.find_top_level_controls(
                    class_name="mmui::SearchContentPopover", name="Weixin",
                    pid=self.root.pid, deadline=deadline,
                )
            except RuntimeError:
                pass
        return result

    @staticmethod
    def _prune_lists(control):
        try:
            return control.ControlTypeName == "ListControl"
        except Exception:
            return False

    def _search_result_items(self, popover, *, deadline=None) -> list[SearchResultElement]:
        if popover is None:
            return []
        list_control = uia.find_descendant(
            popover, control_type="ListControl", automation_id="search_list",
            timeout=0, deadline=deadline, search_depth=7, max_nodes=120,
        )
        if list_control is None:
            return []
        try:
            return [SearchResultElement(child) for child in list_control.GetChildren()]
        except Exception:
            return []

    @uilock
    def search(self, keyword: str, *, deadline=None, matches=None) -> list[SearchResultElement]:
        """Wait for visible results, optionally requiring a matching chat row."""
        deadline = deadline_after(WxParam.SEARCH_CHAT_TIMEOUT, deadline)
        if not self._ui_search_content(keyword, deadline=deadline):
            return []
        while time.monotonic() < deadline:
            for popover in self._search_popover(deadline=deadline):
                items = self._search_result_items(popover, deadline=deadline)
                if matches is not None:
                    items = [item for item in items if matches(item)]
                if items and time.monotonic() < deadline:
                    return items
            poll_wait(deadline)
        return []

    def _click_search_result(self, who: str, exact: bool, *, deadline=None) -> WxResponse:
        def matches(item: SearchResultElement) -> bool:
            if item.class_name != "mmui::SearchContentCellView":
                return False
            name = item.name.replace("\n", " ").strip()
            if not name or name in ("搜索网络结果", "群聊", "聊天记录"):
                return False
            if exact:
                return name == who or item.automation_id == f"search_item_{who}"
            return who in name or who in item.automation_id

        targets = self.search(who, deadline=deadline, matches=matches)
        if not targets or (deadline is not None and time.monotonic() >= deadline):
            return WxResponse.failure(f"未找到联系人/群结果：{who}")
        targets[0].click()
        return WxResponse.success()

    def _close_search_popover(self, *, deadline=None) -> None:
        for popover in self._search_popover(timeout=0.1, deadline=deadline):
            try:
                if getattr(popover, "IsOffscreen", False):
                    continue
                check_emergency_stop()
                popover.SendKeys("{Esc}", waitTime=0)
            except EmergencyStopError:
                raise
            except Exception:
                pass

    def _switch_chat_by_search(self, who: str, exact: bool = True, *, deadline=None) -> WxResponse:
        response = self._click_search_result(who, exact=exact, deadline=deadline)
        if response and self._wait_chat_ready(expected=who, exact=exact, deadline=deadline):
            self._close_search_popover(deadline=deadline)
            return response
        return WxResponse.failure("搜索切换后聊天页未就绪") if response else response

    # ------------------------------------------------------------------
    # 对外切换
    # ------------------------------------------------------------------

    @uilock(budget=WxParam.CHAT_SWITCH_TIMEOUT)
    def switch_chat(
        self,
        who: str,
        exact: bool = True,
        force: bool = False,
        force_wait: float | int = 0.5,
        *, deadline: float | None = None,
    ) -> WxResponse:
        """切换到指定聊天。"""
        deadline = deadline if deadline is not None else deadline_after(WxParam.CHAT_SWITCH_TIMEOUT)
        if not who:
            return WxResponse.failure("未指定聊天对象")
        if time.monotonic() >= deadline:
            return WxResponse.failure("切换聊天超时")
        wxlog.info(f"切换聊天窗口: {who!r} exact={exact}")
        prepare = getattr(self.root, "prepare_chat_switch", None)
        if callable(prepare):
            if not prepare(deadline=deadline):
                return WxResponse.failure("微信前台窗口或导航未就绪")
        else:
            show = getattr(self.root, "show", None)
            if callable(show):
                show()
            switch_page = getattr(self.root, "switch_chat_page", None)
            if callable(switch_page):
                switch_page()
        if self._chat_ready(who, exact, deadline):
            return WxResponse.success()

        response = self._switch_chat_by_search(who, exact=exact, deadline=deadline)
        if response:
            return response
        self._clear_search_state(deadline=deadline)
        if force:
            # In force mode the first result is selected with Enter, then verified.
            force_end = deadline_after(max(0.05, float(force_wait)), deadline)
            if self.search(who, deadline=force_end) and time.monotonic() < deadline:
                edit = self._search_field(deadline=deadline)
                if edit is not None:
                    check_emergency_stop()
                    edit.SendKeys("{Enter}", waitTime=0)
                    if self._wait_chat_ready(expected=who, exact=exact, deadline=deadline):
                        return WxResponse.success()
            return WxResponse.failure("force 模式未确认目标聊天")

        ensure_layout = getattr(self.root, "ensure_session_list_visible", None)
        if callable(ensure_layout) and not ensure_layout(deadline=deadline):
            return WxResponse.failure("会话列表未就绪")
        return self._switch_chat_by_session(who, exact=exact, deadline=deadline)

    def _wait_chat_ready(
        self,
        timeout: float = 3.0,
        expected: str | None = None,
        exact: bool = True,
        *, deadline: float | None = None,
    ) -> bool:
        """Require the expected title and a visible, enabled input."""
        deadline = deadline_after(timeout, deadline)
        while time.monotonic() < deadline:
            if self._chat_ready(expected, exact, deadline):
                return True
            poll_wait(deadline)
        return False

    def _chat_ready(self, expected: str | None, exact: bool, deadline: float) -> bool:
        getter = getattr(self.root, "get_current_chat_name", None)
        try:
            title = (getter(deadline=deadline) if getattr(self.root, "_deadline_chat_title", False)
                     else getter() if callable(getter) else None)
            if not title or (expected is not None and (title != expected if exact else expected not in title)):
                return False
            edit = uia.find_descendant(
                self.root.control, **runtime_selector(self.root, "chat.input"),
                timeout=0, deadline=deadline, search_depth=24, max_nodes=600,
                prune=self._prune_lists,
            )
            return bool(edit is not None and not edit.IsOffscreen and edit.IsEnabled
                        and time.monotonic() < deadline)
        except EmergencyStopError:
            raise
        except Exception:
            return False

    def _separate_window_state(self, who: str) -> bool | None:
        """Return whether an exact detached HWND exists, or None if unsupported."""
        getter = getattr(self.root, "get_sub_window_names", None)
        if not callable(getter):
            return None
        try:
            return who in set(getter())
        except Exception:
            return False

    def _wait_separate_window(self, who: str, timeout: float = 4.0) -> bool | None:
        state = self._separate_window_state(who)
        if state is None or state:
            return state
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.15)
            if self._separate_window_state(who):
                return True
        return False

    def _click_detach_row(self, item: SessionElement, *, double: bool = False) -> None:
        """Deliver to the verified main HWND without global mouse delays."""
        hwnd = int(getattr(self.root, "HWND", 0) or 0)
        control = getattr(item, "control", None)
        if hwnd and control is not None:
            top = control.GetTopLevelControl()
            if int(getattr(top, "NativeWindowHandle", 0) or 0) != hwnd:
                raise RuntimeError("会话行不属于当前微信主窗口")
            rect = control.BoundingRectangle
            click = post_double_click if double else post_left_click
            if not click(hwnd, (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2):
                raise RuntimeError("会话行定向点击失败")
        elif double:
            item.double_click()
        else:
            item.click()

    def _open_by_double_click(self, item: SessionElement, who: str) -> bool | None:
        """Re-resolve the exact row after selection before sending the double click."""
        try:
            self._click_detach_row(item)
            # Selecting a conversation can move its virtualized row. Never
            # double-click the old row merely because its RuntimeId still exists.
            item = self._find_visible_session(who, exact=True)
            if item is None:
                return False
            self._click_detach_row(item)
            self._click_detach_row(item, double=True)
        except Exception as exc:
            wxlog.warning(f"会话双击打开独立窗口失败: {who!r}: {exc}")
            return False
        opened = self._wait_separate_window(who)
        if opened:
            wxlog.info(f"会话双击已创建独立窗口: {who!r}")
        return opened

    @uilock
    def open_separate_window(self, who: str) -> WxResponse:
        """用精确会话行打开独立窗口，并用 Win32 标题验证结果。

        优先使用经过验证的操作顺序：

        1. 先按 ``session_item_<who>`` 找当前可见精确会话；
        2. 对该行先单击、再双击；
        3. 找不到才精确搜索定位后重试；
        4. 双击未生效时再用右键菜单兼容路径。

        任何路径都必须真正观察到同名顶层 HWND 后才报成功。
        """
        if self._separate_window_state(who):
            return WxResponse.success(message=f"独立窗口已存在：{who}")
        # A visible exact row can be detached with targeted HWND messages even
        # when the main window is behind another chat. Keep foreground/layout
        # recovery for the case where the UIA session list is unavailable.
        self._close_search_popover()
        item = self._find_visible_session(who, exact=True)
        if item is not None:
            opened = self._open_by_double_click(item, who)
            if opened is not False:
                return WxResponse.success()

        prepare = getattr(self.root, "prepare_chat_switch", None)
        if callable(prepare):
            prepare(deadline=deadline_after(6.0))
        else:
            show = getattr(self.root, "show", None)
            if callable(show):
                show()
            has_items = getattr(self.root, "_session_list_has_items", None)
            if has_items is None or not has_items():
                switch_page = getattr(self.root, "switch_chat_page", None)
                if callable(switch_page):
                    switch_page()
            ensure_layout = getattr(self.root, "ensure_session_list_visible", None)
            if callable(ensure_layout):
                ensure_layout()

        existing = self._separate_window_state(who)
        if existing:
            return WxResponse.success(message=f"独立窗口已存在：{who}")

        # Do not search when the exact session row is already visible. Search
        # overlays can swallow the following double-click even after UIA says
        # they are closed; the old library intentionally used this fast path.
        self._close_search_popover()
        item = self._find_visible_session(who, exact=True)
        if item is not None:
            opened = self._open_by_double_click(item, who)
            if opened is not False:
                return WxResponse.success()

        response = self._switch_chat_by_search(who, exact=True)
        if response.is_success:
            item = self._wait_visible_session(who, timeout=3.0)
        else:
            # 搜索路径失败时，只尝试当前已经可见/选中的会话，不滚动列表。
            item = self._find_visible_session(who, exact=True)
        if item is None:
            return WxResponse.failure(f"未找到会话：{who}")

        opened = self._open_by_double_click(item, who)
        if opened is not False:
            return WxResponse.success()

        # Re-resolve the row because double-click may rebuild the session list.
        item = self._find_visible_session(who, exact=True) or item
        wxlog.info(f"右键会话列表项打开独立窗口: {who!r} auto_id={item.automation_id!r}")
        for option in ("独立窗口显示", "在独立窗口打开", "在独立窗口中打开"):
            response = item.select_option(option)
            if response.is_success:
                opened = self._wait_separate_window(who)
                if opened is not False:
                    return response
                return WxResponse.failure(f"菜单已点击但独立窗口未出现：{who}")
        return WxResponse.failure("未找到独立窗口菜单项")
