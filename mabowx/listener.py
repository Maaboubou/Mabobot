"""独立窗口消息监听器。

设计目标：`WeChat.AddListenChat(nickname, callback)` 打开独立聊天窗口后，
在后台按固定间隔轮询 `Chat.GetNewMessage()`，并把新消息提交给回调。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from typing import Callable

from mabowx.core import uia
from mabowx.core.com import com_apartment
from mabowx.core.locks import background_ui_polling, EmergencyStopError, check_emergency_stop
from mabowx.core.win32 import get_foreground_window, get_process_name, get_window_geometry, get_window_info
from mabowx.logger import wxlog
from mabowx.param import WxParam


_MINIMIZED_FREEZE_SECONDS = 10.0

_EMBEDDED_BROWSER_CLASS = "Chrome_WidgetWin_0"
_CALLBACK_RETRY_DELAYS = (0.2, 0.5, 1.0)


def _stable_idle_delay(rounds: int, status: dict, delay: float) -> float:
    """Extend only stable windows. Short histories lose anchors sooner."""
    count = (status.get("baseline") or {}).get("count", 0)
    if not count or rounds < 20:
        return delay
    return max(delay, 1.0 if rounds < 45 or count < 6 else 1.5)


class CallbackRetry(RuntimeError):
    """Keep the current delivery pending and optionally resume at a later stage."""

    def __init__(self, message: str, *, resume: Callable | None = None):
        super().__init__(message)
        self.resume = resume


def is_embedded_browser_control(control, process_name: str = "") -> bool:
    """判断顶层控件是否为微信内置浏览器。"""
    if control is None:
        return False
    try:
        class_name = str(getattr(control, "ClassName", "") or "")
        control_type = str(getattr(control, "ControlTypeName", "") or "")
        name = str(getattr(control, "Name", "") or "")
    except Exception:
        return False
    browser_shape = class_name == _EMBEDDED_BROWSER_CLASS or (
        control_type == "PaneControl" and name == "微信"
    )
    return browser_shape and process_name.casefold() == "wechatappex.exe"


def _embedded_browser_is_foreground() -> bool:
    try:
        hwnd = get_foreground_window()
        info = get_window_info(hwnd) if hwnd else None
        if info is None:
            return False
        process_name = get_process_name(info.pid) or ""
        if process_name.casefold() != "wechatappex.exe":
            return False
        return info.class_name == _EMBEDDED_BROWSER_CLASS or is_embedded_browser_control(
            uia.control_from_handle(hwnd), process_name,
        )
    except Exception:
        return False


class ChatListener:
    """管理一个独立聊天窗口的监听任务。"""

    def __init__(
        self,
        nickname: str,
        chat,
        callback: Callable,
        executor: ThreadPoolExecutor,
        interval: float | None = None,
    ) -> None:
        self.nickname = nickname
        self.chat = chat
        self.callback = callback
        self.executor = executor
        self._adaptive = interval is None
        self.interval = interval if interval is not None else WxParam.LISTEN_INTERVAL
        self._stop_event = threading.Event()
        self._refresh_controls = threading.Event()
        self._thread: threading.Thread | None = None
        self._callback_condition = threading.Condition()
        self._callback_queue = deque()
        self._callback_queue_limit = max(1, int(WxParam.LISTENER_CALLBACK_QUEUE_LIMIT))
        self._callback_backlog_threshold = min(
            self._callback_queue_limit, max(1, int(WxParam.LISTENER_CALLBACK_BACKLOG_THRESHOLD)),
        )
        self._callback_warn_interval = max(1.0, float(WxParam.LISTENER_CALLBACK_BACKLOG_WARN_INTERVAL))
        self._callback_warn_at = float('-inf')
        self._callback_backpressure = False
        self._callback_worker_running = False
        self._callback_retry_timer: threading.Timer | None = None
        self._callback_retry_reason: str | None = None
        self._retry_started = None
        self._retry_delay = 0.5
        self._callback_failures = 0
        self.on_callback_stop = None
        self._last_poll_at: float | None = None
        self._last_poll_started = time.monotonic()
        self._last_poll_finished = self._last_poll_started
        self._last_delivery_at: float | None = None
        self._poll_errors = 0
        self._last_poll_error: str | None = None
        self._last_delivery_state = ("starting", None)
        self._window_closed = False
        self._window_minimized = False
        self._browser_blocking = False

    def delivery_status(self) -> dict:
        """Read cached state only, including a stalled poll or missing cursor."""
        core = getattr(self.chat, "core", None)
        box = getattr(core, "_chatbox", None)
        read_status = getattr(box, "message_delivery_status", None)
        status = read_status() if callable(read_status) else {"state": "starting"}
        now = time.monotonic()
        age = max(0.0, now - self._last_poll_finished)
        poll_stalled = (self._last_poll_started > self._last_poll_finished
                        and now - self._last_poll_started >= _MINIMIZED_FREEZE_SECONDS)
        uia_delivery_blocked = bool(
            status.get("state") == "viewport_stalled"
            or (status.get("viewport_follow") or {}).get("state") == "viewport_stalled"
            or status.get("delivery_update_blocked")
        )
        uia_poll_error = self._last_poll_error or status.get("poll_uia_error")
        reason = status.get("inactive_reason")
        if self._window_closed:
            reason = "window_closed"
        elif self._browser_blocking:
            reason = "browser_foreground_blocking"
        elif self._window_minimized and (poll_stalled or uia_poll_error or uia_delivery_blocked):
            reason = "minimized_frozen"
        if not self.is_alive:
            status["state"] = "stopped"
        elif age > max(120.0, self.interval * 5):
            status["state"] = "stalled"
        elif self._poll_errors or uia_poll_error:
            status["state"] = "poll_error"
        elif reason == "minimized_frozen":
            status["state"] = "stalled"
        with self._callback_condition:
            queue_size = len(self._callback_queue)
            backpressure = self._callback_backpressure
            retry_reason = self._callback_retry_reason
        return {
            **status,
            "inactive_reason": reason,
            "hwnd": getattr(core, "HWND", None),
            "uia_poll_stalled": poll_stalled,
            "uia_poll_error": uia_poll_error,
            "uia_delivery_blocked": uia_delivery_blocked,
            "last_poll_at": self._last_poll_at,
            "last_poll_age_sec": round(age, 1),
            "last_delivery_at": self._last_delivery_at,
            "consecutive_poll_errors": self._poll_errors,
            "last_poll_error": self._last_poll_error,
            "callback_failures": self._callback_failures,
            "callback_queue_size": queue_size,
            "callback_queue_limit": self._callback_queue_limit,
            "callback_backlog_threshold": self._callback_backlog_threshold,
            "callback_backlog_warning": queue_size >= self._callback_backlog_threshold or backpressure,
            "callback_backpressure": backpressure,
            "callback_retry_reason": retry_reason,
        }

    def _try_rebind(self) -> bool:
        """用主窗口重新枚举同名独立窗口，替换失效的 Chat/UIA 对象。"""
        try:
            old_core = getattr(self.chat, "core", None)
            root = getattr(old_core, "root", None)
            getter = getattr(root, "get_sub_wnd", None)
            if not callable(getter):
                return False
            try:
                # 监听窗口关闭后，旧 UIA 对象的 Exists() 可能短暂返回 True。
                # 强制从 Win32 顶层窗口重新枚举，绝不能把缓存对象当成重绑成功。
                fresh = getter(self.nickname, force_refresh=True)
            except TypeError:
                # 仅为第三方自定义 root 保留兼容；mabowx 主窗口支持强制刷新。
                fresh = getter(self.nickname)
            fresh_core = getattr(fresh, "core", None)
            if fresh_core is None or not fresh_core.exists():
                return False
            try:
                box = fresh_core.get_chatbox()
                box.prime_message_cache(
                    settle_time=0.6,
                    interval=0.15,
                    stable_rounds=2,
                )
                recover_time = getattr(box, "recover_source_time_for_baseline", None)
                if callable(recover_time):
                    recover_time()
            except Exception:
                pass
            self.chat = fresh
            wxlog.info(f"监听窗口 UIA 对象已重新绑定: {self.nickname!r}")
            return True
        except Exception as exc:
            wxlog.debug(f"监听窗口重新绑定尚未成功: {self.nickname}: {exc}")
            return False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name=f"mabowx-listen-{self.nickname}", daemon=True)
        self._thread.start()
        wxlog.info(f"监听线程已启动: {self.nickname!r} interval={self.interval}s")

    def stop(self, timeout: float = 3.0) -> None:
        self.request_stop()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        wxlog.info(f"监听线程已停止: {self.nickname!r}")

    def request_stop(self) -> None:
        self._stop_event.set()
        with self._callback_condition:
            if self._callback_retry_timer is not None:
                self._callback_retry_timer.cancel()
                self._callback_retry_timer = None
                self._callback_worker_running = False
            self._callback_condition.notify_all()

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def _run(self) -> None:
        with com_apartment():
            from mabowx.api.chat import Chat

            idle_rounds = 0
            missing_since: float | None = None
            last_rebind_attempt = 0.0
            while not self._stop_event.is_set():
                try:
                    check_emergency_stop()
                    chat = self.chat
                    hwnd = getattr(chat.core, "HWND", None)
                    self._last_poll_started = time.monotonic()
                    self._window_minimized = bool(hwnd and get_window_geometry(hwnd).get("iconic"))
                    box = getattr(chat.core, "_chatbox", None)
                    self._browser_blocking = bool(hwnd and (
                        self._window_minimized or getattr(box, "_last_anchor_missing", False)
                    ) and _embedded_browser_is_foreground())
                    if not getattr(chat.core, "poll_exists", chat.core.exists)():
                        idle_rounds = 0
                        info = get_window_info(hwnd) if hwnd else None
                        self._window_closed = (
                            info is None
                            or info.pid != getattr(chat.core, "_binding_pid", info.pid)
                            or info.title != getattr(chat.core, "_binding_title", info.title)
                            or info.class_name != (getattr(chat.core, "_binding_class", None) or info.class_name)
                        )
                        now = time.monotonic()
                        self._last_poll_error = None if self._window_closed else "Window control unavailable"
                        if missing_since is None:
                            missing_since = now
                            wxlog.warning(
                                f"监听窗口暂时不可用，进入重绑宽限期: {self.nickname}"
                            )
                        if now - last_rebind_attempt >= max(0.5, self.interval):
                            last_rebind_attempt = now
                            if self._try_rebind():
                                self._last_poll_finished = time.monotonic()
                                self._last_poll_error = None
                                self._window_closed = False
                                missing_since = None
                                continue
                        self._last_poll_finished = time.monotonic()
                        if now - missing_since >= WxParam.LISTENER_WINDOW_MISSING_GRACE:
                            wxlog.warning(
                                f"监听窗口已关闭: {self.nickname} "
                                f"missing_for={now - missing_since:.1f}s"
                            )
                            break
                        self._stop_event.wait(self.interval)
                        continue
                    missing_since = None
                    self._window_closed = False
                    with background_ui_polling():
                        if self._refresh_controls.is_set() and box is not None:
                            self._refresh_controls.clear()
                            # Reacquire UIA controls on the owning thread, keeping delivery anchors.
                            box.refresh(force=True)
                            idle_rounds = 0
                        if getattr(chat.GetNewMessage, "__func__", None) is Chat.GetNewMessage:
                            messages = chat._read_new_messages()
                        else:
                            messages = chat.GetNewMessage()
                    box = getattr(chat.core, "_chatbox", None)
                    idle_rounds = 0 if messages or getattr(box, "_poll_changed", False) else idle_rounds + 1
                    info = self._capture_chat_info(chat, messages[0]) if messages and isinstance(chat, Chat) else None
                    self._last_poll_finished = time.monotonic()
                    self._last_poll_at = time.time()
                    self._poll_errors = 0
                    self._last_poll_error = None
                    status = self.delivery_status()
                    if box is not None and (status.get("state") != "healthy" or self._window_minimized
                            or not (status.get("baseline") or {}).get("count")
                            or any(status.get(key) for key in (
                                "inactive_reason", "anchor_missing", "poll_uia_error",
                                "unread_catchup_active", "viewport_follow", "delivery_update_blocked",
                                "unresolved_parse_failures", "callback_queue_size",
                                "callback_backpressure", "callback_retry_reason"))):
                        idle_rounds = 0
                    state = status["state"], status["inactive_reason"]
                    if state != self._last_delivery_state:
                        wxlog.info(
                            f"监听消息交付状态变化: chat={self.nickname!r} "
                            f"from={self._last_delivery_state} to={state} "
                            f"failures={status.get('recovery_failures', 0)} "
                            f"retry_in_sec={status.get('retry_in_sec', 0)}"
                        )
                        self._last_delivery_state = state
                    if messages:
                        self._last_delivery_at = time.time()
                        wxlog.info(
                            f"监听消息交付批次: chat={self.nickname!r} count={len(messages)} "
                            f"poll_ms={(self._last_poll_finished - self._last_poll_started) * 1000:.1f} "
                            f"sequence={getattr(messages[0], 'delivery_sequence', None)}"
                            f"..{getattr(messages[-1], 'delivery_sequence', None)}"
                        )
                        for message in messages:
                            if self._stop_event.is_set():
                                break
                            self._submit_callback(message, chat=chat, info=info)
                except EmergencyStopError:
                    break
                except Exception as exc:
                    self._poll_errors += 1
                    self._last_poll_error = f"{type(exc).__name__}: {exc}"
                    self._last_poll_finished = time.monotonic()
                    wxlog.exception(f"监听消息失败: {self.nickname}: {exc}")
                    idle_rounds = 0
                delay = self.interval
                if self._adaptive and WxParam.LISTEN_IDLE_BACKOFF:
                    steps = max(0, idle_rounds - WxParam.LISTEN_IDLE_ROUNDS + 1)
                    delay = min(self.interval * (1 + 0.25 * steps),
                                max(self.interval, WxParam.LISTEN_IDLE_MAX_INTERVAL))
                    if idle_rounds:
                        delay = _stable_idle_delay(idle_rounds, status, delay)
                self._stop_event.wait(delay)

    def _capture_chat_info(self, chat, message) -> dict:
        info = dict(getattr(message, "chat_info", None) or {})
        try:
            current = dict(chat.core.chat_info())
            if info.get("chat_type") == "group":
                current["chat_type"] = "group"
            if not current.get("chat_count"):
                current.pop("chat_count", None)
            info.update(current)
        except Exception as exc:
            wxlog.debug(f"监听聊天元数据读取失败: {self.nickname!r}: {exc}")
        info.setdefault("chat_name", self.nickname)
        info.setdefault("chat_type", "user")
        info.setdefault("exists", True)
        info.setdefault("hwnd", getattr(chat.core, "HWND", None))
        return info

    def _warn_callback_backlog(self, depth: int) -> None:
        now = time.monotonic()
        if now - self._callback_warn_at >= self._callback_warn_interval:
            self._callback_warn_at = now
            wxlog.warning(
                f"callback_backlog: chat={self.nickname!r} depth={depth} "
                f"limit={self._callback_queue_limit} backpressure={self._callback_backpressure} "
                f"retry_reason={self._callback_retry_reason!r}"
            )

    def _submit_callback(self, message, *, chat=None, info=None) -> None:
        """Apply backpressure to this chat's poller and retain FIFO delivery."""
        if chat is None:
            chat = self.chat
        if info is not None:
            message.chat_info = info.copy()
        with self._callback_condition:
            while len(self._callback_queue) >= self._callback_queue_limit and not self._stop_event.is_set():
                self._callback_backpressure = True
                self._warn_callback_backlog(len(self._callback_queue))
                self._callback_condition.wait(timeout=0.25)
            self._callback_backpressure = False
            if self._stop_event.is_set():
                return
            self._callback_queue.append((message, chat, info))
            if len(self._callback_queue) >= self._callback_backlog_threshold:
                self._warn_callback_backlog(len(self._callback_queue))
            if self._callback_worker_running:
                return
            self._callback_worker_running = True
        self._schedule_callback_worker()

    def _schedule_callback_worker(self, attempt=0, resume=None) -> None:
        try:
            self.executor.submit(partial(self._drain_callbacks, attempt, resume))
        except RuntimeError as exc:
            with self._callback_condition:
                self._callback_worker_running = False
            if not self._stop_event.is_set():
                wxlog.error(f"监听消息回调提交失败: {self.nickname}: {exc}")

    def _defer_callback(self, error, attempt, resume=None) -> None:
        transient = isinstance(error, CallbackRetry)
        next_attempt = attempt if transient else attempt + 1
        if transient:
            now = time.monotonic()
            if self._retry_started is None:
                self._retry_started = now
            remaining = 120.0 - (now - self._retry_started)
            if remaining <= 0:
                with self._callback_condition:
                    if self._stop_event.is_set() or not self._callback_queue:
                        return
                    self._report_callback_failure(self._callback_queue[0][0], error)
                if self._acknowledge_callback(None):
                    self._schedule_callback_worker()
                return
            delay = min(self._retry_delay, remaining)
            self._retry_delay = min(5.0, self._retry_delay * 2)
        else:
            delay = _CALLBACK_RETRY_DELAYS[attempt]

        def retry():
            with self._callback_condition:
                self._callback_retry_timer = None
                if self._stop_event.is_set():
                    self._callback_worker_running = False
                    return
            self._schedule_callback_worker(next_attempt, resume)

        with self._callback_condition:
            if self._stop_event.is_set():
                self._callback_worker_running = False
                return
            if transient:
                self._callback_retry_reason = str(error)
                self._warn_callback_backlog(len(self._callback_queue))
            timer = threading.Timer(delay, retry)
            timer.daemon = True
            self._callback_retry_timer = timer
            timer.start()

    def _report_callback_failure(self, message, exc) -> None:
        self._callback_failures += 1
        wxlog.error(
            f"监听回调重试耗尽: chat={self.nickname!r} "
            f"id={getattr(message, 'id', '')!r} type={getattr(message, 'type', '')!r} "
            f"delivery_id={getattr(message, 'delivery_id', '')!r} error={exc}"
        )

    def _acknowledge_callback(self, result) -> bool:
        if result == WxParam.CALLBACK_STOP_SIGN:
            # Revoke the intent before exposing a stopped task to registry sync.
            if self.on_callback_stop is not None:
                self.on_callback_stop(self)
            self.request_stop()
        with self._callback_condition:
            if result == WxParam.CALLBACK_STOP_SIGN:
                self._callback_queue.clear()
            elif not self._stop_event.is_set():
                self._callback_queue.popleft()
            self._callback_retry_reason = None
            self._retry_started = None
            self._retry_delay = 0.5
            self._callback_condition.notify_all()
            self._callback_worker_running = bool(self._callback_queue) and not self._stop_event.is_set()
            return self._callback_worker_running

    def _complete_callback_future(self, future, message, attempt, resume) -> None:
        if self._stop_event.is_set():
            return
        try:
            result = future.result()
        except CallbackRetry as exc:
            self._defer_callback(exc, attempt, exc.resume or resume)
            return
        except Exception as exc:
            if attempt < len(_CALLBACK_RETRY_DELAYS):
                self._defer_callback(exc, attempt, resume)
                return
            self._report_callback_failure(message, exc)
            result = None
        if isinstance(result, Future):
            result.add_done_callback(lambda done: self._complete_callback_future(done, message, attempt, resume))
        elif self._acknowledge_callback(result):
            self._schedule_callback_worker()

    def _drain_callbacks(self, attempt=0, resume=None) -> None:
        from mabowx.api.chat import _callback_chat_info

        with com_apartment():
            while True:
                with self._callback_condition:
                    if not self._callback_queue or self._stop_event.is_set():
                        self._callback_worker_running = False
                        return
                    message, chat, info = self._callback_queue[0]

                result = None
                for retry in range(attempt, len(_CALLBACK_RETRY_DELAYS) + 1):
                    try:
                        token = _callback_chat_info.set((chat, info) if info is not None else None)
                        try:
                            result = resume() if resume is not None else self.callback(message, chat)
                        finally:
                            _callback_chat_info.reset(token)
                        break
                    except CallbackRetry as exc:
                        self._defer_callback(exc, retry, exc.resume or resume)
                        return
                    except Exception as exc:
                        if retry == len(_CALLBACK_RETRY_DELAYS):
                            self._report_callback_failure(message, exc)
                        elif self._stop_event.wait(_CALLBACK_RETRY_DELAYS[retry]):
                            with self._callback_condition:
                                self._callback_worker_running = False
                            return

                if isinstance(result, Future):
                    result.add_done_callback(lambda done: self._complete_callback_future(done, message, retry, resume))
                    return
                if not self._acknowledge_callback(result):
                    return
                attempt, resume = 0, None


class ListenerManager:
    """管理多个 ChatListener。"""

    def __init__(self, executor_workers: int | None = None) -> None:
        self.executor = ThreadPoolExecutor(
            max_workers=executor_workers or WxParam.LISTENER_EXCUTOR_WORKERS,
            thread_name_prefix="mabowx-callback",
        )
        self.listeners: dict[str, ChatListener] = {}
        self._lock = threading.RLock()
        self._shutdown = False
        self.on_callback_stop = None

    def add(self, nickname: str, chat, callback: Callable) -> bool:
        with self._lock:
            if self._shutdown:
                return False
            if nickname in self.listeners:
                return False
            listener = ChatListener(nickname, chat, callback, self.executor)
            listener.on_callback_stop = self.on_callback_stop
            self.listeners[nickname] = listener
            listener.start()
            return True

    def detach(self, nickname: str):
        with self._lock:
            listener = self.listeners.pop(nickname, None)
            if listener is not None:
                listener.request_stop()
            return listener

    def remove(self, nickname: str, timeout: float = 3.0) -> bool:
        listener = self.detach(nickname)
        if listener is None:
            return False
        listener.stop(timeout=timeout)
        return True

    def rebind(self, nickname: str, chat, callback: Callable | None = None) -> bool:
        """把存活监听任务原子地切换到新 Chat/UIA 对象。"""
        with self._lock:
            listener = self.listeners.get(nickname)
            if listener is None or not listener.is_alive:
                return False
            listener.chat = chat
            if callable(callback):
                listener.callback = callback
            wxlog.info(f"监听任务已热重绑: {nickname!r}")
            return True

    def request_stop_all(self, remove: bool):
        with self._lock:
            listeners = list(self.listeners.values())
            for listener in listeners:
                listener.request_stop()
            if remove:
                self.listeners.clear()
            return listeners

    def stop_all(self, remove: bool = True, timeout: float = 3.0) -> None:
        for listener in self.request_stop_all(remove):
            listener.stop(timeout=timeout)

    def shutdown(self, timeout: float = 3.0, wait: bool = False) -> None:
        """停止监听并关闭回调线程池，供进程退出/连接销毁使用。"""
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        self.stop_all(remove=True, timeout=timeout)
        self.executor.shutdown(wait=wait, cancel_futures=True)

    def active_names(self) -> list[str]:
        """Return registered listener names, including a task winding down."""
        with self._lock:
            return sorted(self.listeners)

    def running_names(self) -> list[str]:
        """Return only listener tasks whose polling threads are alive."""
        with self._lock:
            return sorted(
                name for name, listener in self.listeners.items() if listener.is_alive
            )

    def request_access_refresh(self, names):
        with self._lock:
            for name in names:
                listener = self.listeners.get(name)
                if listener is not None:
                    listener._refresh_controls.set()

    def delivery_status(self) -> dict[str, dict]:
        with self._lock:
            listeners = list(self.listeners.items())
        return {name: listener.delivery_status() for name, listener in listeners}

    def get_chat(self, nickname: str):
        """获取监听中的 Chat 对象；未监听返回 None。"""
        with self._lock:
            listener = self.listeners.get(nickname)
            return listener.chat if listener is not None else None

    def active_count(self) -> int:
        with self._lock:
            return len(self.listeners)

    def is_running(self) -> bool:
        with self._lock:
            return any(listener.is_alive for listener in self.listeners.values())

    def only_chat(self):
        """只有一个监听任务时返回其 Chat，否则返回 None。"""
        with self._lock:
            if len(self.listeners) == 1:
                return next(iter(self.listeners.values())).chat
            return None
