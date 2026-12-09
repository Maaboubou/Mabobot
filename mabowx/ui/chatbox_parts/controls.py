"""Shared chat control traversal and read serialization."""

from __future__ import annotations

from functools import wraps
import re

from mabowx.core import uia
from mabowx.core.locks import deadline_after, ui_transaction
from mabowx.core.win32 import get_window_dpi_scale


def _rect_tuple(control) -> tuple[int, int, int, int] | None:
    try:
        rect = control.BoundingRectangle
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        return None


def _control_dpi_scale(control, root_hwnd: int = 0) -> float:
    if not root_hwnd:
        try:
            root_hwnd = control.GetTopLevelControl().NativeWindowHandle
        except Exception:
            pass
    return get_window_dpi_scale(root_hwnd)


def _prune_chat_lists(control) -> bool:
    try:
        return control.AutomationId in ("chat_message_list", "session_list")
    except Exception:
        return False


def is_chatroom_control(root_control) -> bool:
    try:
        automation_id = root_control.AutomationId
        return isinstance(automation_id, str) and automation_id.casefold().endswith("@chatroom")
    except Exception:
        return False


def group_chat_id(root_control) -> str:
    """Read the native group ID when the window exposes it in UIA."""
    try:
        automation_id = root_control.AutomationId
    except Exception:
        return ""
    if not isinstance(automation_id, str):
        return ""
    prefix = "chatsinglewindow"
    if automation_id.casefold().startswith(prefix):
        automation_id = automation_id[len(prefix):]
    match = re.fullmatch(r"([a-z0-9_-]+)@chatroom", automation_id, re.I | re.ASCII)
    return match[1] + "@chatroom" if match else ""


def iter_chat_title_labels(root_control, *, deadline=None):
    """Yield the available chat title and member count as they are found."""
    for control in uia.iter_descendants(
        root_control, max_depth=28, max_nodes=600, deadline=deadline_after(1.0, deadline),
        prune=_prune_chat_lists,
    ):
        try:
            if control.ClassName != "mmui::XTextView" or control.ControlTypeName != "TextControl":
                continue
            automation_id = control.AutomationId or ""
            if automation_id.endswith(("current_chat_name_label", "current_chat_count_label")):
                name = str(control.Name or "")
                if name:
                    yield automation_id, name
        except Exception:
            continue


def _chat_read(method):
    """A detached poll owns the per-chat read lock. Other callers retain UI serialization."""
    @wraps(method)
    def read(self, *args, **kwargs):
        if getattr(getattr(self, "_poll_context", None), "reading", False):
            return method(self, *args, **kwargs)
        with ui_transaction(operation=method.__qualname__):
            return method(self, *args, **kwargs)
    return read
