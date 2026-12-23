#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
内部API - 用于服务间通信
"""

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from typing import Optional

from app.core.event_bus import EventBus, Event, EventType
from app.dependencies import get_event_bus_instance, get_wechat_manager_instance
from app.core.wechat_manager import WeChatManager
from app.services.message_processing import processing
from app.models.base import SessionLocal
from app.models.user_permission import WeChatUser, UserPermission
from mabobot_logging import current_log_context
from app.utils.source_message_policy import source_is_fresh, valid_source_time
from app.utils.wechat_ingress_auth import SIGNATURE_HEADER, authenticate_message, load_process_key

load_process_key()

router = APIRouter()
logger = logging.getLogger(__name__)

_INGRESS_MAX_ENTRIES = 4096
_INGRESS_TTL_SECONDS = 600
_ingress_lock = threading.Lock()
_ingress_publishing = set()
_ingress_progress = OrderedDict()


def _reset_ingress_dedup() -> None:
    """Clear remembered publications between tests, with no requests in flight."""
    with _ingress_lock:
        _ingress_progress.clear()


async def _publish_inbound_events(event_bus, key, events) -> bool:
    """Publish each event once per delivery, resuming after a partial failure."""
    if key is None:
        for event in events:
            await event_bus.publish_async(event)
        return True

    with _ingress_lock:
        now = time.monotonic()
        while _ingress_progress and next(iter(_ingress_progress.values()))[0] <= now:
            _ingress_progress.popitem(last=False)
        published = _ingress_progress.get(key, (0, 0))[1]
        if key in _ingress_publishing or published >= len(events):
            return False
        if len(_ingress_publishing) >= _INGRESS_MAX_ENTRIES:
            raise HTTPException(status_code=503, detail="WeChat ingress is busy")
        _ingress_progress.pop(key, None)
        if len(_ingress_progress) + len(_ingress_publishing) >= _INGRESS_MAX_ENTRIES:
            _ingress_progress.popitem(last=False)
        _ingress_publishing.add(key)

    try:
        for event in events[published:]:
            await event_bus.publish_async(event)
            published += 1
    finally:
        with _ingress_lock:
            _ingress_publishing.remove(key)
            if published:
                _ingress_progress[key] = (time.monotonic() + _INGRESS_TTL_SECONDS, published)
    return True


def _known_group_chat(event_bus, chat_name: str, trace_id, message_id) -> bool:
    session_factory = getattr(event_bus, "db_session_factory", SessionLocal)
    try:
        with session_factory() as db:
            return db.query(WeChatUser.is_group).filter(WeChatUser.chat_name == chat_name).scalar() is True
    except Exception as exc:
        logger.warning("WeChat group lookup failed: chat_name=%r trace_id=%s message_id=%s error=%s",
                       chat_name, trace_id, message_id, exc)
        return False


def check_summary_permission(chat_name: str) -> bool:
    """Read only the grant names; unrelated schema migrations must not affect access."""
    try:
        with SessionLocal() as db:
            grants = db.query(UserPermission.plugin_name).join(
                WeChatUser, UserPermission.user_id == WeChatUser.id
            ).filter(WeChatUser.chat_name == chat_name).all()
            return any(
                str(name).rsplit("/", 1)[-1] in {"builtin_summary", "summary_plus"}
                for (name,) in grants
            )
    except Exception as exc:
        logger.warning("检查摘要权限失败，拒绝摘要处理: %s", exc)
        return False



class WeChatMessage(BaseModel):
    content: str
    sender: str
    sender_id: Optional[str] = None
    sender_remark: Optional[str] = None
    chat_name: str
    is_group: bool
    type: str
    mtype: str
    message_id: Optional[str] = None
    url: Optional[str] = None
    quote_image_path: Optional[str] = None
    quote_nickname: Optional[str] = None
    quote_content: Optional[str] = None
    has_quote_image: Optional[bool] = False
    has_quote_emotion: Optional[bool] = False
    quote_video_path: Optional[str] = None
    has_quote_video: Optional[bool] = False
    file_id: Optional[str] = None
    file_name: Optional[str] = None
    file_path: Optional[str] = None
    file_size: Optional[int] = None
    file_sha256: Optional[str] = None
    file_status: Optional[str] = None
    file_error: Optional[str] = None
    has_quote_file: Optional[bool] = False
    quoted_file_id: Optional[str] = None
    quoted_file_name: Optional[str] = None
    quoted_file_path: Optional[str] = None
    quoted_file_size: Optional[int] = None
    quoted_file_sha256: Optional[str] = None
    quoted_file_status: Optional[str] = None
    quoted_file_candidate_count: Optional[int] = 0
    quoted_file_error: Optional[str] = None
    is_tickle: bool = False
    tickle_from: Optional[str] = None
    tickle_to: Optional[str] = None
    tickle_suffix: Optional[str] = None
    timestamp: float
    sent_at: Optional[float] = None
    raw_source_time: str = ""
    source_time_label: str = ""
    source_time_kind: str = "unknown"
    history_recovered: bool = False
    archive_only: bool = False
    archive_message_id: Optional[str] = None
    archive_source: Optional[str] = None


def _archive_message(message: WeChatMessage, source_timing):
    from app.services.chat_logging_policy import is_chat_logging_enabled
    if not is_chat_logging_enabled(message.chat_name):
        return {"status": "success", "archive_only": True, "recorded": False}
    from app.assistant.chat_log import ChatLogManager
    row_id = ChatLogManager().save_message(
        message.chat_name, message.sender, message.content,
        sender_id=message.sender_id or '', sender_remark=message.sender_remark or '',
        message_type=message.mtype,
        source_message_id=message.archive_message_id or '',
        source_id_namespace=message.archive_source or 'wx_action',
        occurred_at=(datetime.fromtimestamp(message.sent_at, timezone.utc).isoformat()
                     if message.sent_at is not None else ''),
        received_at=datetime.fromtimestamp(message.timestamp, timezone.utc).isoformat(),
        metadata={"archive_only": True, "quote_nickname": message.quote_nickname,
                  "quote_content": message.quote_content, "has_quote_image": message.has_quote_image,
                  "has_quote_emotion": message.has_quote_emotion, **source_timing},
    )
    if not row_id and not is_chat_logging_enabled(message.chat_name):
        return {"status": "success", "archive_only": True, "recorded": False}
    if not row_id:
        raise HTTPException(status_code=500, detail='积压消息存档失败')
    reason = "发送时间未知，仅存档" if message.sent_at is None else "积压消息仅存档"
    logger.info("%s，跳过自动处理: chat=%r sent_at=%r", reason, message.chat_name, message.sent_at)
    return {"status": "success", "archive_only": True}


@router.post("/wechat_message")
async def receive_wechat_message(
    message: WeChatMessage,
    event_bus: EventBus = Depends(get_event_bus_instance),
    wechat_manager: WeChatManager = Depends(get_wechat_manager_instance),
    request: Request = None,
):
    """接收来自wx_bot的消息并发布到事件总线"""
    enabled, generation = await asyncio.to_thread(processing.state)
    if not enabled or message.timestamp < generation / 1e9:
        return {"status": "success", "skipped": "message_processing_paused"}
    logger.debug(f"Received internal message from wx_bot: {message.content[:50]}")

    if event_bus is None or wechat_manager is None:
        logger.error("Event bus or WeChat manager not available")
        raise HTTPException(status_code=503, detail="Core components not available")

    # 旧版接收端可能把预览中的网址放进 url，并把 mtype 改为 link。
    if message.type == 'merge' or message.mtype == 'merge':
        message.mtype = 'merge'
        message.url = None

    # Old deliveries are archived directly, before even the generic quote event.
    # Do not invoke logger plugin handlers: image enrichment can download media.
    message.sent_at = valid_source_time(message.sent_at)
    source_timing = {
        "source_sent_at": message.sent_at,
        "received_at": message.timestamp,
        "source_time_label": message.source_time_label,
        "raw_source_time": message.raw_source_time,
        "source_time_kind": message.source_time_kind,
        "history_recovered": message.history_recovered,
    }
    if message.archive_only or not source_is_fresh(message.sent_at):
        return await asyncio.to_thread(_archive_message, message, source_timing)

    message_id = message.message_id or message.archive_message_id
    trace_id = current_log_context().get("trace_id") or message_id
    if not message.is_group and await asyncio.to_thread(_known_group_chat, event_bus, message.chat_name, trace_id, message_id):
        logger.warning(
            "Corrected WeChat group type: chat_name=%r upstream_is_group=%r trace_id=%s message_id=%s",
            message.chat_name, message.is_group, trace_id, message_id,
        )
        message.is_group = True
    chat_type = "group" if message.is_group else "user"

    trusted_input = None
    if request is not None:
        if request.headers.get(SIGNATURE_HEADER) and authenticate_message(await request.json(), request.headers):
            from app.services.antigravity_input import WeChatInput
            trusted_input = WeChatInput.capture(message)

    events = []
    # 根据消息类型确定事件类型
    # 优先根据显式URL判断为链接事件；其次检查mtype
    is_link_message = (message.url and isinstance(message.url, str) and message.url.startswith('http')) \
        or message.mtype == 'link' \
        or 'http' in message.content \
        or (message.type == 'other' and (message.content.strip().startswith('[链接]')))

    if message.is_tickle:
        event_type = EventType.TICKLE_MESSAGE_RECEIVED
    elif message.mtype == 'merge':
        event_type = EventType.MERGE_MESSAGE_RECEIVED
    elif is_link_message:
        # 对于链接消息，先检查用户是否启用了摘要功能
        if await asyncio.to_thread(check_summary_permission, message.chat_name):
            event_type = EventType.LINK_MESSAGE_RECEIVED
            logger.info(f"🔗 检测到URL内容，用户已启用摘要功能，发布LINK_MESSAGE_RECEIVED事件")
        else:
            logger.info(f"🔗 检测到URL内容，但聊天 '{message.chat_name}' 未启用摘要功能，跳过链接事件发布")
            # 将链接消息当作普通文本消息处理
            event_type = EventType.TEXT_MESSAGE_RECEIVED
    elif message.mtype == 'text':
        event_type = EventType.TEXT_MESSAGE_RECEIVED
    elif message.mtype == 'image':
        event_type = EventType.IMAGE_MESSAGE_RECEIVED
    elif message.mtype == 'quote':
        # 细分引用消息类型
        quote_content = message.quote_content or ""
        if message.has_quote_video or "[视频]" in quote_content:
            event_type = EventType.QUOTE_VIDEO_MESSAGE_RECEIVED
        elif message.has_quote_image or message.has_quote_emotion or "[图片]" in quote_content:
            event_type = EventType.QUOTE_IMAGE_MESSAGE_RECEIVED
        else:
            event_type = EventType.QUOTE_TEXT_MESSAGE_RECEIVED

        # 同时发送通用的QUOTE事件以保持向后兼容
        general_quote_event = Event(
            type=EventType.QUOTE_MESSAGE_RECEIVED,
            source="wx_bot_internal",
            data={
                "trace_id": trace_id,
                "message": message.content,
                "archive_message_id": message.archive_message_id,
                "archive_source": message.archive_source,
                "sender": message.sender,
                "sender_id": message.sender_id,
                "sender_remark": message.sender_remark,
                "chat_name": message.chat_name,
                "chat_type": chat_type,
                "message_type": message.mtype,
                "message_id": message.message_id,
                "url": message.url,
                "quote_image_path": message.quote_image_path,
                "quote_nickname": message.quote_nickname,
                "quote_content": message.quote_content,
                "has_quote_image": message.has_quote_image,
                "has_quote_emotion": message.has_quote_emotion,
                "quote_video_path": message.quote_video_path,
                "has_quote_video": message.has_quote_video,
                "has_quote_file": message.has_quote_file,
                "quoted_file_id": message.quoted_file_id,
                "quoted_file_name": message.quoted_file_name,
                "quoted_file_path": message.quoted_file_path,
                "quoted_file_size": message.quoted_file_size,
                "quoted_file_sha256": message.quoted_file_sha256,
                "quoted_file_status": message.quoted_file_status,
                "quoted_file_candidate_count": message.quoted_file_candidate_count,
                "quoted_file_error": message.quoted_file_error,
                "timestamp": message.timestamp,
                **source_timing, "source_time_policy": "wechat_v1",
            },
            context={
                "wx": wechat_manager
            }
        )
        events.append(general_quote_event)
    elif message.mtype == 'emotion':
        event_type = EventType.EMOTION_MESSAGE_RECEIVED
    elif message.mtype == 'voice':
        event_type = EventType.VOICE_MESSAGE_RECEIVED
    elif message.mtype == 'video':
        event_type = EventType.VIDEO_MESSAGE_RECEIVED
    elif message.mtype == 'file':
        event_type = EventType.FILE_MESSAGE_RECEIVED
    elif message.mtype == 'location':
        event_type = EventType.LOCATION_MESSAGE_RECEIVED
    elif message.mtype == 'personal_card':
        event_type = EventType.PERSONAL_CARD_MESSAGE_RECEIVED
    elif message.mtype == 'note':
        event_type = EventType.NOTE_MESSAGE_RECEIVED
    elif message.mtype in {'other', 'miniapp', 'official', 'time', 'system'}:
        # mabowx 的公开类型集合比业务事件集合更细。当前没有这些类型的
        # 专用插件事件，显式归一化为 OTHER，避免把“已识别但暂无专用消费者”误报为
        # 未知类型；原始 message_type 仍保留在 event.data 中供后续升级使用。
        event_type = EventType.OTHER_MESSAGE_RECEIVED
    else:
        # 对于未知类型，发布通用OTHER事件而不是默认为TEXT
        logger.warning(f"未知消息类型 '{message.mtype}', 发布为OTHER_MESSAGE_RECEIVED事件")
        event_type = EventType.OTHER_MESSAGE_RECEIVED

    event = Event(
        type=event_type,
        source="wx_bot_internal",
        data={
            "trace_id": trace_id,
            "message": message.content,
            "archive_message_id": message.archive_message_id,
            "archive_source": message.archive_source,
            "sender": message.sender,
            "sender_id": message.sender_id,
            "sender_remark": message.sender_remark,
            "chat_name": message.chat_name,
            "chat_type": chat_type,
            "message_type": message.mtype,
            "message_id": message.message_id,
            "url": message.url,
            "quote_image_path": message.quote_image_path,
            "quote_nickname": message.quote_nickname,
            "quote_content": message.quote_content,
            "has_quote_image": message.has_quote_image,
            "has_quote_emotion": message.has_quote_emotion,
            "quote_video_path": message.quote_video_path,
            "has_quote_video": message.has_quote_video,
            "file_id": message.file_id,
            "file_name": message.file_name,
            "file_path": message.file_path,
            "file_size": message.file_size,
            "file_sha256": message.file_sha256,
            "file_status": message.file_status,
            "file_error": message.file_error,
            "has_quote_file": message.has_quote_file,
            "quoted_file_id": message.quoted_file_id,
            "quoted_file_name": message.quoted_file_name,
            "quoted_file_path": message.quoted_file_path,
            "quoted_file_size": message.quoted_file_size,
            "quoted_file_sha256": message.quoted_file_sha256,
            "quoted_file_status": message.quoted_file_status,
            "quoted_file_candidate_count": message.quoted_file_candidate_count,
            "quoted_file_error": message.quoted_file_error,
            "is_tickle": message.is_tickle,
            "tickle_from": message.tickle_from,
            "tickle_to": message.tickle_to,
            "tickle_suffix": message.tickle_suffix,
            "timestamp": message.timestamp,
            **source_timing, "source_time_policy": "wechat_v1",
        },
        context={
            "wx": wechat_manager,
            "authenticated_wechat_input": trusted_input,
        }
    )

    events.append(event)
    for pending in events:
        pending.context["_message_generation"] = generation
    key = None
    if message.archive_message_id:
        key = ("archive", message.archive_message_id)
    elif message.message_id:
        key = ("message", message.chat_name, message.message_id)
    if not await _publish_inbound_events(event_bus, key, events):
        logger.info("Deduplicated WeChat ingress: chat_name=%r trace_id=%s delivery_id=%s",
                    message.chat_name, trace_id, message.archive_message_id or message.message_id)
        return {"status": "success", "deduplicated": True}

    # 更新WeChatManager统计信息
    if wechat_manager:
        wechat_manager._stats['messages_received'] += 1
        wechat_manager._stats['last_message_time'] = message.timestamp

        # 更新聊天统计
        if message.chat_name in wechat_manager._listened_chats:
            wechat_manager._listened_chats[message.chat_name]['message_count'] += 1

    logger.info(f"Published {event.type.value} event for chat: {message.chat_name}")

    return {"status": "success"}

@router.get("/connectivity/websearch")
async def test_websearch_connectivity():
    """测试内置 DDGS 搜索工具，不再依赖独立搜索模型映射。"""
    from app.services.local_web_search import LocalWebSearchService

    service = LocalWebSearchService(
        timeout_seconds=10,
        max_results=1,
        fetch_max_pages=0,
    )
    started_at = time.perf_counter()
    try:
        results = await asyncio.to_thread(
            service.search,
            ["DDGS connectivity test"],
            fetch_pages=False,
        )
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        return {
            "status": "success",
            "provider": "ddgs",
            "ok": bool(results),
            "latency_ms": latency_ms,
            "result_count": len(results),
            "message": "Success" if results else "DDGS 未返回结果",
        }
    except Exception as exc:
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        return {
            "status": "error",
            "provider": "ddgs",
            "ok": False,
            "latency_ms": latency_ms,
            "message": f"{type(exc).__name__}: {str(exc)[:160]}",
        }
