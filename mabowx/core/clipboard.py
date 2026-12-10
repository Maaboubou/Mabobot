"""Windows 剪贴板辅助。"""

from __future__ import annotations

import ctypes
import os
import struct
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mabowx.logger import wxlog
from mabowx.param import WxParam

CF_TEXT = 1
CF_BITMAP = 2
CF_OEMTEXT = 7
CF_DIB = 8
CF_PALETTE = 9
CF_UNICODETEXT = 13
CF_HDROP = 15
CF_DIBV5 = 17
GMEM_MOVEABLE = 0x0002
_STANDARD_FORMAT_NAMES = {
    CF_TEXT: "CF_TEXT", CF_BITMAP: "CF_BITMAP", 3: "CF_METAFILEPICT",
    4: "CF_SYLK", 5: "CF_DIF", 6: "CF_TIFF", CF_OEMTEXT: "CF_OEMTEXT",
    CF_DIB: "CF_DIB", CF_PALETTE: "CF_PALETTE", 10: "CF_PENDATA",
    11: "CF_RIFF", 12: "CF_WAVE", CF_UNICODETEXT: "CF_UNICODETEXT",
    14: "CF_ENHMETAFILE", CF_HDROP: "CF_HDROP", 16: "CF_LOCALE", CF_DIBV5: "CF_DIBV5",
}
# Only known relocatable byte buffers may be copied with GlobalLock.
_BUFFER_FORMATS = {CF_TEXT, 4, 6, CF_OEMTEXT, CF_DIB, 11, 12, CF_UNICODETEXT, CF_HDROP, 16, CF_DIBV5}
_BUFFER_FORMAT_NAMES = {
    "HTML Format", "Rich Text Format", "PNG", "GIF", "JFIF", "image/png", "image/jpeg",
    "image/jpg", "image/gif", "text/html", "UniformResourceLocator", "UniformResourceLocatorW",
    "Preferred DropEffect", "Logical Performed DropEffect", "Shell IDList Array", "FileName",
    "FileNameW", "Chromium Web Custom MIME Data Format", "text/x-moz-url",
}
_OLE_INTERNAL_FORMAT_NAMES = {
    "DataObject", "Ole Private Data", "Object Descriptor", "Link Source Descriptor", "ObjectLink", "OwnerLink",
}
_PRESERVE_MODES = {"off", "best_effort", "strict"}
_PRESERVE_MODE_ENV = "MABOWX_CLIPBOARD_PRESERVE_MODE"
_clipboard_lock = threading.RLock()
_active_transactions = threading.local()


def resolve_preserve_mode(mode: str | None = None) -> str:
    """Resolve the mode for a transaction that requests clipboard protection."""
    if mode is None:
        env_mode = (os.getenv(_PRESERVE_MODE_ENV) or "").strip()
        mode = env_mode or getattr(WxParam, "CLIPBOARD_PRESERVE_MODE", "best_effort")
    normalized = mode.strip().lower() if isinstance(mode, str) else mode
    if normalized in _PRESERVE_MODES:
        return normalized
    wxlog.warning("无效的剪贴板保护模式 %r，使用 best_effort", mode,
                  extra={"event": "wechat.clipboard.invalid_mode", "clipboard_preserve_mode": "best_effort"})
    return "best_effort"


class ClipboardSnapshotError(RuntimeError):
    def __init__(
        self, formats: Iterable[int], *, format_details: tuple[dict[str, Any], ...] = (),
        owner_pid: int | None = None, owner_hwnd: int | None = None,
    ):
        self.formats: tuple[int, ...] = tuple(formats)
        self.format_details: tuple[dict[str, Any], ...] = format_details or tuple(
            _format_detail(fmt, _STANDARD_FORMAT_NAMES.get(fmt), "unsupported") for fmt in self.formats
        )
        self.owner_pid: int | None = owner_pid
        self.owner_hwnd: int | None = owner_hwnd
        labels = ", ".join(
            f"{detail['format_id']}({detail['name']})" if detail["name"] else str(detail["format_id"])
            for detail in self.format_details
        )
        super().__init__(f"无法完整保存剪贴板格式: {labels}")


class ClipboardBusyError(OSError):
    """Windows kept the clipboard locked through the open timeout."""


@dataclass
class ClipboardTransaction:
    mode: str
    timeout: float | None
    initial_sequence: int | None = None
    expected_sequence: int | None = None
    touched: bool = False
    guard_changes: bool = False
    copy_owner_pid: int | None = None
    _observed_sequence: int | None = field(default=None, init=False, repr=False)

    def mark_current_sequence(self) -> None:
        """Accept the sequence of the clipboard data just read, or sample it now."""
        if is_windows():
            sequence = self._observed_sequence
            if sequence is None:
                _, user32 = _win32_modules()
                sequence = user32.GetClipboardSequenceNumber()
            _record_sequence(sequence)

    def require_unchanged(self, user32=None) -> None:
        if self.guard_changes and is_windows():
            if user32 is None:
                _, user32 = _win32_modules()
            expected = self.expected_sequence if self.touched else self.initial_sequence
            if user32.GetClipboardSequenceNumber() != expected:
                raise ClipboardBusyError("图片预取期间剪贴板已被其他程序更新")


@dataclass
class _ClipboardSnapshot:
    buffers: dict[int, bytes]
    sequence: int
    format_details: tuple[dict[str, Any], ...]
    owner_pid: int | None
    owner_hwnd: int | None


def _record_sequence(sequence: int) -> None:
    # A nested write (including a nested restore) also belongs to its parents.
    for tx in getattr(_active_transactions, "stack", ()):
        tx.expected_sequence = sequence
        tx.touched = True
        tx._observed_sequence = None


def is_windows() -> bool:
    return os.name == "nt"


def _win32_modules():
    """返回声明了 64 位安全原型的 kernel32/user32。

    不设置 argtypes/restype 时，ctypes 会把句柄按 32 位整数转换；
    64 位系统上 GlobalAlloc 返回的句柄一旦超过 32 位就会溢出。
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    user32.GetClipboardFormatNameW.argtypes = [wintypes.UINT, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClipboardFormatNameW.restype = ctypes.c_int
    if hasattr(user32, "GetClipboardOwner"):
        user32.GetClipboardOwner.argtypes = []
        user32.GetClipboardOwner.restype = wintypes.HWND
    if hasattr(user32, "GetWindowThreadProcessId"):
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    return kernel32, user32


@contextmanager
def clipboard_transaction(
    *, preserve: bool = False, mode: str | None = None, timeout: float | None = None,
    guard_changes: bool = False, copy_owner_pid: int | None = None,
) -> Iterator[ClipboardTransaction]:
    """Serialize clipboard operations and optionally protect existing clipboard data."""
    with _clipboard_lock:
        stack = getattr(_active_transactions, "stack", None)
        if stack is None:
            stack = _active_transactions.stack = []
        if timeout is None and stack:
            timeout = stack[-1].timeout
        tx = ClipboardTransaction(resolve_preserve_mode(mode) if preserve else "off", timeout,
                                  guard_changes=guard_changes, copy_owner_pid=copy_owner_pid)
        snapshot = None
        # A guarded copy needs a baseline even when no clipboard data is backed up.
        if guard_changes and is_windows():
            _, user32 = _win32_modules()
            tx.initial_sequence = user32.GetClipboardSequenceNumber()
        if tx.mode != "off" and is_windows():
            try:
                snapshot = _snapshot_clipboard(timeout=timeout)
            except OSError as exc:
                if tx.mode == "strict" or (guard_changes and isinstance(exc, ClipboardBusyError)):
                    raise
                wxlog.exception("无法读取剪贴板快照，继续执行事务",
                                extra={"event": "wechat.clipboard.snapshot_failed"})
            if snapshot is not None:
                tx.initial_sequence = snapshot.sequence
                missing = tuple(
                    detail for detail in snapshot.format_details if detail["reason"] != "synthesized_covered"
                )
                if missing:
                    error = ClipboardSnapshotError(
                        (detail["format_id"] for detail in missing), format_details=missing,
                        owner_pid=snapshot.owner_pid, owner_hwnd=snapshot.owner_hwnd,
                    )
                    if tx.mode == "strict":
                        raise error
                    wxlog.warning("%s，继续执行事务并恢复已保存格式", error,
                                  extra={"event": "wechat.clipboard.snapshot_partial", "format_details": missing,
                                         "owner_pid": snapshot.owner_pid, "owner_hwnd": snapshot.owner_hwnd})
        stack.append(tx)
        try:
            yield tx
        finally:
            stack.pop()
            if snapshot is not None:
                try:
                    _restore_clipboard(tx, snapshot)
                except Exception:
                    with suppress(Exception):
                        wxlog.exception("恢复剪贴板快照失败",
                                        extra={"event": "wechat.clipboard.restore_failed",
                                               "initial_sequence": tx.initial_sequence,
                                               "expected_sequence": tx.expected_sequence,
                                               "owner_pid": snapshot.owner_pid, "owner_hwnd": snapshot.owner_hwnd})


@contextmanager
def open_clipboard(user32=None, *, owner=None, timeout: float | None = None):
    """Close the clipboard on every path after a successful OpenClipboard."""
    if user32 is None:
        _, user32 = _win32_modules()
    if timeout is None:
        stack = getattr(_active_transactions, "stack", ())
        timeout = stack[-1].timeout if stack else None
    if timeout is None:
        timeout = WxParam.CLIPBOARD_OPEN_TIMEOUT_SEC
    with _clipboard_lock:
        deadline = time.monotonic() + timeout
        delay = 0.005
        while not user32.OpenClipboard(owner):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ClipboardBusyError("OpenClipboard 失败")
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.02)
        operation_error = None
        try:
            yield user32
        except BaseException as exc:
            operation_error = exc
            raise
        finally:
            if not user32.CloseClipboard():
                if operation_error is None:
                    raise OSError("CloseClipboard 失败")
                operation_error.add_note("CloseClipboard 失败")


@contextmanager
def _clipboard_owner(user32):
    # EmptyClipboard needs a real owner HWND before SetClipboardData can succeed.
    hwnd = user32.CreateWindowExW(0, "Static", "", 0, 0, 0, 0, 0, None, None, None, None)
    if not hwnd:
        raise OSError("CreateWindowExW 剪贴板窗口创建失败")
    try:
        yield hwnd
    finally:
        user32.DestroyWindow(hwnd)


class _SnapshotOversizeError(OSError):
    pass


def _buffer_read_error(operation, fmt):
    error = OSError(f"{operation} 失败: {fmt}")
    error.winerror = ctypes.get_last_error() or None
    return error


def _read_buffer(kernel32, user32, fmt, *, max_bytes=None):
    ctypes.set_last_error(0)
    handle = user32.GetClipboardData(fmt)
    if not handle:
        raise _buffer_read_error("GetClipboardData", fmt)
    ctypes.set_last_error(0)
    size = kernel32.GlobalSize(handle)
    if not size:
        raise _buffer_read_error("GlobalSize", fmt)
    if max_bytes is not None and size > max_bytes:
        raise _SnapshotOversizeError(f"剪贴板格式 {fmt} 超出快照剩余空间")
    ctypes.set_last_error(0)
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        raise _buffer_read_error("GlobalLock", fmt)
    try:
        return ctypes.string_at(ptr, size)
    finally:
        kernel32.GlobalUnlock(handle)


def _clipboard_owner_info(user32):
    get_owner = getattr(user32, "GetClipboardOwner", None)
    hwnd = (get_owner() or None) if get_owner is not None else None
    get_pid = getattr(user32, "GetWindowThreadProcessId", None)
    pid = wintypes.DWORD()
    if hwnd and get_pid is not None:
        get_pid(hwnd, ctypes.byref(pid))
    return pid.value or None, hwnd


def _format_name(user32, fmt):
    if 0xC000 <= fmt <= 0xFFFF:
        name = ctypes.create_unicode_buffer(256)
        if user32.GetClipboardFormatNameW(fmt, name, len(name)):
            return name.value
    return _STANDARD_FORMAT_NAMES.get(fmt)


def _format_detail(fmt, name, reason, winerror=None):
    return {"format_id": fmt, "name": name, "reason": reason, "winerror": winerror}


def _snapshot_clipboard(*, timeout: float | None = None) -> _ClipboardSnapshot:
    kernel32, user32 = _win32_modules()
    buffers = {}
    skipped = {}
    remaining = WxParam.CLIPBOARD_MAX_SNAPSHOT_BYTES

    def save_buffer(fmt):
        nonlocal remaining
        data = _read_buffer(kernel32, user32, fmt, max_bytes=remaining)
        buffers[fmt] = data
        remaining -= len(data)

    with open_clipboard(user32, timeout=timeout):
        owner_pid, owner_hwnd = _clipboard_owner_info(user32)
        fmt = 0
        while True:
            ctypes.set_last_error(0)
            fmt = user32.EnumClipboardFormats(fmt)
            if not fmt:
                if ctypes.get_last_error():
                    raise OSError("EnumClipboardFormats 失败")
                break
            name = _format_name(user32, fmt)
            if name in _OLE_INTERNAL_FORMAT_NAMES:
                skipped[fmt] = _format_detail(fmt, name, "ole_internal")
            elif fmt in _BUFFER_FORMATS or name in _BUFFER_FORMAT_NAMES:
                try:
                    save_buffer(fmt)
                except _SnapshotOversizeError:
                    skipped[fmt] = _format_detail(fmt, name, "oversize")
                except OSError as exc:
                    skipped[fmt] = _format_detail(fmt, name, "read_error", getattr(exc, "winerror", None))
            else:
                skipped[fmt] = _format_detail(fmt, name, "unsupported")

        if CF_BITMAP in skipped and CF_DIBV5 not in buffers and CF_DIB not in buffers:
            errors = []
            for fmt in (CF_DIBV5, CF_DIB):
                try:
                    save_buffer(fmt)
                except OSError as exc:
                    errors.append(exc)
                else:
                    skipped.pop(fmt, None)
                    break
            else:
                detail = skipped[CF_BITMAP]
                if any(isinstance(exc, _SnapshotOversizeError) for exc in errors):
                    detail["reason"] = "oversize"
                else:
                    detail["reason"] = "read_error"
                    detail["winerror"] = getattr(errors[-1], "winerror", None)
        if CF_DIBV5 in buffers or CF_DIB in buffers:
            for fmt in (CF_BITMAP, CF_PALETTE):
                if fmt in skipped:
                    skipped[fmt]["reason"] = "synthesized_covered"
        if CF_UNICODETEXT in buffers:
            for fmt in (CF_TEXT, CF_OEMTEXT):
                if fmt in skipped and skipped[fmt]["reason"] == "read_error":
                    skipped[fmt]["reason"] = "synthesized_covered"
        sequence = user32.GetClipboardSequenceNumber()
    return _ClipboardSnapshot(buffers, sequence, tuple(skipped.values()), owner_pid, owner_hwnd)


@contextmanager
def _allocated_buffer(kernel32, data):
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        raise OSError("GlobalAlloc 失败")
    ownership = [handle]
    try:
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise OSError("GlobalLock 失败")
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        yield ownership
    finally:
        if ownership[0] is not None:
            kernel32.GlobalFree(handle)


@contextmanager
def _staged_buffers(kernel32, formats):
    # Allocate every buffer before clearing the existing clipboard contents.
    with ExitStack() as resources:
        yield {
            fmt: resources.enter_context(_allocated_buffer(kernel32, data))
            for fmt, data in formats.items()
        }


def _write_buffers(user32, buffers):
    if not user32.EmptyClipboard():
        raise OSError("EmptyClipboard 失败")
    try:
        for fmt, ownership in buffers.items():
            if not user32.SetClipboardData(fmt, ownership[0]):
                raise OSError(f"SetClipboardData 失败: {fmt}")
            ownership[0] = None  # Windows now owns this HGLOBAL.
    finally:
        if getattr(_active_transactions, "stack", ()):
            _record_sequence(user32.GetClipboardSequenceNumber())


def _replace_clipboard(formats):
    kernel32, user32 = _win32_modules()
    with _staged_buffers(kernel32, formats) as buffers, _clipboard_owner(user32) as hwnd:
        with open_clipboard(user32, owner=hwnd):
            _write_buffers(user32, buffers)


def _restore_clipboard(tx: ClipboardTransaction, snapshot: _ClipboardSnapshot) -> None:
    kernel32, user32 = _win32_modules()
    with _staged_buffers(kernel32, snapshot.buffers) as buffers, _clipboard_owner(user32) as hwnd:
        with open_clipboard(user32, owner=hwnd, timeout=tx.timeout):
            current_seq = user32.GetClipboardSequenceNumber()
            if current_seq == tx.initial_sequence or (tx.guard_changes and not tx.touched):
                return
            if tx.expected_sequence is None or current_seq == tx.expected_sequence:
                _write_buffers(user32, buffers)
                return
            owner_pid, owner_hwnd = _clipboard_owner_info(user32)
    wxlog.warning("剪贴板序列号已变化，保留外部写入的内容",
                  extra={"event": "wechat.clipboard.restore_skipped", "initial_sequence": tx.initial_sequence,
                         "expected_sequence": tx.expected_sequence, "current_sequence": current_seq,
                         "owner_pid": owner_pid, "owner_hwnd": owner_hwnd})


def _observe_sequence(user32) -> None:
    # Only the caller can decide that the observed data matches the copy action.
    stack = getattr(_active_transactions, "stack", ())
    if stack:
        stack[-1]._observed_sequence = user32.GetClipboardSequenceNumber()


def set_text(text: str) -> None:
    """设置文本到剪贴板。"""
    if not is_windows():
        raise RuntimeError("剪贴板功能只能在 Windows 上使用")
    _set_cf_unicodetext(text)


def get_text() -> str:
    if not is_windows():
        raise RuntimeError("剪贴板功能只能在 Windows 上使用")
    kernel32, user32 = _win32_modules()
    try:
        with open_clipboard(user32):
            data = _read_buffer(kernel32, user32, CF_UNICODETEXT)
            _observe_sequence(user32)
    except OSError:
        return ""
    return data.decode("utf-16-le", errors="replace").split("\x00", 1)[0]


def clear() -> bool:
    """清空剪贴板，Windows 调用失败时抛出异常。"""
    if not is_windows():
        return False
    with open_clipboard() as user32:
        _write_buffers(user32, {})
    return True


def read_files() -> list[str]:
    """读取剪贴板 CF_HDROP 中的文件路径列表。"""
    if not is_windows():
        raise RuntimeError("剪贴板文件功能只能在 Windows 上使用")
    kernel32, user32 = _win32_modules()
    stack = getattr(_active_transactions, "stack", ())
    guarded = stack[-1] if stack and stack[-1].guard_changes else None
    try:
        with open_clipboard(user32):
            if guarded is not None:
                expected = guarded.expected_sequence if guarded.touched else guarded.initial_sequence
                if user32.GetClipboardSequenceNumber() == expected:
                    return []
                owner_pid, _ = _clipboard_owner_info(user32)
                if owner_pid != guarded.copy_owner_pid:
                    raise ClipboardBusyError("剪贴板文件来自其他程序")
            try:
                data = _read_buffer(kernel32, user32, CF_HDROP)
            except OSError:
                if guarded is not None:
                    _observe_sequence(user32)
                    guarded.mark_current_sequence()
                return []
            _observe_sequence(user32)
    except ClipboardBusyError:
        if guarded is not None:
            raise
        return []
    except OSError:
        return []
    if len(data) <= 20:
        return []
    offset, _, _, _, wide = struct.unpack_from("<IiiII", data)
    if not 20 <= offset < len(data):
        return []
    encoding = "utf-16-le" if wide else "mbcs"
    text = data[offset:].decode(encoding, errors="ignore")
    return [part for part in text.split("\x00") if part.strip()]


def set_files(paths) -> None:
    """把文件路径列表放入剪贴板 CF_HDROP 格式。"""
    if not is_windows():
        raise RuntimeError("剪贴板文件功能只能在 Windows 上使用")
    if isinstance(paths, (str, Path)):
        paths = [paths]
    if not paths:
        raise ValueError("文件路径列表不能为空")
    normalized = [str(Path(path).resolve()) for path in paths]
    wide_paths = "\x00".join(normalized) + "\x00\x00"
    payload = struct.pack("<IiiII", 20, 0, 0, 0, 1) + wide_paths.encode("utf-16-le")
    _replace_clipboard({CF_HDROP: payload})


def _set_cf_unicodetext(text: str) -> None:
    _replace_clipboard({CF_UNICODETEXT: text.encode("utf-16-le") + b"\x00\x00"})
