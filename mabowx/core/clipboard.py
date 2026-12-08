"""Windows 剪贴板辅助。"""

from __future__ import annotations

import ctypes
import os
import struct
import threading
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path

CF_UNICODETEXT = 13
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002
# These formats store a relocatable byte buffer. GDI handles, OLE objects and
# arbitrary registered formats must never be copied with GlobalLock.
_BUFFER_FORMATS = {1, 4, 7, 8, CF_UNICODETEXT, CF_HDROP, 16, 17}
_BUFFER_FORMAT_NAMES = {"HTML Format", "Rich Text Format", "PNG"}
_clipboard_lock = threading.RLock()


class ClipboardSnapshotError(RuntimeError):
    def __init__(self, formats):
        self.formats = tuple(formats)
        super().__init__(f"无法完整保存剪贴板格式: {self.formats}")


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
def clipboard_transaction(*, preserve: bool = False):
    """Serialize mabowx clipboard operations, optionally preserving all formats."""
    with _clipboard_lock:
        if not preserve or not is_windows():
            yield
            return
        original, sequence = _snapshot_clipboard()
        try:
            yield
        finally:
            _, user32 = _win32_modules()
            if user32.GetClipboardSequenceNumber() != sequence:
                _replace_clipboard(original)


@contextmanager
def open_clipboard(user32=None, *, owner=None):
    """Close the clipboard on every path after a successful OpenClipboard."""
    if user32 is None:
        _, user32 = _win32_modules()
    with _clipboard_lock:
        deadline = time.monotonic() + 0.2
        while not user32.OpenClipboard(owner):
            if time.monotonic() >= deadline:
                raise OSError("OpenClipboard 失败")
            time.sleep(0.01)
        try:
            yield user32
        finally:
            if not user32.CloseClipboard():
                raise OSError("CloseClipboard 失败")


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


def _read_buffer(kernel32, user32, fmt):
    handle = user32.GetClipboardData(fmt)
    if not handle:
        raise OSError(f"GetClipboardData 失败: {fmt}")
    size = kernel32.GlobalSize(handle)
    ptr = kernel32.GlobalLock(handle) if size else None
    if not ptr:
        raise OSError(f"GlobalLock 失败: {fmt}")
    try:
        return ctypes.string_at(ptr, size)
    finally:
        kernel32.GlobalUnlock(handle)


def _snapshot_clipboard():
    kernel32, user32 = _win32_modules()
    formats = {}
    unavailable = []
    with open_clipboard(user32):
        fmt = 0
        while True:
            ctypes.set_last_error(0)
            fmt = user32.EnumClipboardFormats(fmt)
            if not fmt:
                if ctypes.get_last_error():
                    raise OSError("EnumClipboardFormats 失败")
                break
            if fmt not in _BUFFER_FORMATS:
                name = ctypes.create_unicode_buffer(256)
                if not user32.GetClipboardFormatNameW(fmt, name, len(name)) or name.value not in _BUFFER_FORMAT_NAMES:
                    unavailable.append(fmt)
                    continue
            try:
                formats[fmt] = _read_buffer(kernel32, user32, fmt)
            except OSError:
                unavailable.append(fmt)
        sequence = user32.GetClipboardSequenceNumber()
    if unavailable:
        raise ClipboardSnapshotError(unavailable)
    return formats, sequence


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


def _replace_clipboard(formats):
    kernel32, user32 = _win32_modules()
    with clipboard_transaction(), ExitStack() as resources:
        # Stage memory before replacing any original data.
        buffers = {
            fmt: resources.enter_context(_allocated_buffer(kernel32, data))
            for fmt, data in formats.items()
        }
        with _clipboard_owner(user32) as hwnd, open_clipboard(user32, owner=hwnd):
            if not user32.EmptyClipboard():
                raise OSError("EmptyClipboard 失败")
            for fmt, ownership in buffers.items():
                if not user32.SetClipboardData(fmt, ownership[0]):
                    raise OSError(f"SetClipboardData 失败: {fmt}")
                ownership[0] = None  # Windows now owns this HGLOBAL.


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
    except OSError:
        return ""
    return data.decode("utf-16-le", errors="replace").split("\x00", 1)[0]


def clear() -> bool:
    """清空剪贴板，Windows 调用失败时抛出异常。"""
    if not is_windows():
        return False
    with open_clipboard() as user32:
        if not user32.EmptyClipboard():
            raise OSError("EmptyClipboard 失败")
    return True


def read_files() -> list[str]:
    """读取剪贴板 CF_HDROP 中的文件路径列表。"""
    if not is_windows():
        raise RuntimeError("剪贴板文件功能只能在 Windows 上使用")
    kernel32, user32 = _win32_modules()
    try:
        with open_clipboard(user32):
            data = _read_buffer(kernel32, user32, CF_HDROP)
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
