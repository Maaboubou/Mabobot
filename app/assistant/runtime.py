"""Application-owned lifecycle for the core Codex assistant."""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional

from app.assistant.handler import AssistantHandler
from app.core.event_bus import Event, EventBus, EventType


logger = logging.getLogger(__name__)

ASSISTANT_OWNER_ID = "assistant"


class AssistantRuntime:
    """Own the first-class assistant independently from PluginManager."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._event_bus: Optional[EventBus] = None
        self._handler: Optional[AssistantHandler] = None
        self._listener_ids: List[str] = []
        self._last_error = ""
        self._quote_prefetch = None
        self._image_prefetch = None
        self._tasks = None

    @property
    def handler(self) -> Optional[AssistantHandler]:
        with self._lock:
            return self._handler

    @property
    def task_supervisor(self):
        with self._lock:
            return self._tasks

    def _handle_text(self, event: Event):
        self._enqueue_reply(event, "handle_text_message")

    def _handle_quote_image(self, event: Event):
        self._enqueue_reply(event, "handle_quote_image_message")

    def _handle_quote_video(self, event: Event):
        self._enqueue_reply(event, "handle_quote_video_message")

    def _handle_native_media(self, event: Event):
        if (event.type == EventType.IMAGE_MESSAGE_RECEIVED and event.data.get("chat_type") == "group"
                and not event.data.get("bot_mentioned")):
            return
        self._enqueue_reply(event, "handle_antigravity_message", native_only=True)

    def _enqueue_reply(self, event: Event, handler_name: str, *, native_only: bool = False):
        with self._lock:
            handler, tasks, event_bus = self._handler, self._tasks, self._event_bus
        if handler is None or tasks is None or event_bus is None:
            return

        chat_id = event.context.get("chat_id")

        def still_authorized(queued_event):
            listeners, _, _ = event_bus.eligible_listeners(queued_event)
            return queued_event.context.get("chat_id") == chat_id and any(
                item.owner_kind == "core" and item.plugin_name == ASSISTANT_OWNER_ID
                for item in listeners
            )

        tasks.enqueue(
            event, getattr(handler, handler_name), native_only=native_only,
            authorize=still_authorized if chat_id is not None else None,
        )

    def start(self, event_bus: EventBus) -> bool:
        with self._lock:
            if self._handler is not None:
                return True
            self._event_bus = event_bus
            self._last_error = ""

        handler: Optional[AssistantHandler] = None
        listener_ids: List[str] = []
        try:
            handler = AssistantHandler(context=None)
            handler.event_bus = event_bus
            from app.assistant.task_supervisor import AssistantTaskSupervisor
            from app.services.codex_app_server import CodexThreadStateStore
            self._tasks = AssistantTaskSupervisor(CodexThreadStateStore())
            subscriptions = (
                (EventType.TEXT_MESSAGE_RECEIVED, self._handle_text, "text"),
                (EventType.IMAGE_MESSAGE_RECEIVED, self._handle_native_media, "native-image"),
                (EventType.LINK_MESSAGE_RECEIVED, self._handle_native_media, "native-link"),
                (EventType.QUOTE_IMAGE_MESSAGE_RECEIVED, self._handle_quote_image, "quote-image"),
                (EventType.QUOTE_VIDEO_MESSAGE_RECEIVED, self._handle_quote_video, "quote-video"),
                (EventType.QUOTE_TEXT_MESSAGE_RECEIVED, self._handle_text, "quote-text"),
                (EventType.CHATBOT_FOLLOWUP_APPROVED, self._handle_text, "followup-approved"),
            )
            for event_type, callback, key in subscriptions:
                listener_ids.append(
                    event_bus.subscribe(
                        event_type=event_type,
                        handler=callback,
                        plugin_name=ASSISTANT_OWNER_ID,
                        listener_key=f"assistant:{key}",
                        handler_name=callback.__name__,
                        order_index=0,
                        order_source="core_fixed_fallback",
                        owner_kind="core",
                        permission_key="assistant_policy",
                        display_name="AI 助手",
                    )
                )

            with self._lock:
                self._handler = handler
                self._listener_ids = listener_ids
                from app.assistant.quote_prefetch import ImagePrefetch, QuoteImagePrefetch
                self._quote_prefetch = QuoteImagePrefetch(handler, event_bus.db_session_factory)
                self._image_prefetch = ImagePrefetch(handler, event_bus.db_session_factory)
                event_bus.context["quote_image_prefetch"] = self._quote_prefetch.submit
                event_bus.context["image_prefetch"] = self._image_prefetch.submit
                event_bus.context["assistant_task_control"] = lambda event: self._tasks.submit_control(
                    event, event_bus.db_session_factory, self.handler) if self._tasks and self.handler else None
            logger.info("Core Codex assistant started with %s listeners", len(listener_ids))
            return True
        except Exception as exc:
            for listener_id in listener_ids:
                event_bus.unsubscribe(listener_id)
            for key, resource in (("quote_image_prefetch", self._quote_prefetch),
                                  ("image_prefetch", self._image_prefetch),
                                  ("assistant_task_control", self._tasks)):
                event_bus.context.pop(key, None)
                if resource is not None:
                    resource.close()
            self._quote_prefetch = self._image_prefetch = self._tasks = None
            if handler is not None:
                try:
                    handler.close()
                except Exception:
                    logger.debug("Assistant cleanup after failed start also failed", exc_info=True)
            with self._lock:
                self._handler = None
                self._listener_ids = []
                self._last_error = str(exc)
            logger.exception("Core Codex assistant failed to start; plugins remain available")
            return False

    def stop(self) -> None:
        with self._lock:
            event_bus = self._event_bus
            listener_ids = list(self._listener_ids)
            handler = self._handler
            prefetch = self._quote_prefetch
            image_prefetch = self._image_prefetch
            tasks = self._tasks
            self._tasks = None
            self._image_prefetch = None
            self._quote_prefetch = None
            self._listener_ids = []
            self._handler = None
            self._event_bus = None
        if event_bus is not None:
            event_bus.context.pop("quote_image_prefetch", None)
            event_bus.context.pop("image_prefetch", None)
            event_bus.context.pop("assistant_task_control", None)
            for listener_id in listener_ids:
                event_bus.unsubscribe(listener_id)
        if prefetch is not None:
            prefetch.close()
        if image_prefetch is not None:
            image_prefetch.close()
        if tasks is not None:
            tasks.close()
        if handler is not None:
            try:
                handler.close()
            except Exception:
                logger.exception("Core Codex assistant failed to close cleanly")

    def reconcile_native_delivery(self, service, run_id, manager):
        from app.services.execution_contracts import ExecutionError

        with self._lock:
            tasks = self._tasks
        if tasks is None or manager is None:
            raise ExecutionError("delivery_unavailable", "微信桥接或助手任务账本暂不可用")
        return tasks.reconcile_native_delivery(service, run_id, manager._confirmed_antigravity_delivery)

    def restart(self) -> bool:
        with self._lock:
            event_bus = self._event_bus
        if event_bus is None:
            return False
        # Settings saves must not cancel a turn or lose its background owner.
        try:
            replacement = AssistantHandler(context=None)
            replacement.event_bus = event_bus
            with self._lock:
                old = self._handler
                self._handler = replacement
                if self._quote_prefetch:
                    self._quote_prefetch.handler = replacement
                if self._image_prefetch:
                    self._image_prefetch.handler = replacement
            if old is not None:
                # close() only retires follow-up timers/judges. Existing reply
                # calls keep their handler reference and continue normally.
                old.close()
            return True
        except Exception:
            logger.exception("Assistant settings reload failed")
            return False

    def status(self) -> Dict[str, Any]:
        with self._lock:
            handler = self._handler
            error = self._last_error
            listener_count = len(self._listener_ids)
        return {
            "component": ASSISTANT_OWNER_ID,
            "status": "ready" if handler is not None else ("degraded" if error else "stopped"),
            "ready": handler is not None,
            "listener_count": listener_count,
            "pending_followups": len(handler._followup_sessions) if handler is not None else 0,
            "error": error,
            "tasks": self._tasks.status() if self._tasks else [],
        }

_assistant_runtime: Optional[AssistantRuntime] = None


def get_assistant_runtime() -> AssistantRuntime:
    global _assistant_runtime
    if _assistant_runtime is None:
        _assistant_runtime = AssistantRuntime()
    return _assistant_runtime


def get_assistant_handler() -> Optional[AssistantHandler]:
    """Return the live handler without exposing a plugin-style global."""
    return get_assistant_runtime().handler
