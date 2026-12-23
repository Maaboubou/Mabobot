# Adapted from StudioWright 0.2.13 (MIT). See LICENSE.
"""Every option Flow's composer offers, with the locale-proof handle that selects it.

Handles are icon ligatures or locale-neutral tokens (``16:9``, ``x2``, ``720p``) and model
names, which Flow does not translate. Measured on flow.google.com on 2026-10-10.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class OptionError(ValueError):
    """A combination Flow does not offer."""


class VideoModel(Enum):
    OMNI_FLASH = "omni-flash"
    OMNI_FLASH_1_2 = "omni-flash-1.2"
    VEO_LITE = "veo-lite"
    VEO_FAST = "veo-fast"
    VEO_QUALITY = "veo-quality"

    @property
    def label(self) -> str:
        return {
            VideoModel.OMNI_FLASH: "Omni 1.1 Flash",
            VideoModel.OMNI_FLASH_1_2: "Omni 1.2 Flash",
            VideoModel.VEO_LITE: "Veo 3.1 - Lite",
            VideoModel.VEO_FAST: "Veo 3.1 - Fast",
            VideoModel.VEO_QUALITY: "Veo 3.1 - Quality",
        }[self]

    @property
    def has_length_and_resolution(self) -> bool:
        """Only Omni offers both duration and resolution choices."""
        return self in (VideoModel.OMNI_FLASH, VideoModel.OMNI_FLASH_1_2)

    @property
    def durations(self) -> tuple[int, ...]:
        """Clip lengths Flow offers: Omni 1.1 as 4/6/8/10 s radios, Omni 1.2 as a 3-15 s
        slider. Veo Lite offers 4, 6 or 8 seconds in Frames mode."""
        if self is VideoModel.VEO_LITE:
            return (4, 6, 8)
        if self is VideoModel.OMNI_FLASH_1_2:
            return tuple(range(3, 16))
        return DURATIONS if self.has_length_and_resolution else ()


class Aspect(Enum):
    LANDSCAPE = "16:9"
    LANDSCAPE_4_3 = "4:3"
    SQUARE = "1:1"
    PORTRAIT_3_4 = "3:4"
    PORTRAIT = "9:16"

    @property
    def icon(self) -> str:
        return {
            Aspect.LANDSCAPE: "crop_16_9",
            Aspect.LANDSCAPE_4_3: "crop_landscape",
            Aspect.SQUARE: "crop_square",
            Aspect.PORTRAIT_3_4: "crop_portrait",
            Aspect.PORTRAIT: "crop_9_16",
        }[self]


VIDEO_ASPECTS = (Aspect.LANDSCAPE, Aspect.PORTRAIT)


class VideoMode(Enum):
    FRAMES = "frames"
    INGREDIENTS = "ingredients"

    @property
    def icon(self) -> str:
        return {VideoMode.FRAMES: "crop_free", VideoMode.INGREDIENTS: "chrome_extension"}[self]


RESOLUTIONS = ("360p", "720p")
DURATIONS = (4, 6, 8, 10)
COUNTS = (1, 2, 3, 4)


@dataclass(frozen=True)
class VideoOptions:
    model: VideoModel = VideoModel.OMNI_FLASH
    mode: VideoMode = VideoMode.FRAMES
    aspect: Aspect = Aspect.LANDSCAPE
    resolution: str | None = "720p"
    duration: int | None = 8
    count: int = 1
    start_frame: bool = False


def duration_pattern(seconds: int) -> re.Pattern[str]:
    """Matches a duration radio in any locale ("8s", "8 sn.", "8 Sek.")."""
    return re.compile(rf"^\s*{seconds}(?!\d)")


def count_pattern(count: int) -> re.Pattern[str]:
    return re.compile(rf"^\s*x{count}\s*$")
