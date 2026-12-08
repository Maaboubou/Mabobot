"""微信个人资料卡与字段解析。"""

from __future__ import annotations

import time
from typing import Any

from mabowx.core import uia, win32
from mabowx.core.locks import check_emergency_stop, deadline_after, poll_wait

from ..base import BaseUIWnd
from .popup_base import DIALOG_CLASSES, PopupWindow, _resolve_popup_pid, matches_popup, popup_roots, wait_popup_closed


_PROFILE_LABEL_MAP = {
    "微信号": "wxid",
    "地区": "region",
    "签名": "signature",
    "个性签名": "signature",
    "昵称": "nickname",
    "wechat id": "wxid",
    "region": "region",
    "signature": "signature",
    "nickname": "nickname",
}


def extract_profile_info(items: list[dict[str, Any]]) -> dict[str, str]:
    """从 ProfileWnd 的文本控件列表里提取结构化个人信息。

    ``items`` 每项需包含 ``name`` / ``automation_id`` / ``rect``；
    纯函数，便于 Linux 侧单测。
    """
    result: dict[str, str] = {}
    texts: list[dict[str, Any]] = []
    for item in items:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        aid = str(item.get("aid") or item.get("automation_id") or "")
        rect = item.get("rect") or [0, 0, 0, 0]
        entry = {"name": name, "aid": aid, "rect": [int(v) for v in rect]}
        texts.append(entry)
        if aid.endswith("display_name_text"):
            result["nickname"] = name
            result["display_name"] = name

    # 资料卡是“左侧标签 + 同行右侧值”布局；UIA 的 AutomationId 不含
    # 微信号/地区等语义，因此按垂直中心和左右位置配对。
    for key in texts:
        label = key["name"].rstrip("：").rstrip(":").strip()
        target = _PROFILE_LABEL_MAP.get(label.casefold())
        if not target:
            continue
        k_left, k_top, k_right, k_bottom = key["rect"]
        key_center_y = (k_top + k_bottom) / 2
        best = None
        for value in texts:
            if value is key:
                continue
            v_left, v_top, v_right, v_bottom = value["rect"]
            value_center_y = (v_top + v_bottom) / 2
            if abs(value_center_y - key_center_y) > max(24.0, (k_bottom - k_top) * 0.75):
                continue
            if v_left < k_right - 12:
                continue
            if best is None or v_left < best["rect"][0]:
                best = value
        if best is not None:
            result[target] = best["name"]
    return result


class ProfileWnd(PopupWindow):
    """个人资料卡窗口（用于 sender_info 等）。

    微信 4.1.12 实测：点击群消息头像后出现的是
    ``WindowControl Name=Weixin ClassName=mmui::ProfileUniquePop``。
    """

    _ui_cls_name = "mmui::ProfileUniquePop"

    def __init__(self, parent: BaseUIWnd | None = None, timeout: float = 3.0) -> None:
        self.root = parent
        self.parent = parent
        self._target_pid = _resolve_popup_pid(parent, None, getattr(parent, "HWND", None))
        self.control = self._find(timeout)

    def _find(self, timeout: float):
        for root in popup_roots(self.parent):
            control = uia.find_descendant(
                root.control,
                class_name=self._ui_cls_name,
                timeout=min(timeout, 1.0),
            )
            if matches_popup(control, self._target_pid):
                return control
        if self._target_pid is None:
            return uia.find_top_level_control(self._ui_cls_name, timeout=timeout)
        deadline = deadline_after(timeout if timeout > 0 else 0.15)
        while time.monotonic() < deadline:
            controls = uia.find_top_level_controls(
                self._ui_cls_name, pid=self._target_pid, max_results=1, deadline=deadline,
            )
            if controls:
                return controls[0]
            if timeout <= 0:
                break
            poll_wait(deadline)
        return None

    @property
    def info(self) -> dict[str, str]:
        if self.control is None or not self.exists():
            return {}
        items: list[dict[str, Any]] = []
        for control in uia.find_controls(
            self.control,
            control_type="TextControl",
            max_results=120,
        ):
            try:
                name = str(control.Name or "").strip()
                if not name:
                    continue
                rect = control.BoundingRectangle
                items.append(
                    {
                        "name": name,
                        "aid": str(control.AutomationId or ""),
                        "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                    }
                )
            except Exception:
                continue
        return extract_profile_info(items)

    def close(self) -> bool:
        control = self.control
        if control is None or not self.exists():
            return True
        hwnd = int(control.NativeWindowHandle or 0)
        if not hwnd or not self._target_pid or not matches_popup(
            control, self._target_pid, classes=(self._ui_cls_name,),
        ):
            return False
        top = control.GetTopLevelControl()
        if int(top.NativeWindowHandle or 0) != hwnd or hwnd == getattr(self.parent, "HWND", None):
            return False
        if self._close_hwnd(hwnd, (self._ui_cls_name, *DIALOG_CLASSES)):
            return True
        if win32.get_foreground_window() == hwnd:
            check_emergency_stop()
            control.SendKeys("{Esc}", waitTime=0.2)
            return wait_popup_closed(hwnd)
        return False
