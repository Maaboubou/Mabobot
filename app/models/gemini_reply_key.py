"""Credentials owned by the Gemini final reply configuration."""
from sqlalchemy import Column, String, Text

from .base import Base


class GeminiReplyKey(Base):
    __tablename__ = "gemini_reply_keys"

    id = Column(String(32), primary_key=True)
    value = Column(Text, nullable=False)
