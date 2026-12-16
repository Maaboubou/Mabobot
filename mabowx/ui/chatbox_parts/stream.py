"""Poll the chat and advance the delivery cursor after a complete read."""

from __future__ import annotations

import time
import re
from collections import Counter
from datetime import datetime
from typing import Callable

from mabowx.core.locks import check_emergency_stop, uilock
from mabowx.logger import wxlog
from mabowx.msgs.identity import MEDIA_ROW_CLIPPED, attach_delivery_context
from mabowx.utils.history_time import message_timestamp

from ..avatar_cache import confirmed_group_rows
from . import source_time_cache
from .anchors import (
    ANCHOR_RECOVERY_COOLDOWN_SEC,
    ANCHOR_RECOVERY_MAX_FAILURES,
    anchor_snapshot_summary,
    confirmed_append_prefix,
    control_anchor_token,
    diff_new_messages,
    filter_recent_signatures,
    message_anchor_signature,
    _message_control_token,
    message_signature,
    MESSAGE_SIGNATURE_TTL_SEC,
    messages_after_anchor,
    messages_after_control_tail,
    messages_after_previous_overlap,
)
from .controls import _chat_read


_DeliveryVisibilityCheck = Callable[[bool], bool | tuple[bool, bool]]
_VIDEO_PROGRESS = re.compile(r"(mmui::ChatBubble(?:Refer)?ItemView\x1f视频\s*进度[:：]\s*)\d{1,3}%(\d+:\d{2}(?::\d{2})?)")


def _only_self_video_progress(previous, current, evidence):
    """Ignore percentage changes only. Never use this shortcut to advance the cursor."""
    if not evidence or not evidence[1] or evidence[0] != previous or len(previous) != len(current):
        return False
    for old, new in zip(previous, current):
        if old == new:
            continue
        rid = old[0]
        if (not rid or rid.startswith("rect:") or rid != new[0] or evidence[1].get(old) != "self"
                or sum(row[0] == rid for row in current) != 1):
            return False
        before, after = _VIDEO_PROGRESS.fullmatch(old[1]), _VIDEO_PROGRESS.fullmatch(new[1])
        if not before or not after or before.groups() != after.groups():
            return False
    return True


class _StreamMixin:
    def _sync_chat_cache(self) -> None:
        hwnd, current, runtime_id = self._control_generation()
        root_control = getattr(self.root, "control", None)
        # A missing runtime ID is common during a frozen UIA poll. The local
        # Python object ID can refresh the control cache, but must not reset the cursor.
        current_runtime_id = runtime_id if isinstance(runtime_id, tuple) else None
        previous_runtime_id = getattr(self, "_cache_root_runtime_id", None)
        rebound = hwnd != self._cache_hwnd or bool(
            previous_runtime_id and current_runtime_id and current_runtime_id != previous_runtime_id
        )
        if current_runtime_id is not None or rebound:
            self._cache_root_runtime_id = current_runtime_id
        self._cache_root_control = root_control
        self.control = root_control
        # 独立窗口重绘/切前台的极短时刻，标题控件可能读成空字符串。
        # 这不是切换聊天，不能清空消息基线，否则下一轮会重放整页消息。
        current = current or self._cache_chat_name
        if rebound or current != self._cache_chat_name:
            if rebound:
                self.control = root_control
            if getattr(self, "_control_cache_key", None) is not None:
                self._sync_control_generation((hwnd, current, runtime_id))
            self._cache_hwnd = hwnd
            self._cache_root_control = root_control
            self._group_chat_cache = None
            self._viewport_follow = None
            self._unread_catchup_active = False
            self._unread_check_at, self._unread_count = float("-inf"), None
            self._oversized_tail_scroll_at = float("-inf")
            self._source_time_recovery_chat = None
            self._cache_chat_name = current
            self._last_time, self._last_raw_time = "", ""
            self._used_msg_ids.clear()
            self._last_signatures.clear()
            self._recent_signatures.clear()
            self._tail_message_id = ""
            self._tail_message_signature = ""
            self._visible_message_snapshot = ()
            self._visible_control_snapshot = ()
            self._delivery_direction_snapshot = None
            self._failed_rows = {}
            self._anchor_miss_snapshot = None
            self._anchor_miss_rounds = 0
            self._last_anchor_missing = False
            self._anchor_recovery_failures = 0
            self._anchor_recovery_last_attempt = 0.0
            self._last_anchor_recovery_result = {}
            self._anchor_missing_since = None
            self._anchor_wait_control_snapshot = ()

    def _consume_messages(self, messages: list) -> list:
        candidates = self._delivery_candidates(messages)
        if messages and not self._last_anchor_missing:
            self._adopt_visible_baseline(messages)
        return candidates

    def _delivery_candidates(self, messages: list) -> list:
        """Select occurrences without changing the committed delivery baseline."""
        if not messages and not (self._tail_message_id or self._tail_message_signature):
            return []
        if not (self._tail_message_id or self._tail_message_signature):
            candidates, _, _ = diff_new_messages(messages, self._used_msg_ids, self._last_signatures)
            self._last_anchor_missing = False
            return filter_recent_signatures(candidates, self._recent_signatures, time.monotonic())

        candidates, found = self._messages_since_tail(messages)
        self._last_anchor_missing = not found
        if found:
            return candidates

        snapshot = tuple(_message_control_token(m) for m in messages)
        self._anchor_miss_rounds = self._anchor_miss_rounds + 1 if snapshot == self._anchor_miss_snapshot else 1
        self._anchor_miss_snapshot = snapshot
        self._anchor_wait_control_snapshot = snapshot
        if getattr(self, "_anchor_missing_since", None) is None:
            self._anchor_missing_since = time.monotonic()
        if messages and self._anchor_miss_rounds in {1, 3}:
            wxlog.warning(
                f"消息尾锚点缺失，保留旧基线: chat={self.who!r} rounds={self._anchor_miss_rounds} "
                f"visible={anchor_snapshot_summary(snapshot)}"
            )
        return []

    def _messages_since_tail(self, messages: list) -> tuple[list, bool]:
        previous_controls = self._visible_control_snapshot
        previous = self._visible_message_snapshot
        if previous_controls:
            tail = previous_controls[-1]
            current = [_message_control_token(m) for m in messages]
            if tail in current or sum(token[1] == tail[1] for token in current) > 1:
                # Avatar visibility can change the parsed direction of the old
                # row, making only the *new* duplicate look like a parsed match.
                return messages_after_control_tail(messages, previous_controls)
        candidates, found = messages_after_anchor(
            messages, self._tail_message_id, self._tail_message_signature,
            previous_snapshot=previous,
        )
        if not found:
            candidates, found = messages_after_control_tail(messages, previous_controls)
        if not found:
            candidates, found = messages_after_previous_overlap(messages, previous)
        return candidates, found

    def _adopt_visible_baseline(self, messages: list) -> None:
        """Build all fallible signatures before replacing the delivery cursor."""
        if not messages:
            return
        snapshot = tuple((str(m.id or ""), message_anchor_signature(m)) for m in messages)
        controls = tuple(_message_control_token(m) for m in messages)
        signatures = {m.id: message_signature(m) for m in messages if m.id}
        ids = set(signatures)
        now = time.monotonic()
        recent = {**self._recent_signatures, **dict.fromkeys(signatures.values(), now)}
        if len(recent) > 600:
            recent = {sig: ts for sig, ts in recent.items() if now - ts <= MESSAGE_SIGNATURE_TTL_SEC}

        self._tail_message_id, self._tail_message_signature = snapshot[-1]
        self._visible_message_snapshot, self._visible_control_snapshot = snapshot, controls
        self._used_msg_ids, self._last_signatures, self._recent_signatures = ids, signatures, recent
        self._anchor_miss_snapshot = None
        self._anchor_miss_rounds = 0
        self._last_anchor_missing = False
        self._anchor_recovery_failures = 0
        self._anchor_missing_since = None
        self._anchor_wait_control_snapshot = ()

    def _anchor_retry_in(self) -> float:
        failures = getattr(self, "_anchor_recovery_failures", 0)
        delay = (ANCHOR_RECOVERY_COOLDOWN_SEC if failures >= ANCHOR_RECOVERY_MAX_FAILURES
                 else min(15.0, float(2 ** failures)))
        return max(0.0, getattr(self, "_anchor_recovery_last_attempt", 0.0)
                   + delay - time.monotonic())

    def message_delivery_status(self) -> dict[str, object]:
        """Only cached Python state: health checks must never acquire UI locks."""
        missing = self._last_anchor_missing
        failures = self._anchor_recovery_failures
        since = getattr(self, "_anchor_missing_since", None)
        follow = self._viewport_follow
        viewport_stalled = bool(follow and follow["state"] == "viewport_stalled")
        return {
            "state": ("cooldown" if failures >= ANCHOR_RECOVERY_MAX_FAILURES else "recovering")
                     if missing else ("viewport_stalled" if viewport_stalled else "healthy"),
            "anchor_missing": missing,
            "inactive_reason": "tail_anchor_lost" if missing else None,
            "poll_uia_error": getattr(self, "_poll_uia_error", None),
            "delivery_update_blocked": bool(getattr(self, "_delivery_update_blocked", False)),
            "unread_catchup_active": bool(getattr(self, "_unread_catchup_active", False)),
            "blocked_for_sec": (round(max(0.0, time.monotonic() - since), 1) if since is not None
                                else follow["no_progress_sec"] if viewport_stalled else 0.0),
            "viewport_follow": ({key: follow[key] for key in
                                 ("state", "no_progress_sec", "scroll_attempts", "cause", "unread_count")
                                 if key in follow}
                                if follow else None),
            "recovery_failures": failures,
            "retry_in_sec": round(self._anchor_retry_in(), 1) if missing else 0.0,
            "last_recovery": dict(self._last_anchor_recovery_result),
            "baseline": anchor_snapshot_summary(self._visible_control_snapshot),
            "delivery_sequence": self._delivery_sequence,
            "unresolved_parse_failures": len(self._failed_rows),
        }

    def get_new_messages(
        self, *, ensure_visible_for_delivery: _DeliveryVisibilityCheck | None = None,
    ) -> list:
        """返回自上次读取后出现的新消息。

        微信 4.x 消息列表是虚拟化列表，RuntimeId 会复用。因此综合使用
        RuntimeId、内容签名和上一轮尾消息锚点，避免旧页被重复回调。
        """
        check_emergency_stop()
        with self._message_read_lock:
            return self._poll_new_messages(ensure_visible_for_delivery)

    def _poll_new_messages(self, ensure_visible_for_delivery=None) -> list:
        """Poll under the message read lock held by the caller."""
        chat = self._cache_chat_name
        previous_time = self._last_time, self._last_raw_time
        check_emergency_stop()
        detached = not callable(getattr(self.root, "get_current_chat_name", None))
        self._poll_context.reading = detached
        self._poll_changed = False
        self._poll_uia_error = None
        self._delivery_update_blocked = False
        metrics = {
            "uia_enum_ms": 0.0, "identity_probe_ms": 0.0,
            "right_click_probes": 0, "direction_sources": Counter(),
        }
        self._poll_context.metrics = metrics
        try:
            return self._get_new_messages_serialized(ensure_visible_for_delivery)
        except Exception:
            if self._cache_chat_name == chat:
                self._last_time, self._last_raw_time = previous_time
            raise
        finally:
            self._poll_context.reading = False
            self._poll_context.metrics = None
            if self._poll_changed or metrics["direction_sources"]:
                sources = metrics["direction_sources"]
                wxlog.debug("微信消息读取阶段", extra={
                    "event": "mabowx.message_read", "chat": self._cache_chat_name,
                    "uia_enum_ms": round(metrics["uia_enum_ms"], 1),
                    "identity_probe_ms": round(metrics["identity_probe_ms"], 1),
                    "avatar_cache_hits": sources["avatar_cache"],
                    "visual_fastpath_hits": sources["visual_confirmed"],
                    "right_click_probes": metrics["right_click_probes"],
                    "direction_sources": dict(sources),
                })

    def _pending_delivery_snapshot(
        self, *, ensure_visible_for_delivery: _DeliveryVisibilityCheck | None = None,
    ) -> tuple[list, tuple] | None:
        """Read the live rows once and skip avatar work on an idle poll."""
        started = time.monotonic()
        rows = self.get_visible_messages()
        if getattr(self, "_poll_uia_error", None):
            return None
        snapshot = tuple(control_anchor_token(row) for row in rows)
        metrics = getattr(getattr(self, "_poll_context", None), "metrics", None)
        if metrics is not None:
            metrics["uia_enum_ms"] += (time.monotonic() - started) * 1000
        self._observed_control_snapshot = snapshot
        self._poll_changed = snapshot != self._visible_control_snapshot and snapshot != self._anchor_wait_control_snapshot
        if self._last_anchor_missing:
            self._viewport_follow = None
            waiting = getattr(self, "_anchor_wait_control_snapshot", ())
            if waiting and snapshot == waiting and self._anchor_retry_in() > 0:
                return None
        elif self._visible_control_snapshot and snapshot == self._visible_control_snapshot:
            self._follow_oversized_tail(rows, ensure_visible_for_delivery=ensure_visible_for_delivery)
            return None
        elif (not self._failed_rows and not self._viewport_follow and not self._unread_catchup_active
              and _only_self_video_progress(self._visible_control_snapshot, snapshot, self._delivery_direction_snapshot)):
            self._poll_changed = False
            return None
        else:
            self._viewport_follow = None
        return rows, snapshot

    @_chat_read
    def _read_prepared_delivery_messages(
        self, ensure_visible_for_delivery: _DeliveryVisibilityCheck | None,
    ) -> list | None:
        hwnd = getattr(self.root, "HWND", None)
        if self._cache_hwnd and not hwnd:
            self._viewport_follow = None
            self._group_chat_cache = None
            return None
        # Detached windows have a cheap name lookup. For the main window,
        # avoid walking its title tree during idle polls.
        has_title_lookup = getattr(self.root, "get_current_chat_name", None) is not None
        synced = (not has_title_lookup
                  or hwnd != self._cache_hwnd
                  or getattr(self.root, "control", None) is not self._cache_root_control)
        if synced:
            self._sync_chat_cache()
        pending = self._pending_delivery_snapshot(ensure_visible_for_delivery=ensure_visible_for_delivery)
        if pending is None:
            return None
        if not synced:
            self._sync_chat_cache()
        rows, snapshot = pending
        if ensure_visible_for_delivery is not None:
            if not snapshot and not self._visible_control_snapshot:
                return None
            candidate_changed = bool(snapshot and snapshot != self._visible_control_snapshot
                                     and snapshot != self._anchor_wait_control_snapshot)
            visibility = ensure_visible_for_delivery(candidate_changed)
            # A boolean-only hook cannot report whether it restored the window.
            ready, restored = visibility if isinstance(visibility, tuple) else (visibility, True)
            if not ready:
                self._delivery_update_blocked = candidate_changed
                return None
            if restored:
                rows = self.get_visible_messages()
                if getattr(self, "_poll_uia_error", None):
                    return None
                snapshot = tuple(control_anchor_token(row) for row in rows)
        return self._read_delivery_messages(rows, snapshot)

    def _get_new_messages_serialized(
        self, ensure_visible_for_delivery: _DeliveryVisibilityCheck | None = None,
    ) -> list:
        recovering = self._last_anchor_missing
        visible_messages = self._read_prepared_delivery_messages(ensure_visible_for_delivery)
        if visible_messages is None:
            return []
        messages = self._delivery_candidates(visible_messages)
        missing_rows = [snapshot for snapshot in self._failed_rows.values()
                        if not messages_after_control_tail(visible_messages, snapshot)[1]]
        if missing_rows:
            self._last_anchor_missing = True
        recovered_baseline = False
        if (
            self._last_anchor_missing
            and self._anchor_retry_in() <= 0
        ):
            wxlog.warning(
                "消息尾锚点开始有界恢复: "
                f"chat={self.who!r} attempt={self._anchor_recovery_failures + 1} "
                f"after_cooldown={self._anchor_recovery_failures >= ANCHOR_RECOVERY_MAX_FAILURES} "
                f"baseline={anchor_snapshot_summary(self._visible_control_snapshot)}"
            )
            try:
                recovered, final_visible, recovery_result = (
                    self._recover_messages_after_missing_anchor()
                )
            except Exception as exc:
                recovered, final_visible = None, []
                recovery_result = {"status": "recovery_exception", "error": f"{type(exc).__name__}: {exc}"}
                wxlog.exception(f"消息尾锚点恢复异常: chat={self.who!r}")
            # Start backoff after the attempt finishes, including exceptions.
            # A slow failed attempt must not immediately start another one.
            self._anchor_recovery_last_attempt = time.monotonic()
            self._last_anchor_recovery_result = recovery_result
            if recovered is not None and any(
                not messages_after_control_tail(recovered, snapshot)[1] for snapshot in missing_rows
            ):
                recovered = None
                recovery_result["status"] = "failed_row_not_recovered"
            if recovered is not None:
                recovering = True
                visible_messages = final_visible
                messages = recovered
                recovered_baseline = True
                wxlog.info(
                    "消息尾锚点历史恢复已定位候选: "
                    f"chat={self.who!r} count={len(messages)} metrics={recovery_result}"
                )
            else:
                self._anchor_recovery_failures += 1
                if final_visible:
                    self._anchor_wait_control_snapshot = tuple(_message_control_token(m) for m in final_visible)
                wxlog.error(
                    "消息尾锚点历史恢复失败，保留基线并定时重试: "
                    f"chat={self.who!r} failures={self._anchor_recovery_failures} "
                    f"retry_in_sec={self._anchor_retry_in():.1f} metrics={recovery_result}"
                )

        if self._last_anchor_missing and not recovered_baseline:
            return []

        # RuntimeId belongs to a recyclable UI row, so it must never become the
        # durable identity used by an asynchronous plugin.  Attach a UUID to
        # every delivered occurrence.  Direct images additionally capture their
        # visual/neighbor identity before sender probing opens any context menu.
        context_candidates = [
            message
            for message in messages
            if str(getattr(message, "type", "") or "") != "image"
            or getattr(message, "media_target_identity", None) is None
        ]
        attach_delivery_context(visible_messages, context_candidates)
        delivery_now = datetime.now()
        for offset, message in enumerate(messages, 1):
            if recovering:
                message.history_recovered = True
            # Ordinary scrolling catch-up needs the same cutoff as recovery.
            # get_messages converts displayed separators into absolute local time.
            if not getattr(message, "is_time", False):
                self._resolve_delivery_source_time(message, delivery_now)
            message.delivery_sequence = self._delivery_sequence + offset
        messages = self._resolve_group_senders(messages)
        if messages:
            info = {
                "chat_name": self._cache_chat_name,
                "chat_type": "group" if self.is_group_chat() else "user",
                "exists": True,
                "hwnd": getattr(self.root, "HWND", None),
                "pid": getattr(self.root, "pid", None),
            }
            for message in messages:
                message.chat_info = info.copy()
        for message in messages:
            target_error = str(getattr(message, "media_target_error", "") or "")
            if target_error and getattr(message, "media_target_error_code", "") == MEDIA_ROW_CLIPPED:
                # Keep the image event so it can be archived. Image downloads still require
                # a verified snapshot, but the following messages can now be delivered.
                wxlog.warning("图片行被裁切，交付图片消息记录: chat=%r delivery_id=%s",
                              self.who, getattr(message, "delivery_id", ""))
                continue
            if target_error:
                raise RuntimeError(
                    "图片消息身份快照未建立，保留交付基线: "
                    f"chat={self.who!r} delivery_id="
                    f"{getattr(message, 'delivery_id', '')} error={target_error}"
                )
        directions = None if recovered_baseline else (
            tuple(_message_control_token(m) for m in visible_messages),
            {_message_control_token(m): None if m.direction_source == "baseline_prefix" else m.direction
             for m in visible_messages
             if getattr(m, "direction_source", "") in {"avatar", "avatar_cache", "visual_confirmed", "confirmed_prefix", "baseline_prefix"}},
        )
        check_emergency_stop()
        self._adopt_visible_baseline(visible_messages)
        self._delivery_direction_snapshot = directions
        self._delivery_sequence += len(messages)
        self._failed_rows = {}
        if visible_messages:
            source_time_cache.remember(self)
        return messages

    def _resolve_delivery_source_time(self, message, delivery_now: datetime) -> None:
        resolved_label = getattr(message, "time", "") or ""
        raw_label = getattr(message, "raw_source_time", "") or ""
        message.sent_at = message_timestamp(resolved_label or raw_label, delivery_now)
        delivery_label = (datetime.fromtimestamp(message.sent_at).strftime("%Y-%m-%d %H:%M:%S")
                          if message.sent_at is not None else "")
        if delivery_label == resolved_label:
            return
        message.time = delivery_label
        if delivery_label and not self._last_time and raw_label == self._last_raw_time:
            self._last_time = delivery_label

    def _read_delivery_messages(self, rows: list, snapshot: tuple) -> list:
        """Identify new rows and reuse directions for verified old row sequences."""
        evidence = self._delivery_direction_snapshot
        if not self._last_anchor_missing and evidence and evidence[0] == self._visible_control_snapshot:
            previous, old_directions = evidence
            primed = old_directions is None
            boundary = confirmed_append_prefix(previous, snapshot, primed=primed)
            directions = (dict.fromkeys(snapshot[:boundary]) if primed else
                          {token: old_directions[token] for token in snapshot[:boundary] if token in old_directions})
            if directions:
                previous_time = self._last_time, self._last_raw_time
                messages = self.get_messages(
                    resolve_group_senders=False, controls=rows, _control_snapshot=snapshot,
                    _confirmed_directions=directions,
                )
                # Qt can recycle rows during avatar probing even under the UI lock.
                # Revalidate once, and reuse the refreshed rows if the list changed.
                rows = self.get_visible_messages()
                live_snapshot = tuple(control_anchor_token(row) for row in rows)
                parsed_snapshot = tuple(_message_control_token(m) for m in messages)
                after, found = messages_after_anchor(messages, self._tail_message_id, self._tail_message_signature)
                if not found and primed:
                    after, found = messages_after_control_tail(messages, previous)
                if (parsed_snapshot == live_snapshot == snapshot
                        and found and after == messages[boundary:]):
                    return messages
                wxlog.debug("增量身份校验未通过，回退完整识别")
                self._last_time, self._last_raw_time = previous_time
                return self.get_messages(
                    resolve_group_senders=False, controls=rows, _control_snapshot=live_snapshot,
                    _require_complete=True,
                )
        if (not self._last_anchor_missing and evidence and evidence[1]
                and evidence[0] == self._visible_control_snapshot and self.is_group_chat()):
            directions = confirmed_group_rows(evidence[0], snapshot, evidence[1])
            if directions:
                previous_time = self._last_time, self._last_raw_time
                messages = self.get_messages(
                    resolve_group_senders=False, controls=rows, _control_snapshot=snapshot,
                    _confirmed_directions=directions, _require_complete=True,
                )
                live_rows = self.get_visible_messages()
                live_snapshot = tuple(control_anchor_token(row) for row in live_rows)
                after, found = self._messages_since_tail(messages)
                if (snapshot == live_snapshot and found
                        and all(_message_control_token(msg) not in directions for msg in after)):
                    return messages
                self._last_time, self._last_raw_time = previous_time
                rows, snapshot = live_rows, live_snapshot
        return self.get_messages(resolve_group_senders=False, controls=rows, _control_snapshot=snapshot,
                                 _require_complete=True)

    @uilock
    def prime_message_cache(
        self,
        settle_time: float = 0.0,
        interval: float = 0.15,
        stable_rounds: int = 1,
    ) -> None:
        """初始化消息缓存，等可见列表稳定后再开始监听。

        ``settle_time`` 是最长等待时间；默认参数仍只采样一次，以保持
        普通 ``Chat`` 构造的性能。监听窗口创建/重绑时会要求多轮稳定。
        """
        self._delivery_direction_snapshot = None
        deadline = time.monotonic() + max(0.0, float(settle_time))
        required = max(1, int(stable_rounds))
        previous: tuple[tuple[str, str], ...] | None = None
        stable = 0
        while True:
            check_emergency_stop()
            messages = self.get_messages(
                resolve_group_senders=False,
                probe_avatar_direction=False, _require_complete=True,
            )
            self._consume_messages(messages)
            snapshot = tuple(
                (
                    str(getattr(message, "id", "") or ""),
                    message_anchor_signature(message),
                )
                for message in messages
            )
            if snapshot == previous:
                stable += 1
            else:
                previous = snapshot
                stable = 1
            if stable >= required or time.monotonic() >= deadline:
                if not self._last_anchor_missing and self._visible_control_snapshot:
                    self._delivery_direction_snapshot = (self._visible_control_snapshot, None)
                return
            time.sleep(max(0.01, min(float(interval), deadline - time.monotonic())))
