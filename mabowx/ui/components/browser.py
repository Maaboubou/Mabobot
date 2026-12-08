"""微信内置浏览器的菜单操作、链接复制和关闭。"""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from mabowx.core import uia, win32
from mabowx.core.clipboard import clipboard_transaction, get_text, set_text
from mabowx.core.locks import check_emergency_stop, ui_transaction
from mabowx.logger import wxlog
from mabowx.param import WxResponse

from .browser_window import BrowserWindow


class WeChatBrowser(BrowserWindow):
    """微信内置浏览器（由 WeChatAppEx 承载）。"""

    _copy_names = ("复制链接", "Copy Link", "Copy link")
    _menu_budget = 1.5
    _popup_appearance_budget = 0.4
    _clipboard_budget = 0.4

    def _menu_point(self, root, names: tuple[str, ...], deadline: float):
        point = None

        def matches(control):
            nonlocal point
            if getattr(control, "ControlTypeName", None) == "MenuItemControl" and control.Name in names:
                point = self._control_point(control)
            return point is not None

        # 一次遍历覆盖 MenuBarControl 和其下的 MenuControl / MenuItemControl。
        return point if self._find_shallow(root, matches, deadline) is not None else None

    def _popup_belongs_to_browser(self, hwnd: int | None) -> bool:
        if not hwnd or hwnd == self._hwnd:
            return False
        info = win32.get_window_info(hwnd)
        if info is None or info.pid != self._pid or not info.visible:
            return False
        owner = win32.get_window_owner(hwnd)
        if owner:
            return owner == self._hwnd
        return info.class_name in ("Chrome_WidgetWin_1", "#32768") or (
            info.class_name == self._ui_cls_name and not info.title
        )

    def _menu_popup_hwnds(self) -> list[int]:
        try:
            windows = win32.enum_windows_by_pid(self._pid)
        except (OSError, RuntimeError):
            return []
        return [window.hwnd for window in windows
                if window.visible and self._popup_belongs_to_browser(window.hwnd)]

    def _find_option_fast(self, option: str, deadline: float, *, popup_hwnds: list[int] | None = None):
        aliases = ()
        if option in self._copy_names:
            aliases = tuple(name for name in self._copy_names if name != option)
        names = (option, *aliases)
        if time.monotonic() >= deadline:
            return None
        # 复制链接由外层轮询重新枚举弹窗，单项查找只扫描一次。
        menu_probe_timeout = 0.12 if popup_hwnds is None else 0
        chrome_only = {} if popup_hwnds is None else {
            "prune": lambda node: getattr(node, "ControlTypeName", None) == "DocumentControl",
        }
        if popup_hwnds is None:
            popup_hwnds = self._menu_popup_hwnds()
        popups = []
        for hwnd in popup_hwnds:
            if time.monotonic() >= deadline:
                break
            try:
                control = uia.control_from_handle(hwnd)
                if control is None or int(control.ProcessId or 0) != self._pid:
                    continue
                popups.append((hwnd, control))
            except Exception as exc:
                if not self._is_stale_element(exc):
                    raise
        native_roots = [
            (hwnd, root) for hwnd, root in popups
            if hasattr(root, "MenuItemControl") or hasattr(root, "Control")
        ]
        for hwnd, root in native_roots:
            item = self._find_native(
                root, deadline, menu_probe_timeout, 0xFFFFFFFF, control_type="MenuItemControl", name=option,
            )
            point = self._control_point(item)
            if point is not None:
                return hwnd, point, "popup_native"

        if hasattr(self.control, "MenuBarControl") or hasattr(self.control, "Control"):
            menu_bar = self._find_native(self.control, deadline, 0, 6, control_type="MenuBarControl", **chrome_only)
            if menu_bar is not None:
                try:
                    for name in names:
                        if time.monotonic() >= deadline:
                            return None
                        point = self._control_point(menu_bar.MenuItemControl(Name=name))
                        if point is not None:
                            return self._hwnd, point, "menubar"
                except Exception as exc:
                    if not isinstance(exc, RuntimeError) and not self._is_stale_element(exc):
                        raise

        if hasattr(self.control, "MenuItemControl") or hasattr(self.control, "Control"):
            native_roots.append((self._hwnd, self.control))
            item = self._find_native(
                self.control, deadline, menu_probe_timeout, 0xFFFFFFFF,
                control_type="MenuItemControl", name=option, **chrome_only,
            )
            point = self._control_point(item)
            if point is not None:
                return self._hwnd, point, "main_native"

        for hwnd, root in [*popups, (self._hwnd, self.control)]:
            point = self._menu_point(root, names, deadline)
            if point is not None:
                return hwnd, point, "shallow"

        for hwnd, root in native_roots:
            for name in aliases:
                item = self._find_native(
                    root, deadline, menu_probe_timeout, 0xFFFFFFFF, control_type="MenuItemControl", name=name,
                    **(chrome_only if hwnd == self._hwnd else {}),
                )
                point = self._control_point(item)
                if point is not None:
                    return hwnd, point, "alias_native"
        return None

    @staticmethod
    def _failure(code: str, message: str) -> WxResponse:
        return WxResponse.failure(f"[{code}] {message}", data={"error_code": code})

    def _copy_from_menu(self, click_item, deadline: float) -> WxResponse:
        with clipboard_transaction(preserve=True):
            set_text("")
            if time.monotonic() < deadline:
                if not click_item():
                    return self._failure("focus_failed", "浏览器菜单失去前台焦点")
                clipboard_deadline = min(deadline, time.monotonic() + self._clipboard_budget)
                while time.monotonic() < clipboard_deadline:
                    url = get_text().strip()
                    if time.monotonic() >= clipboard_deadline:
                        break
                    try:
                        parsed = urlsplit(url)
                        if (
                            url.startswith(("http://", "https://")) and parsed.hostname
                            and not any(char.isspace() for char in url)
                        ):
                            return WxResponse.success(data={"url": url})
                    except ValueError:
                        pass
                    time.sleep(min(0.02, max(0.0, clipboard_deadline - time.monotonic())))
            return self._failure("clipboard_timeout", "复制链接后未获得有效 URL")

    def _wait_for_option(
        self, option: str, menu_deadline: float, overall_deadline: float, *, copy_url: bool, timings: dict,
    ):
        probe_deadline = menu_deadline
        if copy_url:
            probe_deadline = min(menu_deadline, time.monotonic() + self._popup_appearance_budget)
        while time.monotonic() < probe_deadline:
            check_emergency_stop()
            if copy_url:
                popup_hwnds = self._menu_popup_hwnds()
                foreground = self._foreground_hwnd()
                if foreground not in popup_hwnds and self._owned_menu_has_focus(foreground):
                    popup_hwnds.insert(0, foreground)
                if popup_hwnds:
                    timings["menu_popup_seen"] = True
                    probe_deadline = menu_deadline
                item = self._find_option_fast(option, probe_deadline, popup_hwnds=popup_hwnds)
            else:
                item = self._find_option_fast(option, probe_deadline)
            if item is not None and time.monotonic() < overall_deadline:
                return item
            time.sleep(min(0.03, max(0.0, probe_deadline - time.monotonic())))
        return None

    def _owned_menu_has_focus(self, foreground: int | None) -> bool:
        return self._popup_belongs_to_browser(foreground) and win32.get_window_owner(foreground) == self._hwnd

    def _select_option_once(
        self, option: str, deadline: float, *, copy_url: bool, timings: dict,
    ) -> WxResponse:
        started = time.monotonic()
        focused = False
        popup_open = False
        if self._identity_is_safe():
            foreground = self._foreground_hwnd()
            popup_open = copy_url and self._owned_menu_has_focus(foreground)
            if foreground != self._hwnd and not popup_open:
                win32.force_foreground(self._hwnd)
            focused = popup_open or self._foreground_hwnd() == self._hwnd
        timings["focus_ms"] = self._elapsed_ms(started)
        if not focused:
            return self._failure("focus_failed", "浏览器窗口无法安全切到前台")

        missing = self._failure("menu_item_missing", f"未找到浏览器菜单项：{option}")
        if copy_url:
            timings["menu_popup_seen"] = popup_open
        if not popup_open:
            started = time.monotonic()
            point = self._control_point(self._more_button)
            if point is None:
                self._more_button, _ = self._find_more(self.control, deadline)
                point = self._control_point(self._more_button)
            timings["more_lookup_ms"] = self._elapsed_ms(started)
            if point is None:
                return self._failure("more_button_missing", "未找到可点击的浏览器「更多」按钮")
            if self._foreground_hwnd() != self._hwnd:
                return self._failure("focus_failed", "浏览器失去前台焦点")
            if deadline - time.monotonic() < 0.1:
                return missing

        item_clicked = False
        try:
            if not popup_open:
                started = time.monotonic()
                uia.click_screen(*point, wait=0)
                timings["click_more_ms"] = self._elapsed_ms(started)
            menu_started = time.monotonic()
            menu_deadline = min(deadline, menu_started + self._menu_budget)
            try:
                item = self._wait_for_option(option, menu_deadline, deadline, copy_url=copy_url, timings=timings)
            finally:
                timings["menu_lookup_ms"] = self._elapsed_ms(menu_started)
            if item is None or time.monotonic() >= deadline:
                return missing
            hwnd, point, strategy = item
            timings["menu_strategy"] = strategy

            def menu_has_focus():
                foreground = self._foreground_hwnd()
                if hwnd != self._hwnd and not self._popup_belongs_to_browser(hwnd):
                    return False
                return foreground in (self._hwnd, hwnd) or (
                    hwnd == self._hwnd and self._popup_belongs_to_browser(foreground)
                )

            def click_item():
                nonlocal item_clicked
                if not menu_has_focus():
                    return False
                uia.click_screen(*point, wait=0)
                item_clicked = True
                return True

            focus_lost = self._failure("focus_failed", "浏览器菜单失去前台焦点")
            if not copy_url:
                return WxResponse.success() if click_item() else focus_lost
            if not menu_has_focus():
                return focus_lost
            started = time.monotonic()
            try:
                return self._copy_from_menu(click_item, deadline)
            finally:
                timings["clipboard_ms"] = self._elapsed_ms(started)
        finally:
            if not item_clicked:
                foreground = self._foreground_hwnd()
                if self._identity_is_safe() and (
                    foreground == self._hwnd or self._popup_belongs_to_browser(foreground)
                ):
                    try:
                        check_emergency_stop()
                        self.control.SendKeys("{Esc}", waitTime=0)
                    except Exception as exc:
                        wxlog.debug(f"收起链接浏览器菜单失败: {exc}")

    def _select_options(
        self, option: str, timeout: float, *, copy_url: bool = False,
        deadline: float | None = None,
    ) -> WxResponse:
        if not self.exists():
            return self._failure("focus_failed", "微信内置浏览器不存在")
        if deadline is None:
            deadline = time.monotonic() + timeout
        last_failure = None
        lock_failure = self._failure("lock_timeout", "等待浏览器桌面事务锁超时")
        self._attempt = 0
        while time.monotonic() < deadline:
            self._attempt += 1
            timings = dict.fromkeys((
                "lock_wait_ms", "focus_ms", "more_lookup_ms", "click_more_ms",
                "menu_lookup_ms", "clipboard_ms",
            ), 0.0)
            timings["menu_strategy"] = None
            started = time.monotonic()
            acquired = False
            outcome = "error"
            try:
                with ui_transaction(timeout=min(0.75, max(0.0, deadline - time.monotonic()))):
                    acquired = True
                    timings["lock_wait_ms"] = self._elapsed_ms(started)
                    if time.monotonic() >= deadline:
                        outcome = "lock_timeout"
                        break
                    response = self._select_option_once(
                        option, deadline, copy_url=copy_url, timings=timings,
                    )
                if response.is_success:
                    outcome = "success"
                    return response
                outcome = response["data"]["error_code"]
                last_failure = response
                if outcome == "clipboard_timeout":
                    return response
            except TimeoutError:
                if acquired:
                    raise
                outcome = "lock_timeout"
            finally:
                if not acquired:
                    timings["lock_wait_ms"] = self._elapsed_ms(started)
                self._log_step("menu_attempt", self._attempt, outcome=outcome, **timings)
            wait = min(0.05, max(0.0, deadline - time.monotonic()))
            if wait:
                time.sleep(wait)
        return last_failure if last_failure is not None else lock_failure

    def select_options(self, option: str, timeout: float = 15.0) -> WxResponse:
        return self._select_options(option, timeout)

    def copy_url(self, timeout: float = 15.0, *, deadline: float | None = None) -> WxResponse:
        return self._select_options("复制链接", timeout, copy_url=True, deadline=deadline)

    def close(self, max_tabs: int = 3, *, deadline: float | None = None) -> WxResponse:
        """优先向已校验的 HWND 投递 WM_CLOSE，再限时尝试前台 Ctrl+W。"""
        started = time.monotonic()
        if deadline is None:
            deadline = started + 2.0 * (max_tabs + 1)
        outcome = "error"
        try:
            response = self._close(max_tabs, deadline)
            outcome = "success" if response.is_success else "failed"
            return response
        finally:
            self._log_step("close", self._attempt, outcome=outcome, close_ms=self._elapsed_ms(started))

    def _close(self, max_tabs: int, deadline: float) -> WxResponse:
        if self._baseline_hwnds is not None and self._hwnd in self._baseline_hwnds:
            return WxResponse.success()
        hwnd, pid = self._hwnd, self._pid
        if not hwnd and self._new_windows:
            hwnd = self._preferred_hwnd
            if hwnd not in self._new_windows:
                if len(self._new_windows) != 1:
                    return WxResponse.failure("新打开的浏览器窗口不唯一")
                hwnd = next(iter(self._new_windows))
            pid = self._new_windows[hwnd]
        if not hwnd or not win32.is_window(hwnd):
            return WxResponse.success()

        def native_info():
            info = win32.get_window_info(hwnd)
            if (info is not None and info.pid == pid and info.class_name == self._ui_cls_name
                    and str(win32.get_process_name(pid) or "").casefold() == "wechatappex.exe"):
                return info
            return None

        safe_control = self._identity_is_safe()
        if not safe_control:
            try:
                still_bound = self.exists()
            except Exception:
                still_bound = False
            if still_bound or native_info() is None:
                return WxResponse.failure("浏览器窗口身份校验失败，已取消关闭")
        if time.monotonic() >= deadline:
            return WxResponse.failure("关闭微信浏览器页面超时")

        def wait_until_closed(until: float) -> bool:
            while win32.is_window(hwnd):
                info = native_info()
                if info is not None and not info.visible:
                    return True
                remaining = until - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(0.05, remaining))
            return True

        if win32.post_close_message(hwnd, {self._ui_cls_name}):
            remaining = max(0.0, deadline - time.monotonic())
            wm_wait = min(2.0, remaining / 2 if max_tabs else remaining)
            if wait_until_closed(time.monotonic() + wm_wait):
                return WxResponse.success()

        if not safe_control:
            return WxResponse.failure("浏览器原生窗口未确认关闭")
        for tabs_left in range(max_tabs, 0, -1):
            if not win32.is_window(hwnd):
                return WxResponse.success()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with ui_transaction(timeout=min(0.75, remaining)):
                    if time.monotonic() >= deadline:
                        break
                    if not self._identity_is_safe():
                        return WxResponse.failure("浏览器窗口身份发生变化，已取消快捷键关闭")
                    if self._foreground_hwnd() != self._hwnd:
                        win32.force_foreground(self._hwnd)
                    if self._foreground_hwnd() != self._hwnd:
                        return WxResponse.failure("浏览器窗口无法安全切到前台，已取消快捷键关闭")
                    if time.monotonic() >= deadline:
                        break
                    check_emergency_stop()
                    self.control.SendKeys("{Ctrl}w", waitTime=0)
            except Exception as exc:
                return WxResponse.error(f"关闭内置浏览器失败: {exc}")
            now = time.monotonic()
            if wait_until_closed(now + min(2.0, max(0.0, deadline - now) / tabs_left)):
                return WxResponse.success()
        return WxResponse.failure("关闭微信浏览器页面超时")
