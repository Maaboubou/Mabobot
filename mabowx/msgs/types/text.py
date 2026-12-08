"""Basic text messages and system notifications."""

from __future__ import annotations

import re

from ..base import BaseMessage, HumanMessage


TICKLE_CONTENT_PATTERN = re.compile(
    r"^\s*(?P<actor>.+?)\s*拍了拍\s*(?P<target>.+?)\s*$"
)
TICKLE_QUOTE_PAIRS = {
    '"': '"',
    "'": "'",
    "“": "”",
    "‘": "’",
}


class SystemMessage(BaseMessage):
    type = "system"
    attr = "system"


def _strip_tickle_quotes(value: str) -> str:
    value = str(value or "").strip()
    if len(value) >= 2 and TICKLE_QUOTE_PAIRS.get(value[0]) == value[-1]:
        return value[1:-1].strip()
    return value


def parse_tickle_content(content: str) -> dict[str, str] | None:
    """解析微信“拍一拍”系统提示，返回拍人者、被拍者及后缀。

    微信 4.1.12 群聊真机样本为 ``"Gerry" 拍了拍 "刘局"``。
    同时兼容弯引号、无引号的“拍了拍我/你/自己”和目标后的自定义后缀。
    普通文本只包含“拍了拍”但缺少两侧主体时不会命中。
    """
    match = TICKLE_CONTENT_PATTERN.fullmatch(str(content or ""))
    if match is None:
        return None
    actor = _strip_tickle_quotes(match.group("actor"))
    target_text = str(match.group("target") or "").strip()
    target = ""
    suffix = ""
    if target_text:
        closing = TICKLE_QUOTE_PAIRS.get(target_text[0])
        if closing:
            closing_index = target_text.find(closing, 1)
            if closing_index > 0:
                target = target_text[1:closing_index].strip()
                suffix = target_text[closing_index + 1 :].strip()
        if not target:
            for pronoun in ("自己", "我", "你"):
                if target_text.startswith(pronoun):
                    target = pronoun
                    suffix = target_text[len(pronoun) :].strip()
                    break
        if not target:
            target = _strip_tickle_quotes(target_text)
    if not actor or not target:
        return None
    return {"from": actor, "to": target, "suffix": suffix}


class TickleMessage(SystemMessage):
    """结构化的“拍一拍”系统消息；公开 ``type`` 仍为 ``system``。"""

    is_tickle = True

    def __init__(self, control=None, parent=None, *, class_name=None, raw_name=None, parsed=None) -> None:
        super().__init__(control=control, parent=parent, class_name=class_name)
        if parsed is None:
            raw = str(getattr(control, "Name", "") or "") if raw_name is None else raw_name
            parsed = parse_tickle_content(raw) or {}
        self.tickle_from = str(parsed.get("from") or "")
        self.tickle_to = str(parsed.get("to") or "")
        self.tickle_suffix = str(parsed.get("suffix") or "")


class TimeMessage(SystemMessage):
    """时间分隔条。按需求统一按系统消息处理。"""

    type = "system"
    is_time = True


class OfficialMessage(BaseMessage):
    type = "official"
    attr = "system"


class TextMessage(HumanMessage):
    type = "text"


class OtherMessage(HumanMessage):
    type = "other"
