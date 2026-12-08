"""COM apartment lifetime for threads that use UI Automation."""

from __future__ import annotations

import sys
import threading
import weakref
from contextlib import contextmanager

_pythoncom = None
if sys.platform == "win32":
    try:
        import pythoncom as _pythoncom
    except ImportError:
        pass

_apartment = threading.local()
_RPC_E_CHANGED_MODE = 0x80010106


def _initialize():
    if _pythoncom is None:
        return None
    try:
        _pythoncom.CoInitializeEx(_pythoncom.COINIT_MULTITHREADED)
    except _pythoncom.com_error as exc:
        # The caller already owns an apartment of a different type.
        if (exc.hresult & 0xFFFFFFFF) != _RPC_E_CHANGED_MODE:
            raise
        return None
    return _pythoncom.CoUninitialize


def release_thread_locals_on_exit(storage):
    """Drop a worker's cached UIA references while its apartment is active."""
    caches = getattr(_apartment, "caches", None)
    if caches is not None:
        caches.add(storage)


@contextmanager
def com_apartment():
    """Initialize once per thread and balance only successful initialization."""
    depth = getattr(_apartment, "depth", 0)
    uninitialize = _initialize() if depth == 0 else None
    if depth == 0:
        _apartment.caches = weakref.WeakSet()
    _apartment.depth = depth + 1
    try:
        yield
    finally:
        _apartment.depth = depth
        if depth == 0:
            try:
                for storage in _apartment.caches:
                    storage.__dict__.clear()
            finally:
                del _apartment.caches
                if uninitialize is not None:
                    uninitialize()
