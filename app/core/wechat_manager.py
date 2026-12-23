"""微信管理器：通过 HTTP 与使用 mabowx 的 wx_bot 桥接进程交互。"""

from app.services.work_coordination import coordinated_delivery
from app.services.wechat_file_receipt import FileSendResult

import logging
import math
import os
import re
import time
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Optional, Dict, Any, List, Callable
from dataclasses import dataclass
from urllib.parse import urlparse
import requests
from mabobot_logging import current_log_context
from app.utils.source_message_policy import require_current_source_fresh

from .event_bus import EventBus, get_event_bus, Event, EventType
from ..utils.health_state import ConsecutiveHealthGate, should_resync_connection

# --- wx_bot.py 的地址 ---
WX_BOT_PORT = os.getenv("WX_BOT_PORT", "5555").strip() or "5555"
WX_BOT_URL = os.getenv("WX_BOT_URL", "").strip() or f"http://127.0.0.1:{WX_BOT_PORT}"
LISTENER_API_TIMEOUT_SEC = 75
CONNECTION_MONITOR_INTERVAL_SEC = 5
CONNECTION_FAILURE_THRESHOLD = 3
CONNECTION_RECOVERY_THRESHOLD = 2
TEXT_SEND_API_TIMEOUT_SEC = 30


def _trace_headers(fallback: Optional[str] = None) -> Dict[str, str]:
    return {"X-Trace-ID": current_log_context().get("trace_id") or str(fallback or uuid.uuid4().hex)}


class LinkURLResolutionError(RuntimeError):
    def __init__(self, error_code: str, http_status: Optional[int] = None, *, reason: Optional[str] = None):
        super().__init__(error_code)
        self.error_code = error_code
        self.http_status = http_status
        self.reason = reason


class ImageClipboardConflict(RuntimeError):
    """A background image download should wait for clipboard availability."""


@dataclass(frozen=True)
class ImageDownloadResult:
    file_path: str | None = None
    http_status: int | None = None
    error_code: str | None = None
    retryable: bool = False
    retry_after: float | None = None
    message: str = ""


@dataclass
class MessageInfo:
    """消息信息"""
    content: str
    sender: str
    chat_name: str
    chat_type: str  # user, group
    message_type: str  # text, image, link, quote, video, file, voice
    timestamp: float
    raw_message: Any = None
    sender_remark: Optional[str] = None


class _BridgeSession(requests.Session, threading.local):
    """Each worker owns its connection pool, cookies and proxy settings."""

    def __init__(self):
        super().__init__()
        if (urlparse(WX_BOT_URL).hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}:
            self.trust_env = False


class WeChatManager:
    """
    微信管理器 - API客户端模式
    - 通过HTTP API与独立的wx_bot.py进程通信
    """
    _outbound_locks = {}
    _outbound_guard = threading.Lock()

    def __init__(self, event_bus: Optional[EventBus] = None):
        self.event_bus = event_bus or get_event_bus()
        self.logger = logging.getLogger(__name__)
        self._http = _BridgeSession()
        self._running = False
        self._listened_chats = {}
        self._stats = {
            'messages_received': 0,
            'messages_processed': 0,
            'events_published': 0,
            'last_message_time': None,
            'listened_chats_count': 0
        }
        # 连接监控
        self._connection_monitor_thread: Optional[threading.Thread] = None
        self._monitor_stop_flag = False
        self._last_health: Dict[str, Any] = {
            'wechat_connected': False,
            'wechat_online': False,
            'timestamp': 0
        }
        self._last_reconnected_ts: float = 0.0
        self._last_connection_id: Optional[str] = None
        self._last_health_error_signature: Optional[str] = None
        self._last_health_error_logged_at: float = 0.0

    def _post_outbound(self, endpoint: str, payload: Dict[str, Any], timeout: int) -> requests.Response:
        """
        同一聊天的多段回复按序发送，其他聊天可独立提交。
        单次 UI 事务、目标校验和重试均由 mabowx 内部负责。
        """
        queued = time.monotonic()
        with self.outbound_send_session(payload.get("who") or payload.get("chat_name")):
            require_current_source_fresh()
            if endpoint == "/api/send_files":
                self.logger.info("附件进入微信发送通道", extra={
                    "event": "wechat.files.dispatch", "request_id": payload.get("request_id"),
                    "lock_wait_ms": round((time.monotonic() - queued) * 1000, 1),
                })
            trace_headers = _trace_headers(str(payload.get("request_id") or ""))
            options = {}
            if payload.get("purpose") in {"antigravity-text-send", "antigravity-file-send"}:
                from app.utils.wechat_ingress_auth import sign_message

                if urlparse(WX_BOT_URL).hostname in {"127.0.0.1", "localhost", "::1"} and (signed := sign_message(payload)):
                    trace_headers = {**trace_headers, **signed}
                    options["allow_redirects"] = False
                else:
                    raise requests.RequestException("Antigravity delivery requires the authenticated local WeChat bridge")
            self.logger.debug(
                "Acquired WeChat outbound send lock: endpoint=%s chat=%s",
                endpoint,
                payload.get("who") or payload.get("chat_name")
            )
            return self._http.post(
                f"{WX_BOT_URL}{endpoint}",
                json=payload,
                timeout=timeout,
                headers=trace_headers,
                **options,
            )

    @contextmanager
    def outbound_send_session(self, chat_name):
        """Serialize multipart replies only within their destination chat."""
        with self._outbound_guard:
            if chat_name not in self._outbound_locks:
                self._outbound_locks[chat_name] = threading.RLock()
            lock = self._outbound_locks[chat_name]
        with lock:
            yield

    def start(self) -> bool:
        """启动微信管理器并检查与wx_bot的连接"""
        self.logger.info("Starting WeChat manager (API client mode)...")
        # Scheduled/plugin deliveries must keep this client even when the
        # bridge starts later. The monitor recovers this same instance; initial
        # connectivity must not decide whether a send channel exists at all.
        self.event_bus.context["wx"] = self
        self._last_health = self._get_health()
        self._last_connection_id = self._last_health.get("connection_id") or None
        if self._last_health.get('wechat_connected'):
            self.logger.info("✅ Successfully connected to wx_bot service.")
            self._running = True
            # 启动连接状态监控线程（无论是否连接都开启，便于后续自动恢复）
            self._start_connection_monitor()
            return True
        elif self._last_health.get("health_status") == "paused":
            self._start_connection_monitor()
            return True
        else:
            self.logger.error("❌ Failed to connect to wx_bot service. Please ensure wx_bot.py is running.")
            self._running = False
            # 即使当前未连接，也启动监控线程以便后续自动恢复
            self._start_connection_monitor()
            return False

    def stop(self) -> None:
        """停止微信管理器"""
        self.logger.info("Stopping WeChat manager (API client mode)...")
        self._running = False
        self._monitor_stop_flag = True
        if self._connection_monitor_thread and self._connection_monitor_thread.is_alive():
            self._connection_monitor_thread.join(timeout=5)
        self.logger.info("WeChat manager stopped.")

    def _check_wechat_connection(self) -> bool:
        """通过API检查与wx_bot的连接状态"""
        health = self._get_health()
        return bool(health.get("bridge_reachable") and health.get("wechat_connected"))

    def _health_failure_sample(self, reason: str, error: object, latency_ms: float) -> Dict[str, Any]:
        now = time.time()
        signature = f"{reason}:{type(error).__name__}:{error}"
        if signature != self._last_health_error_signature or now - self._last_health_error_logged_at >= 60:
            self._last_health_error_signature = signature
            self._last_health_error_logged_at = now
            self.logger.warning(
                "wx_bot health request failed: reason=%s latency_ms=%.1f error=%s",
                reason,
                latency_ms,
                error,
            )
        return {
            'bridge_reachable': False,
            'wechat_connected': False,
            'wechat_online': False,
            'health_status': 'unavailable',
            'failure_reason': reason,
            'failure_error': str(error),
            'response_latency_ms': round(latency_ms, 1),
            'online_probe': {},
            'connection_id': None,
            'listeners': {},
            'timestamp': now,
        }

    def processing_status(self):
        try:
            response = self._http.get(f"{WX_BOT_URL}/health", timeout=1)
            response.raise_for_status()
            return response.json().get("message_processing") or {}
        except (requests.RequestException, ValueError):
            return {}

    def _get_health(self) -> Dict[str, Any]:
        """获取 wx_bot 健康状态详情（包含 online/connected）"""
        started = time.perf_counter()
        try:
            response = self._http.get(f"{WX_BOT_URL}/health", timeout=3)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("wx_bot health response is not an object")
            latency_ms = (time.perf_counter() - started) * 1000
            listeners = data.get('listeners') or {}
            self._sync_listened_chats_from_listener_status(listeners)
            self._last_health_error_signature = None
            return {
                'bridge_reachable': True,
                'wechat_connected': bool(data.get('wechat_connected')),
                'wechat_online': bool(data.get('wechat_online')),
                'health_status': data.get('health_status', 'ok'),
                'failure_reason': None,
                'failure_error': None,
                'response_latency_ms': round(latency_ms, 1),
                'online_probe': data.get('online_probe') or {},
                'service_instance_id': data.get('service_instance_id'),
                'connection_generation': data.get('connection_generation'),
                'connection_id': data.get('connection_id'),
                'listeners': listeners,
                'timestamp': data.get('timestamp', time.time())
            }
        except requests.Timeout as e:
            latency_ms = (time.perf_counter() - started) * 1000
            return self._health_failure_sample("bridge_timeout", e, latency_ms)
        except ValueError as e:
            latency_ms = (time.perf_counter() - started) * 1000
            return self._health_failure_sample("invalid_response", e, latency_ms)
        except requests.RequestException as e:
            latency_ms = (time.perf_counter() - started) * 1000
            return self._health_failure_sample("bridge_request_error", e, latency_ms)
        except Exception as e:
            latency_ms = (time.perf_counter() - started) * 1000
            return self._health_failure_sample("health_processing_error", e, latency_ms)

    def _sync_listened_chats_from_listener_status(self, listeners: Dict[str, Any]) -> None:
        """用 wx_bot 的 desired/actual 快照刷新本进程里的活跃监听视图。"""
        if not isinstance(listeners, dict):
            return
        if listeners.get('probe_skipped'):
            return

        desired = listeners.get('desired') or []
        actual = listeners.get('actual') or []
        if not isinstance(desired, list) or not isinstance(actual, list):
            return

        desired_set = set(str(name) for name in desired if name)
        actual_set = set(str(name) for name in actual if name)
        active_set = desired_set & actual_set

        now_ts = time.time()
        for chat_name in active_set:
            self._listened_chats.setdefault(chat_name, {
                'added_time': now_ts,
                'message_count': 0
            })

        for chat_name in list(self._listened_chats.keys()):
            if chat_name not in active_set:
                self._listened_chats.pop(chat_name, None)

        self._stats['listened_chats_count'] = len(self._listened_chats)

    def _start_connection_monitor(self) -> None:
        """启动后台连接监控；确认连续失败后才发布一次重连事件。"""
        if self._connection_monitor_thread and self._connection_monitor_thread.is_alive():
            return

        self._monitor_stop_flag = False

        def _loop():
            self.logger.info("Starting WeChat connection monitor thread...")
            self._last_health = self._get_health()
            health_gate = ConsecutiveHealthGate(
                self._last_health,
                failure_threshold=CONNECTION_FAILURE_THRESHOLD,
                recovery_threshold=CONNECTION_RECOVERY_THRESHOLD,
            )
            while not self._monitor_stop_flag:
                try:
                    current = self._get_health()
                    if current.get("health_status") == "paused":
                        self._last_health = current
                        self._running = False
                        time.sleep(1)
                        continue
                    transition = health_gate.observe(current)
                    if not transition.accepted:
                        if current.get("wechat_connected") and current.get("wechat_online"):
                            self.logger.debug(
                                "Waiting for stable wx_bot recovery %s/%s",
                                transition.consecutive_successes,
                                CONNECTION_RECOVERY_THRESHOLD,
                            )
                        else:
                            self.logger.debug(
                                "Ignoring transient wx_bot health failure %s/%s reason=%s",
                                transition.consecutive_failures,
                                CONNECTION_FAILURE_THRESHOLD,
                                current.get("failure_reason")
                                or (current.get("online_probe") or {}).get("state"),
                            )
                        time.sleep(CONNECTION_MONITOR_INTERVAL_SEC)
                        continue

                    self._last_health = transition.confirmed
                    self._running = transition.healthy
                    if not transition.healthy:
                        if transition.became_unhealthy:
                            self.logger.warning(
                                "wx_bot health confirmed unavailable after %s failures: "
                                "reason=%s latency_ms=%s probe_state=%s",
                                transition.consecutive_failures,
                                transition.confirmed.get("failure_reason") or "wechat_offline",
                                transition.confirmed.get("response_latency_ms"),
                                (transition.confirmed.get("online_probe") or {}).get("state"),
                            )
                        time.sleep(CONNECTION_MONITOR_INTERVAL_SEC)
                        continue

                    connection_id = transition.confirmed.get("connection_id") or None
                    connection_changed = bool(
                        connection_id and connection_id != self._last_connection_id
                    )
                    if should_resync_connection(
                        self._last_connection_id,
                        connection_id,
                        recovered=transition.reconnected,
                    ):
                        now_ts = time.time()
                        should_publish = connection_changed or now_ts - self._last_reconnected_ts > 60
                        if should_publish:
                            self._last_reconnected_ts = now_ts
                            if connection_id:
                                self._last_connection_id = connection_id
                            self.logger.info(
                                "🔄 检测到新的微信连接实例，发布一次监听器同步事件: connection_id=%s",
                                connection_id or "legacy",
                            )
                            try:
                                if self.event_bus:
                                    self.event_bus.publish(
                                        Event(
                                            type=EventType.WECHAT_RECONNECTED,
                                            source="wechat_manager",
                                            data={
                                                "timestamp": now_ts,
                                                "connection_id": connection_id,
                                            }
                                        )
                                    )
                            except Exception as e:
                                self.logger.error(f"发布微信恢复事件失败: {e}")

                    time.sleep(CONNECTION_MONITOR_INTERVAL_SEC)
                except Exception:
                    # 避免监控线程崩溃
                    time.sleep(CONNECTION_MONITOR_INTERVAL_SEC)

        self._connection_monitor_thread = threading.Thread(target=_loop, name="wechat_connection_monitor", daemon=True)
        self._connection_monitor_thread.start()

    def add_listen_chat(self, chat_name: str, exact: bool = False) -> bool:
        """添加监听聊天 - 通过API"""
        try:
            response = self._http.post(
                f"{WX_BOT_URL}/api/add_listener",
                json={"who": chat_name},
                timeout=LISTENER_API_TIMEOUT_SEC
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                self._listened_chats[chat_name] = {
                    'added_time': time.time(),
                    'message_count': 0
                }
                self._stats['listened_chats_count'] = len(self._listened_chats)
                self.logger.debug(f"✅ Successfully added listen chat via API: {chat_name}")
                return True
            else:
                self.logger.error(f"❌ Failed to add listen chat via API: {data.get('message')}")
                return False
        except requests.RequestException as e:
            self.logger.error(f"❌ Failed to call add_listener API: {e}")
            return False

    def remove_listen_chat(self, chat_name: str) -> bool:
        """移除监听聊天 - 通过API"""
        try:
            response = self._http.post(
                f"{WX_BOT_URL}/api/remove_listener",
                json={"who": chat_name},
                timeout=5
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                self.logger.debug(f"✅ Successfully removed listen chat via API: {chat_name}")
                return True
            else:
                self.logger.error(f"❌ Failed to remove listen chat via API: {data.get('message')}")
                return False
        except requests.RequestException as e:
            self.logger.error(f"❌ Failed to call remove_listener API: {e}")
            return False
        finally:
            # 本地视图立即服从用户的停止意图；桥接残留会在重连同步时再次清理。
            self._listened_chats.pop(chat_name, None)
            self._stats['listened_chats_count'] = len(self._listened_chats)

    @coordinated_delivery("send_message")
    def send_message(self, chat_name: str, message: str, at_users: List[str] = None, *, request_id: str = "") -> bool:
        """发送消息 - 通过API"""
        normalized_at_users = [
            str(user).strip().lstrip("@").strip()
            for user in (at_users or [])
            if str(user).strip().lstrip("@").strip()
        ]

        durable_id = request_id
        request_id = durable_id or uuid.uuid4().hex
        try:
            response = self._post_outbound(
                "/api/send_message",
                {
                    "who": chat_name,
                    "message": message,
                    "at_users": normalized_at_users,
                    "request_id": request_id,
                    **({"purpose": "antigravity-text-send"} if durable_id else {}),
                },
                timeout=TEXT_SEND_API_TIMEOUT_SEC,
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                self.logger.debug(
                    "Sent message to %s via API: request_id=%s route=%s attempts=%s message=%s...",
                    chat_name,
                    request_id,
                    data.get("route"),
                    data.get("attempt_count"),
                    "<protected>" if durable_id else message[:50],
                    extra={"event": "wechat.text.send.completed", "request_id": request_id,
                           "chat": chat_name, "outcome": "success"},
                )
                # 增加处理消息计数：只有成功发送回复时才计数
                self._stats['messages_processed'] += 1
                return True
            else:
                self.logger.error("Failed to send message via API: %s", data.get('message'),
                                  extra={"event": "wechat.text.send.failed", "request_id": request_id,
                                         "chat": chat_name, "error_code": "bot_send_failed"})
                return False
        except requests.HTTPError as e:
            response_body = ""
            if e.response is not None:
                response_body = (e.response.text or "").strip()
                if len(response_body) > 1000:
                    response_body = response_body[:1000] + "...<truncated>"
            self.logger.error(
                "Failed to call send_message API: request_id=%s error=%s | response_body=%s",
                request_id,
                e,
                response_body or "<empty>"
            )
            return False
        except (requests.ReadTimeout, requests.ConnectionError) as e:
            # The Flask worker may still be running after the HTTP client stops
            # waiting. Do not retry here; request_id lets the server deduplicate
            # a deliberate status/retry workflow in the future.
            if durable_id and self._confirmed_antigravity_delivery(chat_name, durable_id, "text"):
                self._stats["messages_processed"] += 1
                return True
            self.logger.error(
                "send_message API acknowledgement unavailable; delivery status unknown and client retry suppressed: "
                "request_id=%s chat=%s timeout=%ss error=%s",
                request_id,
                chat_name,
                TEXT_SEND_API_TIMEOUT_SEC,
                e,
            )
            return False
        except requests.RequestException as e:
            self.logger.error(
                "Failed to call send_message API: request_id=%s error=%s",
                request_id,
                e,
            )
            return False

    def _confirmed_antigravity_delivery(self, chat_name, request_id, kind):
        receipt = self._antigravity_delivery_receipt(chat_name, request_id, kind)
        return receipt.get("confirmed") is True

    def _antigravity_delivery_receipt(self, chat_name, request_id, kind):
        from app.utils.wechat_ingress_auth import sign_message

        if urlparse(WX_BOT_URL).hostname not in {"127.0.0.1", "localhost", "::1"}:
            return {}
        body = {"purpose": f"antigravity-{kind}-receipt", "chat_name": chat_name, "request_id": request_id}
        headers = sign_message(body)
        if not headers:
            return {}
        try:
            response = self._http.post(f"{WX_BOT_URL}/api/antigravity_{kind}_receipt", json=body, headers=headers,
                                       timeout=2, allow_redirects=False)
            receipt = response.json() if response.status_code == 200 else None
            return receipt if isinstance(receipt, dict) else {}
        except (requests.RequestException, ValueError):
            return {}

    @coordinated_delivery("quote_message")
    def quote_message(self, chat_name: str, message_id: str, message: str) -> bool:
        """引用指定的已缓存微信消息并回复。"""
        if not message_id:
            return False

        try:
            response = self._post_outbound(
                "/api/quote_message",
                {
                    "chat_name": chat_name,
                    "message_id": message_id,
                    "message": message,
                },
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                self.logger.debug(
                    "Quoted message in %s via API: message_id=%s",
                    chat_name,
                    message_id,
                )
                self._stats['messages_processed'] += 1
                return True

            self.logger.warning(
                "Failed to quote message via API; caller may fall back to plain send: %s",
                data.get("message"),
            )
            return False
        except requests.RequestException as e:
            response_body = ""
            if getattr(e, "response", None) is not None:
                response_body = (e.response.text or "").strip()
                if len(response_body) > 1000:
                    response_body = response_body[:1000] + "...<truncated>"
            self.logger.warning(
                "Failed to call quote_message API; caller may fall back to plain send: %s | response_body=%s",
                e,
                response_body or "<empty>",
            )
            return False

    def tickle(self, chat_name: str, sender: str) -> bool:
        """拍一拍指定聊天中发起互动的成员。"""
        chat_name = str(chat_name or "").strip()
        sender = str(sender or "").strip()
        if not chat_name or not sender:
            return False

        try:
            response = self._post_outbound(
                "/api/tickle_message",
                {"chat_name": chat_name, "sender": sender},
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()
            if data.get("status") == "success":
                self.logger.info("👋 Successfully tickled %s in %s", sender, chat_name)
                self._stats['messages_processed'] += 1
                return True

            self.logger.warning(
                "Failed to tickle %s in %s: %s",
                sender,
                chat_name,
                data.get("message"),
            )
            return False
        except requests.RequestException as e:
            response_body = ""
            if getattr(e, "response", None) is not None:
                response_body = (e.response.text or "").strip()
                if len(response_body) > 1000:
                    response_body = response_body[:1000] + "...<truncated>"
            self.logger.warning(
                "Failed to call tickle_message API: chat=%s sender=%s error=%s | response_body=%s",
                chat_name,
                sender,
                e,
                response_body or "<empty>",
            )
            return False

    # === 历史桥接脚本使用的方法 ===

    def send_files(
        self, chat_name: str, file_paths: List[str], *, request_id: str = "", require_photo_merge: bool = False,
    ) -> bool:
        return bool(self.send_files_result(chat_name, file_paths, request_id=request_id,
                                           require_photo_merge=require_photo_merge))

    @coordinated_delivery("send_files", file_result=True)
    def send_files_result(
        self, chat_name: str, file_paths: List[str], *, request_id: str = "",
        require_photo_merge: bool = False, snapshot_files: bool = False,
    ) -> FileSendResult:
        """Return the bridge's file-level confirmation, including on HTTP errors."""
        paths = [str(file_paths)] if isinstance(file_paths, (str, Path)) else list(map(str, file_paths))
        transport_id = request_id or uuid.uuid4().hex
        payload = {"who": chat_name, "file_paths": paths, "request_id": transport_id}
        if require_photo_merge:
            payload["require_photo_merge"] = True
        if snapshot_files:
            payload["snapshot_files"] = True
        if request_id:
            payload["purpose"] = "antigravity-file-send"
        try:
            response = self._post_outbound("/api/send_files", payload, timeout=600)
            result = FileSendResult.from_receipt(response.json(), paths, request_id=transport_id)
        except (requests.RequestException, ValueError) as exc:
            result = FileSendResult("uncertain", "send_unconfirmed", message=str(exc), request_id=transport_id)
        if request_id and result.state == "uncertain":
            receipt = self._antigravity_delivery_receipt(chat_name, request_id, "file").get("receipt")
            if isinstance(receipt, dict):
                result = FileSendResult.from_receipt(receipt, paths, request_id=transport_id)
        if result:
            self.logger.info("微信已接收 %s 个附件", len(result.accepted_items), extra={
                "event": "wechat.files.accepted", "request_id": transport_id, "outcome": result.state,
                "attachment_metrics": {"submitted": len(result.submitted_items),
                                       "confirmed": len(result.confirmed_items)},
            })
        else:
            self.logger.error("Failed to confirm all files: chat=%s state=%s code=%s request_id=%s message=%s",
                              chat_name, result.state, result.error_code, result.request_id, result.message)
        return result

    @coordinated_delivery("send_url_card")
    def send_url_card(self, chat_name: str, url: str, timeout: int = 30) -> Dict[str, Any]:
        """发送URL卡片 - 通过API"""
        try:
            response = self._post_outbound(
                "/api/send_url_card",
                {"who": chat_name, "url": url},
                timeout=timeout
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                self.logger.info(f"✅ Successfully sent URL card to {chat_name}")
                return {"success": True, "message": "URL card sent successfully"}
            else:
                error_msg = data.get('message', 'Unknown error')
                self.logger.error(f"❌ Failed to send URL card via API: {error_msg}")
                return {"success": False, "message": error_msg}
        except requests.RequestException as e:
            error_msg = f"API request failed: {e}"
            self.logger.error(f"❌ Failed to call send_url_card API: {e}")
            return {"success": False, "message": error_msg}



    def resolve_link_url(self, chat_name: str, message_id: str, timeout: int = 60) -> Optional[str]:
        """按需解析微信链接卡片真实URL。"""
        if not message_id:
            return None
        try:
            return self.resolve_link_url_or_raise(chat_name, message_id, timeout)
        except LinkURLResolutionError as exc:
            self.logger.info(
                "链接卡片 URL 接口返回空值: chat=%s message_id=%s error_code=%s http_status=%s",
                chat_name, message_id, exc.error_code, exc.http_status,
                extra={"event": "wechat.link.resolve.returned_none", "trace_id": _trace_headers(message_id)["X-Trace-ID"],
                       "chat": chat_name, "message_id": message_id, "error_code": exc.error_code,
                       "http_status": exc.http_status},
            )
            return None

    def resolve_link_url_or_raise(self, chat_name: str, message_id: str, timeout: int = 60) -> str:
        """解析链接卡片，并将桥接错误码交给需要记录任务状态的调用方。"""
        trace_id = _trace_headers(message_id)["X-Trace-ID"]
        response = None
        try:
            response = self._http.post(
                f"{WX_BOT_URL}/api/resolve_link_url",
                json={"chat_name": chat_name, "message_id": message_id, "timeout": timeout},
                timeout=max(timeout + 15, 20),
                headers={"X-Trace-ID": trace_id},
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and data.get("status") == "success":
                url = data.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    self.logger.info(f"✅ 成功解析链接卡片URL: {url}")
                    return url
            fallback_code = "url_unavailable"
        except requests.Timeout as exc:
            self.logger.error("链接卡片 URL 解析请求超时: chat=%s message_id=%s", chat_name, message_id)
            raise LinkURLResolutionError("resolve_timeout") from exc
        except requests.HTTPError as exc:
            response = exc.response if exc.response is not None else response
            fallback_code = "bot_http_error"
            data = {}
            if response is not None:
                try:
                    data = response.json()
                except ValueError:
                    pass
        except ValueError:
            fallback_code = "invalid_response"
            data = {}
        except requests.RequestException as exc:
            self.logger.error(
                "链接卡片 URL 解析请求失败: chat=%s message_id=%s reason=%s",
                chat_name, message_id, exc,
            )
            raise LinkURLResolutionError("bot_request_failed") from exc

        payload = data if isinstance(data, dict) else {}
        status_code = response.status_code if response is not None else None
        code = payload.get("error_code")
        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
            code = fallback_code
        reason = payload.get("message")
        if not isinstance(reason, str) or not reason:
            reason = response.reason if response is not None else None
        self.logger.error(
            "❌ 链接卡片URL解析失败: chat=%s message_id=%s status=%s reason=%s",
            chat_name, message_id, status_code, reason,
            extra={"event": "wechat.link.resolve.failed", "trace_id": trace_id,
                   "chat": chat_name, "message_id": message_id, "error_code": code, "http_status": status_code},
        )
        raise LinkURLResolutionError(code, status_code, reason=reason)

    def download_quote_video(self, chat_name: str, message_id: str = None) -> Optional[str]:
        """按需打开微信预览并下载引用视频。"""
        media_label = "视频"
        # wx_bot 会合并相同 message_id 的并发请求。首次超时留足正常 UI
        # 下载时间，避免 5~10 秒的短超时制造仍在后台执行的重复请求。
        retry_configs = [
            {"attempt": 1, "timeout": 45, "description": "首次尝试"},
            {"attempt": 2, "timeout": 135, "description": "第二次重试"},
        ]

        last_exception = None

        for config in retry_configs:
            attempt = config["attempt"]
            timeout = config["timeout"]
            description = config["description"]

            try:
                self.logger.info(
                    "%s %s - 下载引用%s (消息ID: %s, 超时: %s秒)",
                    "🎬",
                    description,
                    media_label,
                    message_id,
                    timeout,
                )

                response = self._http.post(
                    f"{WX_BOT_URL}/api/download_quote_video_on_demand",
                    json={
                        "chat_name": chat_name,
                        "message_id": message_id,
                        "timeout": 120,
                    },
                    timeout=timeout,
                    headers=_trace_headers(message_id),
                )
                try:
                    data = response.json()
                except ValueError:
                    data = {}
                if not response.ok:
                    code = str(data.get("error_code") or "http_error")
                    reason = str(data.get("message") or response.reason)
                    self.logger.warning("引用%s下载失败: message_id=%s status=%s code=%s reason=%s",
                                        media_label, message_id, response.status_code, code, reason)
                    last_exception = RuntimeError(f"{code}: {reason}")
                    if code in {"preview_busy_unowned", "image_identity_mismatch"} or response.status_code < 500:
                        break
                    if attempt < len(retry_configs):
                        time.sleep(1)
                    continue

                if data.get("status") == "success":
                    file_path = data.get("file_path")
                    if file_path:
                        self.logger.info(f"✅ 成功下载引用{media_label} (第{attempt}次尝试): {file_path}")
                        return file_path
                    else:
                        self.logger.error(f"❌ 第{attempt}次尝试失败: API未返回文件路径")
                        last_exception = Exception("API未返回文件路径")
                        continue
                else:
                    error_msg = data.get('message', '未知错误')
                    self.logger.error(f"❌ 第{attempt}次尝试失败: {error_msg}")
                    last_exception = Exception(f"API返回错误: {error_msg}")

                    # 如果是服务器错误，等待后重试
                    if response.status_code >= 500:
                        if attempt < len(retry_configs):
                            time.sleep(1)
                    else:
                        # 客户端错误（如400、404）直接返回失败
                        break

            except requests.exceptions.Timeout as e:
                self.logger.warning(f"⏰ 第{attempt}次尝试超时 ({timeout}秒): {e}")
                last_exception = e
                # 超时后立即重试，因为可能是网络波动

            except requests.exceptions.ConnectionError as e:
                self.logger.warning(f"🔗 第{attempt}次尝试连接失败: {e}")
                last_exception = e
                if attempt < len(retry_configs):
                    time.sleep(1)

            except requests.RequestException as e:
                self.logger.error(f"❌ 第{attempt}次尝试网络请求失败: {e}")
                last_exception = e
                if attempt < len(retry_configs):
                    time.sleep(1)

        # 所有重试都失败了
        self.logger.error(f"❌ 引用{media_label}下载失败 - 消息ID: {message_id}，已尝试{attempt}次")
        if last_exception:
            self.logger.error(f"最后一次错误: {last_exception}")
        return None

    def download_quote_image(self, chat_name: str, message_id: str = None) -> Optional[str]:
        """兼容仅需要文件路径的调用方。"""
        result = self.download_quote_image_result(chat_name, message_id)
        if not result.file_path:
            self.logger.warning("引用图片下载失败: message_id=%s status=%s code=%s reason=%s",
                                message_id, result.http_status, result.error_code, result.message)
        return result.file_path

    def download_quote_image_result(self, chat_name: str, message_id: str, *,
                                    timeout: float | None = None) -> ImageDownloadResult:
        """下载精确绑定的引用图片，显式时限仅发起一次请求。"""
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            return ImageDownloadResult(error_code="invalid_request", message="无效的引用图片下载时限")
        payload = {"chat_name": chat_name, "message_id": message_id, "timeout": 30 if timeout is None else min(timeout, 30)}
        timeouts = (timeout,) if timeout is not None else (30, 90)
        for index, request_timeout in enumerate(timeouts):
            result = self._request_image_download(payload, request_timeout, quote=True)
            if not result.retryable or result.http_status == 409 or index == len(timeouts) - 1:
                return result
            if result.error_code != "image_download_timeout":
                time.sleep(1)
        return result

    def download_image_message(self, chat_name: str, message_id: str, *,
                               prefetch_timeout: float | None = None) -> Optional[str]:
        """Compatibility interface for callers that only need the downloaded path."""
        result = self.download_image_message_result(chat_name, message_id, prefetch_timeout=prefetch_timeout)
        if not result.file_path:
            self.logger.warning("图片下载失败: message_id=%s status=%s code=%s reason=%s",
                                message_id, result.http_status, result.error_code, result.message)
            if prefetch_timeout is not None and result.http_status == 409:
                raise ImageClipboardConflict(result.message)
        return result.file_path

    def download_image_message_result(self, chat_name: str, message_id: str, *,
                                      prefetch_timeout: float | None = None,
                                      timeout: float | None = None,
                                      can_retry: Callable[[], bool] | None = None) -> ImageDownloadResult:
        """Use a total budget for prefetch, or one regular request with an explicit timeout."""
        payload = {"chat_name": chat_name, "message_id": message_id}
        if prefetch_timeout is not None:
            if not math.isfinite(prefetch_timeout) or not 0 < prefetch_timeout <= 30:
                return ImageDownloadResult(error_code="invalid_prefetch_timeout", message="无效的图片预取时限")
            deadline = time.monotonic() + prefetch_timeout
            for short_delay in (0.8, 1.5, None):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = self._request_image_download({**payload, "prefetch_timeout": remaining}, remaining)
                if not result.retryable or short_delay is None:
                    return result
                delay = result.retry_after if result.retry_after is not None else short_delay
                if time.monotonic() + delay >= deadline or (can_retry is not None and not can_retry()):
                    return result
                time.sleep(delay)
                if can_retry is not None and not can_retry():
                    return result
            return ImageDownloadResult(error_code="image_download_timeout", retryable=True,
                                       message="图片预取超时")

        timeouts = (timeout,) if timeout is not None else (30, 90)
        for index, request_timeout in enumerate(timeouts):
            result = self._request_image_download(payload, request_timeout)
            if not result.retryable or result.http_status == 409 or index == len(timeouts) - 1:
                return result
            time.sleep(0.5 if result.http_status is None and result.error_code == "image_download_timeout" else 1)
        return result

    def _request_image_download(self, payload, timeout, *, quote=False) -> ImageDownloadResult:
        endpoint = "download_quote_image_on_demand" if quote else "download_image_message"
        try:
            response = self._http.post(
                f"{WX_BOT_URL}/api/{endpoint}",
                json=payload,
                timeout=timeout,
                headers=_trace_headers(payload["message_id"]),
            )
        except requests.exceptions.Timeout:
            return ImageDownloadResult(error_code="image_download_timeout", retryable=True, message="微信桥接请求超时")
        except requests.RequestException:
            return ImageDownloadResult(error_code="image_download_transport_error", retryable=True, message="微信桥接请求失败")

        try:
            body = response.json()
        except ValueError:
            body = {}
        data = body if isinstance(body, dict) else {}
        status, http_status = data.get("status"), response.status_code
        path = data.get("file_path")
        if response.ok and status == "success" and isinstance(path, str) and path:
            return ImageDownloadResult(file_path=path, http_status=http_status)

        code = data.get("error_code")
        if not isinstance(code, str) or not code:
            code = (
                "clipboard_busy" if http_status == 409 else
                "message_not_found" if quote and http_status == 404 else
                "image_download_no_path" if status == "success" else "http_error"
            )
        try:
            retry_after = float(data.get("retry_after", response.headers.get("Retry-After")))
            if not math.isfinite(retry_after) or retry_after < 0:
                retry_after = None
        except (TypeError, ValueError, OverflowError):
            retry_after = None
        terminal = status == "identity_rejected" or code in {
            "clipboard_snapshot_unsupported", "image_identity_mismatch", "preview_busy_unowned",
        }
        retryable = not terminal and (
            code == "clipboard_busy" or status in ("retryable", "busy", "success")
            or http_status in {408, 429, 500, 502, 503, 504}
        )
        return ImageDownloadResult(
            http_status=http_status, error_code=code, retryable=retryable, retry_after=retry_after,
            message=str(data.get("message") or response.reason or "微信桥接未返回图片"),
        )

    def get_chat_info(self, chat_name: str) -> Dict[str, Any]:
        """获取聊天信息 - 通过API（模拟chat.ChatInfo()）"""
        try:
            response = self._http.post(
                f"{WX_BOT_URL}/api/get_chat_info",
                json={"who": chat_name},
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                chat_info = data.get("chat_info", {})
                self.logger.debug(f"Successfully got chat info for {chat_name}")
                return chat_info
            else:
                self.logger.error(f"Failed to get chat info via API: {data.get('message')}")
                return {}
        except requests.RequestException as e:
            self.logger.error(f"Failed to call get_chat_info API: {e}")
            return {}

    def keep_running(self) -> None:
        """保持运行 - 通过API（模拟wx.KeepRunning()）"""
        try:
            response = self._http.post(
                f"{WX_BOT_URL}/api/keep_running",
                json={},
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                self.logger.info("✅ Successfully started KeepRunning mode")
            else:
                self.logger.error(f"Failed to start KeepRunning via API: {data.get('message')}")
        except requests.RequestException as e:
            self.logger.error(f"Failed to call keep_running API: {e}")

    def restart_wechat(self) -> bool:
        """重启微信连接 - 通过API"""
        try:
            self.logger.info("🔄 Requesting WeChat restart...")
            response = self._http.post(
                f"{WX_BOT_URL}/api/restart_wechat",
                json={},
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                self.logger.info("✅ WeChat restart request submitted successfully")
                return True
            else:
                self.logger.error(f"Failed to restart WeChat via API: {data.get('message')}")
                return False
        except requests.RequestException as e:
            self.logger.error(f"Failed to call restart_wechat API: {e}")
            return False

    # === 原有方法保持不变 ===

    def get_all_friends(self, keywords: str = None) -> List[Dict[str, Any]]:
        """获取所有好友 - 通过API"""
        try:
            params = {"keywords": keywords} if keywords else {}
            response = self._http.get(f"{WX_BOT_URL}/api/get_friends", params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                return data.get("friends", [])
            else:
                self.logger.error(f"Failed to get friends list via API: {data.get('message')}")
                return []
        except requests.RequestException as e:
            self.logger.error(f"Failed to call get_friends API: {e}")
            return []

    def get_recent_groups(self) -> List[Dict[str, Any]]:
        """获取最近群聊列表 - 通过API"""
        try:
            response = self._http.get(f"{WX_BOT_URL}/api/get_groups", timeout=10)
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                return data.get("groups", [])
            else:
                self.logger.error(f"Failed to get groups list via API: {data.get('message')}")
                return []
        except requests.RequestException as e:
            self.logger.error(f"Failed to call get_groups API: {e}")
            return []

    def get_current_chat_info(self) -> Dict[str, Any]:
        """获取当前聊天信息 - 通过API"""
        try:
            response = self._http.get(f"{WX_BOT_URL}/api/get_current_chat", timeout=10)
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                return data.get("chat_info", {})
            else:
                self.logger.error(f"Failed to get current chat info via API: {data.get('message')}")
                return {}
        except requests.RequestException as e:
            self.logger.error(f"Failed to call get_current_chat API: {e}")
            return {}

    def get_my_info(self) -> Dict[str, Any]:
        """获取当前用户信息 - 通过API"""
        try:
            response = self._http.get(f"{WX_BOT_URL}/api/get_my_info", timeout=10)
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                return data.get("info", {})
            else:
                self.logger.error(f"Failed to get my info via API: {data.get('message')}")
                return {}
        except requests.RequestException as e:
            self.logger.error(f"Failed to call get_my_info API: {e}")
            return {}

    def get_listened_chats(self) -> Dict[str, Dict[str, Any]]:
        """获取正在监听的聊天列表"""
        self.get_listener_status()
        return self._listened_chats.copy()

    def get_listener_status(self) -> Dict[str, Any]:
        """获取 wx_bot 侧期望监听、实际监听窗口和缺失项。"""
        try:
            response = self._http.get(f"{WX_BOT_URL}/api/listeners/status", timeout=5)
            response.raise_for_status()
            data = response.json()
            if data.get("status") == "success":
                self._sync_listened_chats_from_listener_status(data)
            return data
        except requests.RequestException as e:
            self.logger.warning(f"Failed to call listeners status API: {e}")
            return {
                "status": "error",
                "message": str(e),
                "desired": [],
                "actual": [],
                "missing": []
            }

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息；状态页使用监控线程缓存，不额外请求 wx_bot。"""
        cached_health = self.get_cached_health()
        listener_status = cached_health.get('listeners') or {}
        return {
            **self._stats,
            'connected': bool(cached_health.get('wechat_connected')),
            'running': self._running,
            'bridge_reachable': bool(cached_health.get('bridge_reachable')),
            'health_status': cached_health.get('health_status'),
            'connection_id': cached_health.get('connection_id'),
            'online_probe': cached_health.get('online_probe') or {},
            'listened_chats': list(self._listened_chats.keys()),
            'listener_status': listener_status
        }

    def is_connected(self) -> bool:
        """检查是否连接"""
        return self._check_wechat_connection()

    def get_cached_health(self) -> Dict[str, Any]:
        """返回监控线程最近确认的健康状态，不发起新的桥接请求。"""
        return dict(self._last_health)

    def is_connected_cached(self) -> bool:
        """供健康检查等只读路径使用，避免探针反过来阻塞服务。"""
        return bool(self._last_health.get('wechat_connected'))

    def is_online(self) -> bool:
        """检查微信是否在线 - 通过API（模拟wx.IsOnline()）"""
        try:
            response = self._http.get(
                f"{WX_BOT_URL}/api/is_online",
                timeout=5
            )
            response.raise_for_status()
            data = response.json()

            if data.get("status") == "success":
                online = data.get("online", False)
                self.logger.debug(f"WeChat online status: {online}")
                return online
            else:
                self.logger.warning(f"Failed to check online status via API: {data.get('message')}")
                return False
        except requests.RequestException as e:
            self.logger.warning(f"Failed to call is_online API: {e}")
            return False

    # === 兼容性方法 - 保持现有桥接接口 ===

    def SendFiles(self, filepath: str | List[str], who: str, *, require_photo_merge: bool = False) -> bool:
        """兼容性方法 - 发送文件（保持原有接口风格）"""
        paths = list(filepath) if isinstance(filepath, (list, tuple)) else [filepath]
        options = {"require_photo_merge": True} if require_photo_merge else {}
        return self.send_files(who, paths, **options)

    def SendUrlCard(self, url: str, friends: str, timeout: int = 30) -> Dict[str, Any]:
        """兼容性方法 - 发送URL卡片（保持原有接口风格）"""
        return self.send_url_card(friends, url, timeout)

    def AddListenChat(self, user_name: str, callback=None) -> bool:
        """兼容性方法 - 添加监听聊天（保持原有接口风格）"""
        # 注意：callback参数在API模式下不适用，消息通过event_bus处理
        if callback:
            self.logger.warning("callback parameter is ignored in API mode. Messages are handled via event_bus.")
        return self.add_listen_chat(user_name)

    def KeepRunning(self) -> None:
        """兼容性方法 - 保持运行（保持原有接口风格）"""
        self.keep_running()
