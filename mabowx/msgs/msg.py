"""消息类型识别与解析。"""

from __future__ import annotations

import logging
import re
from threading import Lock
from typing import NamedTuple

from mabowx.param import WxParam

from . import mtype
from .mattr import FriendMessage, SelfMessage
from .types import quote, text

logger = logging.getLogger(__name__)

TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
DATE_TIME_RE = re.compile(
    r"^(?:\d{1,4}[/-]\d{1,2}[/-]\d{1,2}|(?:\d{4}年)?\d{1,2}月\d{1,2}日|昨天|前天|今天|星期[一二三四五六日天])\s+\d{1,2}:\d{2}$"
)
VOICE_RE = re.compile(r"^\[语音\]|^语音\s*\d", re.IGNORECASE)
IMAGE_RE = re.compile(r"^(?:\[图片\]|图片\b)", re.IGNORECASE)
VIDEO_RE = re.compile(r"^(?:\[视频\]|视频\b)", re.IGNORECASE)
PROGRESS_RE = re.compile(r"进度\s*[:：]\s*(?:(\d{1,3})\s*%)?")
FAILURE_RE = re.compile(r"^发送失败[\s:：]*")
FILE_RE = re.compile(r"^文件\s*\n?", re.IGNORECASE)
LOCATION_RE = re.compile(r"^(?:\[位置\]|位置\s*\S)", re.IGNORECASE)
LINK_RE = re.compile(r"^\[链接\]", re.IGNORECASE)
EMOTION_RE = re.compile(r"^(?:\[动画表情\]|动画表情)", re.IGNORECASE)
MERGE_RE = re.compile(r"^(?:\[聊天记录\]|聊天记录)", re.IGNORECASE)
PERSONAL_CARD_RE = re.compile(r"^\[名片\]", re.IGNORECASE)
NOTE_RE = re.compile(r"^(?:\[笔记\]|笔记\b|微信笔记)", re.IGNORECASE)
MINIAPP_RE = re.compile(r"^(?:\[小程序\]|小程序|\[视频号\]|视频号)", re.IGNORECASE)
QUOTE_RE = mtype.QUOTE_PATTERN


_CLASS_TO_TYPE = {
    "mmui::ChatImageItemView": mtype.ImageMessage,
    "mmui::ChatVoiceItemView": mtype.VoiceMessage,
    "mmui::ChatNoteCardItemView": mtype.NoteMessage,
    "mmui::ChatPersonalCardItemView": mtype.PersonalCardMessage,
    "mmui::ChatSystemInfoItemView": mtype.SystemMessage,
    "mmui::ChatAppReaderItemView": mtype.OfficialMessage,
}
_TICKLE_SYSTEM_CLASSES = {
    "mmui::ChatItemView",
    "mmui::ChatSystemInfoItemView",
}
_NON_IMAGE_CLASS_RE = re.compile(r"(?:Text|System|AppReader|Official|PublicAccount|Time|Tickle)(?=[A-Z]|$)")
_reported_image_classes: set[str] = set()
_reported_image_classes_lock = Lock()


class _Classification(NamedTuple):
    message_class: type[mtype.BaseMessage]
    parsed: tuple[str, str, str] | dict[str, str] | None = None


_HUMAN_MESSAGE_TYPES = (
    mtype.CardMessage, mtype.EmotionMessage, mtype.FileMessage, mtype.ImageMessage,
    mtype.LinkMessage, mtype.LocationMessage, mtype.MergeMessage, mtype.MiniAppMessage,
    mtype.NoteMessage, mtype.OtherMessage, mtype.PersonalCardMessage, mtype.QuoteMessage,
    mtype.TextMessage, mtype.VideoMessage, mtype.VoiceMessage,
)
_DIRECTION_MIXINS = {"friend": FriendMessage, "self": SelfMessage}
# Build the two MROs per message type once, preserving both isinstance checks.
_DIRECTION_CLASSES = {
    (base_cls, attr_cls): type(f"{prefix}{base_cls.__name__}", (attr_cls, base_cls), {})
    for base_cls in _HUMAN_MESSAGE_TYPES
    for prefix, attr_cls in (("Friend", FriendMessage), ("Self", SelfMessage))
}


def classify(control, *, class_name: str | None = None, raw_name: str | None = None) -> type[mtype.BaseMessage]:
    """根据控件 ClassName 和 Name 返回消息类型。"""
    return _classify_message(control, class_name=class_name, raw_name=raw_name).message_class


def _classify_message(control, *, class_name=None, raw_name=None) -> _Classification:
    if class_name is None:
        class_name = str(getattr(control, "ClassName", "") or "")
    name = str(getattr(control, "Name", "") or "") if raw_name is None else raw_name
    stripped = name.strip()

    # 真机样本（微信 4.1.12）：ListItemControl / mmui::ChatItemView，
    # Name='"Gerry" 拍了拍 "刘局"'。只在系统消息形态的控件上进行
    # 全串解析，避免把用户发送的“他拍了拍我”普通文本误分成系统消息。
    if class_name in _TICKLE_SYSTEM_CLASSES:
        tickle = text.parse_tickle_content(name)
        if tickle is not None:
            return _Classification(mtype.TickleMessage, tickle)

    if class_name == "mmui::ChatTextItemView":
        quoted = quote.parse_quote_content(name)
        if quoted is not None:
            return _Classification(mtype.QuoteMessage, quoted)
        return _Classification(mtype.TextMessage)

    if class_name in _CLASS_TO_TYPE:
        return _Classification(_CLASS_TO_TYPE[class_name])

    if class_name in {"mmui::ChatBubbleReferItemView", "mmui::ChatBubbleItemView"}:
        stripped = FAILURE_RE.sub("", stripped)
        if FILE_RE.match(stripped):
            return _Classification(mtype.FileMessage)

    if class_name == "mmui::ChatBubbleReferItemView":
        # 实测 4.1.12 中图片/视频/动画表情/引用都会使用该类名，
        # 必须继续用 Name 前缀区分。
        if IMAGE_RE.match(stripped):
            return _Classification(mtype.ImageMessage)
        if VIDEO_RE.match(stripped):
            return _Classification(mtype.VideoMessage)
        if EMOTION_RE.match(stripped):
            return _Classification(mtype.EmotionMessage)
        quoted = quote.parse_quote_content(name) or (name, "", "")
        return _Classification(mtype.QuoteMessage, quoted)

    if class_name == "mmui::ChatBubbleItemView":
        if IMAGE_RE.match(stripped):
            return _Classification(mtype.ImageMessage)
        if VIDEO_RE.match(stripped):
            return _Classification(mtype.VideoMessage)
        if LOCATION_RE.match(stripped):
            return _Classification(mtype.LocationMessage)
        if LINK_RE.match(stripped):
            # 普通链接卡片和公众号卡片统一为 card，后续统一提取 URL。
            return _Classification(mtype.CardMessage)
        if EMOTION_RE.match(stripped):
            return _Classification(mtype.EmotionMessage)
        if MERGE_RE.match(stripped):
            return _Classification(mtype.MergeMessage)
        if NOTE_RE.match(stripped):
            return _Classification(mtype.NoteMessage)
        if MINIAPP_RE.match(stripped):
            return _Classification(mtype.MiniAppMessage)
        return _Classification(mtype.OtherMessage)

    if class_name == "mmui::ChatItemView":
        if TIME_RE.match(stripped) or DATE_TIME_RE.match(stripped):
            return _Classification(mtype.TimeMessage)

    if (
        class_name.startswith("mmui::Chat")
        and not _NON_IMAGE_CLASS_RE.search(class_name)
        and IMAGE_RE.match(stripped)
    ):
        with _reported_image_classes_lock:
            if class_name not in _reported_image_classes:
                _reported_image_classes.add(class_name)
                logger.info("识别到新版图片控件类名: %s", class_name)
        return _Classification(mtype.ImageMessage)
    return _Classification(mtype.OtherMessage)


def media_send_state(raw: str) -> str:
    if FAILURE_RE.match(raw.lstrip()):
        return "wechat_rejected"
    if PROGRESS_RE.search(raw):
        return "uploading"
    return "complete"


def parse_content(msg_type: str, raw: str) -> str:
    """把控件原始 Name 转成消息内容。"""
    if msg_type in ("text", "quote", "system", "official", "other"):
        return raw
    if msg_type == "file":
        # 原始格式：文件\n<文件名>\n<大小>\n<来源>
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        return lines[1] if len(lines) >= 2 else raw
    if msg_type == "time":
        return raw.strip()
    # 图片/视频/语音等占位类型
    return raw


def make_message(
    control,
    parent,
    direction: str | None,
    time_text: str,
    *,
    raw_name: str | None = None,
    class_name: str | None = None,
    message_class: type[mtype.BaseMessage] | None = None,
    classification: _Classification | None = None,
    runtime_id: str | None = None,
) -> mtype.BaseMessage:
    """从 UIA 控件构造消息对象。"""
    raw = str(getattr(control, "Name", "") or "") if raw_name is None else raw_name
    if classification is None:
        classification = (
            _Classification(message_class) if message_class is not None
            else _classify_message(control, class_name=class_name, raw_name=raw)
        )
    base_cls, parsed = classification
    cls = _DIRECTION_CLASSES.get((base_cls, _DIRECTION_MIXINS.get(direction)), base_cls)
    fields = {"class_name": class_name}
    if issubclass(base_cls, (mtype.QuoteMessage, mtype.TickleMessage)):
        fields["raw_name"] = raw
        if parsed is not None:
            fields["parsed"] = parsed
    msg = cls(control=control, parent=parent, **fields)
    msg._raw_name = raw
    # QuoteMessage parses the reply text and quoted payload separately in its
    # constructor.  Overwriting content here used to erase quote_content and
    # made the main program unable to cache an on-demand quoted-image download.
    if msg.type != "quote":
        msg.content = parse_content(msg.type, raw)
    else:
        msg.quote_nickname = str(getattr(msg, "quote_nickname", "") or "")
        msg.quote_content = str(getattr(msg, "quote_content", "") or "")
    if msg.type in {"video", "file", "image", "emotion"}:
        msg.send_state = media_send_state(raw)
    msg.mtype = msg.type
    msg.sender_remark = ""
    msg.direction = direction
    # attr 表示消息方向或系统标记。
    if issubclass(cls, FriendMessage):
        msg.attr = "friend"
    elif issubclass(cls, SelfMessage):
        msg.attr = "self"
    elif issubclass(cls, mtype.SystemMessage):
        msg.attr = "system"
    else:
        msg.attr = direction or "unknown"
    msg.time = time_text
    identity_content = msg.content
    if msg.type == "quote":
        identity_content = (
            f"{msg.content}|{msg.quote_nickname}|{msg.quote_content}"
        )
    msg.id = _make_id(control, msg.type, identity_content, runtime_id=runtime_id)
    if WxParam.MESSAGE_HASH:
        msg.hash = msg._make_hash(f"{msg.type}|{raw}|{msg.time}|{msg.direction}")
    return msg


def _make_id(control, msg_type: str, content: str, *, runtime_id: str | None = None) -> str:
    if runtime_id is None:
        try:
            runtime_id = "-".join(str(part) for part in control.GetRuntimeId())
        except Exception:
            runtime_id = ""
    if runtime_id:
        return runtime_id
    try:
        rect = control.BoundingRectangle
        rect_id = f"{rect.left}-{rect.top}-{rect.right}-{rect.bottom}"
    except Exception:
        rect_id = ""
    return f"{msg_type}|{rect_id}|{content[:20]}"
