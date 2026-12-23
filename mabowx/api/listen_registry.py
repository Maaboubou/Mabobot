"""Manage the WeChat client's registry of actively listened chats."""

from __future__ import annotations

import time

from mabowx.core.com import com_apartment
from mabowx.core.locks import ui_transaction
from mabowx.logger import wxlog
from mabowx.param import WxResponse


class _ListenRegistryMixin:
    def _ensure_listen_window(self, nickname: str):
        """返回用于监听的独立窗口 Chat 对象。

        窗口打开策略完全由 mabowx 负责：可见精确会话先单击+双击，
        搜索定位和右键菜单仅作降级路径，最终必须验证真实 HWND。
        """
        with ui_transaction(operation="find_listen_window"):
            chat = self.main_wnd.get_sub_wnd(nickname, force_refresh=True)
            if chat.core.exists():
                return chat, None

        # OpenSeparateWindow 内部已经负责显示主窗口、必要时切聊天页和
        # 恢复会话列表布局，这里不要再重复切换。
        response = self.OpenSeparateWindow(nickname)
        if not response.is_success:
            return None, response

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with ui_transaction(operation="find_listen_window"):
                chat = self.main_wnd.get_sub_wnd(nickname, force_refresh=True)
                if chat.core.exists():
                    # 独立窗口出现后立即拉大一次，让微信注册更多可见 UIA 控件。
                    try:
                        chat.core.auto_resize()
                    except Exception as exc:
                        wxlog.warning(f"独立窗口 resize 失败: {nickname}: {exc}")
                    return chat, None
            time.sleep(0.25)
        return None, WxResponse.failure(f"独立窗口打开超时：{nickname}")

    def AddListenChat(self, nickname, callback):
        """打开独立窗口并开始监听该聊天的新消息。

        成功时返回该聊天的 Chat 对象；同时写入
        ``wx.listen[name] = (chat, callback)``。
        """
        if isinstance(nickname, (list, tuple)):
            result = {}
            failed = []
            for name in nickname:
                chat = self.AddListenChat(name, callback)
                if isinstance(chat, WxResponse) or chat is None:
                    failed.append(name)
                else:
                    result[name] = chat
            if failed:
                return WxResponse.failure("部分监听添加失败", {"failed": failed, "added": result})
            return result
        if not callable(callback):
            return WxResponse.failure("callback 必须是可调用对象")
        with self._listen_registry_lock:
            listener = self.listener_manager.listeners.get(nickname)
        if listener is not None:
            existing = listener.chat
            core = getattr(existing, "core", None)
            with ui_transaction():
                live = core is not None and core.exists()
            with self._listen_registry_lock:
                if self.listener_manager.listeners.get(nickname) is listener:
                    if live and listener.is_alive:
                        self.listen[nickname] = (existing, callback)
                        listener.callback = callback
                        return existing
                    self.listener_manager.detach(nickname)
                    self.listen.pop(nickname, None)

        started = time.monotonic()
        chat, error = self._ensure_listen_window(nickname)
        window_ready = time.monotonic()
        if error is not None:
            return error
        self._prime_listen_cache(chat)
        baseline_ready = time.monotonic()
        with self._listen_registry_lock:
            # 打开窗口/prime 期间可能有另一个调用已完成添加，二次检查。
            existing = self.listener_manager.get_chat(nickname)
            if existing is not None:
                self.listen[nickname] = (existing, callback)
                listener = self.listener_manager.listeners.get(nickname)
                if listener is not None:
                    listener.callback = callback
                return existing
            if self.listener_manager.add(nickname, chat, callback):
                self.listen[nickname] = (chat, callback)
                self._listener_started = True
                self._listener_is_listening = True
                wxlog.info(
                    f"监听任务已添加: {nickname!r} "
                    f"active={self.listener_manager.active_names()} "
                    f"window_ms={(window_ready - started) * 1000:.1f} "
                    f"baseline_ms={(baseline_ready - window_ready) * 1000:.1f} "
                    f"total_ms={(time.monotonic() - started) * 1000:.1f}"
                )
                return chat
        wxlog.error(f"监听任务添加失败: {nickname!r}")
        return WxResponse.failure("监听任务添加失败")

    def BindListenChat(self, nickname, chat, callback):
        """将已存在的独立窗口绑定到监听任务。

        Mabobot 会在 Win32 确认窗口重建后把新的 ``Chat`` 写回监听注册表。
        旧实现只更新公开字典，存活的轮询线程仍持有旧 UIA 对象。此入口在
        不停止线程、不清空回调队列的前提下完成热重绑。
        """
        if not nickname or chat is None:
            return WxResponse.failure("监听名称和 Chat 不能为空")
        if not callable(callback):
            return WxResponse.failure("callback 必须是可调用对象")
        core = getattr(chat, "core", None)
        with ui_transaction(operation="bind_listen_window"):
            if core is None or not core.exists():
                return WxResponse.failure(f"监听窗口不存在：{nickname}")

        self._prime_listen_cache(chat)
        with self._listen_registry_lock:
            listener = self.listener_manager.listeners.get(nickname)
            if listener is not None and listener.is_alive:
                if not self.listener_manager.rebind(nickname, chat, callback):
                    return WxResponse.failure(f"监听任务热重绑失败：{nickname}")
            else:
                if listener is not None:
                    self.listener_manager.detach(nickname)
                if not self.listener_manager.add(nickname, chat, callback):
                    return WxResponse.failure(f"监听任务绑定失败：{nickname}")
            self.listen[nickname] = (chat, callback)
            self._listener_started = True
            self._listener_is_listening = True
        wxlog.info(f"监听窗口已绑定到轮询任务: {nickname!r}")
        return chat

    def _prime_listen_cache(self, chat, timeout: float = 4.0) -> None:
        """等待独立窗口消息列表注册出来后再 prime。

        窗口刚创建时 ``chat_message_list`` 可能还没有子项；如果此时 prime
        会得到空集合，监听线程随后会把整个窗口的旧消息都当成新消息回调。
        """
        try:
            with ui_transaction():
                box = chat.core.get_chatbox()
            # Chat construction already captured an existing populated window.
            # Only newly materialising/empty lists need the readiness wait.
            if box._visible_control_snapshot:
                recover_time = getattr(box, "recover_source_time_for_baseline", None)
                if callable(recover_time):
                    recover_time()
                return
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if box.get_visible_messages():
                    break
                time.sleep(0.25)
            box.prime_message_cache(
                settle_time=0.8,
                interval=0.15,
                stable_rounds=3,
            )
            recover_time = getattr(box, "recover_source_time_for_baseline", None)
            if callable(recover_time):
                recover_time()
        except Exception as exc:
            wxlog.warning(f"初始化监听消息缓存失败: {chat.core.who}: {exc}")

    def RemoveListenChat(self, nickname: str, close_window: bool = True) -> WxResponse:
        """移除监听。"""
        with self._listen_registry_lock:
            # 先撤销公开注册意图，再停止线程；同步线程持同一把锁，不能用
            # Remove 前的旧快照把监听重新加回来。
            registered = self.listen.pop(nickname, None) is not None
            listener = self.listener_manager.detach(nickname)
        if listener is not None:
            listener.stop()
        if listener is not None or registered:
            if close_window:
                with ui_transaction():
                    with self._listen_registry_lock:
                        if nickname in self.listen:
                            return WxResponse.success()
                    chat = self.main_wnd._sub_chat_cache.get(nickname)
                    if chat is not None and chat.core.exists():
                        chat.Close()
                    self.main_wnd._sub_chat_cache.pop(nickname, None)
            wxlog.info(f"监听任务已移除: {nickname!r} close_window={close_window}")
            return WxResponse.success()
        wxlog.warning(f"移除监听任务失败，未找到: {nickname!r}")
        return WxResponse.failure(f"未找到监听对象：{nickname}")

    def _on_callback_stop(self, listener) -> None:
        with self._listen_registry_lock:
            name = listener.nickname
            if self.listener_manager.listeners.get(name) is listener:
                self.listen.pop(name, None)
                self.listener_manager.detach(name)

    def _sync_listen_entries(self) -> None:
        with self._listen_registry_lock:
            entries = list(self.listen.items()) if self._listener_started else []
        for name, entry in entries:
            if not isinstance(entry, (tuple, list)) or len(entry) < 2:
                continue
            chat, callback = entry[:2]
            if chat is None or not callable(callback):
                continue
            key = (name, id(entry))
            with self._listen_registry_lock:
                if key in self._listen_sync_in_progress:
                    continue
                self._listen_sync_in_progress.add(key)
            try:
                self._sync_listen_entry(name, entry, chat, callback)
            except Exception as exc:
                wxlog.warning(f"补注册监听任务失败: {name}: {exc}")
            finally:
                with self._listen_registry_lock:
                    self._listen_sync_in_progress.discard(key)

    def _sync_listen_entry(self, name, entry, chat, callback) -> None:
        with self._listen_registry_lock:
            if not self._listener_started or self.listen.get(name) is not entry:
                return
            listener = self.listener_manager.listeners.get(name)
            if listener is not None and listener.is_alive and listener.chat is chat:
                listener.callback = callback
                return

        registry_live = chat.core.exists()
        if registry_live:
            self._prime_listen_cache(chat)
        elif listener is None or not listener.is_alive or not listener.chat.core.exists():
            return

        with self._listen_registry_lock:
            if (not self._listener_started or self.listen.get(name) is not entry
                    or self.listener_manager.listeners.get(name) is not listener):
                return
            if listener is not None and listener.is_alive:
                if registry_live:
                    self.listener_manager.rebind(name, chat, callback)
                else:
                    self.listen[name] = (listener.chat, callback)
                    listener.callback = callback
            elif registry_live:
                if listener is not None:
                    self.listener_manager.detach(name)
                if self.listener_manager.add(name, chat, callback):
                    self._listener_is_listening = True

    def _listen_registry_sync_loop(self) -> None:
        with com_apartment():
            while not self._listen_sync_stop.is_set():
                try:
                    self._sync_listen_entries()
                except Exception as exc:
                    wxlog.warning(f"监听注册表同步失败: {exc}")
                self._listen_sync_stop.wait(0.5)

    def StartListening(self) -> None:
        with self._listen_registry_lock:
            self._listener_started = True
            self._listener_is_listening = True
        self._sync_listen_entries()

    def StopListening(self, remove: bool = True) -> None:
        with self._listen_registry_lock:
            if remove:
                self.listen.clear()
            self._listener_started = False
            self._listener_is_listening = False
            listeners = self.listener_manager.request_stop_all(remove)
        for listener in listeners:
            listener.stop()
