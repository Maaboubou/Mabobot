"""Link, location and other card messages."""

from __future__ import annotations

import threading
import time
import uuid
from typing import Callable

from mabobot_logging import current_log_context

from mabowx.core import uia, win32
from mabowx.core.link_window_trace import LinkWindowTrace
from mabowx.core.locks import ui_transaction
from mabowx.core.win32 import (
    get_cursor_position, get_foreground_window, get_hit_test_at_point,
    get_root_window_at_point, get_window_info,
)
from mabowx.logger import wxlog

from ..base import HumanMessage
from ..identity import _runtime_id, control_fully_visible
from ..media_diagnostics import media_foreground_snapshot


class LocationMessage(HumanMessage):
    type = "location"


_LINK_BROWSER_LOCK = threading.Lock()


class _LinkResolutionError(RuntimeError):
    def __init__(self, message: str, error_code: str) -> None:
        super().__init__(message)
        self.error_code = error_code


class _LinkWindowGone(_LinkResolutionError):
    def __init__(self, source_row: tuple[int, str]):
        super().__init__("复制链接前浏览器窗口已销毁", "browser_window_gone")
        self.source_row = source_row


class LinkMessage(HumanMessage):
    type = "link"


class CardMessage(HumanMessage):
    """链接/公众号卡片消息。

    微信 4.1.12 中，普通链接卡片和公众号卡片使用相同的 UIA 结构。
    对外类型对齐为 ``link``，Mabobot 的 internal API 会据此发布
    ``LINK_MESSAGE_RECEIVED`` 事件，summary_plus 才能处理。
    """

    type = "link"
    mtype = "link"

    @staticmethod
    def _control_is_clickable(control) -> bool:
        if control is None:
            return False
        try:
            rect = control.BoundingRectangle
            if int(rect.right - rect.left) <= 0 or int(rect.bottom - rect.top) <= 0:
                return False
            return bool(control.Exists(0))
        except Exception:
            return False

    def _refresh_visible_control(self) -> bool:
        """按内容重绑失效或滚动后可能被微信虚拟化复用的卡片控件。"""
        getter = getattr(getattr(self, "parent", None), "get_messages", None)
        if not callable(getter):
            # 兼容手工构造的消息对象；正常监听消息都有 ChatBox parent。
            return self._held_control_is_current()
        try:
            # Rebinding geometry must not re-identify every sender in the
            # viewport. Identity was resolved when this message was delivered.
            messages = getter(resolve_group_senders=False, probe_avatar_direction=False)
        except Exception as exc:
            wxlog.warning(f"刷新链接卡片控件失败: {exc}")
            return False
        candidates = [candidate for candidate in messages if (
                getattr(candidate, "type", "") == self.type
                and getattr(candidate, "content", "") == self.content
                and self._control_is_clickable(getattr(candidate, "control", None))
            )]
        if len(candidates) != 1:
            if candidates:
                wxlog.warning(f"可见区存在多张相同链接卡片，已拒绝猜测: count={len(candidates)}")
            return False
        candidate = candidates[0]
        self.control = candidate.control
        self.parent = candidate.parent
        self.control_class_name = getattr(candidate, "control_class_name", "")
        return True

    def _held_control_is_current(self) -> bool:
        control = getattr(self, "control", None)
        if not self._control_is_clickable(control):
            return False
        try:
            class_name = getattr(self, "control_class_name", "")
            return (
                (not self.content or control.Name == self.content)
                and (not class_name or control.ClassName == class_name)
            )
        except Exception:
            return False

    @staticmethod
    def _card_rect(control) -> tuple[int, int, int, int]:
        rect = control.BoundingRectangle
        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)

    def _scroll_card_if_needed(self, deadline: float) -> bool:
        viewport = getattr(self.parent, "message_list", None)
        if viewport is None or control_fully_visible(self.control, viewport):
            return False
        try:
            before = self._card_rect(self.control)
            self.roll_into_view(activate=False, wait=min(0.1, max(0.0, deadline - time.monotonic())))
            # ScrollIntoView 的成功状态也包含控件已经在视野内的情况。
            return before != self._card_rect(self.control)
        except Exception:
            return True

    def _visible_click_point(self) -> tuple[int, int] | None:
        """把方向点击点约束到消息列表与卡片行的真实可见交集。"""
        point = self._bias()
        if point is None:
            return None
        try:
            row = self.control.BoundingRectangle
            message_list = getattr(self.parent, "message_list", None)
            if message_list is None:
                return point
            viewport = message_list.BoundingRectangle
            left = max(int(row.left), int(viewport.left))
            top = max(int(row.top), int(viewport.top))
            right = min(int(row.right), int(viewport.right))
            bottom = min(int(row.bottom), int(viewport.bottom))
            if right <= left or bottom <= top:
                return None
            margin_x = min(6, max(0, (right - left - 1) // 3))
            margin_y = min(6, max(0, (bottom - top - 1) // 3))
            return (
                min(max(int(point[0]), left + margin_x), right - 1 - margin_x),
                min(max(int(point[1]), top + margin_y), bottom - 1 - margin_y),
            )
        except Exception:
            return point

    def _context_menu_bias(self) -> tuple[int, int] | None:
        # 卡片的右键与打开链接使用同一片可见内容区域。
        return self._visible_click_point()

    def _log_card_ui(self, stage: str, *, point=None) -> dict | None:
        """只读、尽力记录点击证据；诊断失败不能影响原有操作。"""
        try:
            from mabowx.core.win32 import get_window_geometry

            def probe(operation):
                try:
                    return operation()
                except Exception as exc:
                    return {"probe_error": str(exc)[:160]}

            def point_window():
                hit_hwnd = get_root_window_at_point(*point)
                info = get_window_info(hit_hwnd) if hit_hwnd else None
                if info is None:
                    return {"hwnd": hit_hwnd}
                return {
                    "hwnd": info.hwnd,
                    "pid": info.pid,
                    "class_name": info.class_name,
                    "rect": info.rect,
                }

            parent = getattr(self, "parent", None)
            window = getattr(parent, "root", None)
            hwnd = probe(lambda: int(window.HWND))
            details = {
                "stage": stage,
                "raw_runtime_id": getattr(self, "id", None),
                "delivery_id": getattr(self, "delivery_id", None),
                "point": point,
                "row_rect": probe(lambda: self._card_rect(self.control)),
                "viewport_rect": probe(lambda: self._card_rect(parent.message_list)),
                "chat_hwnd": hwnd,
                "chat_geometry": probe(lambda: get_window_geometry(hwnd)) if isinstance(hwnd, int) and hwnd else None,
                "foreground": media_foreground_snapshot(),
            }
            if point is not None:
                details["point_window"] = probe(point_window)
                details["cursor"] = probe(get_cursor_position)
                if stage == "before_click":
                    details["point_hit_test"] = probe(lambda: get_hit_test_at_point(*point))
            wxlog.info(f"链接卡片 UI 诊断: {details}")
            return details
        except Exception:
            return None

    @staticmethod
    def _foreground_hwnd() -> int | None:
        try:
            return get_foreground_window()
        except (OSError, RuntimeError):
            return None

    def _click_visible_card(
        self, *, source_hwnd: int | None, deadline: float,
        on_clicked: Callable[[int | None], None] | None = None,
        window_trace: LinkWindowTrace | None = None,
    ) -> int | None:
        """在已激活的聊天窗口内点击，立即捕获变化的前台 HWND。"""
        point = self._visible_click_point()
        if point is None:
            raise RuntimeError("卡片当前没有可点击的可见区域")
        before = self._log_card_ui("before_click", point=point)
        if source_hwnd is not None and self._foreground_hwnd() != source_hwnd:
            raise _LinkResolutionError("卡片所属聊天窗口失去前台焦点", "focus_failed")
        if deadline - time.monotonic() < 0.1:
            raise TimeoutError("链接解析超时: stage=click_card")
        click_started = time.monotonic()
        try:
            if window_trace is not None:
                window_trace.mark("click_card", hwnd=source_hwnd, point=point)
            uia.click_screen(*point, wait=0)
            preferred_hwnd = None
            try:
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
                foreground = self._foreground_hwnd()
                if foreground != source_hwnd:
                    preferred_hwnd = foreground
            finally:
                if on_clicked is not None:
                    on_clicked(preferred_hwnd)
            return preferred_hwnd
        finally:
            click_ms = round((time.monotonic() - click_started) * 1000)
            after = self._log_card_ui("after_click", point=point)
            if isinstance(before, dict) and isinstance(after, dict):
                old_geometry = before.get("chat_geometry") or {}
                new_geometry = after.get("chat_geometry") or {}
                old_rect = old_geometry.get("window_rect") if isinstance(old_geometry, dict) else None
                new_rect = new_geometry.get("window_rect") if isinstance(new_geometry, dict) else None
                if old_rect and new_rect and old_rect != new_rect:
                    from mabowx.ui.component import WeChatBrowser

                    wxlog.warning(
                        "链接卡片点击期间聊天窗口位置或尺寸变化: "
                        f"delivery_id={getattr(self, 'delivery_id', None)} "
                        f"click_ms={click_ms} point={point} "
                        f"before={old_rect} after={new_rect} "
                        f"point_window_before={before.get('point_window')} "
                        f"point_hit_test_before={before.get('point_hit_test')} "
                        f"browser_windows={WeChatBrowser.native_window_snapshot()}"
                    )

    def get_url(self, timeout: float = 15.0, *, deadline: float | None = None) -> str:
        """Serialize link requests separately from short desktop transactions."""
        started = time.monotonic()
        if deadline is None:
            deadline = started + max(0.1, float(timeout))
        cleanup_budget = min(2.0, (deadline - started) * 0.2)
        resolve_deadline = deadline - cleanup_budget
        if resolve_deadline <= started or not _LINK_BROWSER_LOCK.acquire(
            timeout=max(0.0, resolve_deadline - time.monotonic()),
        ):
            raise _LinkResolutionError("等待链接解析任务超时", "lock_timeout")
        try:
            trace_id = current_log_context().get("trace_id") or str(
                getattr(self, "delivery_id", "") or uuid.uuid4().hex
            )
            try:
                return self._get_url_serialized(resolve_deadline, deadline, started, trace_id)
            except _LinkWindowGone as exc:
                if not all(exc.source_row) or resolve_deadline - time.monotonic() < 2:
                    raise
                wxlog.info("原浏览器窗口已销毁，重新校验原卡片后尝试一次", extra={
                    "event": "wechat.link.card.reopen", "trace_id": trace_id, "attempt": 2,
                })
                return self._get_url_serialized(resolve_deadline, deadline, started, trace_id, retry_row=exc.source_row)
        finally:
            _LINK_BROWSER_LOCK.release()

    def _get_url_serialized(
        self, resolve_deadline: float, deadline: float, started: float, trace_id: str,
        *, retry_row: tuple[int, str] | None = None,
    ) -> str:
        from mabowx.ui.component import WeChatBrowser, close_overlay

        browser = None
        baseline_states = None
        clicked = False
        preferred_hwnd = None
        baseline = {}
        stage = "source_lock"
        window_trace = None
        failed = False

        def record_click(hwnd):
            nonlocal clicked, preferred_hwnd
            clicked = True
            preferred_hwnd = hwnd
            if window_trace is not None:
                window_trace.mark("card_clicked", foreground_hwnd=hwnd)

        def remaining():
            value = resolve_deadline - time.monotonic()
            if value <= 0:
                raise TimeoutError(f"链接解析超时: stage={stage}")
            return value

        try:
            with ui_transaction(timeout=min(3.0, remaining())):
                stage = "before_scroll"
                remaining()
                if retry_row and (not self._held_control_is_current()
                                  or _runtime_id(self.control) != retry_row[1]
                                  or getattr(getattr(self.parent, "root", None), "HWND", None) != retry_row[0]):
                    raise _LinkResolutionError("重开前无法确认原卡片", "source_card_changed")
                if not self._held_control_is_current() and not self._refresh_visible_control():
                    raise RuntimeError("卡片消息当前不可见或已失效")
                if not self._activate_source_window():
                    raise _LinkResolutionError("卡片所属聊天窗口未能安全激活", "focus_failed")
                source_window = getattr(self.parent, "root", None)
                source_hwnd = getattr(source_window, "HWND", None) or self._foreground_hwnd()
                remaining()
                if self._scroll_card_if_needed(resolve_deadline) or not self._held_control_is_current():
                    remaining()
                    if not self._refresh_visible_control():
                        raise RuntimeError("卡片滚动后控件已失效")
                stage = "click_card"
                remaining()
                baseline_states = WeChatBrowser.browser_window_states()
                if baseline_states is None:
                    remaining()
                    baseline_states = WeChatBrowser.browser_window_states()
                if baseline_states is None:
                    raise _LinkResolutionError("无法采集点击前的微信浏览器窗口", "browser_baseline_failed")
                baseline = dict(
                    baseline_hwnds=set(baseline_states),
                    baseline_visible_hwnds={hwnd for hwnd, (visible, _) in baseline_states.items() if visible},
                    baseline_titles={hwnd: title for hwnd, (_, title) in baseline_states.items()},
                )
                source_row = (source_hwnd or 0, _runtime_id(getattr(self, "control", None)))
                if retry_row and (source_row != retry_row or not self._held_control_is_current()):
                    raise _LinkResolutionError("重开前原卡片已变化", "source_card_changed")
                window_trace = LinkWindowTrace.start(source_hwnd, baseline["baseline_hwnds"], deadline)
                self._click_visible_card(
                    source_hwnd=source_hwnd, deadline=resolve_deadline, on_clicked=record_click,
                    window_trace=window_trace,
                )
            stage = "wait_browser"
            browser = WeChatBrowser(
                timeout=max(0.0, resolve_deadline - time.monotonic()),
                preferred_hwnd=preferred_hwnd, trace_id=trace_id, **baseline,
            )
            if browser.find_error == "more_button_missing":
                raise _LinkResolutionError("微信内置浏览器已打开，未找到「更多」按钮", browser.find_error)
            if not getattr(browser, "_hwnd", None) and not browser.exists():
                raise _LinkResolutionError("微信内置浏览器未打开", "browser_not_detected")
            stage = "copy_url"
            remaining()
            if window_trace is not None:
                browser._link_window_trace = window_trace
                window_trace.mark("copy_url_start", hwnd=browser._hwnd, pid=browser._pid)
            response = browser.copy_url(deadline=resolve_deadline)
            if not response.is_success:
                if response["data"]["error_code"] == "focus_failed":
                    deadline = min(deadline, time.monotonic() + 2.0)
                    if (response["data"].get("reason") == "identity_invalid"
                            and browser._hwnd and not win32.is_window(browser._hwnd)):
                        raise _LinkWindowGone(source_row)
                raise _LinkResolutionError(response["message"], response["data"]["error_code"])
            return str(response["data"]["url"])
        except TimeoutError as exc:
            failed = True
            if stage == "source_lock":
                raise _LinkResolutionError(str(exc), "lock_timeout") from exc
            raise
        except Exception as exc:
            failed = True
            if browser is None and stage != "wait_browser":
                self._log_card_ui(f"failed:{stage}")
            wxlog.warning(f"链接卡片解析失败: trace_id={trace_id} stage={stage} error={exc}")
            raise
        finally:
            if window_trace is not None:
                if failed:
                    window_trace.mark("resolution_failed", stage=stage)
                timeline = window_trace.finish(
                    failed=failed, browser_hwnd=getattr(browser, "_hwnd", None) or preferred_hwnd,
                    browser_pid=getattr(browser, "_pid", None) or None,
                )
                if timeline is not None:
                    wxlog.warning("链接卡片解析失败的窗口时间线", extra={
                        "event": "wechat.link.window_timeline", "trace_id": trace_id,
                        "window_timeline": timeline,
                    })
            if browser is not None:
                close_overlay(browser, deadline=deadline)
            elif clicked and baseline_states is not None:
                try:
                    status = WeChatBrowser.cleanup_leaked_windows(
                        preferred_hwnd=preferred_hwnd, deadline=deadline, trace_id=trace_id, **baseline,
                    )
                    if not status.is_success:
                        wxlog.warning(f"链接卡片兜底清理未确认: trace_id={trace_id} {status}")
                except Exception as exc:
                    wxlog.warning(f"链接卡片兜底清理失败: trace_id={trace_id} error={exc}")
            wxlog.info(
                f"链接卡片解析结束: trace_id={trace_id} stage={stage} "
                f"elapsed={time.monotonic() - started:.3f}s"
            )


class MergeMessage(HumanMessage):
    type = "merge"

    def get_url_hint(self) -> dict[str, str]:
        # 预览里的网址属于被转发的消息。
        return {}


class PersonalCardMessage(HumanMessage):
    type = "personal_card"


class NoteMessage(HumanMessage):
    type = "note"


class MiniAppMessage(HumanMessage):
    type = "miniapp"
