"""Product-facing message routing model for the Web automation workbench."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from sqlalchemy.orm import Session

from app.core.event_bus import EventType
from app.core.plugin_manifest import config_value, describe_listener_trigger
from app.models.assistant_policy import AssistantChatPolicy
from app.models.user_permission import WeChatUser


MESSAGE_EVENT_META: Dict[EventType, Dict[str, str]] = {
    EventType.TEXT_MESSAGE_RECEIVED: {"label": "文本消息", "icon": "bi-chat-text"},
    EventType.IMAGE_MESSAGE_RECEIVED: {"label": "图片消息", "icon": "bi-image"},
    EventType.LINK_MESSAGE_RECEIVED: {"label": "链接消息", "icon": "bi-link-45deg"},
    EventType.QUOTE_MESSAGE_RECEIVED: {"label": "通用引用", "icon": "bi-reply"},
    EventType.QUOTE_TEXT_MESSAGE_RECEIVED: {"label": "引用文本", "icon": "bi-chat-quote"},
    EventType.QUOTE_IMAGE_MESSAGE_RECEIVED: {"label": "引用图片", "icon": "bi-images"},
    EventType.QUOTE_VIDEO_MESSAGE_RECEIVED: {"label": "引用视频", "icon": "bi-camera-video-fill"},
    EventType.EMOTION_MESSAGE_RECEIVED: {"label": "表情消息", "icon": "bi-emoji-smile"},
    EventType.VOICE_MESSAGE_RECEIVED: {"label": "语音消息", "icon": "bi-mic"},
    EventType.VIDEO_MESSAGE_RECEIVED: {"label": "视频消息", "icon": "bi-camera-video"},
    EventType.FILE_MESSAGE_RECEIVED: {"label": "文件消息", "icon": "bi-file-earmark"},
    EventType.LOCATION_MESSAGE_RECEIVED: {"label": "位置消息", "icon": "bi-geo-alt"},
    EventType.MERGE_MESSAGE_RECEIVED: {"label": "合并消息", "icon": "bi-collection"},
    EventType.PERSONAL_CARD_MESSAGE_RECEIVED: {"label": "名片消息", "icon": "bi-person-vcard"},
    EventType.NOTE_MESSAGE_RECEIVED: {"label": "通知消息", "icon": "bi-sticky"},
    EventType.OTHER_MESSAGE_RECEIVED: {"label": "其他消息", "icon": "bi-inbox"},
}

CORE_FALLBACK_TRIGGER_SUMMARIES: Dict[str, str] = {
    EventType.TEXT_MESSAGE_RECEIVED.value: "以上插件均未截断时，接管常规对话（群聊需 @ 机器人、主动触发或处于续聊窗口）",
    EventType.QUOTE_TEXT_MESSAGE_RECEIVED.value: "以上插件均未截断时，接管引用对话（群聊需 @ 机器人、主动触发或处于续聊窗口）",
    EventType.IMAGE_MESSAGE_RECEIVED.value: "以上插件均未截断时，由 AI 助手理解图片内容并回复",
    EventType.QUOTE_IMAGE_MESSAGE_RECEIVED.value: "以上插件均未截断时，由 AI 助手处理引用图片并回复",
    EventType.LINK_MESSAGE_RECEIVED.value: "以上插件均未截断时，由 AI 助手处理分享链接",
    EventType.QUOTE_VIDEO_MESSAGE_RECEIVED.value: "以上插件均未截断时，由 AI 助手处理引用视频",
}

_MENTION_PREFIX_RE = re.compile(r"^\s*@[^\s\u2005]+[\s\u2005,，:：]*")
_INFOHASH_RE = re.compile(r"\b([0-9a-fA-F]{40}|[A-Z2-7]{32})\b")
_HTTP_URL_RE = re.compile(r"https?://[^\s]+", re.I)
_MAGNET_RE = re.compile(r"magnet:\?[^\s]*xt=urn:btih:", re.I)
_WEEKLY_ADMIN_COMMANDS = ("周报帮助", "周报状态", "周报失败", "周报重试", "/weekly", "weekly")
_BOC_CURRENCY_ALIASES = (
    "美元", "欧元", "日元", "英镑", "港币", "澳元", "加元", "瑞郎", "韩元", "新币", "泰铢",
    "USD", "EUR", "JPY", "GBP", "HKD",
)


class AutomationRoutingError(ValueError):
    """Raised when a routing edit cannot be applied safely."""


def _plugin_base(plugin_name: str) -> str:
    return str(plugin_name or "").rsplit("/", 1)[-1]


class AutomationRoutingService:
    """Build and mutate the effective per-event listener routing graph."""

    def __init__(self, plugin_manager: Any, db: Optional[Session] = None):
        self.plugin_manager = plugin_manager
        self.event_bus = plugin_manager.event_bus
        self.db = db

    def _chat_context(self, chat_id: Optional[int], mentioned: bool) -> Dict[str, Any]:
        context: Dict[str, Any] = {
            "selected_chat_id": chat_id,
            "mentioned": bool(mentioned),
            "chat": None,
            "permissions": {},
            "assistant_policy": None,
        }
        if self.db is None or chat_id is None:
            return context
        chat = self.db.query(WeChatUser).filter(WeChatUser.id == chat_id).first()
        if chat is None:
            raise AutomationRoutingError("选择的聊天不存在")
        context["chat"] = chat
        context["permissions"] = {permission.plugin_name: permission for permission in chat.permissions}
        context["assistant_policy"] = (
            self.db.query(AssistantChatPolicy)
            .filter(AssistantChatPolicy.user_id == chat.id)
            .first()
        )
        return context

    @staticmethod
    def _permission_for(plugin_name: str, permissions: Mapping[str, Any]) -> Optional[Any]:
        base = _plugin_base(plugin_name)
        if plugin_name in permissions:
            return permissions[plugin_name]
        if base in permissions:
            return permissions[base]
        for permission_name, permission in permissions.items():
            permission_base = str(permission_name).split("#", 1)[0].rsplit("/", 1)[-1]
            if permission_base in {plugin_name, base}:
                return permission
        return None

    def _scope_state(self, listener: Mapping[str, Any], context: Mapping[str, Any]) -> Dict[str, Any]:
        if not listener.get("enabled", True):
            return {"eligible": False, "reason": "监听器已停用", "condition": "已停用"}
        chat = context.get("chat")
        if chat is None:
            return {"eligible": True, "reason": "", "condition": ""}

        spec = listener.get("trigger_spec") or {}
        scope = spec.get("scope") or {}
        selected_chat_type = "group" if bool(chat.is_group) else "user"
        allowed_chat_types = scope.get("chat_types") or ["group", "user"]
        if selected_chat_type not in allowed_chat_types:
            label = "群聊" if selected_chat_type == "group" else "私聊"
            return {
                "eligible": False,
                "reason": f"插件声明不处理{label}",
                "condition": f"不适用于{label}",
            }

        plugin = self.plugin_manager.get_plugin_info(str(listener.get("plugin_name") or ""))
        chat_name_key = scope.get("chat_name_config_key")
        if plugin is not None and chat_name_key:
            configured_chat = str(config_value(plugin.config or {}, str(chat_name_key)) or "").strip()
            if configured_chat and configured_chat != str(chat.chat_name):
                return {
                    "eligible": False,
                    "reason": f"仅处理配置中的聊天：{configured_chat}",
                    "condition": "非目标聊天",
                }

        permission = self._permission_for(listener["plugin_name"], context.get("permissions", {}))
        if permission is None:
            return {"eligible": False, "reason": "未分配到该聊天", "condition": "未分配"}
        plugin_base = _plugin_base(listener["plugin_name"])
        if (
            plugin_base not in {"assistant", "builtin_chatbot"}
            and bool(chat.is_group)
            and bool(permission.require_mention)
            and not bool(context.get("mentioned"))
        ):
            return {"eligible": False, "reason": "该群聊要求 @ 机器人", "condition": "需要 @"}
        condition = "已满足 @ 条件" if bool(chat.is_group) and bool(permission.require_mention) else ""
        return {"eligible": True, "reason": "", "condition": condition}

    def _capability_meta(self, plugin_name: str) -> Dict[str, Any]:
        plugin = self.plugin_manager.get_plugin_info(plugin_name)
        if plugin is None:
            return {
                "display_name": plugin_name,
                "description": "",
                "status": "unknown",
                "icon": "bi-puzzle",
            }
        config = plugin.config or {}
        category_icons = {
            "ai": "bi-stars",
            "content": "bi-file-richtext",
            "language": "bi-translate",
            "image": "bi-image",
            "finance": "bi-graph-up-arrow",
            "logistics": "bi-box-seam",
            "tool": "bi-tools",
            "utility": "bi-lightning-charge",
        }
        if plugin.enabled and plugin.loaded:
            status = "running"
        elif not plugin.enabled:
            status = "disabled"
        else:
            status = "error"
        return {
            "display_name": str(config.get("display_name") or plugin.name or plugin_name),
            "description": plugin.description or str(config.get("description") or ""),
            "status": status,
            "icon": str((config.get("ui") or {}).get("icon") or category_icons.get(config.get("category"), "bi-puzzle")),
        }

    @staticmethod
    def _scope_summary(listener: Mapping[str, Any], config: Mapping[str, Any]) -> str:
        scope = (listener.get("trigger_spec") or {}).get("scope") or {}
        chat_types = set(scope.get("chat_types") or ["group", "user"])
        if chat_types == {"group"}:
            summary = "仅群聊"
        elif chat_types == {"user"}:
            summary = "仅私聊"
        else:
            summary = "群聊与私聊"
        chat_name_key = scope.get("chat_name_config_key")
        if chat_name_key:
            chat_name = str(config_value(config, str(chat_name_key)) or "").strip()
            if chat_name:
                summary += f" · {chat_name}"
        return summary

    def _event_items(
        self,
        event_type: EventType,
        context: Mapping[str, Any],
    ) -> List[Dict[str, Any]]:
        listeners = [
            listener
            for listener in self.event_bus.get_listeners(event_type).get(event_type.value, [])
            if listener.get("owner_kind", "plugin") == "plugin"
        ]
        items: List[Dict[str, Any]] = []
        eligible_rank = 0
        for absolute_rank, listener in enumerate(listeners, start=1):
            scope = self._scope_state(listener, context)
            if scope["eligible"]:
                eligible_rank += 1
            meta = self._capability_meta(listener["plugin_name"])
            propagation = str(listener.get("propagation") or "continue")
            can_block = propagation == "stop_on_consumed"
            plugin = self.plugin_manager.get_plugin_info(str(listener.get("plugin_name") or ""))
            plugin_config = plugin.config if plugin is not None else {}
            trigger = describe_listener_trigger(
                listener.get("trigger_spec") or {},
                plugin_config,
            )
            item = {
                **listener,
                **meta,
                **scope,
                "rank": absolute_rank,
                "eligible_rank": eligible_rank if scope["eligible"] else None,
                "can_block": can_block,
                "propagation": propagation,
                "stage": "observe" if propagation == "observe" else "decision",
                "listener_title": (listener.get("trigger_spec") or {}).get("title", ""),
                "trigger": trigger,
                "scope_summary": self._scope_summary(listener, plugin_config),
            }
            items.append(item)
        return items

    def _core_fallback_items(
        self,
        event_type: EventType,
        context: Mapping[str, Any],
    ) -> List[Dict[str, Any]]:
        listeners = [
            listener
            for listener in self.event_bus.get_listeners(event_type).get(event_type.value, [])
            if listener.get("owner_kind") == "core"
        ]
        chat = context.get("chat")
        policy = context.get("assistant_policy")
        mentioned = bool(context.get("mentioned"))
        results: List[Dict[str, Any]] = []
        for listener in listeners:
            enabled = bool(listener.get("enabled", True))
            proactive_enabled = bool(getattr(policy, "proactive_enabled", False)) if policy is not None else False
            followup_enabled = bool(getattr(policy, "followup_enabled", False)) if policy is not None else False
            if not enabled:
                eligible = False
                reason = "AI 助手监听器已停用"
                condition = "已停用"
            elif chat is None:
                eligible = True
                reason = ""
                condition = "全局兜底"
            elif not (policy and policy.enabled):
                eligible = False
                reason = "该聊天未启用 AI 助手"
                condition = "未启用"
            elif bool(chat.is_group) and not mentioned and not proactive_enabled:
                eligible = True
                reason = ""
                condition = "群聊未 @（仅续聊窗口响应）"
            else:
                eligible = True
                reason = ""
                condition = "已启用兜底"
            results.append(
                {
                    "listener_key": str(listener.get("listener_key") or "assistant:fallback"),
                    "plugin_name": str(listener.get("plugin_name") or "assistant"),
                    "display_name": str(listener.get("display_name") or "AI 助手"),
                    "handler_name": str(listener.get("handler_name") or "handler"),
                    "enabled": enabled,
                    "owner_kind": "core",
                    "stage": "fallback",
                    "eligible": eligible,
                    "reason": reason,
                    "condition": condition,
                    "proactive_enabled": proactive_enabled,
                    "followup_enabled": followup_enabled,
                    "trigger_summary": CORE_FALLBACK_TRIGGER_SUMMARIES.get(
                        event_type.value,
                        "以上插件均未截断时，由核心 AI 助手兜底处理",
                    ),
                    "icon": "bi-stars",
                }
            )
        return results

    @staticmethod
    def _pipeline_hints(items: List[Mapping[str, Any]]) -> List[Dict[str, str]]:
        decisions = [item for item in items if item.get("stage", "decision") == "decision"]
        hints: List[Dict[str, str]] = []
        before_blockers = 0
        before_keyword_blockers = 0
        for item in decisions:
            name = str(item.get("display_name") or item.get("plugin_name") or "")
            propagation = str(item.get("propagation") or "continue")
            trigger_kind = str((item.get("trigger") or {}).get("kind") or "")
            if propagation == "continue" and before_blockers > 0:
                hints.append(
                    {
                        "code": "continue_after_blocker",
                        "level": "info",
                        "message": f"「{name}」当前位于 {before_blockers} 个截断插件之后：前面插件命中并回复后将不会再触发「{name}」；若希望先执行，可将其拖至前方。",
                    }
                )
            if trigger_kind == "session" and before_keyword_blockers > 0:
                hints.append(
                    {
                        "code": "session_after_keyword",
                        "level": "warning",
                        "message": f"多轮会话节点「{name}」位于部分关键词插件之后，建议靠前放置以防等待会话回复时被其他关键词抢答。",
                    }
                )
            if bool(item.get("can_block")):
                before_blockers += 1
                if trigger_kind == "keyword":
                    before_keyword_blockers += 1
        return hints

    def _chats(self) -> List[Dict[str, Any]]:
        if self.db is None:
            return []
        chats = self.db.query(WeChatUser).order_by(WeChatUser.chat_name).all()
        return [
            {
                "id": chat.id,
                "chat_name": chat.chat_name,
                "display_name": chat.chat_name,
                "is_group": bool(chat.is_group),
            }
            for chat in chats
        ]

    @staticmethod
    def _signature(routes: Mapping[str, Iterable[Mapping[str, Any]]]) -> str:
        parts = []
        for event_type, listeners in sorted(routes.items()):
            for listener in listeners:
                parts.append(
                    f"{event_type}|{listener.get('plugin_name')}|{listener.get('listener_key')}|"
                    f"{listener.get('order_index')}|{int(bool(listener.get('enabled')))}"
                )
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]

    def overview(self, chat_id: Optional[int] = None, mentioned: bool = True) -> Dict[str, Any]:
        context = self._chat_context(chat_id, mentioned)
        routes: Dict[str, List[Dict[str, Any]]] = {}
        fallbacks: Dict[str, List[Dict[str, Any]]] = {}
        pipeline_hints: Dict[str, List[Dict[str, str]]] = {}
        event_types: List[Dict[str, Any]] = []
        blocker_count = 0
        listener_count = 0
        for event_type, meta in MESSAGE_EVENT_META.items():
            items = self._event_items(event_type, context)
            if not items:
                continue
            event_fallbacks = self._core_fallback_items(event_type, context)
            routes[event_type.value] = items
            fallbacks[event_type.value] = event_fallbacks
            pipeline_hints[event_type.value] = self._pipeline_hints(items)
            observer_count = sum(1 for item in items if item["stage"] == "observe")
            decision_count = sum(1 for item in items if item["stage"] == "decision")
            blockers = sum(1 for item in items if item["can_block"])
            listener_count += len(items)
            blocker_count += blockers
            event_types.append(
                {
                    "id": event_type.value,
                    "label": meta["label"],
                    "icon": meta["icon"],
                    "listener_count": len(items),
                    "eligible_count": sum(1 for item in items if item["eligible"]),
                    "blocker_count": blockers,
                    "observer_count": observer_count,
                    "decision_count": decision_count,
                    "fallback_count": len(event_fallbacks),
                    "has_competition": decision_count > 1,
                }
            )
        selected_chat = context.get("chat")
        return {
            "event_types": event_types,
            "routes": routes,
            "fallbacks": fallbacks,
            "pipeline_hints": pipeline_hints,
            "chats": self._chats(),
            "context": {
                "chat_id": selected_chat.id if selected_chat is not None else None,
                "chat_name": selected_chat.chat_name if selected_chat is not None else None,
                "chat_display_name": selected_chat.chat_name if selected_chat is not None else "全部聊天",
                "is_group": bool(selected_chat.is_group) if selected_chat is not None else None,
                "mentioned": bool(mentioned),
            },
            "summary": {
                "event_count": len(event_types),
                "listener_count": listener_count,
                "blocker_count": blocker_count,
            },
            "signature": self._signature(routes),
        }

    @staticmethod
    def _strip_leading_mention(text: str) -> str:
        cleaned = str(text or "").strip()
        while True:
            updated = _MENTION_PREFIX_RE.sub("", cleaned, count=1).strip()
            if updated == cleaned:
                return cleaned
            cleaned = updated

    @staticmethod
    def _extract_keywords(trigger: Mapping[str, Any]) -> List[str]:
        keywords: List[str] = []
        for field in trigger.get("editable") or []:
            key = str(field.get("key") or "").lower()
            field_type = str(field.get("type") or "").lower()
            if field_type in {"boolean", "bool", "integer", "number"} or "chat" in key:
                continue
            value = field.get("value")
            if isinstance(value, str):
                text = value.strip()
                if text and text not in keywords:
                    keywords.append(text)
            elif isinstance(value, (list, tuple)):
                for entry in value:
                    text = str(entry or "").strip()
                    if text and text not in keywords:
                        keywords.append(text)
        return keywords

    @staticmethod
    def _editable_value(trigger: Mapping[str, Any], key: str) -> Any:
        for field in trigger.get("editable") or []:
            if field.get("key") == key:
                return field.get("value")
        return None

    def _evaluate_trigger(
        self,
        item: Mapping[str, Any],
        event_type: EventType,
        message: str,
        active_sessions: Set[str],
    ) -> Dict[str, Any]:
        trigger = item.get("trigger") or {}
        kind = str(trigger.get("kind") or "dynamic")
        plugin_name = str(item.get("plugin_name") or "")
        plugin_base = _plugin_base(plugin_name)
        listener_key = str(item.get("listener_key") or "")
        raw_message = str(message or "")
        clean_text = self._strip_leading_mention(raw_message)
        lower_clean = clean_text.lower()

        if kind == "always":
            return {"matched": True, "uncertain": False, "reason": "始终监听该通道消息", "matched_keyword": ""}

        if kind == "session":
            in_session = (
                listener_key in active_sessions
                or plugin_name in active_sessions
                or plugin_base in active_sessions
                or "__all__" in active_sessions
            )
            if not in_session:
                return {
                    "matched": False,
                    "uncertain": False,
                    "reason": "未处于该插件的多轮等待会话中（可勾选「模拟多轮会话中」测试）",
                    "matched_keyword": "",
                }
            if plugin_base == "ebook_downloader":
                if clean_text in {"1", "2", "3", "4", "5", "取消"}:
                    return {
                        "matched": True,
                        "uncertain": False,
                        "reason": f"处于选书会话并匹配回复「{clean_text}」",
                        "matched_keyword": clean_text,
                    }
                return {
                    "matched": False,
                    "uncertain": False,
                    "reason": "会话等待回复 1-5 或 取消",
                    "matched_keyword": "",
                }
            return {
                "matched": True,
                "uncertain": False,
                "reason": "已模拟处于多轮等待会话中",
                "matched_keyword": "",
            }

        if kind == "keyword":
            if not clean_text:
                return {
                    "matched": False,
                    "uncertain": False,
                    "reason": "输入测试文本后可匹配关键词",
                    "matched_keyword": "",
                }
            keywords = self._extract_keywords(trigger)
            if plugin_base == "magnet_check":
                word = str(self._editable_value(trigger, "trigger_word") or (keywords[0] if keywords else "验车")).strip()
                if word and lower_clean.startswith(word.lower()):
                    if _INFOHASH_RE.search(clean_text):
                        return {"matched": True, "uncertain": False, "reason": f"命中触发词「{word}」且包含有效 InfoHash", "matched_keyword": word}
                    return {"matched": False, "uncertain": False, "reason": "命中触发词，但消息中未包含 40 位十六进制或 32 位 Base32 InfoHash", "matched_keyword": word}
                return {"matched": False, "uncertain": False, "reason": f"未以触发词「{word}」开头", "matched_keyword": ""}
            if plugin_base == "image_editor":
                for kw in keywords:
                    if lower_clean.startswith(kw.lower()):
                        return {"matched": True, "uncertain": False, "reason": f"以触发词「{kw}」开头", "matched_keyword": kw}
                preview = "、".join(keywords[:4]) if keywords else "未配置触发词"
                return {"matched": False, "uncertain": False, "reason": f"需以触发词开头（{preview}）", "matched_keyword": ""}
            if plugin_base == "ebook_downloader":
                for kw in keywords:
                    if lower_clean.startswith(kw.lower()):
                        rest = clean_text[len(kw):].strip()
                        if rest:
                            return {"matched": True, "uncertain": False, "reason": f"命中触发词「{kw}」且包含书名或编号", "matched_keyword": kw}
                        return {"matched": False, "uncertain": False, "reason": f"命中「{kw}」但缺少书名、ISBN 或 DOI", "matched_keyword": kw}
                preview = "、".join(keywords[:4]) if keywords else "未配置触发词"
                return {"matched": False, "uncertain": False, "reason": f"未以找书触发词开头（{preview}）", "matched_keyword": ""}
            if plugin_base == "game_release_calendar" and not keywords:
                keywords = ["/月度发售"]
            elif plugin_base == "Weekly" and not keywords:
                keywords = list(_WEEKLY_ADMIN_COMMANDS)
            elif plugin_base == "boc_rate":
                candidates = list(dict.fromkeys([*keywords, *_BOC_CURRENCY_ALIASES]))
                for kw in candidates:
                    if kw.lower() in lower_clean:
                        return {"matched": True, "uncertain": False, "reason": f"命中汇率触发词「{kw}」", "matched_keyword": kw}
                preview = "、".join(keywords[:4]) if keywords else "汇率/币种"
                return {"matched": False, "uncertain": False, "reason": f"未命中触发词（{preview} 等）", "matched_keyword": ""}

            for kw in keywords:
                if kw.lower() in lower_clean:
                    return {"matched": True, "uncertain": False, "reason": f"命中触发词「{kw}」", "matched_keyword": kw}
            if not keywords:
                return {"matched": False, "uncertain": True, "reason": "触发规则由插件内部关键词表判定", "matched_keyword": ""}
            preview = "、".join(keywords[:4]) + ("…" if len(keywords) > 4 else "")
            return {"matched": False, "uncertain": False, "reason": f"未命中触发词（{preview}）", "matched_keyword": ""}

        if kind == "link":
            if plugin_base == "magnet_check":
                full_match = bool(self._editable_value(trigger, "enable_full_magnet_match"))
                if not full_match:
                    return {"matched": False, "uncertain": False, "reason": "未开启「完整磁链匹配」开关", "matched_keyword": ""}
                if _MAGNET_RE.search(raw_message):
                    return {"matched": True, "uncertain": False, "reason": "命中有效 magnet 链接（xt=urn:btih）", "matched_keyword": "magnet:"}
                return {"matched": False, "uncertain": False, "reason": "未检测到包含 xt=urn:btih 的 magnet 链接", "matched_keyword": ""}
            if _HTTP_URL_RE.search(raw_message):
                return {"matched": True, "uncertain": False, "reason": "命中 HTTP/HTTPS 链接（实际仍受支持站点与黑名单规则约束）", "matched_keyword": "http"}
            if event_type == EventType.LINK_MESSAGE_RECEIVED and raw_message.strip():
                return {"matched": True, "uncertain": False, "reason": "命中分享链接消息（受支持站点与黑名单规则约束）", "matched_keyword": "link"}
            return {"matched": False, "uncertain": False, "reason": "未检测到网址或分享链接", "matched_keyword": ""}

        if kind == "dynamic":
            if plugin_base == "builtin_translation":
                if raw_message.strip():
                    return {"matched": True, "uncertain": False, "reason": "非空文本消息，触发自动翻译并继续向下传递", "matched_keyword": ""}
                return {"matched": False, "uncertain": False, "reason": "空消息不触发翻译", "matched_keyword": ""}
            return {"matched": False, "uncertain": True, "reason": "由插件内部逻辑动态判定", "matched_keyword": ""}

        return {"matched": False, "uncertain": True, "reason": "由插件规则动态判定", "matched_keyword": ""}

    def simulate(
        self,
        event_type_value: str,
        *,
        message: str = "",
        chat_id: Optional[int] = None,
        mentioned: bool = True,
        active_sessions: Optional[List[str]] = None,
        draft_listener_keys: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Dry-run the 3-stage pipeline for one message without calling handlers or mutating state."""
        try:
            event_type = EventType(event_type_value)
        except ValueError as exc:
            raise AutomationRoutingError("未知的消息事件类型") from exc
        if event_type not in MESSAGE_EVENT_META:
            raise AutomationRoutingError("该事件不支持消息路由模拟")

        context = self._chat_context(chat_id, mentioned)
        live_items = self._event_items(event_type, context)
        live_fallbacks = self._core_fallback_items(event_type, context)

        observe_items = [dict(item) for item in live_items if item["stage"] == "observe"]
        live_decision_items = [dict(item) for item in live_items if item["stage"] == "decision"]
        decision_items = list(live_decision_items)
        using_draft_order = False
        if draft_listener_keys:
            by_key = {item["listener_key"]: item for item in live_decision_items}
            ordered_decisions = []
            seen = set()
            for key in draft_listener_keys:
                if key in by_key and key not in seen:
                    ordered_decisions.append(by_key[key])
                    seen.add(key)
            for item in live_decision_items:
                if item["listener_key"] not in seen:
                    ordered_decisions.append(item)
            using_draft_order = [i["listener_key"] for i in ordered_decisions] != [
                i["listener_key"] for i in live_decision_items
            ]
            decision_items = ordered_decisions

        session_set = {str(s).strip() for s in (active_sessions or []) if str(s).strip()}
        trace_by_key: Dict[str, Dict[str, str]] = {}

        observed_count = 0
        for item in observe_items:
            if item["eligible"]:
                status = "observed"
                reason = "旁路记录/同步完成，继续进入决策链"
                observed_count += 1
            else:
                status = "skipped"
                reason = str(item.get("reason") or "未满足执行条件")
            item["trace_status"] = status
            item["trace_reason"] = reason
            item["matched_keyword"] = ""
            trace_by_key[item["listener_key"]] = {"status": status, "reason": reason, "matched_keyword": ""}

        stopped_by: Optional[Dict[str, Any]] = None
        continued_count = 0
        blocked_count = 0
        for step_index, item in enumerate(decision_items, start=1):
            item["rank"] = step_index
            matched_keyword = ""
            if stopped_by is not None:
                status = "blocked"
                reason = f"已被第 {stopped_by['step']:02d} 步「{stopped_by['display_name']}」截断，未到达"
                blocked_count += 1
            elif not item["eligible"]:
                status = "skipped"
                reason = str(item.get("reason") or "未满足执行条件")
            else:
                ev = self._evaluate_trigger(item, event_type, message, session_set)
                matched_keyword = ev["matched_keyword"]
                if ev["matched"]:
                    if item["propagation"] == "stop_on_consumed":
                        status = "stopped"
                        reason = f"{ev['reason']}，回复后终止链路"
                        stopped_by = {
                            "step": step_index,
                            "listener_key": item["listener_key"],
                            "plugin_name": item["plugin_name"],
                            "display_name": item["display_name"],
                            "reason": ev["reason"],
                        }
                    else:
                        status = "continued"
                        reason = f"{ev['reason']}（透传，继续下一节点）"
                        continued_count += 1
                elif ev["uncertain"]:
                    status = "uncertain"
                    reason = ev["reason"]
                else:
                    status = "not_matched"
                    reason = ev["reason"]

            item["trace_status"] = status
            item["trace_reason"] = reason
            item["matched_keyword"] = matched_keyword
            trace_by_key[item["listener_key"]] = {
                "status": status,
                "reason": reason,
                "matched_keyword": matched_keyword,
            }

        fallback_stage_items: List[Dict[str, Any]] = []
        reached_fallback = False
        conditional_fallback = False
        for fb in live_fallbacks:
            fb_copy = dict(fb)
            if stopped_by is not None:
                status = "blocked"
                reason = f"消息已被「{stopped_by['display_name']}」截断，AI 助手不会收到"
            elif not fb_copy["eligible"]:
                status = "skipped"
                reason = str(fb_copy.get("reason") or "AI 助手未启用")
            elif (
                context.get("chat") is not None
                and bool(context["chat"].is_group)
                and not bool(context.get("mentioned"))
                and not bool(fb_copy.get("proactive_enabled"))
            ):
                status = "conditional"
                reason = "到达 AI 助手，但群聊未 @ 且未开启主动发言（仅在续聊窗口内响应）"
                conditional_fallback = True
            else:
                status = "fallback_hit"
                reason = "所有插件均未截断，最终由 AI 助手兜底接管"
                reached_fallback = True
            fb_copy["trace_status"] = status
            fb_copy["trace_reason"] = reason
            fallback_stage_items.append(fb_copy)
            trace_by_key[fb_copy["listener_key"]] = {"status": status, "reason": reason, "matched_keyword": ""}

        if stopped_by is not None:
            outcome = "stopped_by_plugin"
            headline = f"将在第 {stopped_by['step']:02d} 步被「{stopped_by['display_name']}」命中并截断（{stopped_by['reason']}）"
        elif reached_fallback:
            outcome = "reached_assistant"
            headline = "所有决策插件均未截断，消息将由「AI 助手」兜底接管"
        elif conditional_fallback:
            outcome = "conditional_assistant"
            headline = "所有决策插件均未截断，到达「AI 助手」（群聊未 @，仅在续聊窗口内触发）"
        else:
            outcome = "unhandled"
            headline = "所有节点均未截断且无可用 AI 助手兜底，消息将静默结束"

        selected_chat = context.get("chat")
        return {
            "event_type": event_type.value,
            "message": message,
            "context": {
                "chat_id": selected_chat.id if selected_chat is not None else None,
                "chat_name": selected_chat.chat_name if selected_chat is not None else None,
                "chat_display_name": selected_chat.chat_name if selected_chat is not None else "全部聊天",
                "is_group": bool(selected_chat.is_group) if selected_chat is not None else None,
                "mentioned": bool(mentioned),
            },
            "using_draft_order": using_draft_order,
            "summary": {
                "outcome": outcome,
                "headline": headline,
                "observed_count": observed_count,
                "continued_count": continued_count,
                "blocked_count": blocked_count,
                "stopped_by": stopped_by,
                "reached_fallback": reached_fallback,
                "using_draft_order": using_draft_order,
            },
            "stages": {
                "observe": observe_items,
                "decision": decision_items,
                "fallback": fallback_stage_items,
            },
            "trace_by_key": trace_by_key,
        }

    def _event_listeners(self, event_type_value: str) -> tuple[EventType, List[Dict[str, Any]]]:
        try:
            event_type = EventType(event_type_value)
        except ValueError as exc:
            raise AutomationRoutingError("未知的消息事件类型") from exc
        if event_type not in MESSAGE_EVENT_META:
            raise AutomationRoutingError("该事件不允许在消息路由中排序")
        listeners = [
            listener
            for listener in self.event_bus.get_listeners(event_type).get(event_type.value, [])
            if listener.get("owner_kind", "plugin") == "plugin"
        ]
        if not listeners:
            raise AutomationRoutingError("该事件当前没有可排序的监听器")
        listener_keys = [str(listener.get("listener_key") or "") for listener in listeners]
        if len(listener_keys) != len(set(listener_keys)):
            raise AutomationRoutingError("当前事件存在重复监听器标识，请重新加载相关插件")
        return event_type, listeners

    def apply_order(
        self,
        event_type_value: str,
        listener_keys: List[str],
        expected_signature: Optional[str] = None,
    ) -> Dict[str, Any]:
        event_type, listeners = self._event_listeners(event_type_value)
        current_keys = [str(listener.get("listener_key") or "") for listener in listeners]
        if len(listener_keys) != len(set(listener_keys)):
            raise AutomationRoutingError("排序列表包含重复监听器")
        if set(listener_keys) != set(current_keys):
            raise AutomationRoutingError("监听器集合已经变化，请刷新页面后重试")
        if expected_signature:
            live_signature = self.overview()["signature"]
            if live_signature != expected_signature:
                raise AutomationRoutingError("路由已被其他操作修改，请刷新后重试")

        previous_order = self.plugin_manager.routing_order.event_order(event_type.value)
        try:
            self.plugin_manager.routing_order.replace_event(event_type.value, listener_keys)
            if not self.event_bus.update_event_order(event_type, listener_keys):
                raise RuntimeError("运行时监听器集合已经变化")
        except Exception:
            if previous_order:
                self.plugin_manager.routing_order.replace_event(event_type.value, previous_order)
            raise
        ordered = [
            listener
            for listener in self.event_bus.get_listeners(event_type).get(event_type.value, [])
            if listener.get("owner_kind", "plugin") == "plugin"
        ]
        return {
            "message": "执行顺序已保存并立即生效",
            "event_type": event_type.value,
            "listeners": ordered,
        }
