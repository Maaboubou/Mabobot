"""Recognize the unread indicator and follow the tail of the viewport."""

from __future__ import annotations

import re
import time

from mabowx.core import uia
from mabowx.core.locks import deadline_after
from mabowx.logger import wxlog

from .anchors import anchor_snapshot_summary
from .controls import _rect_tuple
from .history import _MessageViewportUnavailable
from .stream import _DeliveryVisibilityCheck


class _ViewportMixin:
    @property
    def message_list(self):
        return self._find_message_list()

    def _find_message_list(self, *, deadline=None):
        return self._get_control("_message_list", "chat.message_list", deadline=deadline, timeout=1.2, search_depth=24)

    def _visible_unread_count(self) -> int | None:
        """Read a downward unread indicator inside this chat's lower viewport."""
        root_control = getattr(self.root, "control", None)
        hwnd = int(getattr(self.root, "HWND", 0) or 0)
        viewport = _rect_tuple(self.message_list)
        if root_control is None or not hwnd or not viewport:
            return None
        try:
            end = deadline_after(0.15)
            bars = uia.find_controls(
                root_control, control_type="ButtonControl", class_name="mmui::UnreadBarView",
                search_depth=24, max_nodes=600, max_results=4,
                deadline=end, prune=lambda node: (
                    getattr(node, "ControlTypeName", "") == "ListItemControl"
                    or getattr(node, "AutomationId", "") == "session_list"
                ),
            )
            for bar in bars:
                if (time.monotonic() >= end or bar.IsOffscreen or not bar.IsEnabled
                        or int(bar.GetTopLevelControl().NativeWindowHandle or 0) != hwnd):
                    continue
                bounds = _rect_tuple(bar)
                if not bounds:
                    continue
                left, top, right, bottom = bounds
                center_y = (top + bottom) / 2
                if (right <= left or bottom <= top or right <= viewport[0] or left >= viewport[2]
                        or not (viewport[1] + viewport[3]) / 2 < center_y <= viewport[3]):
                    continue
                labels = [str(bar.Name or "").strip()]
                for child in uia.iter_descendants(bar, max_nodes=8, max_depth=2, deadline=end):
                    labels.extend(str(getattr(child, attr, "") or "").strip()
                                  for attr in ("Name", "AutomationId", "ClassName"))
                if any(re.search(r"[\^↑⬆▲▴⌃︿]|向上|(?:arrow|chevron)[_ -]?up|up[_ -]?(?:arrow|chevron)|^up$",
                                 label, re.I) for label in labels):
                    continue
                for label in labels:
                    match = re.fullmatch(
                        r"(?:[↓⬇▼▾∨v]|向下(?:跳转)?)?\s*(\d+)\s*条新消息"
                        r"\s*(?:[↓⬇▼▾∨v]|[，,]?\s*向下(?:跳转)?)?",
                        label, re.I,
                    )
                    if match and int(match[1]) > 0:
                        return int(match[1])
        except Exception:
            return None
        return None

    def _follow_oversized_tail(
        self, rows: list, *, ensure_visible_for_delivery: _DeliveryVisibilityCheck | None = None,
    ) -> None:
        """Advance a consumed page with hidden arrivals without resetting its cursor.

        Qt can scroll a focused message back into view after sender probing.
        A row taller than the viewport then hides later arrivals indefinitely:
        its RuntimeId and text remain unchanged while its geometry moves.
        An ordinary historical page can also stay unchanged while a verified
        new-message indicator proves that later messages await below it.
        Keep following after that indicator disappears or a page is consumed;
        only two completed downward probes with no movement confirm the bottom.
        Take one targeted wheel step per second, only on an already consumed
        page. The next poll reads any newly visible rows through normal anchor
        matching/recovery, including repeated text and recycled RuntimeIds.
        Never click the indicator: it jumps to an unread boundary, not the end.
        Called under the UI lock; never focus the row or jump/reset the cursor.
        """
        now = time.monotonic()
        if not rows:
            self._viewport_follow = None
            return
        message_list = self.message_list
        if message_list is None:
            self._viewport_follow = None
            return
        viewport = message_list.BoundingRectangle
        tail = rows[-1].BoundingRectangle
        height = viewport.bottom - viewport.top
        if (height <= 4 or viewport.right <= viewport.left
                or tail.right <= tail.left or tail.bottom <= tail.top):
            self._viewport_follow = None
            return
        oversized = (tail.bottom - tail.top > height
                     and tail.top < viewport.bottom and tail.bottom > viewport.top
                     and tail.bottom > viewport.bottom + 2)
        if now - self._unread_check_at >= 1.0:
            self._unread_count = self._visible_unread_count()
            self._unread_check_at = now
        unread_count = self._unread_count
        if unread_count is not None:
            self._unread_catchup_active = True
        catching_up = bool(getattr(self, "_unread_catchup_active", False))
        if not oversized and unread_count is None and not catching_up:
            self._viewport_follow = None
            return
        # Observe before the throttle: even a one-pixel advance clears a stall.
        # Cache an immutable replacement for lock-free, UI-free health reads.
        position = (int(getattr(self.root, "HWND", 0) or 0),
                    tuple(self._visible_control_snapshot),
                    (viewport.left, viewport.top, viewport.right, viewport.bottom),
                    _rect_tuple(rows[0]),
                    (tail.left, tail.top, tail.right, tail.bottom))
        previous = self._viewport_follow
        unchanged = previous is not None and previous["position"] == position
        since = previous["since"] if unchanged else now
        attempts = previous["scroll_attempts"] if unchanged else 0
        elapsed = max(0.0, now - since)
        tail_at_bottom = (tail.top < viewport.bottom and tail.bottom > viewport.top
                          and tail.bottom <= viewport.bottom + 2)
        checking_bottom = (catching_up and unread_count is None
                           and not oversized and tail_at_bottom)
        bottom_attempts = (previous.get("bottom_scroll_attempts", 0)
                           if checking_bottom and unchanged else 0)
        if checking_bottom and bottom_attempts >= 2:
            # The indicator can vanish at the unread *start*. Its absence alone
            # is not evidence of reaching the end. Both downward submissions
            # must be followed by an unchanged snapshot and geometry.
            self._unread_catchup_active = False
            self._viewport_follow = None
            return
        self._viewport_follow = {
            "position": position, "since": since,
            "scroll_attempts": attempts,
            "no_progress_sec": round(elapsed, 1),
            # Silence alone never means stalled. Require repeated successful
            # wheel submissions and a later unchanged viewport with evidence
            # of either a clipped tail or pending unread messages.
            "state": ("viewport_stalled"
                      if not checking_bottom and attempts >= 3 and elapsed >= 10.0
                      else "following"),
        }
        if unread_count is not None:
            self._viewport_follow.update(cause="unread_messages", unread_count=unread_count)
        elif catching_up:
            self._viewport_follow.update(
                cause="unread_catchup", unread_count=None,
            )
            if checking_bottom:
                self._viewport_follow["bottom_scroll_attempts"] = bottom_attempts
        # Three initial probes, then a bounded number of retries with backoff
        # until the anchors or geometry change. The poll keeps observing both.
        if attempts >= 6 and catching_up and not checking_bottom:
            return
        interval = (8.0 * 2 ** (attempts - 3)
                    if catching_up and not checking_bottom and attempts >= 3 else 1.0)
        if now - self._oversized_tail_scroll_at < interval:
            return
        if ensure_visible_for_delivery is not None:
            visibility = ensure_visible_for_delivery(True)
            ready, restored = visibility if isinstance(visibility, tuple) else (visibility, True)
            if not ready:
                self._delivery_update_blocked = True
                wxlog.debug("监听窗口视口未就绪，暂缓尾部跟随")
                return
            if restored:
                self._oversized_tail_scroll_at = float("-inf")
                wxlog.debug("监听窗口刚恢复，下轮读取最新视口后继续尾部跟随")
                return
        self._oversized_tail_scroll_at = now
        try:
            if self._scroll_message_list(-1) is False:
                return
        except _MessageViewportUnavailable:
            wxlog.debug("消息视口已不可用，暂缓尾部跟随")
            return
        self._viewport_follow = {**self._viewport_follow, "scroll_attempts": attempts + 1}
        if checking_bottom:
            self._viewport_follow["bottom_scroll_attempts"] = bottom_attempts + 1
        wxlog.debug(
            ("超高尾消息继续向下跟随: " if oversized else "未读消息逐页向下跟随: ") +
            f"baseline={anchor_snapshot_summary(self._visible_control_snapshot)} "
            f"row_height={tail.bottom - tail.top} viewport_height={height} "
            f"unread_count={unread_count!r}"
        )
