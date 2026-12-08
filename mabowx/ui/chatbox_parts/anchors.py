"""Message signatures, overlap evidence and source time labels."""

from __future__ import annotations

import hashlib
from datetime import datetime
from types import SimpleNamespace

from mabowx.core.locks import check_emergency_stop
from mabowx.logger import wxlog
from mabowx.msgs import classify
from mabowx.utils.history_time import message_timestamp


def _message_signature_content(message) -> str:
    content = str(getattr(message, "content", "") or "")
    if getattr(message, "type", "") == "quote":
        nickname = str(getattr(message, "quote_nickname", "") or "")
        quoted = str(getattr(message, "quote_content", "") or "")
        return f"{content}\x1f{nickname}\x1f{quoted}"
    return content


def message_signature(message) -> str:
    return (
        f"{message.type}|{_message_signature_content(message)}|"
        f"{message.sender}|{message.time}|{message.attr}"
    )


def message_anchor_signature(message) -> str:
    """用于 UIA 尾锚点的稳定签名，不包含可能延迟变化的时间/发送者。"""
    return f"{message.type}|{_message_signature_content(message)}|{message.attr}"


def control_anchor_token(control) -> tuple[str, str]:
    """生成无需截图/发送者识别的轻量 UIA 锚点 token。

    RuntimeId 用于同一轮 UIA 生命周期内的精确匹配；类名与原始 Name
    用于控件虚拟化后 RuntimeId 改变时的内容匹配。扫描历史页只读取这
    三个 UIA 属性，避免逐条截图判断方向拖慢翻页。
    """
    try:
        runtime_id = "-".join(str(part) for part in control.GetRuntimeId())
    except Exception:
        runtime_id = ""
    class_name = str(getattr(control, "ClassName", "") or "")
    raw_name = str(getattr(control, "Name", "") or "")
    signature = f"{class_name}\x1f{raw_name}"
    if not runtime_id:
        try:
            rect = control.BoundingRectangle
            runtime_id = (
                f"rect:{int(rect.left)}:{int(rect.top)}:"
                f"{int(rect.right)}:{int(rect.bottom)}"
            )
        except Exception:
            runtime_id = ""
    return runtime_id, signature


def _has_distinct_anchor_content(signature: str) -> bool:
    """A media placeholder is not evidence that two rebuilt rows are the same.

    Accept both parsed message signatures and raw UIA signatures. Runtime IDs
    can still identify a live row, but content-only recovery needs actual text
    context instead of labels shared by every image or animated sticker.
    """
    kind, separator, rest = str(signature or "").partition("|")
    if separator and "|" in rest and "\x1f" not in kind:
        if kind in {"image", "emotion", "video", "voice", "time", "system"}:
            return False
        content = rest.rsplit("|", 1)[0]
    else:
        control_class, separator, content = str(signature or "").partition("\x1f")
        if not separator:
            content = str(signature or "")
        elif getattr(classify(SimpleNamespace(ClassName=control_class, Name=content)), "type", "") in {
            "image", "emotion", "video", "voice", "time", "system",
        }:
            return False
    return content.strip() not in {
        "", "图片", "[图片]", "动画表情", "[动画表情]", "表情", "[表情]",
        "视频", "[视频]", "语音", "[语音]", "文件", "[文件]",
    }


def find_control_snapshot_overlap(
    current_snapshot: tuple[tuple[str, str], ...] | list[tuple[str, str]],
    previous_snapshot: tuple[tuple[str, str], ...] | list[tuple[str, str]],
) -> tuple[int, int, str] | None:
    """在历史页中寻找上一轮可见列表的可靠重叠项。

    返回 ``(previous_index, current_index, mode)``。先匹配完整 token；
    RuntimeId 被微信虚拟化重建后，要求连续两个原始签名相同，或单个签名
    在两侧都唯一。这样既允许“任意重叠消息”恢复，也避免连续的 ``?``、
    动画表情等同内容消息产生模糊命中。
    """
    current = [tuple(token) for token in current_snapshot]
    previous = [tuple(token) for token in previous_snapshot]
    if not current or not previous:
        return None

    for previous_index in range(len(previous) - 1, -1, -1):
        token = previous[previous_index]
        if (token[0] and not token[0].startswith("rect:")
                and current.count(token) == previous.count(token) == 1):
            return previous_index, current.index(token), "runtime_id"

    # A recurring pair can identify several different occurrences.
    previous_pairs = [(left[1], right[1]) for left, right in zip(previous, previous[1:])]
    current_pairs = [(left[1], right[1]) for left, right in zip(current, current[1:])]
    for index in reversed(range(len(previous_pairs))):
        pair = previous_pairs[index]
        if (all(pair) and any(_has_distinct_anchor_content(s) for s in pair)
                and previous_pairs.count(pair) == current_pairs.count(pair) == 1):
            return index + 1, current_pairs.index(pair) + 1, "signature_pair"

    previous_counts: dict[str, int] = {}
    current_counts: dict[str, int] = {}
    for _runtime_id, signature in previous:
        previous_counts[signature] = previous_counts.get(signature, 0) + 1
    for _runtime_id, signature in current:
        current_counts[signature] = current_counts.get(signature, 0) + 1
    for previous_index in range(len(previous) - 1, -1, -1):
        signature = previous[previous_index][1]
        if not _has_distinct_anchor_content(signature) or previous_counts.get(signature) != 1:
            continue
        if current_counts.get(signature) != 1:
            continue
        for current_index in range(len(current) - 1, -1, -1):
            if current[current_index][1] == signature:
                return previous_index, current_index, "unique_signature"
    return None


def _message_control_token(message) -> tuple[str, str]:
    token = getattr(message, "ui_anchor_token", None)
    if token is not None:
        return tuple(token)
    return (
        str(getattr(message, "id", "") or ""),
        message_anchor_signature(message),
    )


def messages_after_control_tail(messages: list, previous_snapshot) -> tuple[list, bool]:
    """Match the delivered tail without depending on its current avatar visibility.

    Only the previous tail proves the delivery boundary. An earlier overlapping
    row still needs the normal recovery path to avoid replaying delivered rows.
    """
    if not previous_snapshot:
        return [], False
    current = [_message_control_token(message) for message in messages]
    tail = previous_snapshot[-1]
    if tail[0] and not tail[0].startswith("rect:") and current.count(tail) == 1:
        return list(messages[current.index(tail) + 1:]), True
    # A still-live neighbour can locate a rebuilt tail even when it repeats.
    overlap = find_control_snapshot_overlap(current, previous_snapshot)
    if overlap is None:
        return [], False
    old, index, _ = overlap
    remaining = [token[1] for token in previous_snapshot[old + 1:]]
    boundary = index + 1 + len(remaining)
    suffix = [t[1] for t in current[index + 1:boundary]]
    if remaining == suffix:
        return list(messages[boundary:]), True
    return [], False


def confirmed_append_prefix(previous_snapshot, current_snapshot, *, primed: bool = False) -> int:
    """Return an unchanged old prefix length, or zero to require a full read.

    This optimization is deliberately stricter than delivery deduplication:
    exact ordered suffix/prefix overlap, two unambiguous anchors, real runtime
    IDs, and no reuse of a previous row ID in the appended portion. Content-only
    matching and history recovery must never authorize skipping identification.
    """
    previous = tuple(tuple(token) for token in previous_snapshot)
    current = tuple(tuple(token) for token in current_snapshot)
    if not previous or len(current) < 2:
        return 0
    previous_ids = [token[0] for token in previous]
    current_ids = [token[0] for token in current]
    if any(not rid or rid.startswith("rect:") for rid in (*previous_ids, *current_ids)):
        return 0
    if len(set(previous_ids)) != len(previous_ids) or len(set(current_ids)) != len(current_ids):
        return 0
    if primed:
        # A startup snapshot can prove the complete prefix even with one row
        # or repeated text. Each old runtime ID must still be unique and live.
        return len(previous) if len(current) > len(previous) and current[:len(previous)] == previous else 0
    try:
        start = previous.index(current[0])
    except ValueError:
        return 0
    overlap = previous[start:]
    boundary = len(overlap)
    if boundary < 2 or boundary >= len(current) or current[:boundary] != overlap:
        return 0
    if set(previous_ids).intersection(current_ids[boundary:]):
        return 0
    # Identical text/media placeholders cannot serve as unique boundary proof.
    for _rid, signature in overlap[-2:]:
        if (not signature or sum(token[1] == signature for token in previous) != 1
                or sum(token[1] == signature for token in current) != 1):
            return 0
    return boundary


def _find_page_overlap(
    left_page: list, right_page: list, *, allow_buffered_rows: bool = False,
) -> tuple[int, int] | None:
    """Return the unique (start, length) where the right prefix meets the left page.

    Strict joins require a left suffix. History scans also accept a match
    followed by buffered rows or a page contained in the previous frontier.
    An ambiguous match stops the search before falling back to weaker evidence.
    """
    left_tokens = [_message_control_token(message) for message in left_page]
    right_tokens = [_message_control_token(message) for message in right_page]
    if not left_tokens or not right_tokens:
        return None

    for signatures_only in (False, True):
        left = [token[1] for token in left_tokens] if signatures_only else left_tokens
        right = [token[1] for token in right_tokens] if signatures_only else right_tokens
        candidates = []
        first_index = 0 if allow_buffered_rows else max(0, len(left) - len(right))
        for index in range(first_index, len(left)):
            if allow_buffered_rows:
                length = 0
                limit = min(len(left) - index, len(right))
                while length < limit and left[index + length] == right[length]:
                    check_emergency_stop()
                    length += 1
            else:
                length = len(left) - index
                if left[index:] != right[:length]:
                    continue
            if not length:
                continue
            if signatures_only and (
                not any(_has_distinct_anchor_content(s) for s in right[:length])
                or (length == 1 and (left.count(right[0]) != 1 or right.count(right[0]) != 1))
            ):
                continue
            if not allow_buffered_rows:
                return index, length
            candidates.append((index, length))
        if candidates:
            longest = max(length for _, length in candidates)
            matches = [index for index, length in candidates if length == longest]
            return (matches[0], longest) if len(matches) == 1 else None
        if (allow_buffered_rows
                and (not signatures_only or any(_has_distinct_anchor_content(s) for s in left))
                and any(right[i:i + len(left)] == left for i in range(len(right)))):
            return 0, len(left)
    return None


def message_page_overlap_length(previous_page: list, current_page: list) -> int:
    """返回相邻历史页的最长“前页后缀 / 后页前缀”重叠长度。"""
    overlap = _find_page_overlap(previous_page, current_page)
    return overlap[1] if overlap is not None else 0


def merge_overlapping_message_pages(pages: list[list]) -> tuple[list, bool]:
    """按时间顺序合并相邻可见页；任何页间无重叠都保守失败。"""
    nonempty = [list(page) for page in pages if page]
    if not nonempty:
        return [], True
    merged = list(nonempty[0])
    for page in nonempty[1:]:
        overlap = message_page_overlap_length(merged, page)
        if overlap <= 0:
            return merged, False
        merged.extend(page[overlap:])
    return merged, True


def messages_before_history_overlap(page: list, frontier: list) -> list | None:
    """Find the older prefix even if new arrivals extend the page's bottom."""
    overlap = _find_page_overlap(page, frontier, allow_buffered_rows=True)
    return page[:overlap[0]] if overlap is not None else None


def messages_after_history_overlap(frontier: list, page: list) -> list | None:
    """Join a downward page even when UIA changes its buffered older prefix."""
    appended = messages_before_history_overlap(list(reversed(page)), list(reversed(frontier)))
    return None if appended is None else list(reversed(appended))


MESSAGE_SIGNATURE_TTL_SEC = 15.0
MUTABLE_MEDIA_ANCHOR_TYPES = frozenset({"image", "video", "voice", "file"})
ANCHOR_RECOVERY_MAX_FAILURES = 3
ANCHOR_RECOVERY_COOLDOWN_SEC = 60.0


def anchor_snapshot_summary(snapshot) -> dict[str, object]:
    """Compact diagnostics without copying whole chat messages into health JSON."""
    tokens = tuple(snapshot)
    def describe(token):
        return {"id": token[0], "signature_hash": hashlib.sha256(
            str(token[1]).encode("utf-8")).hexdigest()[:12]}
    return {
        "count": len(tokens),
        "first": describe(tokens[0]) if tokens else None,
        "last": describe(tokens[-1]) if tokens else None,
    }


def _anchor_type_attr(signature: str) -> tuple[str, str]:
    """从 ``type|content|attr`` 中取不受 content 内竖线影响的两端字段。"""
    msg_type, separator, _rest = str(signature or "").partition("|")
    _head, tail_separator, attr = str(signature or "").rpartition("|")
    if not separator or not tail_separator:
        return "", ""
    return msg_type, attr


def _is_mutating_self_media_anchor(previous_signature: str, current_signature: str) -> bool:
    """判断同一 RuntimeId 是否只是自发媒体从上传态变成最终态。"""
    previous_type, previous_attr = _anchor_type_attr(previous_signature)
    current_type, current_attr = _anchor_type_attr(current_signature)
    return bool(
        previous_type in MUTABLE_MEDIA_ANCHOR_TYPES
        and current_type in MUTABLE_MEDIA_ANCHOR_TYPES
        and (previous_attr == "self" or current_attr == "self")
    )


def filter_recent_signatures(
    messages: list,
    recent: dict[str, float],
    now: float,
    ttl: float = MESSAGE_SIGNATURE_TTL_SEC,
) -> list:
    """过滤短时间内已经出现过的消息签名。

    微信消息列表滚动时旧消息可能获得新 RuntimeId；只靠 id 去重会把
    旧消息误判为新消息。用最近签名做第二道短 TTL 过滤。
    """
    result: list = []
    for message in messages:
        signature = message_signature(message)
        last_seen = recent.get(signature)
        if last_seen is None or now - last_seen > ttl:
            result.append(message)
    return result


def diff_new_messages(
    messages: list,
    used_ids: set[str],
    last_signatures: dict[str, str],
) -> tuple[list, set[str], dict[str, str]]:
    """纯函数：根据 id + 内容签名计算新消息。

    返回 ``(new_messages, next_used_ids, next_signatures)``。
    """
    new_messages: list = []
    next_ids: set[str] = set()
    next_signatures: dict[str, str] = {}
    for message in messages:
        if not message.id:
            continue
        signature = message_signature(message)
        next_ids.add(message.id)
        next_signatures[message.id] = signature
        old_signature = last_signatures.get(message.id)
        if message.id not in used_ids:
            new_messages.append(message)
        elif old_signature is not None and old_signature != signature:
            new_messages.append(message)
    return new_messages, next_ids, next_signatures


def messages_after_anchor(
    messages: list,
    anchor_id: str,
    anchor_signature: str,
    *, previous_snapshot=(),
) -> tuple[list, bool]:
    """返回上一轮尾消息之后的消息。

    微信 4.x 会虚拟化消息列表：滚动、切换前台或打开内置浏览器后，
    可见旧消息可能获得全新的 RuntimeId。仅靠 RuntimeId/短时签名去重
    仍可能重放旧消息，因此以“上一轮可见列表的最后一条消息”为锚点。

    先匹配 RuntimeId + 内容签名；UIA 重建导致 RuntimeId 改变时，再按
    内容签名匹配唯一候选项。找不到锚点时返回空列表，调用方应
    暂停派发，而不是把整页虚拟化旧消息当成新消息。
    """
    if not anchor_id and not anchor_signature:
        return list(messages), True

    ids = [str(getattr(message, "id", "") or "") for message in messages]
    if anchor_id and ids.count(anchor_id) == 1:
        index = ids.index(anchor_id)
        signature = message_anchor_signature(messages[index])
        if signature == anchor_signature or _is_mutating_self_media_anchor(anchor_signature, signature):
            return list(messages[index + 1:]), True

    if (_has_distinct_anchor_content(anchor_signature)
            and sum(sig == anchor_signature for _, sig in previous_snapshot) <= 1):
        matches = [i for i, row in enumerate(messages) if message_anchor_signature(row) == anchor_signature]
        if len(matches) == 1:
            return list(messages[matches[0] + 1:]), True
    return [], False


def messages_after_previous_overlap(
    messages: list,
    previous_snapshot: tuple[tuple[str, str], ...] | list[tuple[str, str]],
) -> tuple[list, bool]:
    """尾锚点变形/重建后，用更早的可见重叠项恢复确定的新消息后缀。

    优先匹配 RuntimeId + 稳定签名，其次允许同 RuntimeId 的自发媒体变形，
    最后才用稳定签名匹配 UIA 整体重建。只返回匹配项之后的消息；完全没有
    重叠时仍保持保守抑制，避免把滚动到的旧页面整页重放。
    """
    if not messages or not previous_snapshot:
        return [], False

    current_snapshot = [
        (
            str(getattr(message, "id", "") or ""),
            message_anchor_signature(message),
        )
        for message in messages
    ]

    def _result_after(previous_index: int, current_index: int) -> tuple[list, bool]:
        candidates = list(messages[current_index + 1 :])
        # 更早的重叠项之后可能还夹着未变形的旧控件。按完整 token 逐个扣除，
        # 但不按内容签名全局去重；这样 RuntimeId 不同的连续相同文本仍会保留。
        remaining_old = list(previous_snapshot[previous_index + 1 :])
        filtered: list = []
        for message in candidates:
            token = (
                str(getattr(message, "id", "") or ""),
                message_anchor_signature(message),
            )
            try:
                old_index = remaining_old.index(token)
            except ValueError:
                filtered.append(message)
            else:
                remaining_old.pop(old_index)
        return filtered, True

    # A repeated rebuilt tail needs a proven boundary; an earlier overlap
    # alone could be a later occurrence on the wrong side of the new batch.
    tail_signature = previous_snapshot[-1][1]
    if sum(sig == tail_signature for _, sig in current_snapshot) > 1:
        overlap = find_control_snapshot_overlap(current_snapshot, previous_snapshot)
        if overlap is None or overlap[0] != len(previous_snapshot) - 1:
            return [], False
        return _result_after(*overlap[:2])

    # 1) 最可靠：完整 RuntimeId + 稳定签名重叠。
    for previous_index in range(len(previous_snapshot) - 1, -1, -1):
        token = tuple(previous_snapshot[previous_index])
        if token[0] and current_snapshot.count(token) == previous_snapshot.count(token) == 1:
            return _result_after(previous_index, current_snapshot.index(token))

    # 2) 同一 RuntimeId 的自发媒体控件原地变形。
    for previous_index in range(len(previous_snapshot) - 1, -1, -1):
        previous_id, previous_signature = previous_snapshot[previous_index]
        if not previous_id:
            continue
        for current_index in range(len(current_snapshot) - 1, -1, -1):
            current_id, current_signature = current_snapshot[current_index]
            if current_id == previous_id and _is_mutating_self_media_anchor(
                previous_signature,
                current_signature,
            ):
                return _result_after(previous_index, current_index)

    overlap = find_control_snapshot_overlap(current_snapshot, previous_snapshot)
    if overlap is not None:
        return _result_after(overlap[0], overlap[1])
    return [], False


def _resolve_source_time_separator(value: str) -> str:
    """Resolve the current UI label in the WeChat host's local timezone."""
    observed = datetime.now()
    stamp = message_timestamp(value, observed)
    if stamp is None:
        wxlog.warning(
            f"微信时间分隔符无法确认，保留未知时间: label={value!r} "
            f"host_time={observed.isoformat()}"
        )
        return ""
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
