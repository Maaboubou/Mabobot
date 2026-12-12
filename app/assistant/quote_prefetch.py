"""Capture images independently of chat and model queues."""

from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
import hashlib
import logging
from pathlib import Path
import shutil
import threading
import time

from app.core.event_bus import EventType, _parse_sender_blacklist
from app.core.wechat_manager import ImageClipboardConflict, ImageDownloadResult
from app.history.attachments import archive_image_attempt, attachment_attempt_time, attachment_failure, quote_has_image
from app.models.assistant_policy import AssistantChatPolicy
from app.models.user_permission import WeChatUser
from app.services.chat_logging_policy import is_logger_grant
from app.services.plugin_config_context import plugin_config_scope
from app.utils.source_message_policy import event_is_fresh


logger = logging.getLogger(__name__)
PREFETCH_CONTEXT_KEY = "quote_image_prefetch"
QUOTE_PREFETCH_TIMEOUT = 135
IMAGE_PREFETCH_TIMEOUT = 15


def capture_quote_image(wx, chat, bridge_key):
    download = getattr(wx, "download_quote_image_result", None)
    if callable(download):
        return download(chat, bridge_key)
    path = wx.download_quote_image(chat, message_id=bridge_key)
    return ImageDownloadResult(file_path=path, error_code=None if path else "quote_media_download_failed")


class QuoteImagePrefetch:
    event_types = {EventType.QUOTE_MESSAGE_RECEIVED, EventType.QUOTE_IMAGE_MESSAGE_RECEIVED}
    path_key = "quote_image_path"
    context_key = PREFETCH_CONTEXT_KEY
    download_method = "download_quote_image"
    default_directory = "data/quote_image_prefetch"
    max_workers = 2
    max_pending = 8
    expire_cache = True

    def __init__(self, handler, db_session_factory, directory=None):
        self.handler = handler
        self.db_session_factory = db_session_factory
        self.directory = Path(directory or Path(__file__).resolve().parents[2] / self.default_directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix=self.context_key)
        self._slots = threading.BoundedSemaphore(self.max_pending)
        self._lock = threading.Lock()
        self._pending = {}
        self._closed = False
        # Only files owned by this cache are expired; WeChat originals remain.
        if self.expire_cache:
            for path in self.directory.glob("*"):
                if path.is_file() and time.time() - path.stat().st_mtime > 86400:
                    path.unlink(missing_ok=True)

    def _allowed(self, event):
        if not event_is_fresh(event):
            return False
        data = event.data
        chat = str(data.get("chat_name") or "")
        sender = str(data.get("sender") or "").strip()
        with self.db_session_factory() as db:
            user = db.query(WeChatUser).filter(WeChatUser.chat_name == chat).first()
            if user is None:
                return False
            policy = db.query(AssistantChatPolicy).filter(AssistantChatPolicy.user_id == user.id).first()
            if not policy or not policy.enabled:
                return False
            if sender in _parse_sender_blacklist(user.sender_blacklist):
                return False
        if self.handler._is_sender_ignored(chat, sender):
            return False
        chat_type = data.get("chat_type", "")
        if not self.handler._should_respond(data.get("message", ""), chat_type):
            return False
        return chat_type in {"private", "friend", "user"} or (
            chat_type == "group" and self.handler.allow_mention_trigger
            and self.handler._event_mentions_bot(event)
        )

    def submit(self, event):
        if event.type not in self.event_types or event.source != "wx_bot_internal":
            return
        if not self._needs_capture(event):
            return
        key = (str(event.data.get("chat_name") or ""), str(event.data.get("message_id") or event.id))
        with self._lock:
            if self._closed:
                return
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items()
                             if not v[1].done() or now - v[0] < 600}
            if key in self._pending:
                event.context[self.context_key] = self._pending[key][1]
                return
            if not self._slots.acquire(blocking=False):
                logger.warning("图片预取队列已满: kind=%s chat=%s message_id=%s", self.context_key, *key)
                return
            try:
                future = self._pool.submit(self._capture, event, key)
            except Exception:
                self._slots.release()
                raise
            future.add_done_callback(lambda _future: self._slots.release())
            self._pending[key] = (now, future)
            event.context[self.context_key] = future

    def _needs_capture(self, event):
        return (bool(event.data.get("message_id")) and not event.data.get(self.path_key)
                and (event.type == EventType.QUOTE_IMAGE_MESSAGE_RECEIVED or quote_has_image(event.data)))

    def _capture(self, event, key):
        from app.services.message_processing import processing
        if not processing.accept(event):
            return None
        attempted_at = attachment_attempt_time()
        try:
            if self._closed or not self._allowed(event):
                return None
            if not event.data.get(self.path_key) and event.context.get("wx") is None:
                return None
            started = time.monotonic()
            logger.info("图片开始提前保存: kind=%s chat=%s message_id=%s ingress_wait_ms=%.0f",
                        self.download_method, *key, max(0, time.time() - event.timestamp) * 1000)
            result = self._save(self._download(event, key), key, attempted_at=attempted_at)
            logger.info("图片预取结束: kind=%s chat=%s message_id=%s status=%s code=%s elapsed_ms=%.0f",
                        self.context_key, *key, result["status"], result.get("error_code"),
                        (time.monotonic() - started) * 1000)
            return result
        except Exception as exc:
            logger.warning("图片提前保存失败: kind=%s chat=%s message_id=%s error=%s",
                           self.context_key, *key, type(exc).__name__)
            return attachment_failure("image_prefetch_failed", retryable=True, attempted_at=attempted_at)

    def _download(self, event, key):
        return capture_quote_image(event.context["wx"], *key)

    def _save(self, download, key, *, attempted_at):
        if not download.file_path:
            return attachment_failure(download.error_code, retryable=download.retryable, attempted_at=attempted_at)
        source = Path(download.file_path)
        if not source.is_file():
            return attachment_failure("image_file_missing", retryable=True, attempted_at=attempted_at)
        digest = hashlib.sha256("\x1f".join(key).encode()).hexdigest()
        suffix = source.suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}:
            suffix = ".image"
        destination = self.directory / (digest + suffix)
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        try:
            shutil.copyfile(source, temporary)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return {"path": str(destination), "status": "ready"}

    def close(self):
        with self._lock:
            self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)


class ImagePrefetch(QuoteImagePrefetch):
    """Save ordinary images while their rows are still visible, before the chat queue."""
    event_types = {EventType.IMAGE_MESSAGE_RECEIVED}
    path_key = "file_path"
    context_key = "image_prefetch"
    download_method = "download_image_message"
    default_directory = "data/chat_archive/media"
    max_workers = 1
    max_pending = 16
    expire_cache = False

    def _allowed(self, event):
        from app.plugins.builtin_chat_logger.main import chat_logger_plugin
        if not event_is_fresh(event):
            return False
        if chat_logger_plugin is None:
            return False
        sender = str(event.data.get("sender") or "").strip()
        with self.db_session_factory() as db:
            user = db.query(WeChatUser).filter(WeChatUser.chat_name == event.data.get("chat_name")).first()
            if not user or not sender or sender in _parse_sender_blacklist(user.sender_blacklist):
                return False
            if not any(is_logger_grant(p.plugin_name) for p in user.permissions):
                return False
            chat_id = user.id
        with plugin_config_scope(chat_id=chat_id, session_factory=self.db_session_factory):
            return "image" in (chat_logger_plugin.log_message_types or ()) and (
                chat_logger_plugin.is_image_enrichment_enabled(chat_id=chat_id)
                or chat_logger_plugin.is_attachment_path_enabled(chat_id=chat_id)
            )

    def _needs_capture(self, event):
        return bool(event.data.get("message_id") or event.data.get(self.path_key))

    def _download(self, event, key):
        source = event.data.get(self.path_key)
        wx = event.context.get("wx")
        if source or wx is None:
            return source
        download = getattr(wx, "download_image_message_result", None)
        if callable(download):
            return download(*key, prefetch_timeout=IMAGE_PREFETCH_TIMEOUT,
                            can_retry=lambda: not self._closed and event_is_fresh(event))
        try:
            return wx.download_image_message(key[0], message_id=key[1], prefetch_timeout=IMAGE_PREFETCH_TIMEOUT)
        except ImageClipboardConflict:
            return ImageDownloadResult(error_code="clipboard_conflict", retryable=True)

    def _save(self, source, key, *, attempted_at):
        if isinstance(source, ImageDownloadResult):
            if not source.file_path:
                return attachment_failure(source.error_code, retryable=source.retryable, attempted_at=attempted_at)
            source = source.file_path
        return archive_image_attempt(self.directory, key[0], source, attempted_at=attempted_at)


def resolve_quote_image_prefetch(event):
    future = event.context.get(PREFETCH_CONTEXT_KEY)
    if not isinstance(future, Future):
        return
    try:
        result = future.result(timeout=QUOTE_PREFETCH_TIMEOUT)
    except CancelledError:
        result = attachment_failure("image_prefetch_cancelled", retryable=True)
    except TimeoutError:
        result = attachment_failure("image_prefetch_timeout", retryable=True)
    except Exception:
        result = attachment_failure("image_prefetch_failed", retryable=True)
    if result is None:
        return
    event.data["quote_image_prefetch_attempted"] = True
    if result.get("status") == "ready":
        event.data["quote_image_path"] = result["path"]
    else:
        event.data["quote_image_prefetch_error"] = result.get("error", "预取失败")
