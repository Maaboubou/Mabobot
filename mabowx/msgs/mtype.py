"""Compatibility imports for the concrete message types and media helpers."""

# ruff: noqa: F401

from __future__ import annotations

import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from mabobot_logging import current_log_context

from mabowx.core import uia
from mabowx.core.clipboard import clear, clipboard_transaction, read_files
from mabowx.core.win32 import (
    enum_windows_by_pid,
    force_foreground,
    get_cursor_position,
    get_foreground_window,
    get_hit_test_at_point,
    get_root_window_at_point,
    is_window,
    get_window_info,
    post_close_message,
    post_left_click,
    post_right_click,
)
from mabowx.core.locks import (
    EmergencyStopError, check_emergency_stop, current_ui_deadline, deadline_after, poll_wait,
    ui_transaction, uilock,
)
from mabowx.logger import wxlog
from mabowx.param import WxParam
from mabowx.utils.media_files import (
    commit_media_file, is_media_file_lock_error, require_media_budget, retry_media_file_io,
)
from mabowx.utils.tools import (
    find_content_center,
    find_quote_media_center,
    quote_media_fallback_point,
)

from .base import BaseMessage, HumanMessage
from .media_diagnostics import (
    media_download_trace,
    media_event,
    media_foreground_snapshot,
    media_ui_snapshot,
)
from .identity import (
    FILE_COLOR_MAX_DISTANCE,
    FILE_DETAIL_MAX_DISTANCE,
    FILE_MATCH_PROFILE,
    FILE_MATCH_THRESHOLDS,
    FILE_VISUAL_MAX_DISTANCE,
    MediaFileMismatchError,
    MediaIdentityError,
    MediaRowAnchor,
    capture_media_row,
    compare_target_to_file,
    control_fully_visible,
    control_rect,
    control_top_hwnd,
    fingerprint_media_row,
    media_row_matches,
    media_row_neighbors,
    visual_distance,
    select_media_candidate,
    verify_dispatched_candidate,
    verify_stable_candidate,
)


from .media_pipeline import (
    MEDIA_PREVIEW_OPEN_TIMEOUT_SEC,
    _copy_media_file,
    _copy_media_from_preview_more_menu,
    _held_media_row,
    _remember_media_row,
    _run_media_stages,
    _run_ordered_media_operation,
    _validate_media_copy,
    download_media_via_preview,
)
from .media_preview import (
    _find_media_previews,
    _owned_media_previews,
    _preview_baseline,
    _preview_fingerprint,
    _preview_identity_is_safe,
    _preview_marker,
    _preview_property,
    _release_preview,
    _remember_preview,
    _wait_for_media_preview,
    close_preview_window_safely,
)
from .types import (
    CardMessage, EmotionMessage, FileMessage, ImageMessage, LinkMessage, LocationMessage,
    MergeMessage, MiniAppMessage, NoteMessage, OfficialMessage, OtherMessage,
    PersonalCardMessage, QuoteMessage, SystemMessage, TextMessage, TickleMessage,
    TimeMessage, VideoMessage, VoiceMessage,
)
from .types.card import _LINK_BROWSER_LOCK, _LinkResolutionError
from .types.image import PREPARED_MEDIA_CREDENTIAL_TTL_SEC
from .types.quote import QUOTE_PATTERN
from .types.text import TICKLE_CONTENT_PATTERN, TICKLE_QUOTE_PAIRS, _strip_tickle_quotes, parse_tickle_content


THUMBNAIL_COPY_TIMEOUT_SEC = 3.0
THUMBNAIL_COPY_MAX_ATTEMPTS = 1
