"""Map a signed WeChat delivery to a single owner-interactive ACP turn."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re

from app.services.execution_contracts import ExecutionError, InputEnvelope, canonical, digest


OWNER_SOURCE = "wechat_owner"
INPUT_VERSION = "antigravity/wechat-owner-v1"
DEADLINE_INPUT_VERSION = "antigravity/wechat-owner-deadline-v1"
SCHEDULE_PURPOSE = "native_schedule:"
SCHEDULE_SECONDS = 7200
FOREGROUND_SECONDS = 1800
GOAL_SECONDS = 7200
MAX_DEADLINE_MINUTES = 240
IMAGE_MESSAGE_TYPES = frozenset({"image", "quote_image"})


@dataclass(frozen=True)
class WeChatInput:
    delivery_id: str
    actor_name: str
    actor_id: str
    text: str
    private: bool
    attachment_json: str
    unsupported_media: bool = False

    @classmethod
    def capture(cls, message):
        # The listener assigns a new archive delivery identity once per message,
        # before any assistant/plugin enrichment.
        namespace = message.archive_source or ""
        delivery = message.archive_message_id or ""
        if not namespace.startswith("mabowx_delivery:") or not delivery:
            return None
        sender = message.sender.strip()
        if not sender or message.history_recovered or message.is_tickle:
            return None
        attachments = []
        unsupported = bool(message.has_quote_video or message.has_quote_emotion
                           or message.mtype not in {"text", "quote", "link", "file", "image"})
        media = "quote_image" if message.has_quote_image and message.type == "quote" else (
            "image" if message.type == message.mtype == "image" else "")
        if media and (message.message_id or "").startswith(media + "_") and len(message.message_id) <= 256:
            attachments.append({"kind": "wechat_image", "media": media, "message_id": message.message_id})
        elif message.has_quote_image or message.mtype == "image":
            unsupported = True
        if message.has_quote_file or message.mtype == "file":
            quoted = message.has_quote_file
            file_id = message.quoted_file_id if quoted else message.file_id
            status = message.quoted_file_status if quoted else message.file_status
            size = message.quoted_file_size if quoted else message.file_size
            sha256 = message.quoted_file_sha256 if quoted else message.file_sha256
            if status == "ready" and file_id and isinstance(size, int) and size >= 0 and re.fullmatch(r"[a-fA-F0-9]{64}", sha256 or ""):
                name = message.quoted_file_name if quoted else message.file_name
                attachments.append({"kind": "wechat_file", "id": file_id, "name": name or "",
                                    "size": size, "sha256": sha256.lower()})
            else:
                unsupported = True
        return cls(digest([namespace, delivery]), sender, (message.sender_id or "").strip(), message.content,
                   not message.is_group, canonical(attachments), unsupported)

    def matches_owner(self, reference):
        if reference.startswith("wxid:"):
            return bool(self.actor_id) and reference[5:] == self.actor_id
        return reference.startswith("contact:") and reference[8:] == self.actor_name


def owner_reference(source, options):
    message = source.wechat_input if source is not None else None
    if message is None or source.source_kind != "chat" or not message.private:
        return ""
    owner_chat = options.get("owner_chat_id")
    if owner_chat is not None:
        reference = options.get("owner_identity_ref") or ""
        return reference if source.chat_id == owner_chat and message.matches_owner(reference) else ""
    return f"wxid:{message.actor_id}" if message.actor_id else f"contact:{message.actor_name}"


def _parse_task_text(text):
    first, separator, body = text.partition("\n")
    if not re.match(r"^/mabobot-deadline(?:\s|$)", first):
        return text, None
    match = re.fullmatch(r"/mabobot-deadline[ \t]+([1-9][0-9]{0,2})m\r?", first)
    if not separator or match is None or int(match[1]) > MAX_DEADLINE_MINUTES:
        raise ExecutionError("deadline_invalid", "请在第一行填写 /mabobot-deadline 45m（1 至 240 分钟），换行后写任务内容")
    return body, int(match[1]) * 60


def _input_identity(delivery_id, owner_ref, text, attachments, deadline_seconds=None):
    value = [INPUT_VERSION, delivery_id, owner_ref, text, attachments]
    if deadline_seconds is not None:
        value[0] = DEADLINE_INPUT_VERSION
        value.append(deadline_seconds)
    return digest(value)


def grant(source, context, profile_options):
    owner_ref = owner_reference(source, profile_options)
    if (not owner_ref or context.source_chat_id != f"wechat:{source.chat_id}"
            or context.actor_id != source.wechat_input.actor_name
            or context.component != "assistant" or context.task_type != "chat"
            or context.depth
            or context.delivery_chat_id != context.source_chat_id):
        raise ExecutionError("owner_required", "Antigravity 只接受指定微信私聊中本人发起的请求")
    message = source.wechat_input
    if message.unsupported_media:
        raise ExecutionError("attachment_unavailable", "当前微信附件无法导入 Antigravity")
    text, requested_seconds = _parse_task_text(message.text)
    scheduled = bool(re.match(r"^/schedule(?:\s|$)", text.lstrip(), re.I))
    purpose = SCHEDULE_PURPOSE + message.delivery_id[:24] if scheduled else "foreground"
    if context.purpose not in {"foreground", purpose}:
        raise ExecutionError("owner_required", "Antigravity 只接受指定微信私聊中本人发起的请求")
    if not text.strip() and message.attachment_json == "[]":
        raise ExecutionError("input_missing", "Antigravity 需要本人发来的文本或明确附件")
    goal = bool(re.match(r"^/goal(?:\s|$)", text.lstrip(), re.I))
    seconds = SCHEDULE_SECONDS if scheduled else GOAL_SECONDS if goal else FOREGROUND_SECONDS
    explicit_deadline = context.accepted_at + requested_seconds if requested_seconds is not None else None
    deadline = explicit_deadline if explicit_deadline is not None else max(context.deadline, context.accepted_at + seconds)
    return replace(context, source_kind=OWNER_SOURCE, owner_identity_ref=owner_ref, purpose=purpose,
                   deadline=deadline, request_id=f"{message.delivery_id}:chat",
                   input_origin=_input_identity(message.delivery_id, owner_ref, text, message.attachment_json, requested_seconds))


def valid_owner_purpose(context):
    if context.purpose == "foreground":
        return True
    source = context.request_id.removesuffix(":chat")
    return (bool(re.fullmatch(r"[a-f0-9]{64}", source)) and context.request_id.endswith(":chat")
            and context.purpose == SCHEDULE_PURPOSE + source[:24])


def authorizes_control(event, context, *, expected_text=None):
    message = event.context.get("authenticated_wechat_input")
    return (event.source == "wx_bot_internal" and isinstance(message, WeChatInput) and message.private
            and f"wechat:{event.context.get('chat_id')}" == context.source_chat_id
            and message.matches_owner(context.owner_identity_ref)
            and (expected_text is None or message.text.strip() == expected_text.strip()))


def envelope(source, context, profile_options):
    verified = grant(source, context, profile_options)
    if verified != context:
        raise ExecutionError("input_conflict", "微信来源与已受理的 Antigravity 请求不一致")
    text, _ = _parse_task_text(source.wechat_input.text)
    return InputEnvelope("", canonical(text), source.wechat_input.attachment_json,
                         input_origin=context.input_origin)


def validate_input(context, candidate, value):
    if (context.source_kind != OWNER_SOURCE or not value.input_origin
            or value.input_origin != context.input_origin
            or value.instructions or value.reply_options_json != "{}"):
        raise ExecutionError("input_conflict", "Antigravity 只接收已冻结的本人原始输入")
    try:
        text = json.loads(value.input_json)
    except (ValueError, TypeError) as exc:
        raise ExecutionError("input_conflict", "Antigravity 输入格式无效") from exc
    if not isinstance(text, str):
        raise ExecutionError("input_conflict", "Antigravity 输入应为当前消息文本")
    options = json.loads(candidate.profile_config_json)
    owner_chat = options.get("owner_chat_id")
    if (options.get("usage_mode") != "owner_interactive"
            or owner_chat is not None and (f"wechat:{owner_chat}" != context.source_chat_id
                                          or options.get("owner_identity_ref") != context.owner_identity_ref)):
        raise ExecutionError("owner_required", "Antigravity Profile 的本人授权已变更")
    identity = (context.request_id.removesuffix(":chat"), context.owner_identity_ref, text, value.assets_json)
    duration = round(context.deadline - context.accepted_at)
    if value.input_origin not in {_input_identity(*identity), _input_identity(*identity, deadline_seconds=duration)}:
        raise ExecutionError("input_conflict", "Antigravity 当前消息或附件已被修改")
