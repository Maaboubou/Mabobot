"""
聊天记录插件
专门负责无差别记录所有聊天消息
"""

import base64
from concurrent.futures import CancelledError, Future
from contextvars import copy_context
import logging
import os
import time
from app.core.event_bus import Event, EventType
from app.assistant.chat_log import ChatLogManager
from app.assistant.quote_prefetch import PREFETCH_CONTEXT_KEY, QUOTE_PREFETCH_TIMEOUT, capture_quote_image
from app.history.attachments import (
    archive_image_attempt, attachment_attempt_time, attachment_failure, attachment_metadata,
    begin_attachment, finish_attachment, quote_has_image,
)
from app.plugins.builtin_chat_logger.image_understanding import understand_image
from app.services.plugin_config_context import ScopedConfigAttribute
from app.utils.plugin_config import get_config

logger = logging.getLogger(__name__)
IMAGE_FIRST_WRITE_WAIT = 2.0


class ChatLoggerPlugin:
    """聊天记录插件主类"""

    @staticmethod
    def _archive_fields(event, metadata=None):
        data = event.data
        fields = {"source_message_id": str(data.get("archive_message_id") or data.get("message_id") or event.id),
                  "source_id_namespace": str(data.get("archive_source") or ("wx_action" if data.get("message_id") else "event_bus"))}
        if data.get("timestamp"):
            fields["received_at"] = float(data["timestamp"])
        # Persist diagnostics in the original archive write; the displayed time
        # and chronological ordering continue to use their existing semantics.
        timing = {key: data[key] for key in (
            "source_sent_at", "received_at", "source_time_label", "raw_source_time",
            "source_time_kind", "history_recovered",
        ) if key in data}
        if metadata or timing:
            fields["metadata"] = {**(metadata or {}), **timing}
        return fields

    def handle_other_message(self, event):
        data = event.data
        kind = str(data.get("message_type") or event.type.value.removesuffix("_message_received"))
        if not data.get("chat_name"):
            return False
        row_id = self.chat_log_manager.save_message(
            data["chat_name"], str(data.get("sender") or "系统"),
            str(data.get("message") or f"[{kind}]"),
            sender_id=str(data.get("sender_id") or ""), message_type=kind,
            **self._archive_fields(event, metadata={key: data[key] for key in (
                "file_id", "file_name", "file_path", "file_size", "file_sha256", "file_status"
            ) if data.get(key) is not None}))
        if kind == "file" and row_id and self.is_attachment_path_enabled(chat_id=(event.context or {}).get("chat_id")):
            self._save_attachment(data["chat_name"], row_id, str(data.get("file_path") or ""),
                                  str(data.get("file_name") or ""))
        return False

    @ScopedConfigAttribute
    def log_message_types(self):
        return get_config('log_message_types', plugin_name='builtin_chat_logger')

    @ScopedConfigAttribute
    def max_log_size_mb(self):
        return get_config('max_log_size_mb', plugin_name='builtin_chat_logger')

    @ScopedConfigAttribute
    def max_log_days(self):
        return get_config('max_log_days', plugin_name='builtin_chat_logger')

    def __init__(self, context):
        self.context = context
        self.chat_log_manager = ChatLogManager()

        # 从插件配置读取设置
        plugin_name = "builtin_chat_logger"
        self.log_message_types = get_config("log_message_types", plugin_name=plugin_name)
        self.max_log_size_mb = get_config("max_log_size_mb", plugin_name=plugin_name)
        self.max_log_days = get_config("max_log_days", plugin_name=plugin_name)

        logger.info(f"📝 ChatLogger插件初始化完成 - max_days: {self.max_log_days}")

        # 启动后台清理线程
        self._cleanup_thread_started = False
        self._cleanup_thread = None

    def is_image_enrichment_enabled(self, *, chat_id=None) -> bool:
        """Resolve fresh chat overrides, falling back to defaults for unscoped callers."""
        if chat_id is not None:
            from app.services.plugin_chat_config_service import PluginChatConfigError

            try:
                value = self.context.config.resolve(chat_id=chat_id)["image_enrichment_enabled"]
            except (PluginChatConfigError, OSError, ValueError, KeyError) as exc:
                logger.warning("无法读取聊天 %s 的图片识别设置，跳过识别：%s", chat_id, exc)
                return False
        else:
            value = get_config(
                "image_enrichment_enabled",
                False,
                plugin_name="builtin_chat_logger",
            )
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def is_attachment_path_enabled(self, *, chat_id=None):
        try:
            value = (self.context.config.resolve(chat_id=chat_id).get("attachment_path_enabled", False)
                     if chat_id is not None else get_config(
                         "attachment_path_enabled", False, plugin_name="builtin_chat_logger"))
            return value.strip().lower() in {"1", "true", "yes", "on"} if isinstance(value, str) else bool(value)
        except Exception:
            logger.exception("无法读取附件路径设置")
            return False

    def _save_attachment(self, chat_name, row_id, file_path="", name="", *, attachment=None):
        if attachment is None:
            try:
                attachment = attachment_metadata(file_path, name=name)
            except Exception:
                logger.exception("附件路径获取失败: %s", chat_name)
                attachment = attachment_failure("attachment_file_unavailable")
        self.chat_log_manager.update_attachment(chat_name, row_id, attachment)

    def describe_image_for_chat(self, image_base64: str, *, chat_id=None):
        """为不支持视觉输入的聊天模型复用聊天记录图片补充能力。"""
        if not self.is_image_enrichment_enabled(chat_id=chat_id):
            return None
        return understand_image(image_base64)

    def start_cleanup_scheduler(self):
        """启动定期清理任务"""
        def _cleanup_runner():
            # 启动时先运行一次清理
            try:
                self.chat_log_manager.cleanup_logs(
                    max_days=self.max_log_days,
                    max_size_mb=self.max_log_size_mb
                )
            except Exception as e:
                logger.error(f"📝 首次清理任务异常: {e}")

            while self._cleanup_thread_started:
                try:
                    # 每 24 小时运行一次
                    # 为避免阻塞，我们可以分段 sleep
                    for _ in range(24 * 60): # 24小时 * 60分钟
                        if not self._cleanup_thread_started:
                            return
                        time.sleep(60)

                    self.chat_log_manager.cleanup_logs(
                        max_days=self.max_log_days,
                        max_size_mb=self.max_log_size_mb
                    )
                except Exception as e:
                    logger.error(f"📝 定期清理任务异常: {e}")

        if not self._cleanup_thread_started:
            self._cleanup_thread_started = True
            self._cleanup_thread = self.context.workers.start("log-cleanup", _cleanup_runner)
            logger.info("📝 ChatLogger 清理线程已启动")

    def stop_cleanup_scheduler(self):
        """停止定期清理任务"""
        self._cleanup_thread_started = False
        logger.info("📝 ChatLogger 清理线程正在停止...")

    def handle_text_message(self, event: Event):
        """处理文本消息事件，无差别记录"""
        try:
            if "text" not in self.log_message_types:
                return False

            # 获取事件数据
            content = event.data.get("message", "")
            chat_name = event.data.get("chat_name", "")
            sender = event.data.get("sender", "")
            sender_id = event.data.get("sender_id", "")
            sender_remark = event.data.get("sender_remark", "")

            if not content.strip() or not chat_name or not sender:
                logger.debug(f"📝 跳过无效消息: chat={chat_name}, sender={sender}")
                return False

            # 无差别保存所有文本消息
            self.chat_log_manager.save_message(
                chat_name,
                sender,
                content,
                sender_id=sender_id,
                sender_remark=sender_remark,
                message_type="text",
                **self._archive_fields(event),
            )
            logger.debug(f"📝 记录文本消息: {chat_name} - {sender}")

            # 记录型插件不消费事件
            return False
        except Exception as e:
            logger.error(f"📝 记录文本消息失败: {e}")
            return False

    def handle_image_message(self, event: Event):
        """处理图片消息事件"""
        context = event.context or {}
        candidate = context.get("following_image") if context.get("wait_for_following_image") else None
        attachment_id = None
        try:
            if "image" not in self.log_message_types:
                return False

            chat_name = event.data.get("chat_name", "")
            sender = event.data.get("sender", "")
            sender_id = event.data.get("sender_id", "")
            sender_remark = event.data.get("sender_remark", "")

            if not chat_name or not sender:
                logger.debug(f"📝 跳过无效图片消息: chat={chat_name}, sender={sender}")
                return False

            chat_id = (event.context or {}).get("chat_id")
            enrichment_enabled = self.is_image_enrichment_enabled(chat_id=chat_id)
            path_enabled = self.is_attachment_path_enabled(chat_id=chat_id)
            prefetch = (event.context or {}).get("image_prefetch")
            source = ""
            attachment = attachment_failure("image_prefetch_unavailable", retryable=True)
            awaiting_prefetch = False
            if path_enabled or enrichment_enabled:
                if isinstance(prefetch, Future):
                    try:
                        result = prefetch.result(timeout=IMAGE_FIRST_WRITE_WAIT if path_enabled and not candidate else 0)
                        if result:
                            attachment = result
                    except TimeoutError:
                        awaiting_prefetch = True
                    except CancelledError:
                        attachment = attachment_failure("image_prefetch_cancelled", retryable=True)
                    except Exception as exc:
                        logger.warning("图片预取失败: %s %s", chat_name, exc)
                elif event.source != "wx_bot_internal":
                    source = str(event.data.get("file_path") or "")
            attachment_pending = path_enabled and bool(awaiting_prefetch or source)
            enrichment_pending = enrichment_enabled and (
                attachment["status"] == "ready" or bool(awaiting_prefetch or source)
            )
            enrichment = {"status": "pending" if enrichment_pending else "disabled"}
            if enrichment_enabled and not enrichment_pending:
                enrichment = {"status": "failed", "error": "图片文件不可用或下载失败"}

            # 已就绪的附件随原消息入档，慢速下载完成后按同一记录 ID 回填。
            row_id = self.chat_log_manager.save_message(
                chat_name,
                sender,
                "[图片]",
                sender_id=sender_id,
                sender_remark=sender_remark,
                message_type="image",
                **self._archive_fields(event, metadata={"attachment": (
                    {"status": "pending"} if attachment_pending else attachment
                )} if path_enabled else None),
                image_enrichment=enrichment,
            )
            logger.debug(f"📝 记录图片消息: {chat_name} - {sender}")

            if candidate and row_id and path_enabled:
                attachment_id = self.chat_log_manager.archive.canonical_id(chat_name, row_id)

            if row_id and (attachment_pending or enrichment_pending):
                if attachment_pending:
                    begin_attachment(chat_name, row_id, read_deadline=candidate.read_deadline if attachment_id else None)
                scope = copy_context()

                def start_worker(future=None):
                    try:
                        scope.run(
                            self.context.workers.start, f"image-enrichment-{row_id}", self._process_image_enrichment,
                            args=(chat_name, row_id, chat_id, attachment, future, source),
                            kwargs={"attachment_pending": attachment_pending, "enrichment_pending": enrichment_pending},
                        )
                    except Exception:
                        logger.exception("无法启动图片归档任务: %s", row_id)
                        try:
                            if attachment_pending:
                                self._save_attachment(chat_name, row_id, attachment=attachment_failure(
                                    "image_archive_worker_unavailable", retryable=True))
                            if enrichment_pending:
                                self.chat_log_manager.update_image_enrichment(chat_name, row_id, status="failed")
                        finally:
                            if attachment_pending:
                                finish_attachment(chat_name, row_id)

                if awaiting_prefetch:
                    prefetch.add_done_callback(start_worker)
                else:
                    start_worker()

            return False
        except Exception as e:
            logger.error(f"📝 记录图片消息失败: {e}")
            return False
        finally:
            if candidate and not candidate.archive_id.done():
                candidate.archive_id.set_result(attachment_id)

    def _process_image_enrichment(self, chat_name, row_id, chat_id, attachment, prefetch, source, *,
                                  attachment_pending, enrichment_pending):
        """Fill the pending fields of an archived image after capture completes."""
        try:
            enrichment_enabled = enrichment_pending and self.is_image_enrichment_enabled(chat_id=chat_id)
            path_enabled = attachment_pending and self.is_attachment_path_enabled(chat_id=chat_id)
            if enrichment_enabled or path_enabled:
                attempted_at = attachment_attempt_time()
                try:
                    if prefetch is not None:
                        result = prefetch.result()
                        if result:
                            attachment = result
                    elif source:
                        attachment = archive_image_attempt(self.chat_log_manager.archive.root / "media",
                                                           chat_name, source, attempted_at=attempted_at)
                except CancelledError:
                    attachment = attachment_failure("image_prefetch_cancelled", retryable=True, attempted_at=attempted_at)
                except Exception as exc:
                    logger.warning("图片归档失败: %s %s", row_id, exc)
                    attachment = attachment_failure("image_archive_failed", attempted_at=attempted_at)
            if attachment_pending:
                self._save_attachment(chat_name, row_id, attachment=attachment if path_enabled else {"status": "disabled"})
        finally:
            if attachment_pending:
                finish_attachment(chat_name, row_id)

        if not enrichment_pending:
            return
        if not enrichment_enabled:
            self.chat_log_manager.update_image_enrichment(chat_name, row_id, status="disabled")
            return
        try:
            file_path = attachment.get("path")
            if not file_path or not os.path.exists(file_path):
                self.chat_log_manager.update_image_enrichment(
                    chat_name,
                    row_id,
                    status="failed",
                    error="图片文件不可用或下载失败",
                )
                logger.warning("📝 图片内容补充跳过，图片文件不可用: %s", row_id)
                return

            with open(file_path, "rb") as image_file:
                image_base64 = base64.b64encode(image_file.read()).decode("utf-8")

            description = understand_image(image_base64)
            if not description:
                self.chat_log_manager.update_image_enrichment(
                    chat_name,
                    row_id,
                    status="failed",
                    error="图片理解模型未返回有效内容",
                )
                return

            self.chat_log_manager.update_image_enrichment(
                chat_name,
                row_id,
                description=description,
                status="completed",
            )
            logger.info("📝 图片内容已补充到原聊天记录: %s", chat_name)
        except Exception as e:
            self.chat_log_manager.update_image_enrichment(
                chat_name,
                row_id,
                status="failed",
                error=str(e),
            )
            logger.error("📝 图片内容补充失败: %s", e)

    def handle_link_message(self, event: Event):
        """处理链接消息事件"""
        try:
            if "link" not in self.log_message_types:
                return False

            content = event.data.get("message", "")
            chat_name = event.data.get("chat_name", "")
            sender = event.data.get("sender", "")
            sender_id = event.data.get("sender_id", "")
            sender_remark = event.data.get("sender_remark", "")

            if not content.strip() or not chat_name or not sender:
                logger.debug(f"📝 跳过无效链接消息: chat={chat_name}, sender={sender}")
                return False

            # 记录链接消息
            self.chat_log_manager.save_message(
                chat_name,
                sender,
                f"[分享链接] {content}",
                sender_id=sender_id,
                sender_remark=sender_remark,
                message_type="link",
                **self._archive_fields(event),
            )
            logger.debug(f"📝 记录链接消息: {chat_name} - {sender}")

            return False
        except Exception as e:
            logger.error(f"📝 记录链接消息失败: {e}")
            return False

    def handle_quote_message(self, event: Event):
        """处理引用消息事件"""
        row_id = None
        chat_name = ""
        path_enabled = False
        try:
            if "quote" not in self.log_message_types:
                return False

            content = event.data.get("message", "")
            quote_content = event.data.get("quote_content", "") or ""
            quote_nickname = str(event.data.get("quote_nickname") or "").strip()
            chat_name = event.data.get("chat_name", "")
            sender = event.data.get("sender", "")
            sender_id = event.data.get("sender_id", "")
            sender_remark = event.data.get("sender_remark", "")

            if not content.strip() or not chat_name or not sender:
                logger.debug(f"📝 跳过无效引用消息: chat={chat_name}, sender={sender}")
                return False

            # 记录引用消息：保留被引用文字片段，否则后续 LLM 上下文只会看到“[引用消息] 核实一下”
            quote_content = str(quote_content).strip()
            if quote_content and quote_content not in {"[图片]", "图片", "视频", "[视频]", "动画表情", "[动画表情]"}:
                log_content = f"[引用消息] 引用：{quote_content}\n回复：{content}"
            else:
                log_content = f"[引用消息] {content}"
            is_image_quote = quote_has_image(event.data) or bool(event.data.get("quote_image_path"))
            chat_id = (event.context or {}).get("chat_id")
            path_enabled = is_image_quote and self.is_attachment_path_enabled(chat_id=chat_id)
            metadata = {
                "quote_nickname": quote_nickname, "quote_content": quote_content,
                "reply_to": event.data.get("quote_message_id"),
            }
            if is_image_quote:
                metadata["has_quote_image"] = True
                metadata["has_quote_emotion"] = bool(event.data.get("has_quote_emotion"))
            if path_enabled:
                metadata["attachment"] = {"status": "pending"}
            row_id = self.chat_log_manager.save_message(
                chat_name,
                sender,
                log_content,
                sender_id=sender_id,
                sender_remark=sender_remark,
                message_type="quote",
                **self._archive_fields(event, metadata=metadata),
            )
            logger.debug(f"📝 记录引用消息: {chat_name} - {sender}")

            if path_enabled and row_id:
                begin_attachment(chat_name, row_id)
                data = dict(event.data or {})
                data["_quote_image_prefetch"] = (event.context or {}).get(PREFETCH_CONTEXT_KEY)
                self.context.workers.start(
                    f"quote-attachment-{chat_name}-{row_id}",
                    self._process_quote_attachment,
                    args=(data, (event.context or {}).get("wx"), row_id, chat_id),
                )

            return False
        except Exception as e:
            logger.error(f"📝 记录引用消息失败: {e}")
            if row_id and path_enabled:
                try:
                    self.chat_log_manager.update_attachment(chat_name, row_id, attachment_failure(
                        "image_archive_worker_unavailable", retryable=True))
                finally:
                    finish_attachment(chat_name, row_id)
            return False

    def _process_quote_attachment(self, data, wx_manager, row_id: str, chat_id=None) -> None:
        """Attach the exact quoted original without converting animation frames."""
        chat_name = str(data.get("chat_name") or "")
        attempted_at = attachment_attempt_time()
        try:
            if not self.is_attachment_path_enabled(chat_id=chat_id):
                self.chat_log_manager.update_attachment(chat_name, row_id, {"status": "disabled"})
                return
            try:
                attachment = self._archive_quote_image(data, wx_manager, chat_name, attempted_at)
            except CancelledError:
                attachment = attachment_failure("image_prefetch_cancelled", retryable=True, attempted_at=attempted_at)
            except TimeoutError:
                attachment = attachment_failure("image_prefetch_timeout", retryable=True, attempted_at=attempted_at)
            except Exception as exc:
                logger.warning("引用图片归档失败: chat=%s message_id=%s error=%s",
                               chat_name, data.get("message_id"), type(exc).__name__)
                attachment = attachment_failure("image_archive_failed", retryable=True, attempted_at=attempted_at)
            self.chat_log_manager.update_attachment(chat_name, row_id, attachment)
        finally:
            finish_attachment(chat_name, row_id)

    def _archive_quote_image(self, data, wx_manager, chat_name, attempted_at):
        media = self.chat_log_manager.archive.root / "media"
        path = data.get("quote_image_path")
        if path:
            attachment = archive_image_attempt(media, chat_name, path, attempted_at=attempted_at)
            if attachment.get("error_code") != "image_file_missing":
                return attachment

        prefetch = data.get("_quote_image_prefetch")
        if prefetch is not None:
            result = prefetch.result(timeout=QUOTE_PREFETCH_TIMEOUT)
            if result is not None:
                if result.get("status") == "ready":
                    return archive_image_attempt(media, chat_name, result.get("path"), attempted_at=attempted_at)
                return attachment_failure(result.get("error_code"), retryable=result.get("retryable"),
                                          attempted_at=result.get("attempted_at") or attempted_at)

        if not data.get("quote_image_prefetch_attempted") and wx_manager is not None and data.get("message_id"):
            download = capture_quote_image(wx_manager, chat_name, data["message_id"])
            if download.file_path:
                return archive_image_attempt(media, chat_name, download.file_path, attempted_at=attempted_at)
            return attachment_failure(download.error_code, retryable=download.retryable, attempted_at=attempted_at)
        return attachment_failure("image_file_missing" if path else "image_prefetch_unavailable",
                                  retryable=True, attempted_at=attempted_at)

    def save_bot_response(self, chat_name: str, bot_name: str, response: str):
        """保存机器人回复消息"""
        try:
            if not response.strip() or not chat_name or not bot_name:
                logger.debug(f"📝 跳过无效机器人回复: chat={chat_name}, bot={bot_name}")
                return

            # 记录机器人回复
            self.chat_log_manager.save_message(
                chat_name,
                bot_name,
                response,
                is_bot=True,
            )
            logger.debug(f"📝 记录机器人回复: {chat_name} - {bot_name}")

        except Exception as e:
            logger.error(f"📝 记录机器人回复失败: {e}")


# 全局实例
chat_logger_plugin = None


def get_chat_logger_plugin():
    """返回当前聊天记录插件实例。"""
    return chat_logger_plugin


def describe_image_for_chat(image_base64: str, *, chat_id=None):
    """供聊天机器人在主模型不支持视觉时复用图片内容补充。"""
    if chat_logger_plugin:
        return chat_logger_plugin.describe_image_for_chat(image_base64, chat_id=chat_id)
    from pathlib import Path
    from types import SimpleNamespace
    from app.services.plugin_chat_config_service import ChatConfigFacade

    resolver = ChatConfigFacade("builtin_chat_logger", Path(__file__).parent)
    instance = ChatLoggerPlugin.__new__(ChatLoggerPlugin)
    instance.context = SimpleNamespace(config=resolver)
    if not instance.is_image_enrichment_enabled(chat_id=chat_id):
        return None
    return understand_image(image_base64)


def handle_text_message(event: Event):
    """处理文本消息事件"""
    global chat_logger_plugin
    if chat_logger_plugin:
        return chat_logger_plugin.handle_text_message(event)
    return False


def handle_image_message(event: Event):
    """处理图片消息事件"""
    global chat_logger_plugin
    if chat_logger_plugin:
        return chat_logger_plugin.handle_image_message(event)
    return False


def handle_link_message(event: Event):
    """处理链接消息事件"""
    global chat_logger_plugin
    if chat_logger_plugin:
        return chat_logger_plugin.handle_link_message(event)
    return False


def handle_quote_message(event: Event):
    """处理引用消息事件"""
    global chat_logger_plugin
    if chat_logger_plugin:
        return chat_logger_plugin.handle_quote_message(event)
    return False


def handle_other_message(event: Event):
    if chat_logger_plugin:
        return chat_logger_plugin.handle_other_message(event)
    return False


def register(event_bus, subscribe, context):
    """插件注册函数"""
    global chat_logger_plugin

    logger.info("📝 Registering ChatLogger plugin...")

    # 初始化聊天记录插件
    chat_logger_plugin = ChatLoggerPlugin(context)

    # 启动清理任务
    chat_logger_plugin.start_cleanup_scheduler()
    context.health.register(lambda: {
        "status": "healthy" if chat_logger_plugin is not None and chat_logger_plugin._cleanup_thread_started else "degraded",
        "message": "消息记录与清理调度器运行正常" if chat_logger_plugin is not None and chat_logger_plugin._cleanup_thread_started else "消息记录清理调度器未运行",
        "cleanup_scheduler_alive": bool(chat_logger_plugin and chat_logger_plugin._cleanup_thread and chat_logger_plugin._cleanup_thread.is_alive()),
    })
    context.register_cleanup(unregister)

    # 订阅所有消息事件，使用高优先级确保最先处理
    subscribe(
        event_type=EventType.TEXT_MESSAGE_RECEIVED,
        handler=handle_text_message
        # 不指定优先级，使用配置文件中的值
    )

    subscribe(
        event_type=EventType.IMAGE_MESSAGE_RECEIVED,
        handler=handle_image_message
        # 不指定优先级，使用配置文件中的值
    )

    subscribe(
        event_type=EventType.LINK_MESSAGE_RECEIVED,
        handler=handle_link_message
        # 不指定优先级，使用配置文件中的值
    )

    subscribe(
        event_type=EventType.QUOTE_MESSAGE_RECEIVED,
        handler=handle_quote_message
        # 不指定优先级，使用配置文件中的值
    )

    logger.info("✅ ChatLogger 插件注册成功")
    for event_type in (
        EventType.EMOTION_MESSAGE_RECEIVED, EventType.VOICE_MESSAGE_RECEIVED,
        EventType.VIDEO_MESSAGE_RECEIVED, EventType.FILE_MESSAGE_RECEIVED,
        EventType.LOCATION_MESSAGE_RECEIVED, EventType.MERGE_MESSAGE_RECEIVED,
        EventType.PERSONAL_CARD_MESSAGE_RECEIVED, EventType.NOTE_MESSAGE_RECEIVED,
        EventType.TICKLE_MESSAGE_RECEIVED, EventType.OTHER_MESSAGE_RECEIVED,
    ):
        subscribe(event_type=event_type, handler=handle_other_message)


def unregister():
    """取消注册插件"""
    global chat_logger_plugin

    logger.info("📝 Unregistering ChatLogger plugin...")
    if chat_logger_plugin:
        chat_logger_plugin.stop_cleanup_scheduler()
    chat_logger_plugin = None
    logger.info("ChatLogger plugin unregistered")
