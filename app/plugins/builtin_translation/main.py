"""
智能翻译插件
从原系统的TranslationService迁移而来
"""

import re
import logging
import json
import time

from app.core.event_bus import Event, EventType
from app.plugins.builtin_translation.settings import compile_prompt, parse_result
from app.plugins.builtin_translation.protected_text import ProtectedWeChatText, WECHAT_EMOJI_NAMES, WECHAT_EMOJI_PATTERN
from app.services.runtime_operations import get_runtime_operation_service


logger = logging.getLogger(__name__)


class TranslationService:
    """翻译服务"""

    def __init__(self, config_resolver=None, llm_manager=None):
        if llm_manager is None:
            from app.services.llm_manager import get_llm_manager
            llm_manager = get_llm_manager()
        self.llm_manager = llm_manager
        self.config_resolver = config_resolver
        self.logger = logger

        # 注意：enabled_chats 权限检查已移至 EventBus 统一管理

        # Unicode 表情符号范围的正则模式 - 完整版包含所有表情符号
        self._emoji_pattern = re.compile(
            "["
            "\U0001F600-\U0001F64F"  # 情感符号 (Emoticons)
            "\U0001F300-\U0001F5FF"  # 符号和象形文字 (Symbols & Pictographs)
            "\U0001F680-\U0001F6FF"  # 交通和地图符号 (Transport & Map Symbols)
            "\U0001F1E0-\U0001F1FF"  # 地区指示符号 (Flags - Regional Indicators)
            "\U00002500-\U00002BEF"  # 中日韩符号和标点、方框元素等
            "\U00002702-\U000027B0"  # 装饰符号 (Dingbats)
            "\U0000FE0F"  # 变体选择符-16 (VS16) 使字符显示为 Emoji
            "\U0000200D"  # 零宽度连接符 (ZWJ) 用于组合 Emoji，如家庭、彩虹旗等
            "\U0001F900-\U0001F9FF"  # 补充符号和象形文字 (Supplemental Symbols and Pictographs)
            "\U0001FA70-\U0001FAFF"  # 符号和象形文字扩展-A (Symbols and Pictographs Extended-A)
            "\U0001F3FB-\U0001F3FF"  # Emoji 肤色修饰符 (Emoji Modifier Fitzpartick Type)
            # 以下是一些较为零散但也被视为 Emoji 的字符
            "\U00002122"  # 商标 (Trade Mark)
            "\U00002300-\U000023FF" # 杂项技术符号
            "\U00002B50"  # 白色五角星
            "\U00002B55"  # 空心红色圆形
            "\U00002934-\U00002935" # 箭头
            "\U00002640-\U00002642" # 性别符号
            "\U00002600-\U000026FF" # 杂项符号
            "\U00003030"  # 波浪虚线
            "\U0000303D"  # Part Alternation Mark
            "\U00003297"  # Circled Ideograph "Congratulation"
            "\U00003299"  # Circled Ideograph "Secret"
            "\U0001F004"  # 麻将牌红中
            "\U0001F0CF"  # 扑克牌Joker
            "]+",
            re.UNICODE
        )

        # 微信表情标签白名单
        self._wechat_emoji_set = WECHAT_EMOJI_NAMES

        # 微信方括号表情的正则模式
        self._wechat_emoji_pattern = WECHAT_EMOJI_PATTERN

    def _is_emoji_only(self, text: str) -> bool:
        """判断文本是否只包含 emoji 表情而没有实际文字内容"""
        if not text or not text.strip():
            return True

        working_text = text

        # 1. 移除所有 Unicode emoji 表情
        working_text = re.sub(r'[0-9#*]\ufe0f?\u20e3', '', working_text)
        working_text = self._emoji_pattern.sub('', working_text)

        # 2. 移除微信方括号表情（仅白名单内的）
        def replace_wechat_emoji(match):
            inner_text = match.group(1)
            if inner_text in self._wechat_emoji_set:
                return ''  # 移除这个表情
            else:
                return match.group(0)  # 保留非表情的方括号内容

        working_text = self._wechat_emoji_pattern.sub(replace_wechat_emoji, working_text)

        # 3. 移除空白字符后检查是否还有内容
        cleaned_text = working_text.strip()

        # 如果移除所有表情后没有内容，说明原文只有表情
        return len(cleaned_text) == 0

    def _clean_quote_content(self, text: str) -> str:
        """临时处理：移除引用消息后缀 '引用 name 的消息 : content' """
        # 匹配 "引用 ... 的消息 : ..." 或 "引用 ... 的消息 ： ..." (兼顾中英文冒号)
        # non-greedy match for name, matches until end of string
        pattern = r"引用.*?的消息\s*[:：].*$"
        cleaned_text = re.sub(pattern, "", text, flags=re.DOTALL)
        return cleaned_text.strip()

    def translate(self, text: str, settings: dict = None, *, chat_id=None, chat_name="", trace_id="", on_model_call=None) -> dict:
        """Use an invocation-local configuration; never mutate shared state."""
        text = self._clean_quote_content(text)
        if self._is_emoji_only(text):
            return {"status": "emoji_only", "source_language": None, "translations": [], "text": ""}
        if re.fullmatch(r"(?:https?://\S+|[\d\s\W_]+)", text, re.I):
            return {"status": "no_translatable_text", "source_language": None, "translations": [], "text": ""}
        if settings is None:
            settings = self.config_resolver.resolve(chat_id=chat_id)
        protected = ProtectedWeChatText(text)
        messages = [
            {"role": "system", "content": compile_prompt(settings)},
            {"role": "user", "content": json.dumps({"source_text": protected.masked}, ensure_ascii=False)},
        ]
        call_metadata = {}
        if chat_name or trace_id:
            call_metadata = {"_mabobot_chat_name": chat_name, "_mabobot_trace_id": trace_id}
        if on_model_call is not None:
            on_model_call(settings)
        for attempt in range(2):
            response = self.llm_manager.call(
                plugin_name="builtin_translation", call_type="translate", messages=messages, **call_metadata,
            )
            try:
                return parse_result(
                    response, settings, restore_text=protected.restore,
                    expected_source_text=protected.masked,
                )
            except (ValueError, TypeError) as exc:
                if attempt:
                    raise ValueError("模型两次返回未通过翻译协议校验") from exc
                # Do not feed arbitrary malformed model output back as instructions.
                messages = messages + [{"role": "system", "content": "上次结果未通过校验。请仅重新翻译输入 JSON 的 source_text 字符串，不能翻译外层调用说明或 Conversation 标签。返回的 source_text 必须与输入字段逐字一致。严格遵守本次 JSON 协议，核对源语言、目标语言及译文数量；原文中的每个微信表情占位符必须按原顺序原样保留一次，不能遗漏、翻译或解释。"}]
        raise AssertionError("unreachable")

    def translate_text(self, text: str, settings: dict) -> str:
        return self.translate(text, settings)["text"]


# 全局实例
translation_service = None

def handle_text_message(event: Event):
    """Translate using this chat's snapshot after EventBus authorization."""
    service = translation_service
    if service is None:
        return False
    chat_name = event.data.get("chat_name", "")
    trace_id = event.data.get("trace_id") or event.id
    started_at = None
    result = {}
    error = None

    settings = None

    def mark_model_call(snapshot):
        nonlocal started_at, settings
        settings = snapshot
        started_at = time.time()

    try:
        result = service.translate(event.data.get("message", ""), chat_id=event.context.get("chat_id"), chat_name=chat_name,
                                   trace_id=trace_id, on_model_call=mark_model_call)
        if result["status"] != "ok":
            logger.info("Translation skipped for %s: %s", chat_name, result["status"])
            return False
        wx = event.context.get("wx")
        if wx is None:
            error = "微信发送接口不可用"
            logger.error("WeChat manager unavailable for translation")
            return False
        if not wx.send_message(chat_name, result["text"]):
            error = "微信发送失败"
            return False
        return True
    except Exception as exc:
        stage = "微信发送失败" if result.get("status") == "ok" else "翻译模型调用失败"
        error = f"{stage}（{type(exc).__name__}）"
        logger.exception("Translation failed for chat %s", chat_name)
        return False
    finally:
        if started_at is not None:
            try:
                finished_at = time.time()
                source = result.get("source_language")
                targets = [item["language"] for item in result.get("translations", [])]
                if error and not targets:
                    targets = list(settings["languages"])
                if targets:
                    summary = f"{source or '未知'} → {'、'.join(targets)}"
                else:
                    summary = {
                        "ambiguous": "无法确定源语言",
                        "unsupported_source": "源语言不在配置范围内",
                        "no_translatable_text": "模型判定无需翻译",
                    }.get(result.get("status"), "翻译未完成")
                message = f"{summary} · {finished_at - started_at:.2f} 秒"
                if error:
                    message += f" · {error}"
                get_runtime_operation_service().record_completed(
                    owner="plugin:builtin_translation", kind="plugin",
                    title="翻译助手 · 失败" if error else "翻译助手 · 已完成",
                    status="failed" if error else "completed",
                    started_at=started_at, finished_at=finished_at, message=message, error=error,
                    details={"plugin_name": "builtin_translation", "chat_name": chat_name, "trace_id": trace_id,
                             "source_language": source, "target_languages": targets},
                )
            except Exception:
                logger.warning("Failed to record translation operation for %s", chat_name, exc_info=True)


def register(event_bus, subscribe, context):
    """注册插件"""
    global translation_service

    logger.info("🔄 Registering translation plugin...")

    # 初始化翻译服务
    translation_service = TranslationService(config_resolver=context.config)
    context.health.register(lambda: {
        "status": "healthy" if translation_service is not None else "unhealthy",
        "message": "翻译服务已就绪" if translation_service is not None else "翻译服务未初始化",
    })
    context.register_cleanup(unregister)

    # 订阅文本消息事件
    subscribe(
        event_type=EventType.TEXT_MESSAGE_RECEIVED,
        handler=handle_text_message
    )

    # 订阅引用消息事件 - 现在图片是按需下载，不会影响翻译性能
    subscribe(
        event_type=EventType.QUOTE_MESSAGE_RECEIVED,
        handler=handle_text_message
    )


    logger.info("✅ Translation plugin registered successfully")


def unregister():
    """取消注册插件"""
    global translation_service

    logger.info("Unregistering translation plugin...")
    translation_service = None
    logger.info("Translation plugin unregistered")
