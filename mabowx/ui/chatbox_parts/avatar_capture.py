"""Capture group avatars and deliver the snapshots to host hooks."""

from __future__ import annotations

import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

from mabowx.core import uia
from mabowx.core.com import com_apartment
from mabowx.core.win32 import capture_window_rect, get_window_info
from mabowx.logger import wxlog

from .anchors import control_anchor_token
from .controls import _control_dpi_scale, _rect_tuple


GROUP_SENDER_HEAD_CLASS = "mmui::ContactHeadView"


_AVATAR_CAPTURE_HOOKS_LOCK = threading.Lock()
_avatar_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="avatar-reader")
_avatar_slots = threading.BoundedSemaphore(4)
_AVATAR_CAPTURE_HOOKS: dict[str, Any] = {
    "should_capture": None,
    "on_captured": None,
    "on_failed": None,
}


def _adapt_avatar_hook(callback):
    if not callable(callback):
        return callback
    try:
        params = inspect.signature(callback).parameters.values()
    except (TypeError, ValueError):
        params = ()
    if any(p.kind == p.VAR_KEYWORD for p in params):
        return callback
    keywords = {p.name for p in params if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)}

    def call(*args, **metadata):
        return callback(*args, **{k: v for k, v in metadata.items() if k in keywords})

    return call


def set_avatar_capture_hooks(
    *,
    should_capture=None,
    on_captured=None,
    on_failed=None,
    background: bool = False,
) -> None:
    """Register host callbacks, including legacy positional-only hooks."""
    with _AVATAR_CAPTURE_HOOKS_LOCK:
        _AVATAR_CAPTURE_HOOKS["should_capture"] = _adapt_avatar_hook(should_capture)
        _AVATAR_CAPTURE_HOOKS["on_captured"] = _adapt_avatar_hook(on_captured)
        _AVATAR_CAPTURE_HOOKS["on_failed"] = _adapt_avatar_hook(on_failed)
        _AVATAR_CAPTURE_HOOKS["background"] = background


def _get_avatar_capture_hooks() -> tuple[Any, Any, Any, bool]:
    with _AVATAR_CAPTURE_HOOKS_LOCK:
        return (
            _AVATAR_CAPTURE_HOOKS["should_capture"],
            _AVATAR_CAPTURE_HOOKS["on_captured"],
            _AVATAR_CAPTURE_HOOKS["on_failed"],
            _AVATAR_CAPTURE_HOOKS.get("background", False),
        )


def _control_exists(control) -> bool:
    if control is None:
        return False
    exists_fn = getattr(control, "Exists", None)
    if callable(exists_fn):
        try:
            return bool(exists_fn(0))
        except Exception:
            return False
    return True


class _AvatarCaptureMixin:
    def _queue_avatar_capture(self, hwnd, pid, sender, hooks, snapshot):
        # UIA controls belong to the apartment that obtained them. Only pass
        # plain identity/geometry to the reader, and drop work under pressure.
        chat = self._cache_chat_name or self.who
        nickname = getattr(self.root, "nickname", "") or getattr(getattr(self.root, "root", None), "nickname", "")
        if not chat or not _avatar_slots.acquire(blocking=False):
            return
        try:
            profile = getattr(self.root, "_selector_profile", None)
            future = _avatar_reader.submit(self._read_avatar_snapshot, hwnd, pid, chat,
                                           nickname, profile, sender, hooks, snapshot)
        except BaseException:
            _avatar_slots.release()
            raise
        future.add_done_callback(lambda _: _avatar_slots.release())

    @staticmethod
    def _read_avatar_snapshot(hwnd, pid, chat, nickname, profile, sender, hooks, snapshot):
        from ..chatbox import ChatBox

        try:
            with com_apartment():
                info = get_window_info(hwnd)
                if not info or not info.visible or (pid and info.pid != pid):
                    return
                root = SimpleNamespace(HWND=hwnd, control=uia.control_from_handle(hwnd),
                                       pid=info.pid, nickname=nickname, who=chat, _selector_profile=profile)
                if root.control.ClassName == "mmui::MainWindow":
                    from ..main import WeChatMainWnd
                    root.who = ""
                    root.get_current_chat_name = lambda: WeChatMainWnd.get_current_chat_name(root)
                elif info.title != chat:
                    return
                ChatBox(root)._maybe_capture_probed_avatar(
                    None, None, sender, hwnd, hooks=hooks, expected_chat=chat, **snapshot)
        except Exception as exc:
            wxlog.debug(f"后台头像读取失败: chat={chat!r} error={exc}")

    def _maybe_capture_probed_avatar(
        self,
        head_control,
        message_control,
        sender: str,
        root_hwnd: int,
        *,
        hooks,
        expected_chat: str = "",
        direction: str = "friend",
        head_rect_t0: tuple[int, int, int, int] | None = None,
        msg_rect_t0: tuple[int, int, int, int] | None = None,
        anchor_t0: tuple[str, str] | None = None,
    ) -> None:
        should_capture, on_captured, on_failed, _ = hooks

        chat_name = str(
            getattr(self, "who", "") or getattr(self, "_cache_chat_name", "") or ""
        ).strip()
        if not chat_name or (expected_chat and chat_name != expected_chat):
            return
        sender_text = str(sender or "").strip()
        is_self = direction == "self"
        if is_self:
            effective_sender = sender_text or str(getattr(self.root, "nickname", "") or "").strip() or "__SELF__"
        elif sender_text:
            effective_sender = sender_text
        else:
            if bool(self.is_group_chat()):
                return
            effective_sender = chat_name
        if head_rect_t0 is None or msg_rect_t0 is None or not anchor_t0:
            return
        expected_size = (head_rect_t0[2] - head_rect_t0[0], head_rect_t0[3] - head_rect_t0[1])
        if not should_capture(chat_name, effective_sender, expected_size=expected_size, is_bot=is_self):
            return

        def _fail(reason: str) -> None:
            wxlog.debug(
                f"头像采集放弃: chat={chat_name!r} sender={effective_sender!r} reason={reason}"
            )
            if callable(on_failed):
                on_failed(chat_name, effective_sender, reason, is_bot=is_self)

        if message_control is None and expected_chat:
            rows = self.message_list
            if rows is None:
                return
            message_control = next((row for row in rows.GetChildren()
                                    if _rect_tuple(row) == msg_rect_t0 and control_anchor_token(row) == anchor_t0), None)
            if message_control is None:
                return  # The row scrolled away before this background read.
            head = uia.get_focused_control()
            if (_rect_tuple(head) == head_rect_t0 and getattr(head, "ClassName", "") == GROUP_SENDER_HEAD_CLASS
                    and int(head.GetTopLevelControl().NativeWindowHandle or 0) == root_hwnd):
                head_control = head
        if not _control_exists(message_control):
            _fail("message_missing")
            return
        if anchor_t0 and control_anchor_token(message_control) != anchor_t0:
            _fail("anchor_changed")
            return
        msg_rect_before = _rect_tuple(message_control)
        if msg_rect_before is None:
            _fail("rect_unavailable")
            return
        if msg_rect_t0 is not None and msg_rect_before != msg_rect_t0:
            _fail("scroll_drift")
            return

        head_alive = _control_exists(head_control) and _rect_tuple(head_control) is not None
        if head_alive:
            if (
                str(getattr(head_control, "ClassName", "") or "") != GROUP_SENDER_HEAD_CLASS
                or str(getattr(head_control, "ControlTypeName", "") or "") != "ButtonControl"
            ):
                _fail("control_identity_mismatch")
                return
            name_before = str(getattr(head_control, "Name", "") or "").strip()
            if name_before != sender_text:
                _fail("sender_changed_before_capture")
                return
            rect_before = _rect_tuple(head_control)
            if rect_before is None:
                _fail("rect_unavailable")
                return
            if head_rect_t0 is not None and rect_before != head_rect_t0:
                _fail("scroll_drift")
                return
            capture_rect = rect_before
        else:
            if head_rect_t0 is None:
                _fail("control_missing")
                return
            capture_rect = head_rect_t0

        head_left, head_top, head_right, head_bottom = capture_rect
        width = head_right - head_left
        height = head_bottom - head_top
        scale = _control_dpi_scale(message_control, root_hwnd)
        max_px = round(120 * scale)
        if min(width, height) < 24 or max(width, height) > max_px:
            _fail("invalid_head_size")
            return
        ratio = width / float(height)
        if ratio < 0.85 or ratio > 1.15:
            _fail("non_square_head")
            return
        msg_left, msg_top, msg_right, msg_bottom = msg_rect_before
        margin = round(4 * scale)
        if (
            head_left < msg_left - margin
            or head_right > msg_right + margin
            or head_top < msg_top - margin
            or head_bottom > msg_bottom + margin
        ):
            _fail("head_outside_message")
            return

        msg_list = getattr(self, "message_list", None)
        list_rect = _rect_tuple(msg_list) if msg_list is not None else None
        if list_rect is not None and list_rect[3] > list_rect[1]:
            inset = round(2 * scale)
            if (head_left < list_rect[0] or head_right > list_rect[2]
                    or head_top < list_rect[1] + inset or head_bottom > list_rect[3] - inset):
                _fail("head_clipped_at_viewport")
                return

        try:
            image = capture_window_rect(root_hwnd, capture_rect)
        except Exception:
            _fail("capture_error")
            return

        if not _control_exists(message_control):
            _fail("control_missing_after_capture")
            return
        if anchor_t0 and control_anchor_token(message_control) != anchor_t0:
            _fail("anchor_changed_after_capture")
            return
        msg_rect_after = _rect_tuple(message_control)
        if msg_rect_after != msg_rect_before:
            _fail("scroll_drift")
            return
        if head_alive:
            if not _control_exists(head_control):
                _fail("control_missing_after_capture")
                return
            rect_after = _rect_tuple(head_control)
            name_after = str(getattr(head_control, "Name", "") or "").strip()
            if rect_after != capture_rect:
                _fail("scroll_drift")
                return
            if name_after != sender_text:
                _fail("sender_changed_after_capture")
                return

        if expected_chat and self.who != expected_chat:
            _fail("chat_changed")
            return
        on_captured(chat_name, effective_sender, image, is_bot=is_self)
