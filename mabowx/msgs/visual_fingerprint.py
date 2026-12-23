"""Crop and compare media thumbnails and downloaded image files."""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Sequence


# File verification is a secondary guard after the exact row has already been
# rebound, stabilised and clicked. WeChat may aggressively crop, resize and
# recompress the displayed thumbnail, so this stage deliberately uses a much
# wider multi-signal envelope than the live-row checks above.
FILE_MATCH_PROFILE = "relaxed-v2"
FILE_VISUAL_MAX_DISTANCE = 34
FILE_COLOR_MAX_DISTANCE = 56.0
FILE_DETAIL_MAX_DISTANCE = 62.0
FILE_LOW_COLOR_VISUAL_MAX_DISTANCE = 40
FILE_LOW_COLOR_MAX_DISTANCE = 18.0
FILE_LOW_COLOR_DETAIL_MAX_DISTANCE = 34.0
FILE_PANORAMA_ASPECT_MIN = 1.8
FILE_PANORAMA_VISUAL_MAX_DISTANCE = 36
FILE_PANORAMA_COLOR_MAX_DISTANCE = 62.0
FILE_PANORAMA_DETAIL_MAX_DISTANCE = 70.0
NARROW_THUMBNAIL_ASPECT_MAX = 0.42
FILE_NARROW_VISUAL_MAX_DISTANCE = 38
FILE_NARROW_COLOR_MAX_DISTANCE = 35.0
FILE_NARROW_DETAIL_MAX_DISTANCE = 52.0
FILE_NO_DETAIL_VISUAL_MAX_DISTANCE = 28
FILE_NO_DETAIL_COLOR_MAX_DISTANCE = 44.0
FILE_MATCH_THRESHOLDS = {
    "standard": {
        "phash": FILE_VISUAL_MAX_DISTANCE,
        "color": FILE_COLOR_MAX_DISTANCE,
        "detail": FILE_DETAIL_MAX_DISTANCE,
    },
    "low_color": {
        "phash": FILE_LOW_COLOR_VISUAL_MAX_DISTANCE,
        "color": FILE_LOW_COLOR_MAX_DISTANCE,
        "detail": FILE_LOW_COLOR_DETAIL_MAX_DISTANCE,
    },
    "narrow": {
        "max_aspect": NARROW_THUMBNAIL_ASPECT_MAX,
        "phash": FILE_NARROW_VISUAL_MAX_DISTANCE,
        "color": FILE_NARROW_COLOR_MAX_DISTANCE,
        "detail": FILE_NARROW_DETAIL_MAX_DISTANCE,
    },
    "panorama": {
        "min_aspect": FILE_PANORAMA_ASPECT_MIN,
        "phash": FILE_PANORAMA_VISUAL_MAX_DISTANCE,
        "color": FILE_PANORAMA_COLOR_MAX_DISTANCE,
        "detail": FILE_PANORAMA_DETAIL_MAX_DISTANCE,
    },
}
MEDIA_FOREGROUND_THRESHOLDS = (24, 14)


@dataclass(frozen=True)
class MediaVisualFingerprint:
    """Compact visual description shared by UI thumbnails and image files."""

    phash: str
    color_grid: tuple[int, ...]
    width: int
    height: int
    variance: float
    rect: tuple[int, int, int, int] | None = None
    detail_grid: tuple[int, ...] = ()

    @property
    def aspect_ratio(self) -> float:
        return self.width / self.height if self.height else 0.0


@dataclass(frozen=True)
class MediaVisualMatch:
    """Result of comparing the captured thumbnail with a downloaded image."""

    matched: bool
    phash_distance: int | None
    color_distance: float | None
    variant: str
    detail_distance: float | None = None
    variant_metrics: tuple[tuple[str, int, float, float | None], ...] = ()
    match_rule: str = ""


def _dominant_background(image) -> tuple[int, int, int]:
    image = image.convert("RGB")
    width, height = image.size
    step = max(1, int(((width * height) / 30000) ** 0.5))
    buckets: dict[tuple[int, int, int], list[int]] = {}
    for y in range(0, height, step):
        for x in range(0, width, step):
            red, green, blue = image.getpixel((x, y))
            key = red // 8, green // 8, blue // 8
            values = buckets.setdefault(key, [0, 0, 0, 0])
            values[0] += 1
            values[1] += red
            values[2] += green
            values[3] += blue
    if not buckets:
        return 255, 255, 255
    count, red, green, blue = max(buckets.values(), key=lambda values: values[0])
    return red // count, green // count, blue // count


def _largest_foreground_component(
    mask: Sequence[Sequence[bool]],
    *,
    dilation_radius: int = 2,
) -> tuple[int, int, int, int] | None:
    """Locate the likely rectangular media block in a sampled foreground mask.

    Projecting rows and columns independently can select only a dense patch
    *inside* a low-contrast photo. Joining nearby foreground pixels preserves
    the photo-shaped component while a short sender-name glyph run stays small.
    """

    height = len(mask)
    width = len(mask[0]) if height else 0
    if not width:
        return None

    expanded = [[False] * width for _ in range(height)]
    radius = max(0, int(dilation_radius))
    foreground_points: list[tuple[int, int]] = []
    for y, row in enumerate(mask):
        for x, value in enumerate(row):
            if not value:
                continue
            foreground_points.append((x, y))
            for expanded_y in range(max(0, y - radius), min(height, y + radius + 1)):
                expanded_row = expanded[expanded_y]
                for expanded_x in range(max(0, x - radius), min(width, x + radius + 1)):
                    expanded_row[expanded_x] = True
    if not foreground_points:
        return None

    visited = [[False] * width for _ in range(height)]
    best: tuple[float, int, int, int, int] | None = None
    for seed_y in range(height):
        for seed_x in range(width):
            if not expanded[seed_y][seed_x] or visited[seed_y][seed_x]:
                continue
            stack = [(seed_x, seed_y)]
            visited[seed_y][seed_x] = True
            left = right = seed_x
            top = bottom = seed_y
            while stack:
                x, y = stack.pop()
                left = min(left, x)
                right = max(right, x)
                top = min(top, y)
                bottom = max(bottom, y)
                for next_x, next_y in (
                    (x - 1, y),
                    (x + 1, y),
                    (x, y - 1),
                    (x, y + 1),
                ):
                    if (
                        0 <= next_x < width
                        and 0 <= next_y < height
                        and expanded[next_y][next_x]
                        and not visited[next_y][next_x]
                    ):
                        visited[next_y][next_x] = True
                        stack.append((next_x, next_y))

            box_width = right - left + 1
            box_height = bottom - top + 1
            if box_width < 6 or box_height < 8:
                continue
            component_points = [
                (x, y)
                for x, y in foreground_points
                if left <= x <= right and top <= y <= bottom
            ]
            original_count = len(component_points)
            area = box_width * box_height
            if original_count < 18:
                continue
            # Do not let a huge component made from sparse noise win by area.
            occupancy = min(1.0, original_count / max(1.0, area * 0.10))
            score = area * occupancy
            original_left = min(point[0] for point in component_points)
            original_top = min(point[1] for point in component_points)
            original_right = max(point[0] for point in component_points) + 1
            original_bottom = max(point[1] for point in component_points) + 1
            candidate = (
                score,
                original_left,
                original_top,
                original_right,
                original_bottom,
            )
            if best is None or candidate > best:
                best = candidate
    if best is None:
        return None
    return best[1], best[2], best[3], best[4]


def _locate_media_thumbnail(image, direction: str | None):
    """Return ``(crop, box)`` for the media block in a full message row.

    ``box`` is relative to the supplied row image.  It is ``None`` when no
    trustworthy foreground component can be isolated; callers that only need
    pixels may still inspect the conservative side-region crop, while click
    callers must reject the missing box.

    The avatar strip is excluded first.  Dense foreground row/column runs then
    remove chat background, sender text and whitespace without assuming a fixed
    thumbnail size.
    """

    import numpy as np

    image = image.convert("RGB")
    width, height = image.size
    if width < 40 or height < 32:
        return image, (0, 0, width, height)

    avatar_margin = min(88, max(8, int(width * 0.065)))
    content_span = min(680, max(100, int(width * 0.60)))
    if direction == "friend":
        left = avatar_margin
        right = min(width - 2, left + content_span)
    elif direction == "self":
        right = width - avatar_margin
        left = max(2, right - content_span)
    else:
        left = max(2, int(width * 0.12))
        right = min(width - 2, int(width * 0.88))
    if right - left < 32:
        left, right = 0, width

    region = image.crop((left, 0, right, height))
    background = _dominant_background(image)
    sample_step = 2
    sampled = np.asarray(region, dtype=np.int16)[::sample_step, ::sample_step]
    distances = np.abs(sampled - background).sum(axis=2)
    sampled_height, sampled_width = distances.shape

    component = None
    component_area = 0
    for threshold in MEDIA_FOREGROUND_THRESHOLDS:
        candidate = _largest_foreground_component((distances >= threshold).tolist())
        if candidate is None:
            continue
        candidate_width = candidate[2] - candidate[0]
        candidate_height = candidate[3] - candidate[1]
        # A lower contrast threshold can expose the subtle white boundary of a
        # screenshot thumbnail.  If it instead turns almost the entire side
        # region into one component, the background estimate was not reliable;
        # never use that component as a click credential.
        if (
            candidate_width >= sampled_width * 0.90
            and candidate_height >= sampled_height * 0.80
        ):
            continue
        candidate_area = candidate_width * candidate_height
        if candidate_area > component_area:
            component = candidate
            component_area = candidate_area

    if component is None:
        return region, None
    column_start, row_start, column_end, row_end = component

    # Dilation can join a sender label to the thumbnail across a narrow gap.
    # Split only a sparse prefix followed by a blank seam and a solid image edge.
    if direction == "friend" and row_start <= 1.5 * (sampled_height - row_end):
        head = distances[row_start:row_start + (row_end - row_start) // 3, column_start:column_end]
        coverage = (head >= MEDIA_FOREGROUND_THRESHOLDS[-1]).mean(axis=1)
        seams = np.flatnonzero((coverage[:-2] == 0) & (coverage[1:-1] >= 0.7) & (coverage[2:] >= 0.7))
        if seams.size and seams[0] >= 2 and coverage[:seams[0]].max() < 0.5:
            row_start += int(seams[0]) + 1

    region_width, region_height = region.size
    pad = 2
    crop_box = (
        max(0, column_start * sample_step - pad),
        max(0, row_start * sample_step - pad),
        min(region_width, column_end * sample_step + pad),
        min(region_height, row_end * sample_step + pad),
    )
    cropped = region.crop(crop_box)
    if cropped.width < 12 or cropped.height < 20:
        return region, None
    full_box = (
        left + crop_box[0],
        crop_box[1],
        left + crop_box[2],
        crop_box[3],
    )
    return cropped, full_box


def extract_media_thumbnail(image, direction: str | None):
    """Crop the likely image block from a full-width WeChat message row."""

    thumbnail, _ = _locate_media_thumbnail(image, direction)
    return thumbnail


@lru_cache(maxsize=8)
def _dct_basis(size: int, low_size: int) -> tuple[tuple[float, ...], ...]:
    basis: list[tuple[float, ...]] = []
    for frequency in range(low_size):
        alpha = math.sqrt(1 / size) if frequency == 0 else math.sqrt(2 / size)
        basis.append(
            tuple(
                alpha
                * math.cos(((2 * position + 1) * frequency * math.pi) / (2 * size))
                for position in range(size)
            )
        )
    return tuple(basis)


def perceptual_hash_image(image, hash_size: int = 8, highfreq_factor: int = 4) -> str:
    """Compute a DCT perceptual hash without an external imagehash package."""

    import numpy as np
    from PIL import Image

    size = hash_size * highfreq_factor
    grayscale = image.convert("L").resize((size, size), Image.Resampling.LANCZOS)
    pixels = np.asarray(grayscale, dtype=np.float64)
    basis = np.asarray(_dct_basis(size, hash_size))
    weighted_pixels = pixels * basis[:, None, :]
    coefficients: list[float] = []
    for vertical in basis:
        products = (weighted_pixels * vertical[None, :, None]).reshape(hash_size, -1)
        # Preserve the legacy sum order so rounding does not change near ties.
        coefficients.extend(products.cumsum(axis=1)[:, -1].tolist())
    values = sorted(coefficients[1:])
    median = values[len(values) // 2] if values else 0.0
    bits = 0
    for coefficient in coefficients:
        bits = (bits << 1) | int(coefficient > median)
    return f"{bits:0{hash_size * hash_size // 4}x}"


def color_grid_signature(image, grid_size: int = 4) -> tuple[int, ...]:
    """Return a small RGB layout signature robust to thumbnail resizing."""

    import numpy as np
    from PIL import Image

    resized = image.convert("RGB").resize(
        (grid_size * 8, grid_size * 8), Image.Resampling.LANCZOS
    )
    cells = np.asarray(resized).reshape(grid_size, 8, grid_size, 8, 3)
    return tuple((cells.sum(axis=(1, 3)) // 64).ravel().tolist())


def fingerprint_image(
    image,
    *,
    rect: tuple[int, int, int, int] | None = None,
) -> MediaVisualFingerprint:
    """Build a fingerprint and reject visually empty/placeholder captures."""

    from PIL import ImageStat

    from .identity import MediaIdentityError

    image = image.convert("RGB")
    variance = float(sum(ImageStat.Stat(image).var[:3]))
    quantized = image.resize((32, 32)).quantize(colors=32)
    colors = quantized.getcolors(maxcolors=32) or []
    if image.width < 12 or image.height < 20 or len(colors) < 3 or variance < 18.0:
        raise MediaIdentityError("图片缩略图尚未形成可识别的稳定画面")
    return MediaVisualFingerprint(
        phash=perceptual_hash_image(image),
        color_grid=color_grid_signature(image),
        width=int(image.width),
        height=int(image.height),
        variance=variance,
        rect=rect,
        detail_grid=color_grid_signature(image, grid_size=8),
    )


def phash_distance(left: str, right: str) -> int:
    if not left or not right or len(left) != len(right):
        raise ValueError("感知哈希不可比较")
    return (int(left, 16) ^ int(right, 16)).bit_count()


def color_grid_distance(left: Sequence[int], right: Sequence[int]) -> float:
    if not left or len(left) != len(right):
        return float("inf")
    return sum(abs(int(a) - int(b)) for a, b in zip(left, right)) / len(left)


def visual_distance(
    left: MediaVisualFingerprint,
    right: MediaVisualFingerprint,
) -> tuple[int, float]:
    return (
        phash_distance(left.phash, right.phash),
        color_grid_distance(left.color_grid, right.color_grid),
    )


def fingerprint_media_row(image):
    return fingerprint_image(image.resize((64, 32)))


def _image_variants(image, target_aspect: float):
    """Yield full and likely WeChat-thumbnail crops for file verification."""

    from PIL import Image, ImageOps

    image = image.convert("RGB")
    yield "full", image
    if target_aspect <= 0 or image.width <= 0 or image.height <= 0:
        return
    source_aspect = image.width / image.height
    if abs(source_aspect - target_aspect) / max(source_aspect, target_aspect) < 0.04:
        return
    target_width = 320
    target_height = max(32, int(round(target_width / target_aspect)))
    yield "center_crop", ImageOps.fit(
        image,
        (target_width, target_height),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )
    if source_aspect > target_aspect:
        # The source is wider than the bubble. Vary the horizontal anchor;
        # changing the vertical anchor here would produce identical crops.
        crop_centers = (
            ("left_crop", (0.0, 0.5)),
            ("left_center_crop", (0.25, 0.5)),
            ("right_center_crop", (0.75, 0.5)),
            ("right_crop", (1.0, 0.5)),
        )
    else:
        # Tall screenshots can be biased toward their header or lower content.
        crop_centers = (
            ("top_crop", (0.5, 0.0)),
            ("upper_center_crop", (0.5, 0.25)),
            ("lower_center_crop", (0.5, 0.75)),
            ("bottom_crop", (0.5, 1.0)),
        )
    for name, centering in crop_centers:
        yield name, ImageOps.fit(
            image,
            (target_width, target_height),
            method=Image.Resampling.LANCZOS,
            centering=centering,
        )

    contained = ImageOps.contain(
        image,
        (target_width, target_height),
        method=Image.Resampling.LANCZOS,
    )
    for name, background in (
        ("contain_light", (245, 245, 245)),
        ("contain_dark", (24, 24, 24)),
    ):
        canvas = Image.new("RGB", (target_width, target_height), background)
        canvas.paste(
            contained,
            (
                (target_width - contained.width) // 2,
                (target_height - contained.height) // 2,
            ),
        )
        yield name, canvas


def _file_match_rule(
    target_visual: MediaVisualFingerprint,
    distance: int,
    color_distance: float,
    detail_distance: float | None,
) -> str | None:
    """Return the relaxed match rule satisfied by one file variant."""

    # Preserve the old high-confidence path as a named rule for audit logs.
    if distance <= 22 and (color_distance <= 40.0 or distance <= 11):
        return "legacy_strict"

    if detail_distance is None:
        if (
            distance <= FILE_NO_DETAIL_VISUAL_MAX_DISTANCE
            and color_distance <= FILE_NO_DETAIL_COLOR_MAX_DISTANCE
        ):
            return "relaxed_no_detail"
        return None

    if (
        distance <= FILE_LOW_COLOR_VISUAL_MAX_DISTANCE
        and color_distance <= FILE_LOW_COLOR_MAX_DISTANCE
        and detail_distance <= FILE_LOW_COLOR_DETAIL_MAX_DISTANCE
    ):
        return "relaxed_low_color"

    if (
        target_visual.aspect_ratio <= NARROW_THUMBNAIL_ASPECT_MAX
        and distance <= FILE_NARROW_VISUAL_MAX_DISTANCE
        and color_distance <= FILE_NARROW_COLOR_MAX_DISTANCE
        and detail_distance <= FILE_NARROW_DETAIL_MAX_DISTANCE
    ):
        return "relaxed_narrow"

    if (
        target_visual.aspect_ratio >= FILE_PANORAMA_ASPECT_MIN
        and distance <= FILE_PANORAMA_VISUAL_MAX_DISTANCE
        and color_distance <= FILE_PANORAMA_COLOR_MAX_DISTANCE
        and detail_distance <= FILE_PANORAMA_DETAIL_MAX_DISTANCE
    ):
        return "relaxed_panorama"

    if (
        NARROW_THUMBNAIL_ASPECT_MAX < target_visual.aspect_ratio < FILE_PANORAMA_ASPECT_MIN
        and distance <= FILE_VISUAL_MAX_DISTANCE
        and color_distance <= FILE_COLOR_MAX_DISTANCE
        and detail_distance <= FILE_DETAIL_MAX_DISTANCE
    ):
        return "relaxed_standard"
    return None


def compare_visual_to_file(
    target_visual: MediaVisualFingerprint | None,
    file_path: str | Path,
) -> MediaVisualMatch:
    """Compare downloaded pixels with the thumbnail captured at receipt."""

    if target_visual is None:
        return MediaVisualMatch(
            False,
            None,
            None,
            "missing_target",
            match_rule="missing_target",
        )
    from PIL import Image

    with Image.open(file_path) as opened:
        variants = list(_image_variants(opened.copy(), target_visual.aspect_ratio))
    best: tuple[int, float, float | None, str] | None = None
    best_match: tuple[int, float, float | None, str, str] | None = None
    variant_metrics: list[tuple[str, int, float, float | None]] = []
    for name, image in variants:
        try:
            candidate = fingerprint_image(image)
            distance, color_distance = visual_distance(target_visual, candidate)
            detail_distance = (
                color_grid_distance(target_visual.detail_grid, candidate.detail_grid)
                if target_visual.detail_grid and candidate.detail_grid
                else None
            )
        except Exception:
            continue
        variant_metrics.append((name, distance, color_distance, detail_distance))
        result = (distance, color_distance, detail_distance, name)
        result_key = (
            result[0],
            result[1],
            result[2] if result[2] is not None else float("inf"),
        )
        best_key = (
            best[0],
            best[1],
            best[2] if best is not None and best[2] is not None else float("inf"),
        ) if best is not None else None
        if best is None or (best_key is not None and result_key < best_key):
            best = result
        match_rule = _file_match_rule(
            target_visual,
            distance,
            color_distance,
            detail_distance,
        )
        if match_rule:
            matched_result = (*result, match_rule)
            match_key = (
                best_match[0],
                best_match[1],
                best_match[2]
                if best_match is not None and best_match[2] is not None
                else float("inf"),
            ) if best_match is not None else None
            if best_match is None or (match_key is not None and result_key < match_key):
                best_match = matched_result
    if best is None:
        return MediaVisualMatch(
            False,
            None,
            None,
            "unreadable",
            variant_metrics=tuple(variant_metrics),
            match_rule="unreadable",
        )
    matched = best_match is not None
    if best_match is not None:
        distance, color_distance, detail_distance, name, match_rule = best_match
    else:
        distance, color_distance, detail_distance, name = best
        match_rule = "rejected"
    return MediaVisualMatch(
        matched,
        distance,
        color_distance,
        name,
        detail_distance,
        tuple(variant_metrics),
        match_rule,
    )
