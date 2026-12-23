"""Read visible message rows and serialize delayed media operations."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

from mabowx.core.locks import deadline_after, EmergencyStopError, ui_transaction
from mabowx.logger import wxlog
from mabowx.msgs import make_message, parse_content
from mabowx.msgs.identity import attach_delivery_context, capture_delivery_thumbnail
from mabowx.msgs.msg import _classify_message

from .anchors import control_anchor_token, _resolve_source_time_separator
from .controls import _chat_read
from .history import _MessagePage
from .sender_probe import _BatchMessageFrame


class _MessageReaderMixin:
    _resolve_source_time_separator = staticmethod(_resolve_source_time_separator)

    def run_ordered_media_operation(self, message, operation):
        """Run one delayed media action in listener delivery order.

        Ordering is resolved before acquiring the global UI transaction.  This
        avoids a later request holding the UI lock while an earlier request is
        still waiting to enter the per-chat queue.
        """
        return self._run_ordered_media_stages(message, operation, None)

    def _run_ordered_media_stages(self, message, interact, finish, *, deadline=None):
        sequence = int(getattr(message, "delivery_sequence", 0) or 0)
        deadline = deadline_after(120.0) if deadline is None else deadline

        def run():
            if not self._message_read_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise TimeoutError("等待媒体消息读取锁超时")
            try:
                with ui_transaction(deadline=deadline, operation="media"):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("媒体操作总预算已用尽")
                    source = interact()
            finally:
                self._message_read_lock.release()
            return finish(source) if finish else source

        return self._media_operation_sequencer.run(self.who, sequence, run, deadline=deadline)

    @_chat_read
    def get_messages(
        self,
        resolve_group_senders: bool = True,
        *,
        probe_avatar_direction: bool = True,
        controls: list | None = None,
        _require_complete: bool = False,
        _confirmed_directions: dict | None = None,
        _control_snapshot: tuple | None = None,
        _frame: _BatchMessageFrame | None = None,
    ) -> list:
        """读取当前可见消息并解析为消息对象。

        监听初始化可关闭头像探测，只建立轻量基线；正常读取与原版一样
        逐条探测当前头像，不以可复用的 RuntimeId 跳过身份识别。
        """
        if controls is None:
            self._sync_chat_cache()
        previous_separator = None
        friend_sender = None
        rows = self.get_visible_messages() if controls is None else controls
        frame = _frame
        if frame is None and rows:
            frame = _BatchMessageFrame(self, rows)
        result = _MessagePage(frame=frame)
        for index, control in enumerate(rows):
            try:
                anchor_token = control_anchor_token(control) if _control_snapshot is None else _control_snapshot[index]
                runtime_id, signature = anchor_token
                class_name, _, raw_name = signature.partition("\x1f")
                classification = _classify_message(control, class_name=class_name, raw_name=raw_name)
                msg_type = classification.message_class.type
                old_prefix = bool(_confirmed_directions and anchor_token in _confirmed_directions)
                if old_prefix:
                    # Only the delivery reader can supply a proven old prefix.
                    # Never reuse sender names or identify new rows from this map.
                    direction = _confirmed_directions[anchor_token]
                    avatar_sender = ""
                    direction_source = "confirmed_prefix" if direction else "baseline_prefix"
                elif probe_avatar_direction:
                    identity_started = time.monotonic()
                    direction, avatar_sender, direction_source = self._identity_for(
                        control, anchor_token=anchor_token, frame=frame,
                    )
                    metrics = getattr(getattr(self, "_poll_context", None), "metrics", None)
                    if metrics is not None:
                        metrics["identity_probe_ms"] += (time.monotonic() - identity_started) * 1000
                else:
                    # A startup baseline records order, not sender identity. Do
                    # not screenshot or walk the group header for old messages.
                    direction, avatar_sender, direction_source = None, "", "baseline"
                if direction is None:
                    direction = self._direction_for_message(msg_type, raw_name, parse_content(msg_type, raw_name))
                    if probe_avatar_direction and not old_prefix:
                        direction_source = "fallback"
                msg = make_message(
                    control, self, direction, self._last_time,
                    raw_name=raw_name, class_name=class_name, classification=classification,
                    runtime_id="" if runtime_id.startswith("rect:") else runtime_id,
                )
                msg.raw_source_time = self._last_raw_time
                msg.ui_anchor_token = anchor_token
                msg.direction_source = direction_source
                # In a burst, later avatar probes can take long enough to recycle this row.
                # Only front-load new non-tail images on a live incremental page.
                if (msg.type == "image" and _control_snapshot and index + 1 < len(rows)
                        and self._visible_control_snapshot and anchor_token not in self._visible_control_snapshot):
                    try:
                        msg._receipt_thumbnail = capture_delivery_thumbnail(msg, frame.media_sampler(anchor_token))
                    except EmergencyStopError:
                        raise
                    except Exception:
                        pass  # Normal delivery still gets a chance after layout settles.
                metrics = getattr(getattr(self, "_poll_context", None), "metrics", None)
                if metrics is not None:
                    metrics["direction_sources"][direction_source] += 1
                if getattr(msg, "is_time", False):
                    self._last_raw_time = msg.content
                    self._last_time = self._resolve_source_time_separator(msg.content)
                    if self._last_time:
                        current = datetime.fromisoformat(self._last_time)
                        if previous_separator and previous_separator - current > timedelta(seconds=120):
                            wxlog.warning(
                                f"同页微信时间分隔符倒退: previous={previous_separator} "
                                f"current={current} label={msg.content!r}"
                            )
                        previous_separator = current
                    msg.sender = "系统"
                elif probe_avatar_direction and not old_prefix:
                    if direction == "friend":
                        if not avatar_sender and friend_sender is None:
                            friend_sender = self._sender_for(direction, msg.type)
                        msg.sender = avatar_sender or friend_sender
                    else:
                        msg.sender = self._sender_for(direction, msg.type)
                else:
                    msg.sender = ""
                result.append(msg)
            except EmergencyStopError:
                raise
            except Exception as exc:
                try:
                    raw_cls = getattr(control, "ClassName", "")
                    raw_name = getattr(control, "Name", "")
                except Exception:
                    raw_cls, raw_name = "", ""
                wxlog.warning(
                    f"解析消息失败: row_index={index} class={raw_cls!r} name={raw_name[:120]!r} error={exc}"
                )
                if _control_snapshot is not None:
                    # Publish a fresh dictionary so health reads need no UI/read lock.
                    token = _control_snapshot[index]
                    if token not in self._failed_rows:
                        self._failed_rows = {**self._failed_rows, token: _control_snapshot[:index + 1]}
                if _require_complete:
                    raise RuntimeError(f"消息页在第 {index + 1} 行解析失败") from exc
                break
        if resolve_group_senders:
            self._resolve_group_senders(result)
        return result

    @_chat_read
    def get_all_messages(self) -> list:
        page = self.get_messages(resolve_group_senders=False)
        attach_delivery_context(page, page)
        return list(self._resolve_group_senders(page))

    @_chat_read
    def get_visible_messages(self) -> list[Any]:
        message_list = self.message_list
        if message_list is None:
            if getattr(self._poll_context, "reading", False):
                self._poll_uia_error = "Message list control unavailable"
            return []
        try:
            return list(message_list.GetChildren())
        except EmergencyStopError:
            raise
        except Exception as exc:
            if getattr(self._poll_context, "reading", False):
                self._poll_uia_error = f"{type(exc).__name__}: {exc}"
            return []
