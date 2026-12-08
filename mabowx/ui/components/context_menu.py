"""微信右键与弹出菜单。"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any

from mabowx.core import uia, win32
from mabowx.core.locks import check_emergency_stop, deadline_after, poll_wait, uilock
from mabowx.logger import wxlog
from mabowx.param import WxResponse

from ..base import BaseUIWnd
from .popup_base import (
    PopupWindow, _resolve_popup_pid, anchor_distance_squared, close_overlay, dpi_pixels,
    matches_popup, popup_roots, wait_popup_closed,
)


def _close_new_native_menu(pid, baseline_hwnds, owner_hwnd) -> bool:
    """Recover a menu whose UIA binding failed after the opening click."""
    if not pid or not owner_hwnd or baseline_hwnds is None:
        return False
    classes = Menu._native_window_classes
    matches = [w.hwnd for w in win32.enum_windows_by_pid(pid)
               if w.pid == pid and w.visible and w.class_name in classes
               and w.hwnd not in baseline_hwnds and win32.get_window_owner(w.hwnd) == owner_hwnd]
    if not matches:
        return True
    if len(matches) != 1:
        return False
    hwnd = matches[0]
    return PopupWindow._close_hwnd(hwnd, classes)


@contextmanager
def managed_menu(parent, trigger, *, pid: int | None = None, expected_owner_hwnd: int | None = None, **kwargs):
    owner_hwnd = int(expected_owner_hwnd or 0)
    pid = _resolve_popup_pid(parent, pid, owner_hwnd)
    menu = None
    try:
        trigger()
        menu = Menu(parent, pid=pid, expected_owner_hwnd=owner_hwnd, **kwargs)
        yield menu
    finally:
        if menu is not None:
            close_overlay(menu)
        elif kwargs.get("require_new"):
            try:
                if not _close_new_native_menu(pid, kwargs.get("baseline_hwnds"), owner_hwnd):
                    wxlog.warning("右键菜单关闭未确认")
            except Exception as exc:
                wxlog.warning(f"右键菜单清理失败: {exc}")


class Menu(PopupWindow):
    """微信右键/弹出菜单。"""

    _ui_cls_name = "mmui::XMenu"
    _control_classes = frozenset({_ui_cls_name, "CMenuWnd"})
    # 微信 4.1.12 的同一个菜单在 UIA 层是 mmui::XMenu，但对应的真实
    # 顶层 Win32 窗口类是 Qt51514QWindowToolSaveBits。
    _native_window_classes = frozenset(
        {_ui_cls_name, "Qt51514QWindowToolSaveBits", "CMenuWnd"}
    )
    _anchor_tolerance_dip = 96

    def __init__(
        self,
        parent: BaseUIWnd,
        timeout: float = 2.0,
        anchor: tuple[int, int] | None = None,
        baseline_hwnds: set[int] | None = None,
        require_new: bool = False,
        expected_owner_hwnd: int | None = None,
        *,
        pid: int | None = None,
    ) -> None:
        self.root = parent
        self.parent = parent
        self.anchor = anchor
        self.baseline_hwnds = {
            int(hwnd or 0) for hwnd in (baseline_hwnds or set()) if int(hwnd or 0)
        }
        self.require_new = bool(require_new)
        self.expected_owner_hwnd = int(expected_owner_hwnd or 0)
        self._target_pid = _resolve_popup_pid(parent, pid, self.expected_owner_hwnd)
        self._rejections: dict[tuple[int, str], dict[str, Any]] = {}
        self._probe_errors: list[str] = []
        self._popup_deadline = deadline_after(timeout if timeout > 0 else 0.15)
        self._capture(self._find(timeout))

    @classmethod
    def window_baseline(cls, pid: int, owner_hwnd: int) -> set[int]:
        """Capture visible menus before the trigger, including native-only Qt popups."""
        baseline = set()
        try:
            baseline.update(
                window.hwnd for window in win32.enum_windows_by_pid(pid)
                if window.pid == pid and window.visible and window.class_name in cls._native_window_classes
                and win32.get_window_owner(window.hwnd) == owner_hwnd
            )
        except Exception as exc:
            wxlog.debug(f"Win32 菜单基线枚举失败: {exc}")
        try:
            controls = uia.find_top_level_controls(cls._ui_cls_name, pid=pid, max_results=10)
        except Exception as exc:
            wxlog.debug(f"UIA 菜单基线枚举失败: {exc}")
            controls = []
        for control in controls:
            try:
                # Qt 缓存隐藏的菜单 HWND，下次右键会复用。
                if control.Exists(0) and not getattr(control, "IsOffscreen", False):
                    hwnd = int(control.NativeWindowHandle or 0)
                    if hwnd and win32.get_window_owner(hwnd) == owner_hwnd:
                        baseline.add(hwnd)
            except Exception:
                continue
        return baseline

    def _record_rejection(self, hwnd: int, class_name: str, owner: int | None, reason: str) -> None:
        key = (hwnd, class_name)
        if len(self._rejections) < 10 or key in self._rejections:
            self._rejections[key] = dict(hwnd=hwnd, class_name=class_name, owner=owner, reject_reason=reason)

    def _record_probe_error(self, stage: str, error: Exception | str) -> None:
        summary = f"{type(error).__name__}: {error}" if isinstance(error, Exception) else error
        entry = f"{stage}: {summary[:180]}"
        if len(self._probe_errors) < 4 and entry not in self._probe_errors:
            self._probe_errors.append(entry)

    def _log_not_ready(self) -> None:
        wxlog.debug(
            f"微信菜单未就绪: target_pid={self._target_pid} owner_hwnd={self.expected_owner_hwnd} "
            f"candidates={list(self._rejections.values())!r} probe_errors={self._probe_errors!r}"
        )

    def _capture(self, control) -> None:
        self.control = control
        try:
            self._captured_hwnd = int(
                getattr(self.control, "NativeWindowHandle", 0) or 0
            )
            self._captured_pid = int(getattr(self.control, "ProcessId", 0) or 0)
        except Exception:
            self._captured_hwnd = 0
            self._captured_pid = 0

    def _candidate_identity(self, control) -> tuple[bool, int]:
        """Validate a menu candidate and return its anchor distance."""
        hwnd, class_name, owner = 0, "", None

        def reject(reason, distance=2**63):
            self._record_rejection(hwnd, class_name, owner, reason)
            return False, distance

        if control is None:
            return False, 2**63
        try:
            class_name = str(getattr(control, "ClassName", "") or "")
            hwnd = int(getattr(control, "NativeWindowHandle", 0) or 0)
            owner = win32.get_window_owner(hwnd) if hwnd else None
            if class_name not in self._control_classes:
                return reject("class_mismatch")
            if not control.Exists(0) or bool(getattr(control, "IsOffscreen", False)):
                return reject("not_visible")
            control_pid = int(getattr(control, "ProcessId", 0) or 0)
            if self._target_pid and control_pid != self._target_pid:
                return reject("pid_mismatch")
            if self.require_new and (not hwnd or hwnd in self.baseline_hwnds):
                return reject("baseline" if hwnd else "missing_hwnd")
            if self.expected_owner_hwnd and owner != self.expected_owner_hwnd:
                return reject("owner_mismatch")
            rect = control.BoundingRectangle
            if int(rect.right - rect.left) <= 0 or int(rect.bottom - rect.top) <= 0:
                return reject("empty_rect")
            distance = 0
            if self.anchor is not None:
                distance = anchor_distance_squared(rect, self.anchor)
                if self.require_new:
                    tolerance = dpi_pixels(self._anchor_tolerance_dip, self.expected_owner_hwnd or hwnd)
                    if distance > tolerance ** 2:
                        return reject("anchor_too_far", distance)
            return True, distance
        except Exception as exc:
            self._record_probe_error("UIA candidate", exc)
            return reject("probe_error")

    def _captured_identity_is_current(self) -> bool:
        valid, _ = self._candidate_identity(self.control)
        if not valid or not self.require_new:
            return valid
        try:
            hwnd = int(getattr(self.control, "NativeWindowHandle", 0) or 0)
            pid = int(getattr(self.control, "ProcessId", 0) or 0)
            top = self.control.GetTopLevelControl()
            top_hwnd = int(getattr(top, "NativeWindowHandle", 0) or 0)
        except Exception as exc:
            self._record_probe_error("UIA captured menu", exc)
            self._record_rejection(self._captured_hwnd, self._ui_cls_name, None, "probe_error")
            return False
        owner = win32.get_window_owner(hwnd)
        foreground_hwnd = int(win32.get_foreground_window() or 0)
        if hwnd != self._captured_hwnd or top_hwnd != hwnd or pid != self._captured_pid:
            reason = "captured_identity_changed"
        elif self.expected_owner_hwnd and owner != self.expected_owner_hwnd:
            reason = "owner_mismatch"
        # Qt popup menus can keep their owner as the foreground window.
        elif foreground_hwnd not in {hwnd, self.expected_owner_hwnd}:
            reason = "foreground_mismatch"
        else:
            return True
        self._record_rejection(hwnd, self._ui_cls_name, owner, reason)
        return False

    def _search_roots(self) -> list[Any]:
        """菜单可能挂在独立窗口或主窗口下，两个范围都搜索。"""
        # 如果 parent 是 ChatBox，其 root 可能是 WeChatSubWnd，再向上找主窗口。
        return list(popup_roots(getattr(self, "parent", None), levels=3))

    def _closest_candidate(self, controls, foreground_hwnd: int | None, deadline: float):
        closest = None
        best_rank = None
        for control in controls:
            if time.monotonic() >= deadline:
                break
            valid, distance = self._candidate_identity(control)
            if valid:
                try:
                    hwnd = int(getattr(control, "NativeWindowHandle", 0) or 0)
                except Exception:
                    continue
                rank = (hwnd != foreground_hwnd, distance)
                if best_rank is None or rank < best_rank:
                    closest, best_rank = control, rank
        return closest

    def _native_candidates(self, pid: int, deadline: float):
        try:
            windows = win32.enum_windows_by_pid(pid)
        except Exception as exc:
            self._record_probe_error("Win32 enumeration", exc)
            return
        for window in windows:
            if time.monotonic() >= deadline:
                return
            if window.class_name not in self._native_window_classes:
                continue
            owner = win32.get_window_owner(window.hwnd)
            if window.pid != pid:
                reason = "pid_mismatch"
            elif not window.visible:
                reason = "not_visible"
            elif self.require_new and window.hwnd in self.baseline_hwnds:
                reason = "baseline"
            elif self.expected_owner_hwnd and owner != self.expected_owner_hwnd:
                reason = "owner_mismatch"
            else:
                try:
                    control = uia.control_from_handle(window.hwnd)
                    if control is not None:
                        yield control
                        continue
                    reason = "uia_control_missing"
                except Exception as exc:
                    self._record_probe_error("UIA ControlFromHandle", exc)
                    reason = "uia_bind_error"
            self._record_rejection(window.hwnd, window.class_name, owner, reason)

    def _find(self, timeout: float):
        deadline = deadline_after(timeout if timeout > 0 else 0.15, getattr(self, "_popup_deadline", None))
        while time.monotonic() < deadline:
            foreground_hwnd = win32.get_foreground_window()
            if foreground_hwnd and foreground_hwnd != self.expected_owner_hwnd:
                try:
                    foreground = uia.control_from_handle(foreground_hwnd)
                    valid, _ = self._candidate_identity(foreground)
                    if valid:
                        return foreground
                except Exception as exc:
                    self._record_probe_error("UIA foreground", exc)
            # Qt ToolSaveBits 有时不会出现在桌面 UIA 子项中。先绑定同进程
            # 的原生弹窗，避免桌面遍历吃完本轮等待预算。
            if self._target_pid:
                control = self._closest_candidate(
                    self._native_candidates(self._target_pid, deadline), foreground_hwnd, deadline,
                )
                if control is not None:
                    return control
            diagnostics = {}
            try:
                top_level = uia.find_top_level_controls(
                    self._ui_cls_name,
                    pid=self._target_pid,
                    max_results=10, deadline=deadline, diagnostics=diagnostics,
                )
            except Exception as exc:
                self._record_probe_error("UIA top-level", exc)
                top_level = []
            if diagnostics.get("last_error"):
                self._record_probe_error("UIA top-level", diagnostics["last_error"])
            control = self._closest_candidate(top_level, foreground_hwnd, deadline)
            if control is not None:
                return control

            if not self.require_new:
                for root in self._search_roots():
                    control = uia.find_descendant(
                        root.control, class_name=self._ui_cls_name,
                        timeout=0, deadline=deadline, search_depth=8, max_nodes=256,
                    )
                    if self._candidate_identity(control)[0]:
                        return control
            if timeout <= 0:
                break
            poll_wait(deadline)
        if timeout > 0:
            self._log_not_ready()
        return None

    @property
    def option_controls(self) -> list[Any]:
        # _find() 已经拿到了精确菜单控件。菜单项应优先只在这棵很小的
        # 子树中查找；旧实现忽略 self.control，转而遍历聊天窗口、独立
        # 窗口和主窗口，真机上一轮可能耗费数秒甚至十几秒。
        deadline = deadline_after(0.25)
        if self.control is not None:
            try:
                direct = uia.find_controls(
                    self.control,
                    control_type="MenuItemControl",
                    max_results=50,
                    max_nodes=200, search_depth=8, deadline=deadline,
                )
            except Exception:
                direct = []
            if direct:
                return direct

        # 兼容少数 UIA 树把菜单项挂回宿主窗口的微信版本。
        result: list[Any] = []
        for root in self._search_roots():
            result.extend(
                uia.find_controls(
                    root.control,
                    control_type="MenuItemControl",
                    class_name="mmui::XMenuView",
                    max_results=50,
                    max_nodes=350, search_depth=10, deadline=deadline,
                )
            )
        return result

    @property
    def option_names(self) -> list[str]:
        return [str(item.Name) for item in self.option_controls]

    @uilock
    def select(self, item: str) -> WxResponse:
        """选择指定菜单项。"""
        while not self._captured_identity_is_current():
            # HWND 可能先于 UIA 顶层身份和焦点就绪。沿用右键启动时的
            # deadline，允许新绑定的菜单就绪或被重建为另一个 HWND。
            if not self.require_new or time.monotonic() >= self._popup_deadline:
                if self.control is not None:
                    self._log_not_ready()
                return WxResponse.failure("菜单窗口不存在")
            poll_wait(self._popup_deadline)
            control = self._find(timeout=0)
            if control is not None:
                self._capture(control)
        options = self.option_controls
        for option in options:
            if str(option.Name or "").strip() == item:
                try:
                    if self.require_new and self._captured_hwnd:
                        if not self._captured_identity_is_current():
                            self._log_not_ready()
                            return WxResponse.failure("菜单窗口不存在")
                        rect = option.BoundingRectangle
                        point = (
                            (int(rect.left) + int(rect.right)) // 2,
                            (int(rect.top) + int(rect.bottom)) // 2,
                        )
                        # The stock uiautomation mouse click can close a Qt
                        # ToolSaveBits menu without firing its action. Deliver
                        # the click synchronously to the already owner/PID/HWND
                        # verified popup instead.
                        if not win32.post_left_click(
                            self._captured_hwnd,
                            point[0],
                            point[1],
                        ):
                            return WxResponse.error("无法向已校验菜单投递点击")
                    else:
                        check_emergency_stop()
                        option.Click(waitTime=0.3)
                    wxlog.debug(f"点击微信菜单项: {item!r}")
                    return WxResponse.success()
                except Exception as exc:
                    return WxResponse.error(f"点击菜单项失败: {exc}")
        available = [
            str(getattr(option, "Name", "") or "").strip()
            for option in options
            if str(getattr(option, "Name", "") or "").strip()
        ]
        wxlog.debug(f"微信菜单未找到选项 {item!r}: available={available!r}")
        return WxResponse.failure(
            f"未找到选项：{item}",
            data={"available_options": available},
        )

    def close(self) -> bool:
        """只定向关闭已校验的菜单 HWND，绝不向宿主聊天窗口发送 Esc。

        微信 4.x 的 XMenu UIA 对象有时复用聊天顶层 HWND；菜单已经自行
        消失后，向这个陈旧对象 SendKeys("{Esc}") 会把独立聊天窗口关闭。
        如果 Win32 类名不能确认是独立 XMenu，就保留它给下一次右键自然
        替换，不能冒险发送键盘或 WM_CLOSE。
        """
        if self.control is None:
            if self.require_new:
                return _close_new_native_menu(self._target_pid, self.baseline_hwnds, self.expected_owner_hwnd)
            return True
        if self._captured_hwnd and wait_popup_closed(self._captured_hwnd, timeout=0):
            return True
        try:
            hwnd = int(getattr(self.control, "NativeWindowHandle", 0) or 0)
            top_control = self.control.GetTopLevelControl()
            top_hwnd = int(getattr(top_control, "NativeWindowHandle", 0) or 0)
            matches = matches_popup(
                self.control, self._target_pid, classes=self._control_classes,
                owner_hwnd=self.expected_owner_hwnd,
            )
        except Exception:
            return False

        # UIA 类、顶层 HWND、微信 PID 和宿主 HWND 四重校验。这样即使
        # Qt 的 ToolSaveBits 类也被其他浮层复用，也不会误关聊天或主窗。
        owner_hwnds = {
            int(getattr(owner, "HWND", 0) or 0)
            for owner in (self.parent, getattr(self.parent, "root", None))
            if owner is not None
        }
        if (
            not matches
            or not hwnd
            or top_hwnd != hwnd
            or hwnd in owner_hwnds
            or hwnd != self._captured_hwnd
            or hwnd in self.baseline_hwnds
        ):
            wxlog.debug("菜单身份校验失败，跳过 WM_CLOSE")
            return False

        if self._close_hwnd(hwnd, self._native_window_classes):
            return True
        wxlog.debug("菜单 HWND 无法通过独立 XMenu 校验，跳过 Esc/WM_CLOSE")
        return False


# CMenuWnd 是同一菜单组件的另一种微信窗口类名。
CMenuWnd = Menu
