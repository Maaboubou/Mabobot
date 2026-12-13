"""mabowx 公开 API。"""

from __future__ import annotations

import threading
import time
from contextlib import ExitStack
from typing import Any

from mabowx.core.com import com_apartment
from mabowx.core.locks import EmergencyStopError, UITransactionTimeout, deadline_after, ui_transaction, uilock
from mabowx.listener import ListenerManager
from mabowx.listener_monitor import ListenerWindowMonitor
from mabowx.logger import wxlog
from mabowx.ui.chatbox_parts.attachment_receipt import preparation_failure, result as attachment_result
from mabowx.param import WxParam, WxResponse
from mabowx.ui.main import WeChatLoginWnd, WeChatMainWnd


from .listen_registry import _ListenRegistryMixin


class WeChat(_ListenRegistryMixin):
    """微信主对象。

    V1 当前里程碑只实现 A 类基础能力；B/C/D/E/F/G 将在后续里程碑逐步开放。
    """

    def __init__(
        self,
        nickname: str | None = None,
        debug: bool = False,
        resize: bool = True,
        version: str = "微信",
        **kwargs: Any,
    ) -> None:
        wxlog.set_debug(debug)
        self.nickname = nickname
        self.debug = debug
        self.version_name = version
        self.myinfo: dict[str, str] | None = None
        self.listener_manager = ListenerManager()
        # ``listen`` 是稳定的公开字典，同时有后台同步线程读取。
        # 内部的增删/补注册必须原子化，避免 RemoveListenChat 刚停止监听，
        # 同步线程又凭旧快照把同名监听复活。
        self._listen_registry_lock = threading.RLock()
        # 初始不宣称监听循环已运行：Mabobot 恢复“已存在窗口”时会直接写
        # wx.listen，然后调用 StartListening()。只有 StartListening 或
        # AddListenChat 真正启动轮询线程后才把状态置 True。
        self._listener_started = False
        # Mabobot 会直接读写 wx.listen 并检查监听线程状态。
        self.listen: dict = {}
        self._listener_is_listening = False
        self._dispose_lock = threading.RLock()
        self._dispose_event = threading.Event()
        self._disposed = False
        # 监听注册表同步线程：Mabobot 可能直接向 wx.listen 写入已存在的
        # (Chat, callback)，且只调用一次 StartListening。这里持续把未注册
        # 的条目补进 listener_manager，避免第二/后续会话漏监听。
        self._listen_sync_stop = threading.Event()
        self._listen_sync_in_progress = set()
        self._listen_sync_thread = threading.Thread(
            target=self._listen_registry_sync_loop,
            name="mabowx-listen-registry-sync",
            daemon=True,
        )
        self.listener_manager.on_callback_stop = self._on_callback_stop
        self.listener_window_monitor = None
        try:
            self.main_wnd = WeChatMainWnd(nickname=nickname, debug=debug, resize=resize, version=version)
            self.listener_window_monitor = ListenerWindowMonitor(self.main_wnd, self.listener_manager)
            self._listen_sync_thread.start()
            self.listener_window_monitor.start()
        except BaseException:
            self.Dispose(timeout=None, wait=True)
            raise

    def __repr__(self) -> str:
        return f"<mabowx WeChat pid={self.main_wnd.pid}>"

    @property
    def path(self) -> str | None:
        return self.main_wnd.path

    @property
    def dir(self) -> str | None:
        return self.main_wnd.dir

    @property
    def wechat_version(self) -> str | None:
        return self.main_wnd.wechat_version

    @uilock
    def Show(self) -> None:
        """显示并激活微信主窗口。"""
        self.main_wnd.show()

    def IsOnline(self) -> bool:
        """判断微信是否已登录。"""
        return bool(self.main_wnd.exists())

    def KeepRunning(self) -> None:
        """保持当前 Python 进程运行，直到微信退出。"""
        with com_apartment():
            from mabowx.core.win32 import is_window
            try:
                while not self._dispose_event.is_set():
                    hwnd = getattr(self.main_wnd, "HWND", None)
                    online = is_window(hwnd) if hwnd else self.IsOnline()
                    if not online:
                        break
                    self._dispose_event.wait(3)
            except KeyboardInterrupt:
                pass

    def Dispose(self, timeout: float | None = 3.0, wait: bool = False) -> None:
        """释放 mabowx 后台监听资源，但不关闭微信客户端窗口。"""
        with self._dispose_lock:
            if self._disposed:
                return
            self._disposed = True
            self._dispose_event.set()
            self._listen_sync_stop.set()
        if self._listen_sync_thread.is_alive():
            self._listen_sync_thread.join(timeout=timeout)
        if self.listener_window_monitor is not None:
            self.listener_window_monitor.stop(timeout=timeout)
        with self._listen_registry_lock:
            self.listen.clear()
            self._listener_started = False
            self._listener_is_listening = False
        self.listener_manager.shutdown(timeout=timeout, wait=wait)
        wxlog.info("mabowx 后台监听资源已释放")

    def ShutDown(self) -> None:
        """关闭微信进程。"""
        self.main_wnd.shutdown()

    # ------------------------------------------------------------------
    # M2：会话与窗口切换
    # ------------------------------------------------------------------

    def GetSession(self):
        """获取当前会话列表。"""
        return self.main_wnd.get_session_box().get_session()

    @uilock(budget=WxParam.CHAT_SWITCH_TIMEOUT)
    def ChatWith(
        self,
        who: str,
        exact: bool = True,
        force: bool = False,
        force_wait: float | int = 0.5,
        *, deadline: float | None = None,
    ) -> WxResponse:
        """打开指定聊天窗口。"""
        return self.main_wnd.get_session_box().switch_chat(
            who=who,
            exact=exact,
            force=force,
            force_wait=force_wait, deadline=deadline,
        )

    @uilock
    def GetSubWindow(self, nickname: str):
        """获取指定昵称的独立聊天子窗口。"""
        return self.main_wnd.get_sub_wnd(nickname)

    @uilock
    def GetAllSubWindow(self):
        """获取所有独立聊天子窗口。"""
        return self.main_wnd.get_all_sub_wnds()

    def GetListenChat(self, nickname: str, *, include_open_window: bool = True):
        """Return the live registered listener chat for ``nickname``.

        The public method hides listener-manager/registry layout from hosts.
        When requested, a detached window that survived a process reconnect is
        returned so :meth:`BindListenChat` can attach it without reopening UI.
        """
        nickname = str(nickname or "").strip()
        if not nickname:
            return None
        chat = self.listener_manager.get_chat(nickname)
        core = getattr(chat, "core", None)
        if chat is not None and core is not None and core.exists():
            return chat
        with self._listen_registry_lock:
            entry = self.listen.get(nickname)
        if isinstance(entry, (tuple, list)) and entry:
            chat = entry[0]
        else:
            chat = entry
        core = getattr(chat, "core", None)
        if chat is not None and core is not None and core.exists():
            return chat
        if not include_open_window:
            return None
        chat = self.main_wnd.get_sub_wnd(nickname, force_refresh=True)
        core = getattr(chat, "core", None)
        return chat if core is not None and core.exists() else None

    def GetListenNames(self, *, include_open_windows: bool = True) -> list[str]:
        """Return a fast, UIA-free snapshot of listener/detached-window names."""
        names = set(self.listener_manager.active_names())
        with self._listen_registry_lock:
            names.update(str(name or "").strip() for name in self.listen)
        if include_open_windows:
            names.update(self._listener_window_names())
        names.discard("")
        return sorted(names)

    def IsListening(self) -> bool:
        """Whether the listener loop is enabled and has live tasks."""
        if not self._listener_started or not self._listener_is_listening:
            return False
        return self.listener_manager.is_running()

    def EnsureListening(self) -> None:
        """Start any registered listener tasks that are not running."""
        if not self.IsListening():
            self.StartListening()

    def _listener_window_names(self):
        monitor = getattr(self, "listener_window_monitor", None)
        names = getattr(monitor, "window_names", None)
        return names() if callable(names) else self.main_wnd.get_sub_window_names()

    def GetListenerStatus(self) -> dict[str, Any]:
        """Return the library-owned listener snapshot used by health APIs."""
        return {
            "actual": self.listener_manager.running_names(),
            "registered": self.listener_manager.active_names(),
            "windows": self._listener_window_names(),
            "running": self.IsListening(),
            "message_delivery": self.listener_manager.delivery_status(),
            "window_auto_repair": self.listener_window_monitor.status(),
        }

    def SwitchToChat(self) -> bool:
        """切换到聊天页面。"""
        return self.main_wnd.switch_chat_page()

    def SwitchToContact(self) -> bool:
        """切换到通讯录页面。"""
        return self.main_wnd.switch_contact_page()

    def OpenSeparateWindow(self, who: str) -> WxResponse:
        """在独立窗口打开指定会话。"""
        return self.main_wnd.open_separate_window(who)

    @uilock
    def GetMyGroupNickname(self, who: str) -> str:
        """从主窗口群资料只读返回当前账号的群昵称，再恢复原聊天。"""
        who = str(who or "").strip()
        if not who:
            raise ValueError("群名称不能为空")
        # Detached chat-info panels can retain an old nickname even while that
        # window's messages show the new one. Reopening the main chat reads the
        # current settings; repeating a detached read only confirms stale data.
        info = self.ChatInfo()
        previous = str(info.get("chat_name") or "").strip()
        try:
            # An already verified group does not require the session list to be visible.
            if previous != who or info.get("chat_type") != "group":
                response = self.ChatWith(who, exact=True)
                if not response.is_success:
                    raise RuntimeError(response["message"])
                info = self.ChatInfo()
            if (
                str(info.get("chat_name") or "").strip() != who
                or str(info.get("chat_type") or "").lower() != "group"
            ):
                raise RuntimeError(f"群聊校验失败：{who}")
            return self.main_wnd.get_chatbox().get_group_my_nickname()
        finally:
            if previous and previous != who:
                try:
                    if str(self.ChatInfo().get("chat_name") or "").strip() != previous:
                        restored = self.ChatWith(previous, exact=True)
                        if not restored.is_success:
                            raise RuntimeError(restored["message"])
                except Exception as exc:
                    wxlog.warning(f"群昵称读取后恢复原聊天失败: chat={previous!r} error={exc}")

    # ------------------------------------------------------------------
    # M3：消息发送
    # ------------------------------------------------------------------

    def _switch_and_validate(
        self,
        who: str | None,
        exact: bool,
        max_retries: int,
        *, deadline: float | None = None,
    ) -> WxResponse:
        deadline = deadline if deadline is not None else deadline_after(WxParam.CHAT_SWITCH_TIMEOUT)

        def current_title():
            if getattr(self.main_wnd, "_deadline_chat_title", False) is True:
                return self.main_wnd.get_current_chat_name(deadline=deadline)
            return self.main_wnd.get_current_chat_name()

        if time.monotonic() >= deadline:
            return WxResponse.failure("切换聊天超时")
        if not who:
            title = current_title()
            if title:
                return WxResponse.success()
            return WxResponse.failure("当前没有打开任何聊天窗口")
        for attempt in range(1, max_retries + 1):
            if time.monotonic() >= deadline:
                break
            response = self.ChatWith(who, exact=exact, deadline=deadline)
            if not response.is_success:
                wxlog.warning(f"切换聊天对象失败，第 {attempt}/{max_retries} 次: {response['message']}")
                continue
            title = current_title() or ""
            if exact and title == who:
                return WxResponse.success()
            if not exact and who in title:
                return WxResponse.success()
            wxlog.warning(f"切换聊天对象校验失败: title={title!r}, 第 {attempt}/{max_retries} 次")
        return WxResponse.failure("切换聊天对象失败，为避免发送错误，取消发送")

    def _resolve_listener_chat(self, who: str | None):
        """监听优先：如果有匹配的监听独立窗口，直接使用该窗口发送。

        这是为了避免 AddListenChat 之后又切回主窗口操作，导致目标漂移。
        """
        if who:
            chat = self.listener_manager.get_chat(who)
            if chat is not None and chat.core.exists():
                return chat, None
            return None, None
        count = self.listener_manager.active_count()
        if count == 1:
            chat = self.listener_manager.only_chat()
            if chat is not None and chat.core.exists():
                return chat, None
        if count > 1:
            return None, WxResponse.failure("存在多个监听窗口，who=None 无法确定发送目标")
        return None, None

    @uilock(budget=WxParam.OUTBOUND_TIMEOUT)
    def SendMsg(
        self,
        msg: str,
        who: str | None = None,
        clear: bool = True,
        at: str | list[str] | None = None,
        exact: bool = False,
        max_retries: int = 3,
        *, deadline: float | None = None,
    ) -> WxResponse:
        """可靠发送文本，并把目标选择、精确 @ 和一次安全重试封装在库内。

        只有底层明确返回失败时才重试一次。异常可能发生在微信已经执行
        动作之后，因此异常路径绝不自动重试，避免重复发送。
        """
        if time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时")
        if not msg:
            return WxResponse.failure("消息内容不能为空")
        listener_chat, error = self._resolve_listener_chat(who)
        if error is not None:
            return error

        wxlog.info(
            f"发送文本消息: who={who or '当前聊天'!r} "
            f"preview={msg[:30]!r} at={bool(at)}"
        )
        attempts: list[dict[str, Any]] = []

        if listener_chat is not None:
            route = "listener_chat"

            def operation():
                return listener_chat.SendMsg(msg=msg, clear=clear, at=at, deadline=deadline)
        else:
            route = "main_window"

            def operation():
                response = self._switch_and_validate(who, exact, max_retries, deadline=deadline)
                if not response.is_success:
                    return response
                return self.main_wnd.get_chatbox().send_text(
                    msg=msg,
                    clear=clear,
                    at=at, deadline=deadline,
                )

        def run_attempt(attempt_route: str):
            started_at = time.monotonic()
            try:
                response = operation()
            except Exception as exc:
                attempts.append({
                    "route": attempt_route,
                    "success": False,
                    "elapsed_ms": round((time.monotonic() - started_at) * 1000, 1),
                    "response": None,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                return None, exc
            payload = (
                response.to_dict()
                if callable(getattr(response, "to_dict", None))
                else dict(response) if isinstance(response, dict) else str(response)
            )
            attempts.append({
                "route": attempt_route,
                "success": bool(response),
                "elapsed_ms": round((time.monotonic() - started_at) * 1000, 1),
                "response": payload,
                "error": None,
            })
            return response, None

        response, raised = run_attempt(route)
        if raised is not None:
            return WxResponse.error(str(raised), {"route": route, "attempts": attempts})
        if response:
            return WxResponse.success(
                "消息已发送",
                {"route": route, "attempts": attempts},
            )

        failure = (response.get("data") or {}) if isinstance(response, dict) else {}
        if failure.get("send_unconfirmed") or failure.get("error_code") == "send_unconfirmed":
            return WxResponse.failure(response["message"], {
                "route": route, "attempts": attempts,
                "error_code": "send_unconfirmed", "send_unconfirmed": True,
            })
        if time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时", {"route": route, "attempts": attempts})

        # Only retry failures that occurred before submission.
        try:
            if listener_chat is not None:
                listener_chat.Show()
            else:
                self.Show()
        except Exception as exc:
            wxlog.warning(f"发送重试前激活窗口失败: who={who!r} error={exc}")
        if time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时", {"route": route, "attempts": attempts})
        retry_route = f"{route}_retry"
        response, raised = run_attempt(retry_route)
        data = {"route": retry_route, "attempts": attempts}
        if raised is not None:
            return WxResponse.error(str(raised), data)
        if response:
            return WxResponse.success("消息已发送", data)
        message = "消息发送失败"
        if isinstance(response, dict):
            message = str(response.get("message") or message)
            if (response.get("data") or {}).get("send_unconfirmed"):
                data.update(error_code="send_unconfirmed", send_unconfirmed=True)
        return WxResponse.failure(message, data)

    def SendFiles(
        self,
        filepath,
        who: str | None = None,
        exact: bool = False,
        max_retries: int = 3,
        *, require_photo_merge: bool = False, deadline: float | None = None,
    ) -> WxResponse:
        """发送一个或多个文件。"""
        filepaths = list(filepath) if isinstance(filepath, (list, tuple)) else [filepath]
        route_end = deadline_after(WxParam.OUTBOUND_TIMEOUT, deadline)
        try:
            with ui_transaction(deadline=route_end):
                if time.monotonic() >= route_end or not filepaths:
                    return attachment_result("failed", code="send_failed", message="文件列表为空或准备超时")
                listener_chat, error = self._resolve_listener_chat(who)
                if error is not None:
                    return preparation_failure(error)
                if listener_chat is None:
                    response = self._switch_and_validate(who, exact, max_retries, deadline=route_end)
                    if not response:
                        return preparation_failure(response)
                    box = self.main_wnd.get_chatbox()
                    generation = box._control_generation(route_end)
        except EmergencyStopError:
            raise
        except Exception as exc:
            return attachment_result("failed", code="send_failed", message=str(exc))
        if listener_chat is not None:
            return listener_chat.SendFiles(filepaths, require_photo_merge=require_photo_merge, deadline=deadline)
        return box.send_files(filepaths, require_photo_merge=require_photo_merge, deadline=deadline,
                              expected_generation=generation)

    # ------------------------------------------------------------------
    # 以下为 V1 后续里程碑接口占位。现在调用会显式抛出 NotImplementedError。
    # ------------------------------------------------------------------

    def _not_ready(self, feature: str) -> None:
        raise NotImplementedError(f"{feature} 尚未在当前里程碑实现")

    def GetAllMessage(self):
        """获取当前聊天窗口的所有可见消息。"""
        return self.main_wnd.get_chatbox().get_all_messages()

    def GetNewMessage(self):
        """获取当前聊天窗口自上次缓存之后的新消息。"""
        return self.main_wnd.get_chatbox().get_new_messages()

    def GetNextNewMessage(
        self,
        filter_mute: bool = False,
        callback=None,
        timeout: float | None = 10.0,
    ) -> dict[str, list]:
        """轮询会话列表，返回第一个出现新消息的会话。

        只检查带 ``[N条]`` 未读标记的会话，不会逐个打开所有会话。
        """
        import re
        import time as _time

        unread_re = re.compile(r"\[\d+条\]")
        deadline = None if timeout is None else _time.monotonic() + timeout

        def _emit(chat_name: str, messages: list) -> dict[str, list]:
            if callback is not None:
                for message in messages:
                    try:
                        callback(message)
                    except Exception:
                        pass
            return {chat_name: messages}

        def read_for(title, box, read_messages):
            if self.main_wnd.get_current_chat_name() != title:
                return []
            if getattr(box, "_cache_chat_name", title) != title:
                box._sync_chat_cache()
            messages = read_messages()
            if self.main_wnd.get_current_chat_name() != title:
                return []
            if any((getattr(msg, "chat_info", None) or {}).get("chat_name") not in (None, "", title)
                   for msg in messages):
                return []
            return messages

        while deadline is None or _time.monotonic() < deadline:
            found = None
            try:
                with ui_transaction(deadline=deadline, operation="GetNextNewMessage"), ExitStack() as read_guard:
                    box = self.main_wnd.get_chatbox()
                    read_messages = box.get_new_messages
                    read_lock = getattr(box, "_message_read_lock", None)
                    # History takes the read lock before each of its UI transactions.
                    # Yield this poll if history already owns it.
                    if read_lock is not None:
                        if not read_lock.acquire(blocking=False):
                            raise UITransactionTimeout("当前聊天正在读取历史消息")
                        read_guard.callback(read_lock.release)
                        read_messages = box._poll_new_messages
                    current_title = self.main_wnd.get_current_chat_name()
                    if current_title:
                        if box._used_msg_ids:
                            messages = read_for(current_title, box, read_messages)
                            if messages:
                                found = current_title, messages

                    if found is None:
                        for session in self.GetSession():
                            if deadline is not None and _time.monotonic() >= deadline:
                                break
                            name = session.name
                            full = session.full_name or ""
                            if not name or name in WxParam.SPECIAL_SESSION_NAME or not unread_re.search(full):
                                continue
                            if filter_mute and "消息免打扰" in full:
                                continue
                            if not self.ChatWith(name, exact=True).is_success:
                                continue
                            messages = read_for(name, box, read_messages)
                            if messages:
                                found = name, messages
                                break
            except UITransactionTimeout:
                if deadline is not None and _time.monotonic() >= deadline:
                    break
            if found is not None:
                return _emit(*found)
            delay = WxParam.LISTEN_INTERVAL
            if deadline is not None:
                delay = min(delay, max(0.0, deadline - _time.monotonic()))
            _time.sleep(delay)
        return {}

    def GetHistoryMessage(
        self,
        n: int,
        callback=None,
        interval: float = 0.2,
        speed: int = 1,
        goback: bool = True,
        timeout: float | None = None,
    ) -> list:
        """获取当前聊天历史消息。"""
        return self.main_wnd.get_chatbox().get_history_messages(
            n=n,
            callback=callback,
            interval=interval,
            speed=speed,
            goback=goback,
            timeout=timeout,
        )

    # ------------------------------------------------------------------
    # 公开兼容 API
    # ------------------------------------------------------------------

    @uilock
    def ChatInfo(self) -> dict[str, str | bool]:
        """Mabobot 兼容：返回主窗口当前聊天信息。"""
        return self.main_wnd.get_current_chat_info()

    @property
    def ChatBox(self):
        """Mabobot 兼容：返回主窗口当前聊天页 ChatBox。"""
        return self.main_wnd.get_chatbox()

    @uilock
    def GetCurrentChat(self) -> dict[str, str]:
        """返回当前聊天基础信息。"""
        info = self.ChatInfo()
        return {"chat_name": str(info.get("chat_name") or ""), "chat_type": str(info.get("chat_type") or "")}

    @uilock
    def GetMyInfo(self) -> dict[str, str]:
        """获取当前登录账号信息。"""
        if self.myinfo is None:
            self.myinfo = self.main_wnd.get_my_info()
        return dict(self.myinfo or {})

    def SendUrlCard(self, url: str, friends, message: str | None = None, timeout: int = 10) -> WxResponse:
        """兼容占位：链接卡片发送暂未实现。"""
        return WxResponse.failure("SendUrlCard 尚未实现")

    def GetAllRecentGroups(self, *args, **kwargs):
        """兼容占位：暂未实现最近群聊扫描。"""
        return []

    def GetAllFriends(self, *args, **kwargs):
        """兼容占位：暂未实现好友列表扫描。"""
        return []


class LoginWnd:
    """登录窗口门面。"""

    def __init__(self, debug: bool = False):
        self.wnd = WeChatLoginWnd(debug=debug)

    def open(self):
        return self.wnd.open()

    def login(self) -> bool:
        return self.wnd.login()

    def shutdown(self) -> None:
        self.wnd.shutdown()
