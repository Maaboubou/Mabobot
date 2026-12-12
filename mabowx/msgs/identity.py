"""Fail-closed identity helpers for delayed media UI operations.

WeChat 4.x renders messages in a virtualized recycler.  A UIA RuntimeId is an
identifier for a currently materialized row, not a durable message identifier.
This module therefore keeps two identities separate:

* ``delivery_id`` identifies the event delivered to Mabobot.
* ``MediaTargetIdentity`` describes the visible image that may later be clicked.

The target description combines surrounding message order with a visual
fingerprint of the thumbnail.  A delayed action is allowed only after a fresh
row or a bounded rebind verifies one unambiguous visual match.
"""

from __future__ import annotations

import math
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

# Re-export the fingerprint API from its original import path.
from .visual_fingerprint import (  # noqa: F401
    FILE_COLOR_MAX_DISTANCE, FILE_DETAIL_MAX_DISTANCE, FILE_LOW_COLOR_DETAIL_MAX_DISTANCE,
    FILE_LOW_COLOR_MAX_DISTANCE, FILE_LOW_COLOR_VISUAL_MAX_DISTANCE, FILE_MATCH_PROFILE,
    FILE_MATCH_THRESHOLDS, FILE_NARROW_COLOR_MAX_DISTANCE, FILE_NARROW_DETAIL_MAX_DISTANCE,
    FILE_NARROW_VISUAL_MAX_DISTANCE, FILE_NO_DETAIL_COLOR_MAX_DISTANCE, FILE_NO_DETAIL_VISUAL_MAX_DISTANCE,
    FILE_PANORAMA_ASPECT_MIN, FILE_PANORAMA_COLOR_MAX_DISTANCE, FILE_PANORAMA_DETAIL_MAX_DISTANCE,
    FILE_PANORAMA_VISUAL_MAX_DISTANCE, FILE_VISUAL_MAX_DISTANCE, MEDIA_FOREGROUND_THRESHOLDS,
    NARROW_THUMBNAIL_ASPECT_MAX, MediaVisualFingerprint, MediaVisualMatch,
    _dct_basis, _dominant_background, _file_match_rule, _image_variants,
    _largest_foreground_component, _locate_media_thumbnail, color_grid_distance,
    color_grid_signature, compare_visual_to_file, extract_media_thumbnail, fingerprint_image,
    fingerprint_media_row, perceptual_hash_image, phash_distance, visual_distance,
)


CONTEXT_BEFORE_COUNT = 8
CONTEXT_AFTER_COUNT = 4
VISUAL_REBIND_MAX_DISTANCE = 12
VISUAL_REBIND_COLOR_MAX_DISTANCE = 24.0
VISUAL_REBIND_DETAIL_MAX_DISTANCE = 28.0
VISUAL_STABLE_MAX_DISTANCE = 5
VISUAL_STABLE_COLOR_MAX_DISTANCE = 12.0
LISTENER_MEDIA_CAPTURE_TIMEOUT_SEC = 1.2
ACTION_MEDIA_STABLE_TIMEOUT_SEC = 1.2
MEDIA_ROW_CLIPPED = "media_row_clipped"


class MediaIdentityError(RuntimeError):
    """The requested media row/file could not be proven to be the target."""

    def __init__(self, message: str, *, code: str = "image_ui_identity_changed"):
        super().__init__(message)
        self.code = code


class MediaFileMismatchError(MediaIdentityError):
    """A downloaded file failed the final thumbnail-to-file comparison."""


@dataclass(frozen=True)
class MediaTargetIdentity:
    """Immutable description captured when an image event is delivered."""

    delivery_id: str
    raw_message_id: str
    chat_name: str
    chat_hwnd: int
    message_type: str
    direction: str
    content: str
    control_class_name: str
    before: tuple[str, ...]
    after: tuple[str, ...]
    observed_index: int
    observed_count: int
    observed_at: float
    visual: MediaVisualFingerprint | None
    window_runtime_id: str = ""


def ensure_delivery_id(message: Any) -> str:
    """Return an application-owned occurrence ID, creating it once per object."""

    current = str(getattr(message, "delivery_id", "") or "").strip()
    if current:
        return current
    current = uuid.uuid4().hex
    message.delivery_id = current
    return current


def message_context_token(message: Any) -> str:
    """Return a stable, non-RuntimeId token for visible-order matching."""

    msg_type = str(getattr(message, "type", "") or "")
    direction = str(
        getattr(message, "direction", "")
        or getattr(message, "attr", "")
        or ""
    )
    content = " ".join(str(getattr(message, "content", "") or "").split())
    if msg_type == "quote":
        quote_nickname = " ".join(
            str(getattr(message, "quote_nickname", "") or "").split()
        )
        quote_content = " ".join(
            str(getattr(message, "quote_content", "") or "").split()
        )
        content = f"{content}\x1f{quote_nickname}\x1f{quote_content}"
    return f"{msg_type}\x1f{direction}\x1f{content}"


def _runtime_id(control: Any) -> str:
    try:
        return "-".join(str(part) for part in control.GetRuntimeId())
    except Exception:
        return ""


def control_rect(control: Any) -> tuple[int, int, int, int] | None:
    try:
        rect = control.BoundingRectangle
        result = (
            int(rect.left),
            int(rect.top),
            int(rect.right),
            int(rect.bottom),
        )
        if result[2] <= result[0] or result[3] <= result[1]:
            return None
        return result
    except Exception:
        return None


def control_top_hwnd(control: Any) -> int:
    try:
        top = control.GetTopLevelControl()
        return int(getattr(top, "NativeWindowHandle", 0) or 0)
    except Exception:
        return 0


def capture_media_control_visual(
    control: Any,
    direction: str | None,
    *,
    image=None,
) -> MediaVisualFingerprint:
    """Capture and fingerprint one message thumbnail through its exact HWND."""

    from mabowx.core.win32 import capture_window_rect, get_window_rect

    rect = control_rect(control)
    if rect is None:
        raise MediaIdentityError("图片消息控件没有可点击矩形")
    hwnd = control_top_hwnd(control)
    if not hwnd:
        raise MediaIdentityError("图片消息控件缺少所属窗口 HWND")
    try:
        window_rect = tuple(int(value) for value in get_window_rect(hwnd))
    except Exception as exc:
        raise MediaIdentityError(f"无法读取图片所属窗口矩形: {exc}") from exc
    tolerance = 1
    if not (
        rect[0] >= window_rect[0] - tolerance
        and rect[1] >= window_rect[1] - tolerance
        and rect[2] <= window_rect[2] + tolerance
        and rect[3] <= window_rect[3] + tolerance
    ):
        raise MediaIdentityError(
            "图片消息行未完整位于所属聊天窗口，拒绝截取局部画面", code=MEDIA_ROW_CLIPPED,
        )
    if image is None:
        image = capture_window_rect(hwnd, rect)
    elif image.size != (rect[2] - rect[0], rect[3] - rect[1]):
        raise MediaIdentityError("共享画面的图片行尺寸已变化")
    thumbnail, relative_box = _locate_media_thumbnail(image, direction)
    if relative_box is None:
        raise MediaIdentityError("无法从图片消息行中隔离出可安全点击的缩略图")
    media_rect = (
        rect[0] + relative_box[0],
        rect[1] + relative_box[1],
        rect[0] + relative_box[2],
        rect[1] + relative_box[3],
    )
    return fingerprint_image(thumbnail, rect=media_rect)


def _capture_stable_visual(
    control: Any,
    direction: str,
    *,
    timeout: float,
    interval: float,
    capture: Callable[[Any, str | None], MediaVisualFingerprint],
) -> MediaVisualFingerprint:
    from mabowx.core.locks import EmergencyStopError, deadline_after, poll_wait

    deadline = deadline_after(timeout)
    previous: MediaVisualFingerprint | None = None
    last_error = None
    while time.monotonic() < deadline:
        try:
            current = capture(control, direction)
            if previous is not None:
                distance, color_distance = visual_distance(previous, current)
                rect_stable = previous.rect == current.rect
                if (
                    distance <= VISUAL_STABLE_MAX_DISTANCE
                    and color_distance <= VISUAL_STABLE_COLOR_MAX_DISTANCE
                    and rect_stable
                ):
                    return current
            previous = current
        except EmergencyStopError:
            raise
        except Exception as exc:
            last_error = exc
            previous = None
        poll_wait(deadline, interval)
    if isinstance(last_error, MediaIdentityError) and last_error.code == MEDIA_ROW_CLIPPED:
        raise last_error
    raise MediaIdentityError(str(last_error or "图片缩略图或布局在采样期间持续变化"))


def build_media_target_identity(
    message: Any,
    visible_messages: Sequence[Any],
    observed_index: int,
    *,
    capture: Callable[[Any, str | None], MediaVisualFingerprint] | None = None,
    capture_timeout: float = LISTENER_MEDIA_CAPTURE_TIMEOUT_SEC,
    context_tokens: Sequence[str] | None = None,
) -> MediaTargetIdentity:
    """Capture an immutable target before the listener yields to async plugins."""

    capture = capture or capture_media_control_visual
    delivery_id = ensure_delivery_id(message)
    messages = visible_messages
    if not 0 <= observed_index < len(messages) or messages[observed_index] is not message:
        raise MediaIdentityError("无法在当前可见消息序列中定位图片事件")

    parent = getattr(message, "parent", None)
    root = getattr(parent, "root", None)
    chat_hwnd = int(
        getattr(root, "HWND", 0)
        or getattr(getattr(root, "control", None), "NativeWindowHandle", 0)
        or 0
    )
    chat_name = str(getattr(parent, "who", "") or "").strip()
    control = getattr(message, "control", None)
    try:
        window_runtime_id = _runtime_id(control.GetTopLevelControl())
    except Exception:
        window_runtime_id = ""
    direction = str(getattr(message, "direction", "") or "")
    visual = _capture_stable_visual(
        control,
        direction,
        timeout=capture_timeout,
        interval=0.06,
        capture=capture,
    )
    tokens = context_tokens
    if tokens is None:
        tokens = [message_context_token(item) for item in messages]
    return MediaTargetIdentity(
        delivery_id=delivery_id,
        raw_message_id=str(getattr(message, "id", "") or ""),
        chat_name=chat_name,
        chat_hwnd=chat_hwnd,
        message_type=str(getattr(message, "type", "") or ""),
        direction=direction,
        content=str(getattr(message, "content", "") or ""),
        control_class_name=str(
            getattr(message, "control_class_name", "")
            or getattr(getattr(message, "control", None), "ClassName", "")
            or ""
        ),
        before=tuple(tokens[max(0, observed_index - CONTEXT_BEFORE_COUNT) : observed_index]),
        after=tuple(tokens[observed_index + 1 : observed_index + 1 + CONTEXT_AFTER_COUNT]),
        observed_index=int(observed_index),
        observed_count=len(messages),
        observed_at=time.time(),
        visual=visual,
        window_runtime_id=window_runtime_id,
    )


@dataclass(frozen=True)
class MediaRowAnchor:
    hwnd: int
    token: tuple[str, str]
    rect: tuple[int, int, int, int]
    unique: bool
    visual: MediaVisualFingerprint | None = None
    neighbors: tuple | None = None


def media_row_neighbors(control):
    from mabowx.ui.chatbox import control_anchor_token

    previous = getattr(control, "GetPreviousSiblingControl", None)
    following = getattr(control, "GetNextSiblingControl", None)
    if not callable(previous) or not callable(following):
        return None
    return tuple(control_anchor_token(row) if row is not None else None
                 for row in (previous(), following()))


def capture_media_row(control):
    from mabowx.core.win32 import capture_window_rect

    hwnd, rect = control_top_hwnd(control), control_rect(control)
    if not hwnd or rect is None:
        raise MediaIdentityError("媒体消息行缺少所属窗口或有效矩形")
    return capture_window_rect(hwnd, rect)


def media_row_matches(anchor, control, token) -> bool:
    from mabowx.core.locks import EmergencyStopError

    try:
        return bool(anchor and anchor.unique and anchor.token == token
                    and anchor.rect == control_rect(control)
                    and anchor.hwnd == control_top_hwnd(control)
                    and control.Exists(0)
                    and (anchor.neighbors is None or media_row_neighbors(control) == anchor.neighbors))
    except EmergencyStopError:
        raise
    except Exception:
        return False


class DeliveryContext:
    """Index page occurrences once and attach snapshots while they are visible."""

    def __init__(self, visible_messages):
        self.indexes = {id(message): index for index, message in enumerate(visible_messages)}
        self.tokens = [message_context_token(message) for message in visible_messages]
        self.anchor_counts = Counter(getattr(message, "ui_anchor_token", None) for message in visible_messages)
        self.media_keys = [tuple(token.split("\x1f", 2)[::2]) for token in self.tokens]
        self.media_counts = Counter(self.media_keys)

    def replace(self, visible, original, parsed):
        index = self.indexes.pop(id(original))
        self.indexes[id(parsed)] = index
        visible[index] = parsed
        # Context tokens describe the original stable page. Keep them coherent
        # even when only some rows have had their sender/direction resolved.
        return index

    def attach(self, visible, message, *, capture=None):
        from mabowx.core.locks import EmergencyStopError

        ensure_delivery_id(message)
        kind = getattr(message, "type", "")
        if kind not in {"image", "quote", "file", "video"}:
            return
        index = self.indexes.get(id(message))
        if index is None:
            message.media_target_error = "媒体事件不在当前可见序列中"
            return
        control = getattr(message, "control", None)
        token = getattr(message, "ui_anchor_token", None)
        rect, hwnd = control_rect(control), control_top_hwnd(control)
        frame = getattr(visible, "frame", None)
        if token and rect and hwnd:
            unique = self.anchor_counts[token] == 1 and (
                kind == "image" or self.media_counts[self.media_keys[index]] == 1
            )
            visual = None
            if kind != "image" and unique:
                try:
                    row = frame.row(control, token) if frame is not None else None
                    visual = fingerprint_media_row(row if row is not None else capture_media_row(control))
                except EmergencyStopError:
                    raise
                except Exception:
                    pass
            try:
                neighbors = media_row_neighbors(control)
            except EmergencyStopError:
                raise
            except Exception:
                unique = False
                neighbors = None
            message.media_row_anchor = MediaRowAnchor(hwnd, token, rect, unique, visual, neighbors)
        if kind != "image":
            return
        if capture is None and frame is not None:
            capture = frame.media_sampler(token)
        try:
            message.media_target_identity = build_media_target_identity(
                message, visible, index, capture=capture, context_tokens=self.tokens,
            )
            message.media_target_error = ""
            message.media_target_error_code = ""
        except EmergencyStopError:
            raise
        except Exception as exc:
            message.media_target_identity = None
            message.media_target_error = str(exc)
            message.media_target_error_code = getattr(exc, "code", "")


def attach_delivery_context(
    visible_messages: Sequence[Any],
    delivered_messages: Iterable[Any],
    *,
    capture: Callable[[Any, str | None], MediaVisualFingerprint] | None = None,
) -> None:
    """Attach delivery IDs, row anchors, and direct image snapshots."""
    context = DeliveryContext(visible_messages)
    for message in delivered_messages:
        context.attach(visible_messages, message, capture=capture)


def _suffix_match(expected: Sequence[str], actual: Sequence[str]) -> int:
    count = 0
    for left, right in zip(reversed(expected), reversed(actual)):
        if left != right:
            break
        count += 1
    return count


def _prefix_match(expected: Sequence[str], actual: Sequence[str]) -> int:
    count = 0
    for left, right in zip(expected, actual):
        if left != right:
            break
        count += 1
    return count


def _candidate_basic_match(target: MediaTargetIdentity, candidate: Any) -> bool:
    if str(getattr(candidate, "type", "") or "") != target.message_type:
        return False
    direction = str(getattr(candidate, "direction", "") or "")
    direction_source = getattr(candidate, "direction_source", "")
    if (target.direction and direction and direction != target.direction
            and direction_source not in {"baseline", "baseline_prefix", "fallback"}):
        return False
    if str(getattr(candidate, "content", "") or "") != target.content:
        return False
    control = getattr(candidate, "control", None)
    if control is None or control_rect(control) is None:
        return False
    try:
        if not control.Exists(0):
            return False
    except Exception:
        return False
    return media_candidate_in_target_chat(target, candidate)


def media_candidate_in_target_chat(target: MediaTargetIdentity, candidate: Any) -> bool:
    parent = getattr(candidate, "parent", None)
    if not target.chat_name or str(getattr(parent, "who", "") or "").strip() != target.chat_name:
        return False
    try:
        top = candidate.control.GetTopLevelControl()
        if not target.chat_hwnd or int(top.NativeWindowHandle or 0) != target.chat_hwnd:
            return False
    except Exception:
        return False
    return not target.window_runtime_id or _runtime_id(top) == target.window_runtime_id


def select_media_candidate(
    target: MediaTargetIdentity,
    visible_messages: Sequence[Any],
    *,
    capture: Callable[[Any, str | None], MediaVisualFingerprint] | None = None,
) -> Any:
    """Return the sole visual/context match, otherwise raise and never guess."""

    from mabowx.core.locks import EmergencyStopError, check_emergency_stop, current_ui_deadline

    if target.visual is None:
        raise MediaIdentityError("接收时没有取得图片缩略图身份，拒绝延迟点击")
    if not target.window_runtime_id:
        raise MediaIdentityError("接收时没有取得图片聊天窗口代次，拒绝重定位")
    capture = capture or capture_media_control_visual
    messages = list(visible_messages)
    tokens = [message_context_token(item) for item in messages]
    token_counts = Counter(tokens)
    original_counts = Counter((*target.before, *target.after))
    has_original_image_neighbor = any(
        token.split("\x1f", 1)[0] == target.message_type for token in original_counts
    )
    matches: list[dict[str, Any]] = []
    diagnostics = []
    unresolved_candidates = 0
    deadline = current_ui_deadline()
    for index, candidate in enumerate(messages):
        check_emergency_stop()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("等待媒体行重绑超时")
        if not _candidate_basic_match(target, candidate):
            continue
        try:
            viewport = getattr(candidate.parent, "message_list", None)
            if getattr(candidate.control, "IsOffscreen", False) or not control_fully_visible(
                candidate.control, viewport,
            ):
                unresolved_candidates += 1
                diagnostics.append({"index": index, "rejected": "partial_row"})
                continue
            visual = capture(getattr(candidate, "control", None), target.direction)
            distance, color_distance = visual_distance(target.visual, visual)
            detail_distance = (
                color_grid_distance(target.visual.detail_grid, visual.detail_grid)
                if target.visual.detail_grid and visual.detail_grid
                else None
            )
        except EmergencyStopError:
            raise
        except Exception as exc:
            unresolved_candidates += 1
            diagnostics.append({"index": index, "rejected": "capture_failed", "error": type(exc).__name__})
            continue
        diagnostics.append({"index": index, "phash": distance,
                            "color": round(color_distance, 2), "detail": detail_distance})
        if (
            distance > VISUAL_REBIND_MAX_DISTANCE
            or color_distance > VISUAL_REBIND_COLOR_MAX_DISTANCE
            or (
                detail_distance is not None
                and detail_distance > VISUAL_REBIND_DETAIL_MAX_DISTANCE
            )
        ):
            continue
        before = tokens[max(0, index - CONTEXT_BEFORE_COUNT) : index]
        after = tokens[index + 1 : index + 1 + CONTEXT_AFTER_COUNT]
        before_match = _suffix_match(target.before, before)
        after_match = _prefix_match(target.after, after)
        aligned = (*target.before[len(target.before) - before_match:], *target.after[:after_match])
        context_anchors = sum(
            token_counts[token] == original_counts[token] == 1
            and token.split("\x1f", 2)[0] in {"text", "time", "system"}
            and bool(token.rsplit("\x1f", 1)[-1])
            for token in aligned
        )
        matches.append(
            {
                "candidate": candidate,
                "distance": distance,
                "color_distance": color_distance,
                "context_anchors": context_anchors,
                "raw_id": bool(target.raw_message_id)
                and _runtime_id(candidate.control) == target.raw_message_id,
                "exact_visual": distance == color_distance == detail_distance == 0
                and (visual.width, visual.height) == (target.visual.width, target.visual.height),
            }
        )

    from mabowx.msgs.media_diagnostics import media_event
    media_event("candidate_selection", visible_count=len(messages), matching_count=len(matches),
                candidates=diagnostics[:12], candidate_count=len(diagnostics))
    if not matches:
        raise MediaIdentityError("当前可见区没有与接收缩略图一致的图片消息", code="target_not_visible")
    if len(matches) == 1:
        only = matches[0]
        exact_visual = only["exact_visual"] and not has_original_image_neighbor and not unresolved_candidates
        if only["raw_id"] or only["context_anchors"] or exact_visual:
            return only["candidate"]
        raise MediaIdentityError("单个相似图片缺少能唯一确认身份的证据，无法唯一绑定",
                                 code="identity_ambiguous")

    matches.sort(
        key=lambda item: (
            item["context_anchors"],
            -item["distance"],
            -item["color_distance"],
            int(item["raw_id"]),
        ),
        reverse=True,
    )
    best, second = matches[0], matches[1]
    best_context = best["context_anchors"]
    second_context = second["context_anchors"]
    if best_context > second_context:
        return best["candidate"]
    if (best["raw_id"] or best_context) and best["distance"] + 3 <= second["distance"]:
        return best["candidate"]
    raise MediaIdentityError(
        f"可见区存在 {len(matches)} 条无法唯一绑定的相似图片消息", code="identity_ambiguous"
    )


def control_fully_visible(control: Any, message_list: Any) -> bool:
    """Return whether the complete message row is inside the list viewport."""

    row_rect = control_rect(control)
    list_rect = control_rect(message_list)
    if row_rect is None or list_rect is None:
        return False
    return bool(
        row_rect[0] >= list_rect[0]
        and row_rect[1] >= list_rect[1]
        and row_rect[2] <= list_rect[2]
        and row_rect[3] <= list_rect[3]
    )


def verify_stable_candidate(
    target: MediaTargetIdentity,
    candidate: Any,
    *,
    capture: Callable[[Any, str | None], MediaVisualFingerprint] | None = None,
    timeout: float = ACTION_MEDIA_STABLE_TIMEOUT_SEC,
) -> MediaVisualFingerprint:
    """Sample the chosen row twice immediately before a click."""

    capture = capture or capture_media_control_visual
    visual = _capture_stable_visual(
        getattr(candidate, "control", None),
        target.direction,
        timeout=timeout,
        interval=0.05,
        capture=capture,
    )
    _verify_candidate_visual(target, candidate, visual, stage="点击前")
    return visual


def verify_dispatched_candidate(
    target: MediaTargetIdentity,
    candidate: Any,
    *,
    capture: Callable[[Any, str | None], MediaVisualFingerprint] | None = None,
) -> MediaVisualFingerprint:
    """Revalidate the origin row after its exact menu/preview has appeared."""

    if target.visual is None:
        raise MediaIdentityError("目标缺少接收时缩略图")
    capture = capture or capture_media_control_visual
    visual = capture(getattr(candidate, "control", None), target.direction)
    _verify_candidate_visual(target, candidate, visual, stage="点击投递后", description="原消息")
    return visual


def _verify_candidate_visual(target, candidate, visual, *, stage, description=""):
    if target.visual is None:
        raise MediaIdentityError("目标缺少接收时缩略图")
    distance, color_distance = visual_distance(target.visual, visual)
    detail_distance = (
        color_grid_distance(target.visual.detail_grid, visual.detail_grid)
        if target.visual.detail_grid and visual.detail_grid
        else None
    )
    if (
        distance > VISUAL_REBIND_MAX_DISTANCE
        or color_distance > VISUAL_REBIND_COLOR_MAX_DISTANCE
        or (
            detail_distance is not None
            and detail_distance > VISUAL_REBIND_DETAIL_MAX_DISTANCE
        )
    ):
        raise MediaIdentityError(
            f"{stage}{description}缩略图身份变化（"
            f"感知距离 {distance}，颜色距离 {color_distance:.1f}，"
            f"细节距离 {detail_distance}）"
        )
    if target.chat_hwnd:
        hwnd = control_top_hwnd(getattr(candidate, "control", None))
        if not hwnd or hwnd != target.chat_hwnd:
            raise MediaIdentityError(f"{stage}图片控件已离开原聊天窗口")


def compare_target_to_file(
    target: MediaTargetIdentity,
    file_path: str | Path,
) -> MediaVisualMatch:
    """Compare downloaded pixels with the thumbnail captured at receipt."""
    return compare_visual_to_file(target.visual, file_path)
