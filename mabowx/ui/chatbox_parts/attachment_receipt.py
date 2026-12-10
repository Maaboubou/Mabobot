"""Read-only attachment receipts scoped to one chat generation and submission."""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections import Counter
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from mabowx.core import uia, win32
from mabowx.core.locks import EmergencyStopError, current_ui_deadline
from mabowx.msgs.msg import classify, media_send_state, FAILURE_RE, PROGRESS_RE
from mabowx.param import WxResponse
from mabowx.utils.tools import detect_message_direction

from ..components.popup_base import DIALOG_CLASSES
from .anchors import control_anchor_token, find_control_snapshot_overlap
from .controls import _prune_chat_lists

VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".wmv", ".3gp"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".jfif", ".bmp", ".webp", ".gif"}
SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(B|KB|MB|GB|字节)", re.I)
DURATION = re.compile(r"(?<!\d)(?:(\d+):)?(\d+):([0-5]\d)$")
PHOTO_COUNT = re.compile(r"(?:图片|照片)\s*[（(]?\s*(\d+)\s*张")
REJECTION = re.compile(r"发送失败|无法发送|不能发送|不支持发送|文件过大|文件大小超过|超过.{0,12}发送限制")


def result(state, items=(), *, message="", code=None):
    data = dict(state=state, confirmed_items=[str(p) for p in items],
                error_code=code, send_unconfirmed=state in {"partial", "uncertain"})
    if state == "confirmed":
        return WxResponse.success(data=data)
    return WxResponse.failure(message or "附件发送未全部确认", data)


def preparation_failure(response):
    code = response["data"].get("error_code") or "send_failed"
    return result("failed", message=response["message"], code=code)


@dataclass(frozen=True)
class Attachment:
    path: Path
    size: int
    kind: str
    duration: float | None

    @classmethod
    def read(cls, path, deadline):
        suffix = path.suffix.lower()
        kind = "file"
        duration = None
        if suffix in VIDEO_SUFFIXES:
            kind = "video"
            # Probe local files outside the desktop lock. WeChat displays whole seconds.
            try:
                bundled = Path(__file__).resolve().parents[3] / "tools" / "ffmpeg" / "bin"
                bundled /= "ffprobe.exe" if os.name == "nt" else "ffprobe"
                probe = os.environ.get("FFPROBE_PATH") or (str(bundled) if bundled.is_file() else "ffprobe")
                completed = subprocess.run(
                    [probe, "-v", "error", "-protocol_whitelist", "file", "-show_entries",
                     "format=duration", "-of", "csv=p=0", str(path.resolve())],
                    capture_output=True, timeout=min(2, max(0, deadline - time.monotonic())),
                    check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                duration = float(completed.stdout)
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
        elif suffix in IMAGE_SUFFIXES:
            kind = "image"
        return cls(path, path.stat().st_size, kind, duration)


def size_matches(lines, size):
    for line in lines:
        match = SIZE.fullmatch(line)
        if match:
            value, unit = match.groups()
            scale = {"B": 1, "字节": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}[unit.upper()]
            precision = len(value.partition(".")[2])
            return abs(float(value) - size / scale) <= 0.5 * 10**-precision
    return True


@dataclass
class Row:
    token: tuple[str, str]
    control: object


def read_tail(box, limit=64):
    """None denotes an unreadable list. Only a successful enumeration may return []."""
    try:
        message_list = box.message_list
        last = getattr(message_list, "GetLastChildControl", None)
        if last is None:
            children = message_list.GetChildren()[-limit:]
            return [Row(control_anchor_token(child), child) for child in children]
        deadline = current_ui_deadline()
        tail = []
        child = last()
        while child is not None and len(tail) < limit:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            tail.append(Row(control_anchor_token(child), child))
            child = child.GetPreviousSiblingControl()
        return list(reversed(tail))
    except EmergencyStopError:
        raise
    except Exception:
        return None


def appended_rows(baseline, rows):
    if rows is None or baseline is None:
        return None
    if not baseline:
        return rows
    tokens = [row.token for row in rows]
    overlap = find_control_snapshot_overlap(tokens, baseline)
    if overlap is None:
        return None
    old, current, mode = overlap
    # Also corroborate any old neighbors still visible before a surviving tail ID.
    neighbors = min(old, current)
    old_context = [signature for _, signature in baseline[old - neighbors:old]]
    new_context = [signature for _, signature in tokens[current - neighbors:current]]
    if old_context != new_context:
        return None
    boundary = current + len(baseline) - old
    if mode == "unique_signature" or (
        [signature for _, signature in tokens[current:boundary]]
        != [signature for _, signature in baseline[old:]]
    ):
        return None
    if {key for key, _ in baseline}.intersection(key for key, _ in tokens[boundary:]):
        return None
    return rows[boundary:]


def rejection_dialog(box, deadline):
    owner = getattr(box.root, "HWND", 0)
    pid = getattr(box.root, "pid", 0)
    if not owner or not pid:
        return False

    def rejected(root, title=""):
        labels = chain((root.Name, title), (node.Name for node in uia.iter_descendants(
            root, max_nodes=48, deadline=deadline)))
        return any(REJECTION.search(label or "") for label in labels)

    for window in win32.enum_windows_by_pid(pid):
        if not (window.visible and window.pid == pid and win32.get_window_owner(window.hwnd) == owner):
            continue
        root = uia.control_from_handle(window.hwnd)
        if (root is None or root.ProcessId != pid or root.NativeWindowHandle != window.hwnd
                or not (window.class_name in DIALOG_CLASSES or root.ClassName in DIALOG_CLASSES)):
            continue
        if rejected(root, window.title):
            return True
    # Some Qt dialogs are hosted within the chat's existing top-level HWND.
    for node in uia.iter_descendants(box.root.control, max_nodes=180, max_depth=16,
                                     deadline=deadline, prune=_prune_chat_lists):
        if (node.ClassName in DIALOG_CLASSES and not node.IsOffscreen and node.ProcessId == pid
                and node.GetTopLevelControl().NativeWindowHandle == owner and rejected(node)):
            return True
    return False


@dataclass(frozen=True)
class Candidate:
    rid: str
    raw: str
    kind: str
    state: str
    duration: int | None
    count: int

    def matches(self, item):
        if self.kind == "file":
            lines = [line.strip() for line in FAILURE_RE.sub("", self.raw.strip()).splitlines()]
            payload = [line for line in lines[1:] if line and not PROGRESS_RE.fullmatch(line)]
            return bool(payload and payload[0] == item.path.name and size_matches(payload[1:], item.size))
        if self.kind == "emotion":
            return item.path.suffix.lower() == ".gif"
        if self.kind != item.kind:
            return False
        if self.kind == "video":
            if self.duration is None:
                return self.state != "complete"
            if item.duration is None:
                return self.state != "complete"
            return abs(item.duration - self.duration) < 1
        return True


class Receipt:
    def __init__(self, items, generation, baseline, dialog_hwnd=None, dialog_rid=()):
        self.dialog_rid = dialog_rid
        self.dialog_hwnd = dialog_hwnd
        self.items = items
        self.generation = generation
        self.baseline = None if baseline is None else [row.token for row in baseline]
        self.previous = {}
        self.confirmed = {}
        self.progress = {}
        self.self_rows = {}
        self.bound_rows = {}
        self.durations = {}

    def response(self, code="send_unconfirmed"):
        items = [item.path for i, item in enumerate(self.items) if i in self.confirmed]
        if code == "wechat_rejected":
            state = "partial" if items else "wechat_rejected"
        elif len(items) == len(self.items):
            return result("confirmed", items)
        else:
            state = "partial" if items else "uncertain"
        return result(state, items, code=code)

    def candidates(self, rows, deadline):
        candidates = []
        counts = Counter(row.token[0] for row in rows)
        live_self = {}
        for row in rows:
            if time.monotonic() >= deadline:
                return None
            rid, signature = row.token
            cls, _, raw = signature.partition("\x1f")
            kind = classify(None, class_name=cls, raw_name=raw).type
            if kind not in {"file", "video", "image", "emotion"}:
                continue
            if not rid or rid.startswith("rect:") or counts[rid] != 1:
                return None
            direction = detect_message_direction(row.control, hwnd=self.generation[0])
            if control_anchor_token(row.control) != row.token:
                return None
            if direction == "friend":
                continue
            identity = cls, " ".join(PROGRESS_RE.sub("", FAILURE_RE.sub("", raw.strip())).split())
            if direction != "self" and self.self_rows.get(rid) != identity:
                # An unidentified row could be a second match.
                return None
            live_self[rid] = identity
            state = media_send_state(raw)
            duration = DURATION.search(raw.strip()) if kind == "video" else None
            seconds = None if not duration else (
                int(duration[1] or 0) * 3600 + int(duration[2]) * 60 + int(duration[3]))
            count = PHOTO_COUNT.search(raw) if kind == "image" else None
            candidates.append(Candidate(rid, raw, kind, state, seconds, int(count[1]) if count else 1))
        self.self_rows = live_self
        return candidates

    def assignments(self, candidates):
        """Match named cards first, then anonymous media in original batch order."""
        assigned = {}
        blocked = set()
        names = Counter(item.path.name.casefold() for item in self.items)
        for index, item in enumerate(self.items):
            matches = [c for c in candidates if c.kind == "file" and c.matches(item)]
            if names[item.path.name.casefold()] > 1 or len(matches) > 1:
                blocked.add(index)
            elif matches:
                assigned[index] = matches[0]
        for kind in ("image", "video"):
            indices = [i for i, item in enumerate(self.items) if item.kind == kind and i not in assigned]
            rows = [c for c in candidates if c.kind == kind or (kind == "image" and c.kind == "emotion")]
            slots = sum(row.count for row in rows)
            if slots > len(indices):
                blocked.update(indices)
                continue
            if slots == len(indices):
                ordered = (row for row in rows for _ in range(row.count))
                pairs = list(zip(indices, ordered))
                if all(row.matches(self.items[i]) for i, row in pairs):
                    assigned.update(pairs)
                elif all(row.kind != "video" or row.duration is not None for row in rows):
                    blocked.update(indices)
                continue
            # A shorter cohort can still prove an item with a unique duration.
            for row in rows:
                matches = [i for i in indices if row.matches(self.items[i])]
                if row.count == len(matches) == 1:
                    i = matches[0]
                    if i in assigned:
                        blocked.add(i)
                    assigned[i] = row
        for i in blocked:
            assigned.pop(i, None)
        return assigned, blocked

    def observe(self, box, deadline):
        """Return terminal response (or None) and whether identified progress advanced."""
        if box._control_generation(deadline) != self.generation:
            return self.response(), False
        if rejection_dialog(box, deadline):
            rejected = box._control_generation(deadline) == self.generation
            return self.response("wechat_rejected" if rejected else "send_unconfirmed"), False
        if self.dialog_hwnd:
            if win32.is_window(self.dialog_hwnd):
                self.previous.clear()
                return None, False
            self.dialog_hwnd = None
        rows = appended_rows(self.baseline, read_tail(box, 64 + len(self.items)))
        candidates = self.candidates(rows, deadline) if rows is not None else None
        if time.monotonic() >= deadline:
            self.previous.clear()
            return None, False
        if box._control_generation(deadline) != self.generation:
            return self.response(), False
        if candidates is None:
            if rows is None:
                return self.response(), False
            self.previous.clear()
            return None, False

        current = {}
        advanced = False
        rejected = any(c.state == "wechat_rejected" and any(c.matches(item) for item in self.items)
                       for c in candidates)
        assigned, blocked = self.assignments(candidates)
        visible = {row.token[0] for row in rows}
        for i, (rid, _) in list(self.confirmed.items()):
            if i in blocked or (rid in visible and i not in assigned):
                del self.confirmed[i]
        for index, candidate in assigned.items():
            if self.bound_rows.setdefault(index, candidate.rid) != candidate.rid:
                self.confirmed.pop(index, None)
                blocked.add(index)
                continue
            if candidate.duration is not None:
                if self.durations.setdefault(index, candidate.duration) != candidate.duration:
                    self.confirmed.pop(index, None)
                    blocked.add(index)
                    continue
            if candidate.state == "complete":
                key = candidate.rid, candidate.raw
                current[index] = key
                if self.previous.get(index) == key:
                    self.confirmed[index] = key
                elif self.confirmed.get(index) != key:
                    self.confirmed.pop(index, None)
            else:
                self.confirmed.pop(index, None)
                progress = PROGRESS_RE.search(candidate.raw)
                if progress and progress[1]:
                    key = index, candidate.rid
                    value = int(progress[1])
                    advanced |= key in self.progress and value > self.progress[key]
                    self.progress[key] = value
        self.previous = current
        if rejected:
            return self.response("wechat_rejected"), advanced
        if len(self.confirmed) == len(self.items):
            return self.response(), advanced
        if blocked:
            return self.response(), False
        return None, advanced
