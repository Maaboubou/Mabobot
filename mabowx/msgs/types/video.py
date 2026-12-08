"""Video and voice messages."""

from __future__ import annotations

import time
from pathlib import Path

from mabowx.core.locks import deadline_after

from ..base import HumanMessage
from ..media_pipeline import _download_media, download_media_via_preview


class VideoMessage(HumanMessage):
    type = "video"

    def download(self, dir_path: str | Path | None = None, timeout: int = 30) -> Path:
        """Open the video preview and retrieve its local media file."""
        deadline = deadline_after(timeout)
        return _download_media(
            self, lambda: download_media_via_preview(self, timeout=max(0.0, deadline - time.monotonic())),
            dir_path, deadline=deadline,
        )


class VoiceMessage(HumanMessage):
    type = "voice"
