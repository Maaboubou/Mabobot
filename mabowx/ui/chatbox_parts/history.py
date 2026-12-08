"""Index live rows and read history without losing the current viewport."""

from __future__ import annotations

import math
import sys
import time

from mabowx.core import uia
from mabowx.core.locks import (
    check_emergency_stop,
    current_ui_deadline,
    deadline_after,
    EmergencyStopError,
    poll_wait,
    ui_transaction,
    uilock,
    UITransactionTimeout,
)
from mabowx.core.win32 import get_window_geometry, scroll_window
from mabowx.core.window_health import is_usable_window_rect
from mabowx.logger import wxlog
from mabowx.msgs.identity import DeliveryContext
from mabowx.param import WxParam

from .anchors import (
    anchor_snapshot_summary,
    control_anchor_token,
    _message_control_token,
    messages_before_history_overlap,
)
from .controls import _rect_tuple
from .sender_probe import _BatchMessageFrame, group_sender_head_point


class _MessageViewportUnavailable(RuntimeError):
    """The message viewport disappeared or could no longer receive a wheel step."""


class _HistoryRowIndex:
    def __init__(self, rows, tokens=None):
        self.rows = list(rows)
        self.tokens = tuple(tokens) if tokens is not None else tuple(control_anchor_token(row) for row in self.rows)
        self.by_token = {}
        self.by_context = {}
        for index, token in enumerate(self.tokens):
            self.by_token.setdefault(token, []).append(index)
            self.by_context.setdefault(self.context(index), []).append(index)

    def context(self, index):
        before = self.tokens[index - 1] if index else None
        after = self.tokens[index + 1] if index + 1 < len(self.tokens) else None
        return self.tokens[index], before, after

    def match(self, context, *, require_context=False):
        token = context[0]
        matches = self.by_token.get(token, ())
        if require_context or len(matches) > 1:
            matches = self.by_context.get(context, ())
        if len(matches) != 1:
            raise RuntimeError(
                f"历史消息无法唯一定位: matches={len(matches)} "
                f"target={anchor_snapshot_summary((token,))}"
            )
        return self.rows[matches[0]]


class _MessagePage(list):
    def __init__(self, messages=(), *, frame=None):
        super().__init__(messages)
        self.frame = frame
        self.deadline = None
        self.delivery = None
        self.live_index = None

    def history_context(self, box):
        if self.delivery is None:
            self.delivery = DeliveryContext(self)
            rows = [message.control for message in self]
            tokens = [_message_control_token(message) for message in self]
            self.original_index = self.live_index = _HistoryRowIndex(rows, tokens)
            self.generation = getattr(box, "_viewport_generation", 0)
            if rows and self.frame is None:
                self.frame = _BatchMessageFrame(box, rows)
        return self.delivery

    def refresh_history_index(self, box):
        rows = box.get_visible_messages()
        self.live_index = _HistoryRowIndex(rows)
        self.frame = _BatchMessageFrame(box, rows) if rows else None
        self.generation = getattr(box, "_viewport_generation", 0)


class _HistoryMixin:
    def _scroll_message_list(self, wheel_times: int, *, deadline=None) -> bool:
        """Short UI transaction shared by history reads and anchor recovery."""
        try:
            with ui_transaction(timeout=0.75, deadline=deadline):
                message_list = self.message_list
                if message_list is None:
                    raise _MessageViewportUnavailable("历史消息窗口不可用")
                hwnd = int(message_list.GetTopLevelControl().NativeWindowHandle or 0)
                expected = int(getattr(self.root, "HWND", 0) or 0)
                if expected and hwnd != expected:
                    raise RuntimeError("历史消息窗口身份发生变化")
                viewport = message_list.BoundingRectangle
                self._viewport_generation = getattr(self, "_viewport_generation", 0) + 1
                if not scroll_window(hwnd, viewport, wheel_times):
                    geometry = get_window_geometry(hwnd)
                    bounds = geometry["window_rect"]
                    if (geometry["iconic"] or not geometry["visible"] or not is_usable_window_rect(bounds)
                            or min(bounds["right"], viewport.right) - max(bounds["left"], viewport.left) < 4
                            or min(bounds["bottom"], viewport.bottom) - max(bounds["top"], viewport.top) < 4):
                        raise _MessageViewportUnavailable("历史消息定向滚动失败")
                    raise RuntimeError("历史消息定向滚动失败")
        except UITransactionTimeout:
            now = time.monotonic()
            if now - getattr(self, "_scroll_lock_log_at", float("-inf")) >= 15.0:
                self._scroll_lock_log_at = now
                wxlog.debug("消息滚动等待 UI 锁超时，延后重试")
            return False
        return True

    def _message_page_state(self):
        return self._read_control_anchor_snapshot(), self._message_scroll_position()

    def _wait_message_page(self, previous, *, timeout: float, deadline=None):
        """Distinguish a settled move, a stationary viewport and a timeout."""
        end = deadline_after(timeout, deadline)
        last = None
        stable_since = time.monotonic()
        while time.monotonic() < end:
            check_emergency_stop()
            try:
                with ui_transaction(timeout=0.5, deadline=end):
                    state = self._message_page_state()
            except UITransactionTimeout:
                return "timeout"
            now = time.monotonic()
            if now >= end:
                return "timeout"
            if state != last:
                stable_since = now
            stable = bool(state[0] and state[1] and now - stable_since >= 0.08)
            if stable and state != previous:
                return "changed"
            last = state
            poll_wait(end, 0.025)
        if last == previous and last and last[0] and last[1] and time.monotonic() - stable_since >= 0.08:
            return "unmoved"
        return "timeout"

    def _message_scroll_position(self):
        with ui_transaction(timeout=0.5):
            rows = self.get_visible_messages()
            if not rows:
                return ()
            position = []
            for row in (rows[0], rows[-1]):
                rect = _rect_tuple(row)
                if not rect or rect[2] <= rect[0] or rect[3] <= rect[1]:
                    return ()
                left, top, right, bottom = rect
                position.append((control_anchor_token(row), top, bottom, left, right))
            return tuple(position)

    def _ensure_history_message_visible(self, message, page, index):
        # UIA includes buffered rows just outside the viewport. Refresh the
        # live index only when a scroll/rebuild invalidates its generation.
        deadline = deadline_after(2.0, page.deadline)
        expected = page.original_index.context(index)
        require_context = len(page.original_index.by_token[expected[0]]) > 1
        while True:
            check_emergency_stop()
            with ui_transaction(timeout=0.5, deadline=deadline):
                if page.generation != getattr(self, "_viewport_generation", 0):
                    page.refresh_history_index(self)
                control = page.live_index.match(expected, require_context=require_context)
                row = _rect_tuple(control)
                if (not row or row[2] <= row[0] or row[3] <= row[1]
                        or control_anchor_token(control) != expected[0]):
                    page.refresh_history_index(self)
                    control = page.live_index.match(expected, require_context=require_context)
                    row = _rect_tuple(control)
                    if not row or row[2] <= row[0] or row[3] <= row[1]:
                        raise RuntimeError(f"历史消息控件矩形无效: rect={row}")
                message.control = control
                viewport = self.message_list.BoundingRectangle
                media_row = str(getattr(message, "type", "")) in {"image", "quote", "file", "video"}
                fits_viewport = row[3] - row[1] <= viewport.bottom - viewport.top
                if media_row and fits_viewport:
                    visible = row[1] >= viewport.top and row[3] <= viewport.bottom
                    above = row[1] < viewport.top
                else:
                    point = group_sender_head_point(control, "friend")
                    y = point[1] if point is not None else (row[1] + row[3]) // 2
                    visible = viewport.top + 2 <= y < viewport.bottom - 2
                    above = y < viewport.top + 2
                if visible:
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("历史消息无法滚动到可见区域")
                previous = self._message_page_state()
                if self._scroll_message_list(1 if above else -1) is False:
                    raise TimeoutError("历史消息无法滚动到可见区域")
            if self._wait_message_page(previous, timeout=0.35, deadline=deadline) != "changed":
                raise TimeoutError("历史消息无法滚动到可见区域")
            with ui_transaction(timeout=0.5, deadline=deadline):
                page.refresh_history_index(self)

    def _read_history_message(self, message, page):
        if not isinstance(page, _MessagePage):
            page = _MessagePage(page)
        context = page.history_context(self)
        index = context.indexes[id(message)]
        self._ensure_history_message_visible(message, page, index)
        with ui_transaction(timeout=0.75, deadline=page.deadline):
            token = _message_control_token(message)
            if control_anchor_token(message.control) != token:
                raise RuntimeError("历史消息在读取前已变化")
            self._last_time = str(getattr(message, "time", "") or "")
            self._last_raw_time = message.raw_source_time
            parsed = self.get_messages(
                controls=[message.control], resolve_group_senders=False, _frame=page.frame,
            )
            if len(parsed) != 1 or _message_control_token(parsed[0]) != token:
                raise RuntimeError("历史消息无法确认身份")
            parsed = parsed[0]
            context.replace(page, message, parsed)
            context.attach(page, parsed)
            if getattr(parsed, "is_time", False):
                parsed.time, parsed.raw_source_time = self._last_time, self._last_raw_time
            return parsed

    def get_history_messages(
        self, n: int, callback=None, interval: float = 0.2,
        speed: int = 1, goback: bool = True, timeout: float | None = None,
    ) -> list:
        """Read newest-to-oldest, return oldest-to-newest, without moving a cursor.

        The count n excludes system/time messages; callbacks see every
        object, including the object that returns CALLBACK_STOP_SIGN.
        """
        if not isinstance(n, int) or not isinstance(speed, int):
            raise ValueError("n 和 speed 必须为整数")
        if not 1 <= speed <= 100 or not math.isfinite(interval) or interval < 0:
            raise ValueError("speed 必须为 1..100，interval 必须为非负有限数")
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout 必须为非负有限数")
        if n <= 0:
            return []
        deadline = current_ui_deadline() if timeout is None else deadline_after(timeout)
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        read_deadline = deadline - min(1.5, remaining * 0.25) if goback and remaining is not None else deadline
        if not self._message_read_lock.acquire(timeout=-1 if remaining is None else remaining):
            raise TimeoutError("等待历史消息读取锁超时")
        try:
            saved_time = self._last_time, self._last_raw_time
            collected = []
            frontier = None
            count = 0
            no_progress = 0
            scroll_moved = True
            def check_deadline():
                if read_deadline is not None and time.monotonic() >= read_deadline:
                    raise TimeoutError("timed out while loading message history")
            try:
                check_deadline()
                with ui_transaction(timeout=0.75, deadline=read_deadline):
                    self.refresh()
                expected_chat = self.who
                while True:
                    check_emergency_stop()
                    check_deadline()
                    if self.who != expected_chat:
                        raise RuntimeError("读取历史消息期间聊天已切换")
                    with ui_transaction(timeout=0.75, deadline=read_deadline):
                        page = self.get_messages(resolve_group_senders=False,
                                                 probe_avatar_direction=False, _require_complete=True,
                                                 controls=self.get_visible_messages())
                    if not isinstance(page, _MessagePage):
                        page = _MessagePage(page)
                    page.deadline = read_deadline
                    if not page:
                        raise RuntimeError("历史消息页面为空，无法证明连续性")
                    new = page
                    if frontier is not None:
                        new = messages_before_history_overlap(page, frontier)
                        if new is None:
                            raise RuntimeError("历史消息页间不连续，停止读取")
                    for message in reversed(new):
                        check_deadline()
                        parsed = self._read_history_message(message, page)
                        collected.append(parsed)
                        if str(parsed.type) not in {"time", "system"}:
                            count += 1
                        stopped = False
                        if callback is not None:
                            history_time = self._last_time, self._last_raw_time
                            self._last_time, self._last_raw_time = saved_time
                            self._message_read_lock.release()
                            try:
                                stopped = callback(parsed) == WxParam.CALLBACK_STOP_SIGN
                            finally:
                                self._message_read_lock.acquire()
                                saved_time = self._last_time, self._last_raw_time
                                self._last_time, self._last_raw_time = history_time
                            if self.who != expected_chat:
                                raise RuntimeError("历史消息回调期间聊天已切换")
                        if stopped or count >= n:
                            return list(reversed(collected))
                    no_progress = no_progress + 1 if not new and not scroll_moved else 0
                    if no_progress >= 2:
                        return list(reversed(collected))
                    frontier = page
                    with ui_transaction(timeout=0.5, deadline=read_deadline):
                        previous = self._message_page_state()
                        if self._scroll_message_list(speed) is False:
                            return list(reversed(collected))
                    status = self._wait_message_page(previous, timeout=max(0.35, interval),
                                                     deadline=read_deadline)
                    if status == "timeout":
                        raise TimeoutError("历史消息滚动后未取得稳定页面")
                    scroll_moved = status == "changed"
            finally:
                self._last_time, self._last_raw_time = saved_time
                if goback:
                    prior_error = sys.exception()
                    try:
                        self._return_to_latest(wait_time=0.1, deadline=deadline)
                    except Exception as exc:
                        if prior_error is None:
                            raise
                        prior_error.add_note(f"返回最新消息失败: {exc}")
        finally:
            self._message_read_lock.release()

    def _read_control_anchor_snapshot(self) -> tuple[tuple[str, str], ...]:
        """在调用方持有 UI 锁时读取轻量可见锚点。"""
        message_list = self.message_list
        if message_list is None:
            return ()
        try:
            return tuple(
                control_anchor_token(control)
                for control in message_list.GetChildren()
            )
        except Exception:
            return ()

    @uilock
    def get_control_anchor_snapshot(self) -> tuple[tuple[str, str], ...]:
        """返回当前可见页的轻量锚点快照，供独立恢复窗口使用。"""
        return self._read_control_anchor_snapshot()

    def _return_to_latest(self, wait_time: float = 0.5, *, deadline=None) -> None:
        """把消息列表滚回最新位置。

        不点击消息内容；真实窗口必须验证向下滚动后底部连续稳定。
        """
        deadline = deadline_after(5.0, deadline)
        if time.monotonic() >= deadline:
            raise TimeoutError("返回最新消息的总预算已用尽")
        hwnd = int(getattr(self.root, "HWND", 0) or 0)
        if hwnd:
            import win32gui
            with ui_transaction(timeout=0.5, deadline=deadline):
                message_list = self.message_list
                if message_list is None:
                    raise RuntimeError("消息列表不存在，无法返回最新位置")
                # SetFocus can fail while the editor still owns keyboard focus.
                # Even directed End must not move that editor's caret. Failure to
                # prove list focus simply skips this optional acceleration.
                try:
                    check_emergency_stop()
                    focused = uia.get_focused_control() if message_list.SetFocus() else None
                    list_id = tuple(message_list.GetRuntimeId())
                    if (focused is not None and list_id
                            and tuple(focused.GetRuntimeId()) == list_id
                            and int(focused.GetTopLevelControl().NativeWindowHandle or 0) == hwnd):
                        win32gui.PostMessage(hwnd, 0x100, 0x23, 0)
                        win32gui.PostMessage(hwnd, 0x101, 0x23, 0)
                except EmergencyStopError:
                    raise
                except Exception:
                    pass
            time.sleep(min(max(0.15, float(wait_time)), max(0.0, deadline - time.monotonic())))

            def view_state():
                with ui_transaction(timeout=0.5, deadline=deadline):
                    current_list = self.message_list
                    if current_list is None:
                        raise RuntimeError("消息列表不存在，无法返回最新位置")
                    viewport = current_list.BoundingRectangle
                    bounds = tuple(int(getattr(viewport, edge)) for edge in ("left", "top", "right", "bottom"))
                    snapshot = self._read_control_anchor_snapshot()
                    position = self._message_scroll_position()
                    valid = bool(
                        snapshot and len(position) == 2
                        and bounds[2] > bounds[0] and bounds[3] > bounds[1]
                        and all(entry[2] > entry[1] for entry in position)
                        and position[0][1] < bounds[3]
                        and position[-1][2] > bounds[1]
                    )
                    return snapshot, position, bounds, valid

            if time.monotonic() >= deadline:
                raise TimeoutError("返回最新消息超时：未确认列表底部稳定")
            stable_rounds = 0
            before = view_state()
            for _ in range(16):
                check_emergency_stop()
                if time.monotonic() >= deadline:
                    break
                with ui_transaction(timeout=0.5, deadline=deadline):
                    if self._scroll_message_list(-40) is False:
                        raise _MessageViewportUnavailable("返回最新消息延后，UI 锁未就绪")
                # Qt may delay the first animation frame. Let the wheel take
                # effect before asking the shared page waiter for stable rows.
                time.sleep(min(0.12, max(0.0, deadline - time.monotonic())))
                status = self._wait_message_page(before[:2], timeout=0.35, deadline=deadline)
                if time.monotonic() >= deadline:
                    break
                after = view_state()
                tail_at_bottom = bool(after[3] and after[1][-1][2] <= after[2][3] + 2)
                stationary_bottom = status == "unmoved" and tail_at_bottom and after == before
                if stationary_bottom:
                    with ui_transaction(timeout=0.5, deadline=deadline):
                        stationary_bottom = self._visible_unread_count() is None
                if stationary_bottom and time.monotonic() < deadline:
                    stable_rounds += 1
                    if stable_rounds >= 2:
                        return
                else:
                    stable_rounds = 0
                before = after
            raise TimeoutError("返回最新消息超时：定向滚动后未确认列表底部稳定")
        message_list = self.message_list
        try:
            if message_list is not None:
                check_emergency_stop()
                message_list.SetFocus()
                check_emergency_stop()
                message_list.SendKeys(
                    "{End}",
                    waitTime=min(max(0.0, float(wait_time)), max(0.0, deadline - time.monotonic())),
                )
                return
        except Exception:
            pass
        try:
            if message_list is not None:
                check_emergency_stop()
                message_list.WheelDown(wheelTimes=40, waitTime=0.1)
        except Exception:
            pass
