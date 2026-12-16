"""Recover delivery and source-time anchors through bounded history scans."""

from __future__ import annotations

import time
from types import SimpleNamespace

from mabowx.core.locks import check_emergency_stop, deadline_after, poll_wait, ui_transaction
from mabowx.logger import wxlog

from . import source_time_cache
from .anchors import (
    anchor_snapshot_summary,
    find_control_snapshot_overlap,
    _message_control_token,
    messages_after_control_tail,
    messages_after_history_overlap,
    messages_before_history_overlap,
)
from .history import _MessagePage


class _AnchorRecoveryMixin:
    def _prepare_recovered_messages(self, visible_page: list, messages: list) -> None:
        """Resolve only new occurrences while their historical page is visible."""
        page = visible_page if isinstance(visible_page, _MessagePage) else _MessagePage(visible_page)
        indexes = {id(row): index for index, row in enumerate(page)}
        for index, message in enumerate(messages):
            parsed = self._read_history_message(message, page)
            messages[index] = parsed
            row_index = indexes.get(id(message))
            if row_index is not None:
                page[row_index] = parsed
                visible_page[row_index] = parsed

    def _recover_messages_after_missing_anchor(
        self,
        *,
        max_pages: int = 128,
        timeout: float = 30.0,
        wheel_times: int = 4,
        settle_interval: float = 0.12,
    ) -> tuple[list | None, list, dict[str, object]]:
        """找到旧锚点后逐页向下重建消息，并在末尾重新读取最新页。

        返回 ``(recovered_or_none, final_visible, metrics)``。``None`` 表示
        无法证明页间连续，调用方必须保留旧锚点；空列表则表示恢复成功但
        没有新增。翻页期间到达的消息会在最后一次 ``End`` 后并入。
        """
        previous_control_snapshot = tuple(self._visible_control_snapshot)
        result: dict[str, object] = {
            "status": "not_started",
            "messages_recovered": 0,
            "collection_pages": 0,
            "collection_elapsed_ms": 0.0,
            "baseline": anchor_snapshot_summary(previous_control_snapshot),
            "max_pages": max_pages,
            "timeout_sec": timeout,
        }
        if not previous_control_snapshot:
            result["status"] = "missing_control_snapshot"
            return None, [], result

        deadline = deadline_after(timeout)
        scan_deadline = deadline - min(2.0, max(0.0, deadline - time.monotonic()) * 0.25)
        probe = self.find_previous_snapshot_upward(
            previous_control_snapshot,
            max_pages=max_pages,
            timeout=max(0.1, scan_deadline - time.monotonic()),
            wheel_times=wheel_times,
            settle_interval=settle_interval,
            no_progress_rounds=2,
            restore_latest=False,
        )
        result["probe"] = probe
        final_visible: list = []
        accumulated: list = []
        recovered_start: int | None = None
        collection_started = time.monotonic()
        collection_ok = bool(probe.get("found"))
        stationary_rounds = 0
        result["collection_scrolls"] = 0
        result["recent_pages"] = []

        try:
            if collection_ok:
                if time.monotonic() >= scan_deadline:
                    raise TimeoutError("历史锚点恢复读取预算已用尽")
                # The upward probe may have landed on a completely different
                # day. Only separators on that page can establish its clock.
                self._last_time, self._last_raw_time = "", ""
                with ui_transaction(timeout=0.75, deadline=scan_deadline):
                    anchor_page = self.get_messages(
                        resolve_group_senders=False, probe_avatar_direction=False, _require_complete=True,
                    )
                if isinstance(anchor_page, _MessagePage):
                    anchor_page.deadline = scan_deadline
                result["collection_pages"] = 1
                # A delivered long row can have its avatar far above the
                # viewport. Raw tail identity already proves the boundary;
                # do not scroll back through that old row just to reparse it.
                candidates, anchor_found = messages_after_control_tail(
                    anchor_page, previous_control_snapshot,
                )
                if anchor_found:
                    recovered_start = len(anchor_page) - len(candidates)
                overlap_anchor = find_control_snapshot_overlap(
                    tuple(_message_control_token(m) for m in anchor_page),
                    previous_control_snapshot,
                )
                if not anchor_found and overlap_anchor is not None:
                    self._prepare_recovered_messages(
                        anchor_page, [anchor_page[overlap_anchor[1]]],
                    )
                if not anchor_found:
                    candidates, anchor_found = self._messages_since_tail(anchor_page)
                if not anchor_found:
                    result["status"] = "collection_anchor_lost"
                    collection_ok = False
                else:
                    self._prepare_recovered_messages(anchor_page, candidates)
                    accumulated = list(anchor_page)

            # Resolving an offscreen row can itself scroll the list. Upward
            # and downward scroll counts therefore cannot be paired. Continue
            # until the bottom is stationary, with explicit page/time bounds.
            for _ in range(max_pages * 2 if collection_ok else 0):
                check_emergency_stop()
                if time.monotonic() >= scan_deadline:
                    result["status"] = "collection_timeout"
                    collection_ok = False
                    break
                with ui_transaction(timeout=0.75, deadline=scan_deadline):
                    if self.message_list is None:
                        result["status"] = "window_unavailable"
                        collection_ok = False
                        break
                    before_scroll = self._read_control_anchor_snapshot()
                    before_position = self._message_scroll_position()
                    if self._scroll_message_list(-max(1, int(wheel_times))) is False:
                        result["status"] = "ui_busy"
                        collection_ok = False
                        break
                    result["collection_scrolls"] = int(result["collection_scrolls"]) + 1
                status = self._wait_message_page(
                    (before_scroll, before_position), timeout=max(0.35, settle_interval), deadline=scan_deadline,
                )
                if status == "timeout":
                    result["status"] = "collection_timeout"
                    collection_ok = False
                    break
                with ui_transaction(timeout=0.75, deadline=scan_deadline):
                    page = self.get_messages(
                        resolve_group_senders=False, probe_avatar_direction=False, _require_complete=True,
                    )
                    after_position = self._message_scroll_position()
                if isinstance(page, _MessagePage):
                    page.deadline = scan_deadline
                result["collection_pages"] = int(result["collection_pages"]) + 1
                appended = messages_after_history_overlap(accumulated, page)
                page_metrics = {
                    "page": result["collection_pages"],
                    "before": anchor_snapshot_summary(before_scroll),
                    "after": anchor_snapshot_summary(tuple(_message_control_token(m) for m in page)),
                    "appended": None if appended is None else len(appended),
                    "moved": before_position != after_position,
                    "row_y": [(entry[1], entry[2]) for entry in after_position] if isinstance(after_position, tuple) else [],
                }
                result["recent_pages"] = (list(result["recent_pages"]) + [page_metrics])[-8:]
                wxlog.debug(f"消息恢复翻页: chat={self.who!r} metrics={page_metrics}")
                if appended is None:
                    result["status"] = "collection_page_gap"
                    result["gap_before"] = anchor_snapshot_summary(tuple(_message_control_token(m) for m in accumulated[-12:]))
                    result["gap_after"] = anchor_snapshot_summary(tuple(_message_control_token(m) for m in page))
                    wxlog.debug(f"恢复翻页未能衔接: chat={self.who!r} "
                                f"before={[_message_control_token(m) for m in accumulated[-8:]]!r} "
                                f"after={[_message_control_token(m) for m in page]!r}")
                    collection_ok = False
                    break
                self._prepare_recovered_messages(page, appended)
                accumulated.extend(appended)
                stationary_rounds = stationary_rounds + 1 if not appended and before_position == after_position else 0
                if stationary_rounds >= 2:
                    result["bottom_confirmed"] = True
                    break
            else:
                if collection_ok:
                    result["status"] = "collection_max_pages"
                    collection_ok = False
        except Exception as exc:
            result["status"] = "collection_error"
            result["error"] = f"{type(exc).__name__}: {exc}"
            collection_ok = False
        finally:
            # End is only a navigation attempt, not proof of source time. Do
            # not lend the scanned historical clock (or the old live clock)
            # to an unverified viewport when returning from recovery.
            self._last_time, self._last_raw_time = "", ""
            try:
                self._return_to_latest(wait_time=0.1, deadline=deadline)
                poll_wait(deadline, max(0.12, float(settle_interval)))
                with ui_transaction(timeout=0.75, deadline=deadline):
                    final_visible = self.get_messages(
                        resolve_group_senders=False, probe_avatar_direction=False, _require_complete=True,
                    )
                if isinstance(final_visible, _MessagePage):
                    final_visible.deadline = deadline
            except Exception as exc:
                result["status"] = "restore_error"
                result["restore_error"] = f"{type(exc).__name__}: {exc}"
                collection_ok = False

        result["collection_elapsed_ms"] = round(
            (time.monotonic() - collection_started) * 1000,
            1,
        )
        if not collection_ok or not final_visible or not accumulated:
            if result["status"] == "not_started":
                result["status"] = str(probe.get("status") or "not_found")
            return None, final_visible, result

        final_appended = messages_after_history_overlap(accumulated, final_visible)
        if final_appended is None:
            result["status"] = "concurrent_bottom_gap"
            result["gap_before"] = anchor_snapshot_summary(tuple(_message_control_token(m) for m in accumulated[-12:]))
            result["gap_after"] = anchor_snapshot_summary(tuple(_message_control_token(m) for m in final_visible))
            return None, final_visible, result
        self._prepare_recovered_messages(final_visible, final_appended)
        accumulated.extend(final_appended)

        if recovered_start is not None:
            recovered, anchor_found = accumulated[recovered_start:], True
        else:
            recovered, anchor_found = self._messages_since_tail(accumulated)
        if not anchor_found:
            result["status"] = "merged_anchor_lost"
            return None, final_visible, result
        result["status"] = "found"
        result["messages_recovered"] = len(recovered)
        return list(recovered), final_visible, result

    def recover_source_time_for_baseline(self) -> bool:
        """监听启动时从连续历史补齐时间，不推进已建立的消息投递基线。"""
        # Match get_new_messages' lock order. This is called only when starting
        # or rebinding a listener, never by ordinary Chat construction.
        if not self._message_read_lock.acquire(timeout=0.75):
            raise TimeoutError("监听来源时间恢复等待消息读取锁超时")
        try:
            with ui_transaction(timeout=0.75):
                if self._last_time:
                    source_time_cache.remember(self)
                    return True
                # An unparseable visible separator must also block cache reuse.
                if self._last_raw_time:
                    source_time_cache.remember(self)
                    return False
                baseline_tokens = tuple(self._visible_control_snapshot)
                chat_name = self.who
                if (not baseline_tokens
                        or getattr(self, "_source_time_recovery_chat", None) == chat_name):
                    return False
                self._source_time_recovery_chat = chat_name
                if self._cache_chat_name == chat_name and source_time_cache.restore(self):
                    wxlog.info(f"监听启动来源时间恢复: chat={chat_name!r} source_time={self._last_time!r} method=cache")
                    return True
                baseline = [SimpleNamespace(ui_anchor_token=token) for token in baseline_tokens]
                scan_deadline = deadline_after(1.0)
                reason = "page_limit"
                pages_read = 0
                recovered_time, recovered_raw_time = "", ""
                frontier = None

                def read_page():
                    if self.who != chat_name:
                        raise RuntimeError("监听时间恢复期间聊天发生变化")
                    self._last_time, self._last_raw_time = "", ""
                    # Explicit controls avoid synchronizing/mutating the delivery
                    # cache while we temporarily inspect historical pages.
                    return self.get_messages(
                        controls=self.get_visible_messages(),
                        resolve_group_senders=False,
                        probe_avatar_direction=False,
                    )

                def has_separator(page):
                    return any(getattr(message, "is_time", False) or getattr(message, "type", "") == "time"
                               for message in page)

                try:
                    # Inspect the current page and at most two older pages.
                    for page_number in range(3):
                        if time.monotonic() >= scan_deadline:
                            reason = "timeout"
                            break
                        page = read_page()
                        pages_read += 1
                        if not page:
                            reason = "empty"
                            break
                        connected = (
                            messages_after_history_overlap(baseline, page)
                            if frontier is None
                            else messages_before_history_overlap(page, frontier)
                        )
                        if connected is None:
                            reason = "gap"
                            break
                        if has_separator(page):
                            reason = "found" if self._last_time else "invalid_separator"
                            recovered_time, recovered_raw_time = self._last_time, self._last_raw_time
                            # An invalid/future nearest separator is a barrier.
                            # Never continue upward and borrow an older clock.
                            break
                        if page_number == 2:
                            break
                        if time.monotonic() >= scan_deadline:
                            reason = "timeout"
                            break
                        frontier = page
                        snapshot = (tuple(_message_control_token(message) for message in page),
                                    self._message_scroll_position())
                        if self._scroll_message_list(4, deadline=scan_deadline) is False:
                            reason = "scroll_failed"
                            break
                        if self._wait_message_page(snapshot, timeout=0.3, deadline=scan_deadline) == "unmoved":
                            reason = "unmoved"
                            break
                finally:
                    self._last_time, self._last_raw_time = "", ""
                    # Returning needs two stationary bottom checks even after End.
                    self._return_to_latest(wait_time=0.1, deadline=deadline_after(2.0))
                    final_page = read_page()
                    if has_separator(final_page):
                        reason = "visible" if self._last_time else "invalid_separator"
                    elif recovered_raw_time:
                        if messages_after_history_overlap(baseline, final_page) is not None:
                            self._last_time, self._last_raw_time = recovered_time, recovered_raw_time
                        else:
                            reason = "final_gap"
                if tuple(map(_message_control_token, final_page)) == baseline_tokens:
                    source_time_cache.remember(self)
                wxlog.info(
                    f"监听启动来源时间恢复: chat={chat_name!r} "
                    f"source_time={self._last_time!r} recovered={bool(self._last_time)} "
                    f"method=scan pages={pages_read} reason={reason}"
                )
                return bool(self._last_time)
        finally:
            self._message_read_lock.release()

    def find_previous_snapshot_upward(
        self,
        previous_snapshot: tuple[tuple[str, str], ...] | list[tuple[str, str]],
        *,
        max_pages: int = 8,
        timeout: float = 4.0,
        wheel_times: int = 4,
        settle_interval: float = 0.12,
        no_progress_rounds: int = 2,
        restore_latest: bool = True,
    ) -> dict[str, object]:
        """有限地向上翻页寻找上一轮任意可靠重叠消息。

        此方法应由当前聊天的单一读取线程或专用恢复窗口调用，不能和同一
        窗口的其他滚动操作并发。每一页只在“读取快照 + 滚轮”期间持有 UI
        锁，页间等待会释放锁；同时受页数、总时长和页面不再变化三重上限
        保护，因此不会无限向上翻页。
        """
        max_pages = max(1, int(max_pages))
        timeout = max(0.1, float(timeout))
        wheel_times = max(1, int(wheel_times))
        settle_interval = max(0.0, float(settle_interval))
        no_progress_rounds = max(1, int(no_progress_rounds))
        previous_snapshot = tuple(tuple(token) for token in previous_snapshot)
        started = time.monotonic()
        total_deadline = deadline_after(timeout)
        deadline = total_deadline - min(1.5, timeout * 0.25) if restore_latest else total_deadline
        result: dict[str, object] = {
            "status": "not_found",
            "found": False,
            "match_mode": "",
            "previous_index": -1,
            "current_index": -1,
            "pages_scanned": 0,
            "scrolls": 0,
            "items_scanned": 0,
            "scan_elapsed_ms": 0.0,
            "lock_hold_total_ms": 0.0,
            "lock_hold_max_ms": 0.0,
            "restore_elapsed_ms": 0.0,
        }
        last_page_fingerprint: tuple | None = None
        repeated_pages = 0

        try:
            while True:
                check_emergency_stop()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result["status"] = "timeout"
                    break
                try:
                    with ui_transaction(timeout=0.5, deadline=deadline):
                        lock_started = time.monotonic()
                        try:
                            snapshot = self._read_control_anchor_snapshot()
                            result["pages_scanned"] = int(result["pages_scanned"]) + 1
                            result["items_scanned"] = int(
                                result["items_scanned"]
                            ) + len(snapshot)
                            overlap = find_control_snapshot_overlap(
                                snapshot,
                                previous_snapshot,
                            )
                            if overlap is not None:
                                previous_index, current_index, match_mode = overlap
                                result.update(
                                    {
                                        "status": "found",
                                        "found": True,
                                        "match_mode": match_mode,
                                        "previous_index": previous_index,
                                        "current_index": current_index,
                                    }
                                )
                                break

                            position = self._message_scroll_position()
                            page_fingerprint = (
                                tuple(signature for _id, signature in snapshot), position,
                            )
                            if page_fingerprint == last_page_fingerprint:
                                repeated_pages += 1
                            else:
                                repeated_pages = 0
                                last_page_fingerprint = page_fingerprint
                            if repeated_pages >= no_progress_rounds:
                                result["status"] = "no_progress"
                                break
                            if int(result["pages_scanned"]) >= max_pages:
                                result["status"] = "max_pages"
                                break
                            if time.monotonic() >= deadline:
                                result["status"] = "timeout"
                                break
                            if self.message_list is None:
                                result["status"] = "window_unavailable"
                                break
                            if self._scroll_message_list(wheel_times) is False:
                                result["status"] = "ui_busy"
                                break
                            result["scrolls"] = int(result["scrolls"]) + 1
                        finally:
                            lock_hold_ms = (time.monotonic() - lock_started) * 1000
                            result["lock_hold_total_ms"] = round(
                                float(result["lock_hold_total_ms"]) + lock_hold_ms,
                                1,
                            )
                            result["lock_hold_max_ms"] = round(
                                max(float(result["lock_hold_max_ms"]), lock_hold_ms),
                                1,
                            )
                except TimeoutError:
                    result["status"] = "ui_busy"
                    break
                self._wait_message_page((snapshot, position), timeout=max(0.2, settle_interval),
                                        deadline=deadline)
        except Exception as exc:
            result["status"] = "error"
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            result["scan_elapsed_ms"] = round(
                (time.monotonic() - started) * 1000,
                1,
            )
            if restore_latest:
                restore_started = time.monotonic()
                try:
                    self._return_to_latest(wait_time=0.1, deadline=total_deadline)
                except Exception as exc:
                    result["restore_error"] = f"{type(exc).__name__}: {exc}"
                result["restore_elapsed_ms"] = round(
                    (time.monotonic() - restore_started) * 1000,
                    1,
                )
        return result
