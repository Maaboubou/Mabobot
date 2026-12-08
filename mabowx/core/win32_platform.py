"""Platform checks and lazy loading for native Win32 APIs."""

import os
import sys


def is_windows() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def _require_win32():
    if not is_windows():
        raise RuntimeError("mabowx Win32 功能只能在 Windows 上使用")
    import win32api  # noqa: F401
    import win32con  # noqa: F401
    import win32gui  # noqa: F401
    import win32process  # noqa: F401

    return win32api, win32con, win32gui, win32process
