"""Invoke WeChat's own tray action when its Qt window is hidden internally."""

from __future__ import annotations

import time

from mabowx.core.locks import EmergencyStopError, check_emergency_stop, deadline_after, poll_wait
from . import uia


def _shell_controls(deadline):
    import win32gui

    for class_name in (
        "Shell_TrayWnd",
        "NotifyIconOverflowWindow",
        "TopLevelWindowForOverflowXamlIsland",
    ):
        hwnd = win32gui.FindWindow(class_name, None)
        if hwnd and win32gui.IsWindowVisible(hwnd):
            yield from uia.iter_descendants(uia.control_from_handle(hwnd), max_nodes=400, max_depth=12, deadline=deadline)


def _find_buttons(deadline):
    icons, expanders = [], []
    for control in _shell_controls(deadline):
        try:
            if control.ControlTypeName != "ButtonControl":
                continue
            name = str(control.Name or "").strip()
            auto_id = str(control.AutomationId or "")
            class_name = str(control.ClassName or "")
            # Exclude pinned taskbar buttons: only notification-area icons count.
            if name in {"微信", "Weixin", "WeChat"} and (
                auto_id == "NotifyItemIcon" or class_name == "ToolbarWindow32"
            ):
                icons.append(control)
            elif auto_id == "Chevron" or name in {
                "显示隐藏的图标", "显示隐藏图标", "Show hidden icons"
            }:
                expanders.append(control)
        except Exception:
            continue
    return icons, expanders


def invoke_wechat_tray(*, deadline=None) -> bool:
    """Request tray activation without global hotkeys or moving the pointer.

    Success means Invoke was accepted; the caller must verify its own main
    window's UIA tree. Ambiguous icons are never selected arbitrarily.
    """
    deadline = deadline_after(1.0, deadline)
    expander = None
    try:
        icons, expanders = _find_buttons(deadline)
        if not icons and len(expanders) == 1:
            expander = expanders[0]
            check_emergency_stop()
            expander.GetInvokePattern().Invoke()
            while time.monotonic() < deadline:
                icons, _ = _find_buttons(deadline)
                if icons:
                    break
                poll_wait(deadline)
        if len(icons) != 1 or time.monotonic() >= deadline:
            return False
        check_emergency_stop()
        icons[0].GetInvokePattern().Invoke()
        return True
    except EmergencyStopError:
        raise
    except Exception:
        return False
    finally:
        # Only collapse an overflow we opened, and only if it is still expanded.
        if expander is not None:
            try:
                pattern = expander.GetExpandCollapsePattern()
                if pattern.ExpandCollapseState == 1:
                    check_emergency_stop()
                    pattern.Collapse()
            except Exception:
                pass
