"""Freshness of WeChat-triggered actions, anchored once at live delivery."""
from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
import math
import time
from app.services.message_processing import processing

MAX_SOURCE_AGE_SECONDS = 600
MAX_SOURCE_FUTURE_SKEW_SECONDS = 180
_active_source = ContextVar("wechat_action_source", default=None)
_admitted_task = ContextVar("wechat_admitted_task", default=(None, ()))
_interaction_notice = ContextVar("wechat_interaction_notice", default=None)
DELIVERY_ACTIONS = frozenset({"send_message", "send_files", "send_url_card"})


@dataclass(frozen=True)
class ActionSource:
    event_id: str
    chat: str
    sent_at: object
    received_at: object
    time_kind: str

    @classmethod
    def from_event(cls, event):
        return cls(str(event.id), str(event.data.get("chat_name") or ""),
                   event.data.get("source_sent_at"), event.data.get("timestamp"),
                   str(event.data.get("source_time_kind") or "unknown"))


@contextmanager
def admitted_task_scope(task, event, *, files_only=False):
    """Bind delivery to the original source of a task admitted while fresh."""
    task.source = ActionSource.from_event(event) if has_source_policy(event) else None
    token = _admitted_task.set((task, ("send_files",) if files_only else DELIVERY_ACTIONS))
    try:
        yield
    finally:
        _admitted_task.reset(token)


@contextmanager
def interaction_notice_scope(task, *, ongoing_only=False, still_pending=None):
    token = _interaction_notice.set((task, ongoing_only, still_pending))
    try:
        yield
    finally:
        _interaction_notice.reset(token)


def valid_source_time(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    try:
        datetime.fromtimestamp(value)
    except (ValueError, OverflowError, OSError):
        return None
    return float(value)


def delivery_source_time(sent_at, received_at, *, history_recovered):
    """Only a confirmed live increment may inherit a missing or old separator."""
    sent = valid_source_time(sent_at)
    received = valid_source_time(received_at)
    if history_recovered is False and received is not None and (
        sent_at is None or (sent is not None and received - sent > MAX_SOURCE_AGE_SECONDS)
    ):
        return received, "received_at"
    return sent, "wechat_separator" if sent is not None else "unknown"


def source_is_fresh(value, now=None):
    source = valid_source_time(value)
    now = time.time() if now is None else now
    return source is not None and -MAX_SOURCE_FUTURE_SKEW_SECONDS <= now - source <= MAX_SOURCE_AGE_SECONDS


def has_source_policy(event):
    return getattr(event, "source", "") == "wx_bot_internal" or event.data.get("source_time_policy") == "wechat_v1"


def event_is_fresh(event):
    return not has_source_policy(event) or source_is_fresh(event.data.get("source_sent_at"))


class ActionBlocked(RuntimeError):
    """An action was rejected locally before submission to WeChat."""


class StaleSourceMessage(ActionBlocked):
    pass


def require_current_source_fresh():
    if not processing.allowed():
        raise ActionBlocked("消息处理已暂停或任务已失效")
    active = _active_source.get()
    if active is None:
        return
    source, action, target_chat = active
    task, actions = _admitted_task.get()
    if task is not None and task.source is not None and action in actions:
        if source != task.source or target_chat != task.chat:
            raise ActionBlocked("任务发送被拦截：消息来源或目标聊天与已接单任务不匹配")
        result_allowed = task.require_delivery_allowed()
        notice = _interaction_notice.get()
        related_notice = action == "send_message" and notice is not None and notice[0] is task
        if related_notice and notice[1] and task.result_ready:
            raise ActionBlocked("团队进展通知已关闭：任务进入最终交付")
        if related_notice and notice[2] is not None and not notice[2]():
            raise ActionBlocked("Antigravity 交互已结束或过期")
        if result_allowed or related_notice:
            return
    now = time.time()
    if not source_is_fresh(source.sent_at, now):
        sent_at = valid_source_time(source.sent_at)
        age = now - sent_at if sent_at is not None else None
        raise StaleSourceMessage(
            "WeChat source message expired or has no reliable timestamp: "
            f"source_sent_at={source.sent_at!r} received_at={source.received_at!r} "
            f"source_time_kind={source.time_kind} source_age_seconds={age!r} "
            f"limit_seconds={MAX_SOURCE_AGE_SECONDS} action={action}"
        )


def archive_expired_event(event):
    """Preserve a queued original before suppressing its actions; no plugin calls."""
    if event.data.get("_source_policy_archived"):
        return
    from app.services.chat_logging_policy import is_chat_logging_enabled
    if not is_chat_logging_enabled(event.data.get("chat_name")):
        event.data["_source_policy_archived"] = True
        return
    from app.assistant.chat_log import ChatLogManager, local_message_time
    data = event.data
    source = valid_source_time(data.get("source_sent_at"))
    received = valid_source_time(data.get("timestamp"))
    metadata = {key: data[key] for key in (
        "quote_nickname", "quote_content", "quote_image_path", "quote_video_path",
        "has_quote_image", "has_quote_emotion",
        "file_id", "file_name", "file_path", "file_size", "file_sha256", "file_status",
        "quoted_file_id", "quoted_file_name", "quoted_file_path", "quoted_file_status",
    ) if data.get(key) is not None}
    metadata.update(archive_only=True, action_suppressed="source_time")
    metadata.update({key: data[key] for key in (
        "source_sent_at", "source_time_label", "raw_source_time", "source_time_kind", "history_recovered",
    ) if key in data})
    metadata["received_at"] = data.get("timestamp")
    display_time, received_iso = local_message_time(received if received is not None else time.time())
    archive_time = local_message_time(source)[1] if source is not None else received_iso
    # The canonical archive deduplicates source occurrences. Do not append a
    # second legacy JSONL projection if an observer already archived this event.
    saved = ChatLogManager().archive.append(data["chat_name"], {
        "id": event.id,
        "sender": str(data.get("sender") or ""), "content": str(data.get("message") or ""),
        "sender_id": str(data.get("sender_id") or ""),
        "sender_remark": str(data.get("sender_remark") or ""),
        "message_type": str(data.get("message_type") or ""),
        "source_message_id": str(data.get("archive_message_id") or data.get("message_id") or event.id),
        "source_id_namespace": str(data.get("archive_source") or "event_bus"),
        "time": display_time,
        "occurred_at": archive_time,
        "time_source": "platform" if source is not None else "received",
        "metadata": metadata,
    }, source="expired_wechat_event")
    if not saved:
        raise RuntimeError("Expired WeChat message archive failed")
    data["_source_policy_archived"] = True


class ActionTransportWrapper:
    """Internal wrappers that can be removed when a new event takes ownership."""


def capture_followup_transport(wx, event):
    source = ActionSource.from_event(event) if has_source_policy(event) else None
    if source is not None and (not source.chat or not source_is_fresh(source.sent_at)):
        raise StaleSourceMessage("续聊消息来源已过期或缺失")
    while isinstance(wx, ActionTransportWrapper):
        if isinstance(wx, SourceMessageActionProxy) and wx._source != source:
            raise ActionBlocked("续聊消息来源与发送代理不匹配")
        wx = wx._wx
    return wx, source


def bind_followup_transport(event, wx, source, chat):
    if str(event.data.get("chat_name") or "") != chat:
        raise ActionBlocked("续聊批准的目标聊天与原消息不匹配")
    if source is None:
        if has_source_policy(event):
            raise ActionBlocked("续聊批准缺少原消息来源")
        return wx
    event.data["source_time_policy"] = "wechat_v1"
    candidate = replace(ActionSource.from_event(event), event_id=source.event_id)
    if candidate != source or isinstance(wx, ActionTransportWrapper):
        raise ActionBlocked("续聊批准的消息来源与原消息不匹配")
    if not source_is_fresh(source.sent_at):
        raise StaleSourceMessage("续聊批准的原消息已过期")
    return SourceMessageActionProxy(wx, event, same_chat_only=True) if wx is not None else None


class SourceMessageActionProxy(ActionTransportWrapper):
    """Freeze the source timestamp with the wx reference retained by worker tasks."""
    ACTIONS = frozenset({"send_message", "quote_message", "send_files", "send_files_result", "send_url_card",
                         "tickle", "SendMsg", "SendFiles", "SendUrlCard",
                         "resolve_link_url", "resolve_link_url_or_raise", "download_image_message",
                         "download_quote_image", "download_quote_image_result", "download_quote_video"})

    def __init__(self, wx, event, *, same_chat_only=False):
        self._wx = wx
        self._source = ActionSource.from_event(event) if has_source_policy(event) else None
        self._same_chat_only = same_chat_only
        self._generation = event.context.get("_message_generation")

    def __getattr__(self, name):
        target = getattr(self._wx, name)
        if name not in self.ACTIONS or self._source is None:
            return target
        def action(*args, **kwargs):
            if not processing.allowed(self._generation):
                raise ActionBlocked("消息处理已暂停或任务已失效")
            alias = {"SendFiles": ("send_files", "who"), "SendMsg": ("send_message", "who"),
                     "SendUrlCard": ("send_url_card", "friends")}.get(name)
            if alias:
                action_name, keyword = alias
                chat = args[1] if len(args) >= 2 else kwargs.get(keyword, "")
            else:
                action_name = "send_files" if name == "send_files_result" else name
                chat = args[0] if args else kwargs.get("chat_name", kwargs.get("who", ""))
            if self._same_chat_only and action_name in DELIVERY_ACTIONS | {"quote_message", "tickle"}:
                if str(chat) != self._source.chat:
                    raise ActionBlocked("续聊回复的目标聊天与原消息不匹配")
            guarded_action = {"send_files_result": "send_files", "resolve_link_url_or_raise": "resolve_link_url"}.get(name, name)
            token = _active_source.set((self._source, guarded_action, str(chat)))
            try:
                require_current_source_fresh()
                return target(*args, **kwargs)
            finally:
                _active_source.reset(token)
        return action
