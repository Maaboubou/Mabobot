"""微信内置浏览器的菜单操作、链接复制和关闭。"""

from __future__ import annotations

import time
from collections import Counter
from urllib.parse import urlsplit

from mabowx.core import uia, win32
from mabowx.core.clipboard import clipboard_transaction, get_text, set_text
from mabowx.core.link_window_trace import LinkWindowTrace
from mabowx.core.locks import EmergencyStopError, check_emergency_stop, current_ui_deadline, interruptible_sleep, ui_transaction
from mabowx.logger import wxlog
from mabowx.param import WxResponse

from .browser_window import BrowserWindow


class WeChatBrowser(BrowserWindow):
    """微信内置浏览器（由 WeChatAppEx 承载）。"""

    _copy_names = ("复制链接", "Copy Link", "Copy link")
    _menu_budget = 1.5
    on_repeated_menu_miss = None
    _popup_appearance_budget = 0.4
    _clipboard_budget = 0.4
    _link_window_trace: LinkWindowTrace | None = None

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
        with clipboard_transaction(preserve=True) as tx:
            set_text("")
            if time.monotonic() < deadline:
                if not click_item():
                    return self._focus_failure("before_menu_click")
                clipboard_deadline = min(deadline, time.monotonic() + self._clipboard_budget)
                while time.monotonic() < clipboard_deadline:
                    copied = get_text()
                    if copied:
                        tx.mark_current_sequence()
                    url = copied.strip()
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
                    timings["menu_popup_hwnds"] = popup_hwnds[:8]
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

    def _focus_failure(self, reason):
        response = self._failure("focus_failed", "浏览器窗口无法安全获焦")
        response["data"]["reason"] = reason
        return response

    def _click_hits_target(self, point, hwnd, *, allow_owned_menu=False):
        try:
            hit = win32.get_root_window_at_point(*point)
            return self._owned_native_browser() is not None and (
                hit == hwnd or (allow_owned_menu and hwnd == self._hwnd and self._owned_menu_has_focus(hit))
            )
        except (OSError, RuntimeError):
            return False

    def _more_hit(self, point):
        """Check the actual UIA element under the physical mouse coordinate."""
        try:
            button_id = tuple(self._more_button.GetRuntimeId())
            hit = uia.control_from_point(*point)
            hit_class = str(hit.ClassName or "") if hit else ""
            for _ in range(4):
                if hit is None:
                    break
                if button_id and tuple(hit.GetRuntimeId()) == button_id:
                    return True, hit_class
                hit = hit.GetParentControl()
            return False, hit_class
        except Exception as exc:
            return False, type(exc).__name__

    def _focus_more_button(self):
        """Chromium can expose the tab strip at the right button coordinates."""
        try:
            button = self._more_button
            if (button.ClassName != "AppMenuButton" or button.ControlTypeName != "ButtonControl"
                    or button.ProcessId != self._pid
                    or button.GetTopLevelControl().NativeWindowHandle != self._hwnd):
                return False
            wanted = tuple(button.GetRuntimeId())
            button.SetFocus()
            focused = uia.get_focused_control()
            return bool(wanted and focused and focused.ProcessId == self._pid
                        and tuple(focused.GetRuntimeId()) == wanted and self._foreground_hwnd() == self._hwnd)
        except Exception:
            return False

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
            return self._focus_failure("activation_unconfirmed")

        missing = self._failure("menu_item_missing", f"未找到浏览器菜单项：{option}")
        use_keyboard = False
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
            if self._foreground_hwnd() != self._hwnd or not self._click_hits_target(point, self._hwnd):
                return self._focus_failure("before_more")
            if deadline - time.monotonic() < 0.1:
                return missing
            matched, hit_class = self._more_hit(point)
            timings.update(more_point=point, more_hit_class=hit_class)
            if not matched:
                use_keyboard = self._focus_more_button()
                if not use_keyboard:
                    self._more_button = None  # Re-read button geometry on the next iteration.
                    return self._failure("more_target_mismatch", "按钮坐标尚未命中浏览器「更多」控件")
            if self._foreground_hwnd() != self._hwnd or not self._click_hits_target(point, self._hwnd):
                return self._focus_failure("before_more")

        item_clicked = False
        trace = self._link_window_trace
        try:
            if not popup_open:
                started = time.monotonic()
                action = "keyboard_more" if use_keyboard else "click_more"
                timings["more_action"] = action
                if trace is not None:
                    trace.mark(action, hwnd=self._hwnd, point=point, hit_class=hit_class, attempt=self._attempt)
                check_emergency_stop()
                if use_keyboard:
                    if not self._focus_more_button():
                        return self._focus_failure("before_more_key")
                    uia.send_keys("{Space}", wait=0)
                else:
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
                if not menu_has_focus() or not self._click_hits_target(point, hwnd, allow_owned_menu=True):
                    return False
                if trace is not None:
                    trace.mark("click_copy_link", hwnd=hwnd, point=point, attempt=self._attempt)
                uia.click_screen(*point, wait=0)
                item_clicked = True
                return True

            focus_lost = self._focus_failure("before_menu_click")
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
                timings["menu_dismissal"] = "skipped"
                if self._identity_is_safe() and (
                    foreground == self._hwnd or self._popup_belongs_to_browser(foreground)
                ):
                    try:
                        check_emergency_stop()
                        if trace is not None:
                            trace.mark("dismiss_menu_escape", hwnd=self._hwnd, attempt=self._attempt)
                        self.control.SendKeys("{Esc}", waitTime=0)
                        timings["menu_dismissal"] = "escape_sent"
                    except Exception as exc:
                        timings["menu_dismissal"] = "escape_failed"
                        wxlog.debug(f"收起链接浏览器菜单失败: {exc}")

    def _select_options(
        self, option: str, timeout: float, *, copy_url: bool = False,
        deadline: float | None = None,
    ) -> WxResponse:
        started = time.monotonic()
        deadline = started + timeout if deadline is None else deadline
        outer = current_ui_deadline()
        if outer is not None:
            deadline = min(deadline, outer)
        response = self._failure("lock_timeout", "等待浏览器桌面事务锁超时")
        counts = Counter()
        focus_reasons = Counter()
        next_progress_log = started + 1
        consecutive_focus_failed = longest = suppressed = 0
        consecutive_no_popup = 0
        focus_end = None
        rebound = restored = False
        self._attempt = 0
        exit_reason = "deadline"
        first_menu_miss = None
        first_target_miss = None
        timings = {}
        while time.monotonic() < deadline:
            end = min(deadline, focus_end) if focus_end is not None else deadline
            if time.monotonic() >= end:
                exit_reason = "focus_deadline"
                break
            self._attempt += 1
            timings = dict.fromkeys(("focus_ms", "more_lookup_ms", "click_more_ms", "menu_lookup_ms",
                                     "clipboard_ms", "lock_wait_ms"), 0.0)
            timings["menu_strategy"] = None
            if not restored and self._owned_native_browser() and win32.get_window_geometry(self._hwnd)["iconic"]:
                restored = True
                win32.restore_minimized_window(self._hwnd, timeout=min(0.25, max(0, end - time.monotonic())))
            lock_start = time.monotonic()
            acquired = False
            try:
                with ui_transaction(timeout=min(0.75, max(0, end - lock_start))):
                    acquired = True
                    timings["lock_wait_ms"] = self._elapsed_ms(lock_start)
                    timings["foreground_before"] = self._foreground_hwnd()
                    if time.monotonic() >= end:
                        outcome = "lock_timeout"
                    else:
                        safe = self._owned_native_browser() is not None
                        if not safe:
                            timings["browser_identity"] = {"check": "native_window"}
                        elif not self._identity_is_safe():
                            stale = None if rebound else self._control_is_stale()
                            safe = bool(stale) and self._rebind_control(end)
                            timings["browser_identity"] = {
                                "check": "uia_control",
                                "uia_stale": stale,
                                "rebind_succeeded": safe if stale else None,
                            }
                            rebound = True
                        response = (self._select_option_once(option, end, copy_url=copy_url, timings=timings)
                                    if safe else self._focus_failure("identity_invalid"))
                        outcome = "success" if response else response["data"]["error_code"]
                    timings["foreground_after"] = self._foreground_hwnd()
            except TimeoutError:
                if acquired:
                    raise
                outcome = "lock_timeout"
                timings["lock_wait_ms"] = self._elapsed_ms(lock_start)
            delay = 0.05
            if outcome != "success":
                counts[outcome] += 1
            if (copy_url and outcome == "menu_item_missing" and timings.get("more_action") == "keyboard_more"
                    and timings.get("menu_popup_seen") is False):
                consecutive_no_popup += 1
                callback = type(self).on_repeated_menu_miss
                if consecutive_no_popup == 3 and callback and callback():
                    exit_reason = "reader_conflict_suspected"
                    response = self._failure("menu_item_missing", "菜单连续未弹出，请检查 NVDA 空格键拦截后重试")
                    break
            else:
                consecutive_no_popup = 0
            if outcome == "menu_item_missing" and first_menu_miss is None:
                first_menu_miss = dict(timings, attempt=self._attempt, elapsed_ms=self._elapsed_ms(started))
            if outcome == "more_target_mismatch" and first_target_miss is None:
                first_target_miss = dict(timings, attempt=self._attempt, elapsed_ms=self._elapsed_ms(started))
                if self._link_window_trace is not None:
                    self._link_window_trace.mark("more_target_mismatch", point=timings["more_point"],
                                                 hit_class=timings["more_hit_class"], attempt=self._attempt)
            if outcome == "focus_failed":
                details = response["data"]
                details.update(foreground_before=timings["foreground_before"],
                               foreground_after=timings["foreground_after"])
                timings["reason"] = details.get("reason")
                focus_reasons[timings["reason"]] += 1
                consecutive_focus_failed += 1
                longest = max(longest, consecutive_focus_failed)
                if focus_end is None:
                    focus_end = time.monotonic() + 2
                if timings["reason"] == "identity_invalid":
                    timings["browser_identity"].update(self._native_identity_snapshot())
                    if self._link_window_trace is not None:
                        self._link_window_trace.mark(
                            "browser_identity_invalid", hwnd=self._hwnd, pid=self._pid, attempt=self._attempt,
                            hwnd_exists=win32.is_window(self._hwnd), process_name=win32.get_process_name(self._pid),
                        )
                if counts[outcome] == 1:
                    self._log_step("menu_attempt", self._attempt, outcome=outcome, **timings)
                    next_progress_log = time.monotonic() + 1
                if timings["reason"] == "identity_invalid" or consecutive_focus_failed >= 4:
                    exit_reason = timings["reason"] if timings["reason"] == "identity_invalid" else "focus_limit"
                    break
                delay = (0.15, 0.3, 0.6)[consecutive_focus_failed - 1]
            elif outcome != "lock_timeout":
                consecutive_focus_failed = 0
                focus_end = None
                if outcome in {"success", "clipboard_timeout"}:
                    exit_reason = outcome
                    break
            if outcome != "focus_failed" or counts[outcome] > 1:
                suppressed += 1
                if time.monotonic() >= next_progress_log:
                    self._log_step("menu_attempt", self._attempt, debug=True, outcome=outcome, **timings)
                    next_progress_log = time.monotonic() + 1
            end = min(deadline, focus_end) if focus_end is not None else deadline
            interruptible_sleep(min(delay, max(0, end - time.monotonic())))
        self._log_step("menu_summary", self._attempt, outcome="success" if response else response["data"]["error_code"],
                       exit_reason=exit_reason, error_counts=dict(counts), longest_focus_failed=longest,
                       focus_reasons=dict(focus_reasons), suppressed=suppressed, elapsed_ms=self._elapsed_ms(started),
                       first_menu_miss=first_menu_miss, first_target_miss=first_target_miss, **timings)
        return response

    def select_options(self, option: str, timeout: float = 15.0) -> WxResponse:
        return self._select_options(option, timeout)

    def copy_url(self, timeout: float = 15.0, *, deadline: float | None = None) -> WxResponse:
        return self._select_options("复制链接", timeout, copy_url=True, deadline=deadline)

    @classmethod
    def cleanup_leaked_windows(
        cls, *, baseline_hwnds: set[int] | None, baseline_visible_hwnds: set[int] | None = None,
        baseline_titles: dict[int, str] | None = None, preferred_hwnd: int | None = None,
        deadline: float, trace_id: str = "",
    ) -> WxResponse:
        """使用点击证据清理窗口，无需等待浏览器菜单加载。"""
        browser = cls.__new__(cls)
        if baseline_hwnds is None:
            # 枚举基线失败时，只处理已确认从聊天切入的那个浏览器标签。
            baseline_visible_hwnds = {preferred_hwnd} if preferred_hwnd else None
        browser._init_window_state(
            baseline_hwnds, baseline_visible_hwnds, baseline_titles, preferred_hwnd, trace_id,
        )
        return browser.close(deadline=deadline)

    def close(self, max_tabs: int = 3, *, deadline: float | None = None) -> WxResponse:
        """按点击前的窗口归属关闭整个窗口或本次打开的标签。"""
        started = time.monotonic()
        if deadline is None:
            deadline = started + 2.0 * (max_tabs + 1)
        outer_deadline = current_ui_deadline()
        if outer_deadline is not None:
            deadline = min(deadline, outer_deadline)
        actions: dict[int, str] = {}
        action = "failed"
        closed_hwnds: list[int] = []
        reused_window = False
        outcome = "failed"
        try:
            action, reused_window = self._close(max_tabs, deadline, actions)
            closed_hwnds = [hwnd for hwnd, result in actions.items() if result.startswith("closed_")]
            if action == "failed":
                return WxResponse.failure("关闭微信浏览器页面未确认", data={"close_actions": actions})
            outcome = "success" if closed_hwnds else action
            if not actions and action == "already_closed":
                outcome = "no_target"
            return WxResponse.success()
        finally:
            self._log_step(
                "close", self._attempt, outcome=outcome, close_ms=self._elapsed_ms(started),
                close_action=action, closed_hwnds=closed_hwnds, reused_window=reused_window,
                close_actions=actions,
            )

    def _close(self, max_tabs: int, deadline: float, actions: dict[int, str]) -> tuple[str, bool]:
        baseline_visible = self._baseline_visible_hwnds or set()
        targets = dict(self._new_windows)
        if self._hwnd:
            targets[self._hwnd] = self._pid
        now = time.monotonic()
        watch_until = min(deadline, now + 1.0) if not self._hwnd or self.find_error else now
        reused_window = False
        skipped_baseline = False
        while True:
            check_emergency_stop()
            windows = self._browser_windows() if self._baseline_hwnds is not None else []
            for window in windows or []:
                if not window.visible:
                    continue
                hwnd = window.hwnd
                if hwnd in baseline_visible and not self._has_reused_tab_evidence(hwnd, window.title):
                    skipped_baseline = True
                    continue
                targets.setdefault(hwnd, window.pid)
            if self._preferred_hwnd and self._preferred_hwnd not in targets:
                preferred = self.browser_window_info(self._preferred_hwnd)
                if preferred is not None and preferred.visible:
                    targets[preferred.hwnd] = preferred.pid

            pending = [hwnd for hwnd in targets if hwnd not in actions]
            foreground = self._foreground_hwnd() if pending else None
            pending.sort(key=lambda hwnd: hwnd != foreground)
            for index, hwnd in enumerate(pending):
                now = time.monotonic()
                # 保留其余窗口的关闭预算，即使某个窗口没有响应。
                target_deadline = now + max(0.0, deadline - now) / (len(pending) - index)
                reused = hwnd in baseline_visible
                reused_window |= reused
                try:
                    actions[hwnd] = self._close_target(hwnd, targets[hwnd], reused, max_tabs, target_deadline)
                except Exception as exc:
                    wxlog.warning(f"关闭链接浏览器失败: hwnd={hwnd} error={exc}")
                    actions[hwnd] = "failed"

            now = time.monotonic()
            if pending and now < deadline:
                continue  # 捕获关闭过程中出现的其他窗口。
            if now >= watch_until:
                break
            time.sleep(min(0.05, watch_until - now))

        if "failed" in actions.values() or (not actions and windows is None):
            return "failed", reused_window
        for action in actions.values():
            if action.startswith("closed_"):
                return action, reused_window
        if (skipped_baseline and not actions) or "skipped_unowned_baseline" in actions.values():
            return "skipped_unowned_baseline", True
        return "already_closed", reused_window

    def _close_target(self, hwnd: int, pid: int, reused: bool, max_tabs: int, deadline: float) -> str:
        info = win32.get_window_info(hwnd)
        if reused and not self._has_reused_tab_evidence(hwnd, info.title if info is not None else None):
            return "skipped_unowned_baseline"
        if not win32.is_window(hwnd):
            return "already_closed"

        def matches_native(window):
            return window is not None and window.pid == pid and window.class_name == self._ui_cls_name

        if info is not None and not matches_native(info):
            return "failed"
        if info is not None and not info.visible:
            return "already_closed"
        if time.monotonic() >= deadline:
            return "failed"

        control = self.control if hwnd == self._hwnd else None
        safe_control = self._control_identity_is_safe(control, hwnd, pid)
        native = info is not None and str(win32.get_process_name(pid) or "").casefold() == "wechatappex.exe"
        if not safe_control and not native:
            return "failed"
        if not safe_control and (reused or max_tabs > 0):
            try:
                control = uia.control_from_handle(hwnd)
                safe_control = self._control_identity_is_safe(control, hwnd, pid)
            except Exception as exc:
                wxlog.debug(f"重绑链接浏览器控件失败: hwnd={hwnd} error={exc}")

        def send_ctrl_w(*, allow_focus: bool) -> bool:
            remaining = deadline - time.monotonic()
            if not (safe_control or (reused and native)) or remaining <= 0:
                return False
            try:
                with ui_transaction(timeout=min(0.75, remaining), deadline=deadline):
                    current = win32.get_window_info(hwnd)
                    if current is not None and (not matches_native(current) or not current.visible):
                        return False
                    if reused and not self._has_reused_tab_evidence(hwnd, current.title if current else None):
                        return False
                    if self._foreground_hwnd() != hwnd and allow_focus:
                        win32.force_foreground(hwnd)
                    has_control = self._control_identity_is_safe(control, hwnd, pid)
                    if not has_control:
                        current = self.browser_window_info(hwnd) if reused else None
                        if (not matches_native(current) or not current.visible
                                or not self._has_reused_tab_evidence(hwnd, current.title)):
                            return False
                    if time.monotonic() >= deadline or self._foreground_hwnd() != hwnd:
                        return False
                    check_emergency_stop()
                    if has_control:
                        control.SendKeys("{Ctrl}w", waitTime=0)
                    else:
                        uia.send_keys("{Ctrl}w")
                    return True
            except EmergencyStopError:
                raise
            except Exception as exc:
                wxlog.debug(f"链接浏览器快捷键关闭失败: hwnd={hwnd} error={exc}")
                return False

        def wait_until_closed(seconds: float) -> bool:
            until = min(deadline, time.monotonic() + seconds)
            while win32.is_window(hwnd):
                check_emergency_stop()
                current = win32.get_window_info(hwnd)
                if current is not None and (not matches_native(current) or not current.visible):
                    return True
                remaining = until - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(0.05, remaining))
            return True

        if reused:
            if send_ctrl_w(allow_focus=True):
                wait_until_closed(0.15)
                return "closed_reused_tab"
            return "failed"

        tabs_left = max_tabs
        if tabs_left > 0 and self._foreground_hwnd() == hwnd and send_ctrl_w(allow_focus=False):
            tabs_left -= 1
            if wait_until_closed(min(0.2, max(0.0, deadline - time.monotonic()) / 2)):
                return "closed_window_ctrl_w"

        current = win32.get_window_info(hwnd)
        if not win32.is_window(hwnd) or (matches_native(current) and not current.visible):
            return "already_closed"
        if time.monotonic() >= deadline:
            return "failed"
        can_post = (
            self._control_identity_is_safe(control, hwnd, pid) if current is None
            else matches_native(current) and str(win32.get_process_name(pid) or "").casefold() == "wechatappex.exe"
        )
        if can_post and win32.post_close_message(hwnd, {self._ui_cls_name}):
            remaining = max(0.0, deadline - time.monotonic())
            if wait_until_closed(min(2.0, remaining / 2 if safe_control and tabs_left > 0 else remaining)):
                return "closed_window_wm_close"

        for tabs_left in range(tabs_left, 0, -1):
            if not win32.is_window(hwnd):
                return "already_closed"
            if not send_ctrl_w(allow_focus=True):
                break
            if wait_until_closed(min(2.0, max(0.0, deadline - time.monotonic()) / tabs_left)):
                return "closed_window_ctrl_w"
        return "failed"
