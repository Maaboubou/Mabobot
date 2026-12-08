"""ChatBox and the original chatbox module entry points."""

from __future__ import annotations

# Preserve historical imports and helpers exposed by this module.

import difflib
import hashlib
import inspect
import math
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from mabowx.core import uia
from mabowx.core.clipboard import set_files, set_text
from mabowx.core.com import com_apartment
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
from mabowx.core.operation_sequencer import OrderedOperationSequencer
from mabowx.core.selectors import runtime_selector
from mabowx.core.win32 import (
    capture_window_rect,
    enum_windows_by_pid,
    force_foreground,
    get_foreground_window,
    get_window_dpi_scale,
    get_window_geometry,
    get_window_info,
    get_window_owner,
    is_window,
    post_close_message,
    post_middle_click,
    post_right_click,
    scroll_window,
    window_pid,
)
from mabowx.core.window_health import is_usable_window_rect
from mabowx.logger import wxlog
from mabowx.msgs import classify, make_message, parse_content
from mabowx.msgs.identity import (
    attach_delivery_context,
    capture_media_control_visual,
    control_top_hwnd,
    DeliveryContext,
)
from mabowx.msgs.msg import _classify_message
from mabowx.param import WxParam, WxResponse
from mabowx.utils.history_time import message_timestamp
from mabowx.utils.tools import detect_message_direction
from mabowx.utils.wechat_emoji import WECHAT_EMOJI_NAMES, WECHAT_EMOJI_PATTERN

from .avatar_cache import (
    avatar_evidence,
    AvatarSenderCache,
    confirmed_group_rows,
    group_label_stamp,
)
from .base import BaseUISubWnd, BaseUIWnd
from .chatbox_parts.anchor_recovery import _AnchorRecoveryMixin
from .chatbox_parts.anchors import (
    ANCHOR_RECOVERY_COOLDOWN_SEC,
    ANCHOR_RECOVERY_MAX_FAILURES,
    anchor_snapshot_summary,
    _anchor_type_attr,
    confirmed_append_prefix,
    control_anchor_token,
    diff_new_messages,
    filter_recent_signatures,
    find_control_snapshot_overlap,
    _has_distinct_anchor_content,
    _is_mutating_self_media_anchor,
    merge_overlapping_message_pages,
    message_anchor_signature,
    _message_control_token,
    message_page_overlap_length,
    message_signature,
    _message_signature_content,
    MESSAGE_SIGNATURE_TTL_SEC,
    messages_after_anchor,
    messages_after_control_tail,
    messages_after_history_overlap,
    messages_after_previous_overlap,
    messages_before_history_overlap,
    MUTABLE_MEDIA_ANCHOR_TYPES,
)
from .chatbox_parts.attachments import (
    _AttachmentMixin,
    MERGE_PHOTO_MIN_COUNT,
    MERGE_PHOTO_SUFFIXES,
    UIA_TOGGLE_STATE_ON,
)
from .chatbox_parts.avatar_capture import (
    _adapt_avatar_hook,
    _AVATAR_CAPTURE_HOOKS,
    _AVATAR_CAPTURE_HOOKS_LOCK,
    _avatar_reader,
    _avatar_slots,
    _AvatarCaptureMixin,
    _control_exists,
    _get_avatar_capture_hooks,
    GROUP_SENDER_HEAD_CLASS,
    set_avatar_capture_hooks,
)
from .chatbox_parts.composer import (
    _ComposerMixin,
    _edit_text_matches,
    text_similarity,
)
from .chatbox_parts.controls import (
    _chat_read,
    _control_dpi_scale,
    iter_chat_title_labels,
    _prune_chat_lists,
    _rect_tuple,
)
from .chatbox_parts.group_profile import ChatMoreInfoWnd, _GroupProfileMixin
from .chatbox_parts.history import (
    _HistoryMixin,
    _HistoryRowIndex,
    _MessagePage,
    _MessageViewportUnavailable,
)
from .chatbox_parts.mentions import MENTION_OBJECT_CHARACTER, _MentionMixin
from .chatbox_parts.message_reader import _MessageReaderMixin
from .chatbox_parts.sender_probe import (
    AVATAR_MENU_NATIVE_CLASSES,
    _BatchAvatarFrame,
    _BatchMessageFrame,
    GROUP_SENDER_FOCUS_TIMEOUT_SEC,
    group_sender_from_focused_control,
    group_sender_head_point,
    message_avatar_from_focused_control,
    _SenderProbeMixin,
)
from .chatbox_parts.stream import _DeliveryVisibilityCheck, _StreamMixin
from .chatbox_parts.viewport import _ViewportMixin
from .component import close_overlay, managed_overlay, wait_popup_closed


class ChatBox(
    _ComposerMixin,
    _MentionMixin,
    _AttachmentMixin,
    _StreamMixin,
    _ViewportMixin,
    _AnchorRecoveryMixin,
    _HistoryMixin,
    _MessageReaderMixin,
    _SenderProbeMixin,
    _AvatarCaptureMixin,
    _GroupProfileMixin,
    BaseUISubWnd,
):
    """聊天页面：输入框、发送按钮、消息列表。"""

    _ui_cls_name = "mmui::ChatMessagePage"
    control = uia.ThreadLocalField()
    _cache_root_control = uia.ThreadLocalField()
    _control_cache_key = uia.ThreadLocalField()
    _page = uia.ThreadLocalField()
    _input = uia.ThreadLocalField()
    _send_btn = uia.ThreadLocalField()
    _message_list = uia.ThreadLocalField()
    _group_chat_cache = uia.ThreadLocalField()

    def __init__(self, root: BaseUIWnd) -> None:
        self.root = root
        self.parent = None
        self.control = None
        self._control_cache_key = None
        self._page = None
        self._input = None
        self._send_btn = None
        self._message_list = None
        self._last_time, self._last_raw_time = "", ""
        self._used_msg_ids: set[str] = set()
        self._last_signatures: dict[str, str] = {}
        self._recent_signatures: dict[str, float] = {}
        self._tail_message_id = ""
        self._tail_message_signature = ""
        self._visible_message_snapshot: tuple[tuple[str, str], ...] = ()
        self._visible_control_snapshot: tuple[tuple[str, str], ...] = ()
        self._anchor_miss_snapshot: tuple[tuple[str, str], ...] | None = None
        self._anchor_miss_rounds = 0
        self._last_anchor_missing = False
        self._anchor_recovery_last_attempt = 0.0
        self._anchor_recovery_failures = 0
        self._last_anchor_recovery_result: dict[str, object] = {}
        self._anchor_missing_since: float | None = None
        self._anchor_wait_control_snapshot = ()
        self._message_read_lock = threading.Lock()
        self._poll_context = threading.local()
        self._avatar_cache = AvatarSenderCache()
        self._delivery_direction_snapshot = None
        self._failed_rows = {}
        self._oversized_tail_scroll_at = float("-inf")
        self._unread_check_at = float("-inf")
        self._unread_count = None
        self._viewport_follow = None
        self._unread_catchup_active = False
        self._sent_marks_lock = threading.Lock()
        self._sent_texts: dict[str, float] = {}
        self._sent_filenames: dict[str, float] = {}
        self._cache_chat_name: str | None = None
        self._cache_hwnd = getattr(root, "HWND", None)
        self._cache_root_control = getattr(root, "control", None)
        self._cache_root_runtime_id = None
        self._group_chat_cache = None
        self._delivery_sequence = 0
        self._media_operation_sequencer = OrderedOperationSequencer()
        # Listening only needs the message list. Input/button/page discovery is
        # deferred until a send operation calls refresh() or input_control.
        self.control = getattr(root, "control", None)

    @property
    def pid(self) -> int | None:
        # ChatBox 的 UIA 控件按线程绑定，宿主窗口的进程身份可跨线程读取。
        if self.control is None:
            root = self.root
            return (
                getattr(root, "pid", None)
                or window_pid(getattr(root, "HWND", None) or getattr(self, "_cache_hwnd", 0))
                or super().pid
            )
        return super().pid or getattr(self.root, "pid", None)
