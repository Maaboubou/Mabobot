"""Lossless WeChat emoji transport and conservative output cleanup."""

import re
import secrets


from mabowx.utils.wechat_emoji import WECHAT_EMOJI_NAMES, WECHAT_EMOJI_PATTERN

# Only remove generated trailing whitespace entities, never decode arbitrary
# HTML (which may be literal code, a URL, or the actual subject of translation).
_TRAILING_SPACE_ENTITIES = re.compile(r"(?:\s*(?:&#(?:x0*20|0*32|x0*a0|0*160);|&nbsp;))+\s*$", re.I)


def clean_translation_text(text, source=""):
    if not _TRAILING_SPACE_ENTITIES.search(source):
        text = _TRAILING_SPACE_ENTITIES.sub("", text)
    return text.strip()


class ProtectedWeChatText:
    def __init__(self, source):
        self.source = source
        self.prefix = "__WX_EMOJI_" + secrets.token_hex(8) + "_"
        while self.prefix in source:
            self.prefix = "__WX_EMOJI_" + secrets.token_hex(8) + "_"
        self.tokens = []
        self.originals = []

        def replace(match):
            if match[1] not in WECHAT_EMOJI_NAMES:
                return match[0]
            token = f"{self.prefix}{len(self.tokens)}__"
            self.tokens.append(token)
            self.originals.append(match[0])
            return token

        self.masked = WECHAT_EMOJI_PATTERN.sub(replace, source)

    def restore(self, text):
        observed = re.findall(re.escape(self.prefix) + r"\d+__", text)
        if observed != self.tokens:
            raise ValueError("微信表情占位符缺失、重复或顺序改变")
        # The masked input contains no literal recognized emoji labels. A model
        # inventing any here would otherwise duplicate the restored original.
        if self.tokens and any(match[1] in WECHAT_EMOJI_NAMES for match in WECHAT_EMOJI_PATTERN.finditer(text)):
            raise ValueError("译文额外生成了微信表情")
        for token, original in zip(self.tokens, self.originals):
            text = text.replace(token, original)
        return clean_translation_text(text, self.source)
