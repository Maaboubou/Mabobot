"""Browser summarization helpers for summary_plus."""

import re
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass
from functools import cached_property
from typing import Optional

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.support.ui import WebDriverWait
from .content_cleaner import build_clean_stats, clean_extracted_article_text, strip_markdown

__all__ = [
    "browser_summarize",
    "detect_access_gate_page",
    "is_access_gate_silent_response",
]

ACCESS_GATE_SILENT_SENTINEL = "__SUMMARY_PLUS_SILENT_SKIP_ACCESS_GATE__"

MIN_READY_CHARS = 20
MIN_BODY_READY_CHARS = 80
MIN_FULL_TEXT_CHARS = 300
MAX_CHALLENGE_TEXT_CHARS = 1200
MAX_SCROLL_STEPS = 3
SCROLL_SETTLE_SECONDS = 0.15

PAGE_SNAPSHOT_SCRIPT = """
const url = location.href;
const state = document.readyState;
const title = document.title;
const content = document.querySelector('#js_content') ||
    document.querySelector('article') || document.querySelector('main') || document.body;
const text = content ? content.innerText || '' : '';
const loading = !!content && (
    !!content.closest('[aria-busy="true"]') ||
    /^[\\s]*(?:(?:正在)?加载中|正在加载|请稍候|loading|please wait)[\\s.!。…⋯]*$/i.test(text)
);
const lazy = !!content && !!content.querySelector(
    '[data-lazy-placeholder], .lazy-placeholder, .skeleton, [aria-busy="true"]'
);
return {url, state, title, text, loading, lazy, body_fallback: content === document.body};
"""

SCROLL_STEP_SCRIPT = """
const root = document.scrollingElement;
if (!root) return false;
const bottom = root.scrollHeight - root.clientHeight;
window.scrollBy({top: Math.max(window.innerHeight * 0.85, 400), behavior: 'instant'});
return root.scrollTop < bottom;
"""


@dataclass(frozen=True)
class AccessGateMatch:
    reason: str
    signal: str


@dataclass(frozen=True)
class PageSnapshot:
    url: str
    state: str
    title: str
    text: str
    loading: bool
    lazy: bool
    body_fallback: bool = False

    @cached_property
    def normalized_text(self) -> str:
        return _normalize_whitespace(self.text)

    @property
    def text_length(self) -> int:
        return len(self.normalized_text)

    @cached_property
    def gate_match(self) -> Optional[AccessGateMatch]:
        return _match_access_gate(self.normalized_text, self.url, self.title)


@dataclass(frozen=True)
class BrowserArticle:
    url: str
    text: str
    title: str = ""


CHALLENGE_PROMPTS = (
    "向右滑动以保护您的访问",
    "请完成安全验证",
    "请完成下方验证",
    "请完成验证后继续",
    "请输入验证码",
    "verify you are human",
    "verify that you are human",
    "verifying you are human",
    "are you human?",
    "checking your browser before accessing",
    "complete the security check",
    "enter the captcha",
)

CHALLENGE_HEADINGS = (
    "环境异常",
    "人机验证",
    "安全验证",
    "安全检查",
    "验证码",
    "captcha",
    "security check",
    "access denied",
)

ACCESS_GATE_URL_KEYWORDS = (
    "captcha",
    "challenge",
    "verify",
    "verification",
    "signin",
    "sign-in",
    "login",
    "auth/login",
)

LOGIN_GATE_PHRASES = (
    "登录后继续",
    "请先登录",
    "请登录后",
    "账号登录",
    "帐号登录",
    "扫码登录",
    "手机号登录",
    "密码登录",
    "登录即可继续",
    "login required",
    "please sign in",
    "sign in to continue",
    "authentication required",
)


def safe_get_current_url(driver):
    try:
        return driver.current_url or ""
    except Exception:
        return ""


def is_valid_content_url(url: str) -> bool:
    if not url:
        return False
    return not url.lower().startswith(("about:", "chrome:", "devtools:"))


def _normalize_whitespace(text: str) -> str:
    return " ".join((text or "").split())


def _match_access_gate(normalized_text: str, url: str, title: str) -> Optional[AccessGateMatch]:
    text = normalized_text.lower()
    heading = _normalize_whitespace(title).lower()
    combined = f"{heading} {text}"
    normalized_url = (url or "").lower()
    content_length = len(normalized_text)

    # 验证提示也会出现在教程里。正文足够长时交给正常摘要流程，
    # 短页面则要求专用 URL、明确指令或独立的验证标题。
    if content_length <= MAX_CHALLENGE_TEXT_CHARS:
        if "/mp/wappoc_appmsgcaptcha" in normalized_url.partition("?")[0]:
            return AccessGateMatch("human_verification", "url:wappoc_appmsgcaptcha")
        for source, value in (("title", heading), ("body", text)):
            for prompt in CHALLENGE_PROMPTS:
                if prompt in value:
                    return AccessGateMatch("human_verification", f"{source}:{prompt}")
            label = value.rstrip(".!?。！？")
            if label in CHALLENGE_HEADINGS:
                return AccessGateMatch("human_verification", f"{source}:{label}")

    if content_length <= 2000:
        for keyword in ACCESS_GATE_URL_KEYWORDS:
            if keyword in normalized_url:
                return AccessGateMatch("access_gate_url", f"url:{keyword}")
        for phrase in LOGIN_GATE_PHRASES:
            if phrase in combined:
                return AccessGateMatch("login_required", f"text:{phrase}")

    # 极短的通用登录框通常只有“登录 / 账号 / 密码（或扫码）”等控件文案。
    if content_length <= 500:
        has_login = "登录" in combined or "log in" in combined or "sign in" in combined
        if has_login:
            for marker in ("账号", "帐号", "密码", "扫码", "手机号", "username", "password", "qr code"):
                if marker in combined:
                    return AccessGateMatch("login_form", f"text:login+{marker}")

    return None


def detect_access_gate_page(text: str, url: str = "", title: str = "") -> Optional[str]:
    """识别只有登录/人机验证内容、没有可摘要正文的访问门槛页面。"""
    match = _match_access_gate(_normalize_whitespace(text), url, title)
    return match.reason if match else None


def _log_access_gate(logger, match: AccessGateMatch, content_length: int, title: str, url: str) -> None:
    logger.info(
        "🔇 静默跳过访问门槛页面: reason=%s, matched_signal=%s, content_length=%d, title=%r, url=%s",
        match.reason, match.signal, content_length, _normalize_whitespace(title)[:120], url[:240],
    )


def is_access_gate_silent_response(text: str) -> bool:
    """模型仅返回约定哨兵时，视为语义判定的访问门槛页面。"""
    normalized = (text or "").strip().strip("`").strip()
    return normalized == ACCESS_GATE_SILENT_SENTINEL


def _read_page(driver) -> PageSnapshot:
    return PageSnapshot(**driver.execute_script(PAGE_SNAPSHOT_SCRIPT))


def _wait_for_page_snapshot(driver, page_load_timeout: int, logger) -> PageSnapshot:
    def ready(d):
        try:
            page = _read_page(d)
        except Exception:
            return False  # 导航时 CDP 的执行上下文可能短暂不可用。
        if not is_valid_content_url(page.url):
            return False
        if page.gate_match:
            return page
        min_chars = MIN_BODY_READY_CHARS if page.body_fallback else MIN_READY_CHARS
        if not page.loading and (page.state == "complete" or page.text_length >= min_chars):
            return page
        return False

    wait = WebDriverWait(driver, page_load_timeout, poll_frequency=0.2)
    try:
        return wait.until(ready)
    except TimeoutException:
        logger.info("🔄 网页正文等待超时，刷新后重试")
        try:
            driver.refresh()
        except Exception:
            logger.warning("刷新摘要页面失败", exc_info=True)
        return wait.until(ready)


def wait_for_page_load(driver, page_load_timeout: int, page_content_stabilize_delay: float, logger) -> None:
    """等待网页可提取正文。保留旧的等待参数以兼容调用方。"""
    _wait_for_page_snapshot(driver, page_load_timeout, logger)


def strip_summary_tag_section(text: str) -> str:
    """普通摘要模式不输出“标签”段；兼容模型偶尔仍生成标签的情况。"""
    if not text:
        return text

    lines = text.splitlines()
    kept = []
    skipping_tags = False

    tag_line_pattern = re.compile(r"^\s*(?:🏷\s*)?(?:标签|tag|tags)\s*[:：]", re.IGNORECASE)
    section_header_pattern = re.compile(r"^\s*[📖🔑📰🎯📋💡🔧]\s*[^\n]*[:：]?\s*$")

    for line in lines:
        if tag_line_pattern.match(line):
            skipping_tags = True
            continue
        if skipping_tags:
            stripped = line.strip()
            if not stripped:
                continue
            if section_header_pattern.match(line):
                skipping_tags = False
                kept.append(line)
            continue
        kept.append(line)

    return "\n".join(kept).strip()


def optimized_scroll(driver, logger) -> None:
    try:
        for _ in range(MAX_SCROLL_STEPS):
            can_scroll_more = driver.execute_script(SCROLL_STEP_SCRIPT)
            time.sleep(SCROLL_SETTLE_SECONDS)
            if not can_scroll_more:
                break
    except Exception as e:
        logger.warning(f"⚠️ 滚动加载过程中出现异常: {e}")


def fetch_browser_article(ctx, url: Optional[str], is_link_message: bool = False) -> Optional[BrowserArticle]:
    """抓取本次 CDP 页面，在清洗正文前释放页面与共享 Chrome 锁。"""
    if not url or not url.startswith(("https://", "http://")):
        ctx.logger.warning("后台摘要需要已解析的 HTTP URL")
        return None

    ctx.logger.info("🧭 开始抓取网页正文: is_link_message=%s, url=%s", is_link_message, url[:180])
    try:
        with (
            getattr(ctx, "background_operation_lock", nullcontext()),
            getattr(ctx, "driver_operation_lock", nullcontext()),
            closing(ctx._open_background_page(url)) as driver,
        ):
            page = _wait_for_page_snapshot(driver, ctx.page_load_timeout, ctx.logger)
            if not page.gate_match and (page.text_length < MIN_FULL_TEXT_CHARS or page.lazy):
                optimized_scroll(driver, ctx.logger)
                try:
                    updated = _read_page(driver)
                    if is_valid_content_url(updated.url):
                        if updated.gate_match or updated.url != page.url or updated.text_length >= page.text_length:
                            page = updated
                except Exception:
                    ctx.logger.warning("滚动后读取正文失败，使用首读内容", exc_info=True)
    except Exception:
        ctx.logger.exception("❌ 浏览器正文抓取失败")
        return None

    if page.gate_match:
        _log_access_gate(ctx.logger, page.gate_match, page.text_length, page.title, page.url)
        return None
    return BrowserArticle(page.url, text=page.text, title=page.title)


def _clean_article(ctx, text: str) -> str:
    cleaned_text = clean_extracted_article_text(text)
    if cleaned_text and len(cleaned_text.strip()) >= MIN_FULL_TEXT_CHARS:
        stats = build_clean_stats(text, cleaned_text).as_dict()
        ctx.logger.info(
            "🧼 正文清洗完成: %s -> %s chars (reduction %s%%)",
            stats["raw_chars"], stats["cleaned_chars"], stats["reduction_pct"],
        )
        text = cleaned_text
    return text[: ctx.MAX_CONTENT_LENGTH]


def summarize_browser_article(
    ctx,
    article: Optional[BrowserArticle],
    chat_name: str = "",
    sender: str = "",
) -> Optional[str]:
    if article is None:
        return None
    if not article.text.strip():
        return "❌ 抓取正文为空"
    try:
        text = _clean_article(ctx, article.text)
    except Exception:
        ctx.logger.exception("❌ 正文清洗失败")
        return "❌ 抓取正文失败"

    messages = [
        {"role": "system", "content": ctx.prompt_summary},
        {
            "role": "system",
            "content": (
                "先判断用户内容是否只有登录界面、人机验证、验证码、安全检查或访问受限提示，"
                "而没有可总结的正文。若是，只输出以下哨兵字符串，不得输出其他任何内容："
                f"{ACCESS_GATE_SILENT_SENTINEL}。"
                "若存在可总结正文，则忽略本条并正常完成摘要。"
            ),
        },
        {"role": "user", "content": text},
    ]
    ctx.logger.info(
        "🤖 准备调用摘要 LLM: call_type=summary, content_len=%s, chat=%s, sender=%s",
        len(text), chat_name, sender,
    )
    try:
        call_kwargs = {"_mabobot_chat_name": chat_name} if chat_name else {}
        response = ctx.llm_manager.call(
            plugin_name="summary_plus",
            call_type="summary",
            messages=messages,
            **call_kwargs,
        )
    except Exception:
        ctx.logger.exception("❌ 摘要 LLM 请求失败")
        return "❌ 摘要模型调用失败"
    if is_access_gate_silent_response(response):
        _log_access_gate(
            ctx.logger, AccessGateMatch("model_access_gate", "model_sentinel"),
            len(text), article.title, article.url,
        )
        return None
    return strip_summary_tag_section(strip_markdown((response or "").strip()))


def browser_summarize(
    ctx,
    url: Optional[str],
    is_link_message: bool = False,
    chat_name: str = "",
    sender: str = "",
) -> Optional[str]:
    """抓取网页正文并在释放后台页面后生成摘要。"""
    article = fetch_browser_article(ctx, url, is_link_message)
    return summarize_browser_article(ctx, article, chat_name, sender)
