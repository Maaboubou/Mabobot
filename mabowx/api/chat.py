"""Chat 公开对象。"""

from __future__ import annotations

from contextvars import ContextVar
import time

from mabowx.core.locks import EmergencyStopError, deadline_after, uilock, ui_transaction
from mabowx.core.win32 import get_window_geometry, restore_window_no_activate
from mabowx.core.window_health import is_usable_window_rect
from mabowx.listener import _embedded_browser_is_foreground
from mabowx.logger import wxlog
from mabowx.ui.chatbox_parts.attachment_receipt import result as attachment_result
from mabowx.param import WxParam, WxResponse
from mabowx.ui.main import WeChatSubWnd


_callback_chat_info = ContextVar("callback_chat_info", default=None)


class Chat:
    """一个聊天窗口的公开操作对象。

    M2 只实现窗口级能力；消息发送与读取将在 M3/M4 开放。
    """

    def __init__(self, core: WeChatSubWnd | None = None) -> None:
        # Do not use truthiness here: ``WeChatSubWnd.__bool__`` performs a live
        # UIA/Win32 probe. A freshly detached window can need a short moment to
        # become queryable; replacing that valid wrapper with an empty one makes
        # the caller lose the HWND permanently and later report an open timeout.
        self.core = core if core is not None else WeChatSubWnd(None)
        self.who = self.core.who
        if self.core.exists():
            try:
                self.core.get_chatbox().prime_message_cache()
            except Exception:
                pass

    def __repr__(self) -> str:
        return f"<mabowx Chat({self.who!r}) exists={self.core.exists()}>"

    def __bool__(self) -> bool:
        return self.core.exists()

    @uilock
    def Show(self) -> None:
        self.core.show()

    @property
    def ChatBox(self):
        """Mabobot 兼容：返回本窗口的 ChatBox 操作对象。"""
        return self.core.get_chatbox()

    @property
    def _api(self):
        """Mabobot 兼容：部分版本通过 ``chat._api.ChatBox`` 访问。"""
        return self

    def ChatInfo(self) -> dict[str, object]:
        snapshot = _callback_chat_info.get()
        if snapshot is not None and snapshot[0] is self:
            return snapshot[1].copy()
        with ui_transaction(operation="Chat.ChatInfo"):
            return self.core.chat_info()

    @uilock
    def Close(self) -> None:
        self.core.close()

    def _not_ready(self, feature: str) -> None:
        raise NotImplementedError(f"{feature} 将在后续里程碑实现")

    @uilock(budget=WxParam.OUTBOUND_TIMEOUT)
    def SendMsg(
        self,
        msg: str,
        who: str | None = None,
        clear: bool = True,
        at: str | list[str] | None = None,
        exact: bool = False,
        *, deadline: float | None = None,
    ):
        """向当前独立聊天窗口发送文本消息；who 参数在子窗口模式下无效。"""
        if time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时")
        if not msg:
            return WxResponse.failure("消息内容不能为空")
        if not self.core.exists():
            return WxResponse.failure("聊天窗口不存在")
        return self.core.get_chatbox().send_text(msg=msg, clear=clear, at=at, deadline=deadline)

    @uilock
    def GetMyGroupNickname(self) -> str:
        """只读返回当前账号在本群的昵称。"""
        if not self.core.exists():
            raise RuntimeError("聊天窗口不存在")
        info = self.ChatInfo()
        expected_name = str(self.who or "").strip()
        actual_name = str(info.get("chat_name") or "").strip()
        actual_type = str(info.get("chat_type") or "").lower()
        if not expected_name or actual_name != expected_name or actual_type != "group":
            raise RuntimeError(
                "群聊窗口身份校验失败："
                f"期望={expected_name!r}，实际={actual_name!r}，类型={actual_type!r}"
            )
        return self.core.get_chatbox().get_group_my_nickname()

    def SendFiles(
        self, filepath, who: str | None = None, exact: bool = False,
        *, require_photo_merge: bool = False, deadline: float | None = None,
    ):
        """向当前独立聊天窗口发送一个或多个文件。"""
        filepaths = list(filepath) if isinstance(filepath, (list, tuple)) else [filepath]
        route_end = deadline_after(WxParam.OUTBOUND_TIMEOUT, deadline)
        try:
            with ui_transaction(deadline=route_end):
                if time.monotonic() >= route_end or not filepaths:
                    return attachment_result("failed", code="send_failed", message="文件列表为空或准备超时")
                if not self.core.exists():
                    return attachment_result("failed", code="send_failed", message="聊天窗口不存在")
                box = self.core.get_chatbox()
                generation = box._control_generation(route_end)
        except EmergencyStopError:
            raise
        except Exception as exc:
            return attachment_result("failed", code="send_failed", message=str(exc))
        return box.send_files(filepaths, require_photo_merge=require_photo_merge, deadline=deadline,
                              expected_generation=generation)

    @uilock
    def GetAllMessage(self):
        if not self.core.exists():
            return []
        return self.core.get_chatbox().get_all_messages()

    def GetNewMessage(self):
        if not getattr(self.core, "poll_exists", self.core.exists)():
            return []
        return self._read_new_messages()

    def _read_new_messages(self):
        return self.core.get_chatbox().get_new_messages(
            ensure_visible_for_delivery=self._ensure_visible_for_delivery,
        )

    def _ensure_visible_for_delivery(self, candidate_changed: bool) -> tuple[bool, bool]:
        """Return whether delivery can proceed and whether the viewport was restored."""
        hwnd = self.core.HWND
        geometry = get_window_geometry(hwnd)
        if geometry["iconic"]:
            normal = geometry["normal_rect"]
            if not candidate_changed or not is_usable_window_rect(normal) or _embedded_browser_is_foreground():
                return False, False
            with ui_transaction(operation="restore_minimized_window"):
                if (self.core.HWND != hwnd or _embedded_browser_is_foreground()
                        or not getattr(self.core, "poll_exists", self.core.exists)()):
                    return False, False
                current = get_window_geometry(hwnd)
                if current["iconic"] and (
                    not is_usable_window_rect(current["normal_rect"])
                    or not restore_window_no_activate(hwnd, current["normal_rect"])
                ):
                    return False, False
                after = get_window_geometry(hwnd)
            return (self.core.HWND == hwnd and after["visible"] and not after["iconic"]
                    and is_usable_window_rect(after["window_rect"])
                    and not _embedded_browser_is_foreground()), True
        if getattr(getattr(self.core, "_chatbox", None), "_last_anchor_missing", False) and _embedded_browser_is_foreground():
            return False, False
        if not geometry["visible"] or not is_usable_window_rect(geometry["window_rect"]):
            wxlog.debug(f"监听窗口视口不可用，暂缓消息交付: chat={self.who!r} hwnd={hwnd}")
            return False, False
        return True, False

    def GetHistoryMessage(
        self,
        n: int,
        callback=None,
        interval: float = 0.2,
        speed: int = 1,
        goback: bool = True,
        timeout: float | None = None,
    ) -> list:
        if not self.core.exists():
            return []
        return self.core.get_chatbox().get_history_messages(
            n=n,
            callback=callback,
            interval=interval,
            speed=speed,
            goback=goback,
            timeout=timeout,
        )
