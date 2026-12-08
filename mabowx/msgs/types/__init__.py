"""Concrete WeChat message types."""

from .card import (
    CardMessage, LinkMessage, LocationMessage, MergeMessage, MiniAppMessage,
    NoteMessage, PersonalCardMessage,
)
from .file import FileMessage
from .image import EmotionMessage, ImageMessage
from .quote import QuoteMessage
from .text import OfficialMessage, OtherMessage, SystemMessage, TextMessage, TickleMessage, TimeMessage
from .video import VideoMessage, VoiceMessage

__all__ = [
    "CardMessage", "EmotionMessage", "FileMessage", "ImageMessage", "LinkMessage",
    "LocationMessage", "MergeMessage", "MiniAppMessage", "NoteMessage", "OfficialMessage",
    "OtherMessage", "PersonalCardMessage", "QuoteMessage", "SystemMessage", "TextMessage",
    "TickleMessage", "TimeMessage", "VideoMessage", "VoiceMessage",
]
