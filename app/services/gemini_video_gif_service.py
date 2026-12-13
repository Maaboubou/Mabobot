"""Generate a GIF through Gemini Interactions, sharing the final-reply key pool."""
from __future__ import annotations

import base64
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import lru_cache
import io
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from urllib.parse import quote

import httpx
from PIL import Image, ImageOps

from app.services.gemini_final_reply import load_gemini_reply_keys, try_gemini_keys_in_order
from app.services.image_generation_config import GeminiVideoGifConfig, ImageConfigError
from app.services.image_generation_media import MAX_ANIMATION_PIXELS, MAX_GIF_FRAMES, _gif_palette_filter, inspect_gif
from app.services.image_generation_service import (
    ImageChannelsExhausted, ImageGenerationCancelled, ImageGenerationError, ImageResult, _parameters, record_media_history,
)
from app.services.llm_usage_context import resolve_usage_subject
from app.services.llm_usage_service import LLMUsageService, compute_billing_cycle_window
from app.utils.video_frames import _resolve_media_tools, _run_command, probe_video_duration
from scripts.file_tools.gemini_error_details import MAX_ERROR_BODY_BYTES, gemini_error_details

MODEL = "gemini-omni-1.2-flash"
API_HOST = "generativelanguage.googleapis.com"
INTERACTIONS_URL = f"https://{API_HOST}/v1beta/interactions"
TASK = "assistant.gemini_video_gif"
INPUT = Decimal("1.50")
TEXT_AND_THOUGHT_OUT = Decimal("9.00")
VIDEO_OUT = Decimal("12.00")
ESTIMATED_USD_PER_SECOND = {"360p": Decimal("0.0232"), "720p": Decimal("0.070")}
GIF_LIMIT = 5 * 1024 * 1024
VIDEO_LIMIT = 100 * 1024 * 1024
MAX_REFERENCE_IMAGES = 6
REFERENCE_LONG_EDGE = 1280
PENDING = {"in_progress", "queued", "pending", "running"}
SUCCESS = {"completed", "succeeded", "success"}
GEMINI_OPTIONS = {"aspect_ratio", "duration_seconds", "edit_mode"}
logger = logging.getLogger(__name__)

_MESSAGES = {
    "budget": "Gemini 动图额度不足",
    "no_keys": "Gemini 动图没有可用 Key",
    "keys_exhausted": "Gemini 动图 Key 均未返回可用结果",
    "content_blocked": "Gemini 拦截了这次动图请求",
    "unsupported": "Gemini 动图最多支持 1 个原 GIF 与 6 张静态参考图，且不支持蒙版或标注",
    "media": "Gemini 动图转换失败",
    "unavailable": "Gemini 动图暂不可用",
    "provider": "Gemini 动图请求失败",
    "timeout": "Gemini 动图请求超时",
}


class GeminiGifError(ImageGenerationError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(_MESSAGES[reason])


class _TryNextKey(Exception):
    pass


@lru_cache(maxsize=1)
def _default_usage_ledger():
    return LLMUsageService(Path("data") / "llm_usage_v2.sqlite3")


def _usage_ledger():
    from app.services import llm_manager

    manager = llm_manager._llm_manager_instance
    return manager.usage_service if manager else _default_usage_ledger()


_budget_lock = threading.Lock()
_in_flight: dict[str, Decimal] = {}
_pending_usage: dict[str, dict] = {}


def _available_keys(db=None):
    return [entry for entry in load_gemini_reply_keys(db) if entry["value"] and entry.get("enabled", True)]


def _cycle(config, ledger):
    start, end, start_ts, end_ts = compute_billing_cycle_window(config.billing_cycle_day, ledger.clock())
    return start, end, ledger.summarize_task_window(TASK, start_ts, end_ts)


def gemini_video_gif_status(config, *, db=None):
    config = GeminiVideoGifConfig.model_validate(config)
    ledger = _usage_ledger()
    with _budget_lock:
        start, end, summary = _cycle(config, ledger)
        reserved = sum(_in_flight.values())
        pending_usage = bool(_pending_usage)
    has_keys = bool(_available_keys(db))
    budget = Decimal(str(config.monthly_budget_usd))
    spent = summary["spent_usd"]
    over_budget = budget <= 0 or spent >= budget
    minimum = ESTIMATED_USD_PER_SECOND[config.resolution] * 3
    state = ("disabled" if not config.enabled else "budget_exhausted"
             if over_budget or spent + reserved + minimum > budget else "accounting_unavailable"
             if pending_usage else "no_keys" if not has_keys else "active")
    return {"cycle_start": start.isoformat(), "cycle_end": end.isoformat(),
            "cycle_start_ts": start.timestamp(), "cycle_end_ts": end.timestamp(),
            "spent_usd": float(spent), "monthly_budget_usd": config.monthly_budget_usd,
            "calls": summary["calls"], "has_available_keys": has_keys,
            "active": state == "active", "over_budget": over_budget, "state": state}


def gif_route_available(config):
    try:
        with _budget_lock:
            if _pending_usage:
                _flush_pending_usage(_usage_ledger())
        return gemini_video_gif_status(config)["active"]
    except Exception as exc:
        logger.warning("Gemini GIF availability check failed (%s)", type(exc).__name__)
        return False


def _estimate(config, seconds):
    return ESTIMATED_USD_PER_SECOND[config.resolution] * Decimal(str(round(seconds, 3)))


def _flush_pending_usage(ledger):
    for request_id, fields in list(_pending_usage.items()):
        ledger.record(request_id=request_id, **fields)
        del _pending_usage[request_id]


def _check_budget(config, ledger, estimate):
    _flush_pending_usage(ledger)
    spent = _cycle(config, ledger)[2]["spent_usd"]
    cap = Decimal(str(config.monthly_budget_usd))
    if cap <= 0 or spent + sum(_in_flight.values()) + estimate > cap:
        raise GeminiGifError("budget")


def _reserve(config, ledger, estimate):
    with _budget_lock:
        _check_budget(config, ledger, estimate)
        reservation = uuid.uuid4().hex
        _in_flight[reservation] = estimate
        return reservation


def _get(value, key, default=None):
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _tokens(raw, field):
    value = _get(raw, field)
    return value if type(value) is int and value >= 0 else None


def _modalities(raw, field):
    counts = {}
    for item in _get(raw, field) or ():
        modality = _get(item, "modality")
        count = _tokens(item, "tokens")
        if isinstance(modality, str) and count is not None:
            modality = modality.lower()
            counts[modality] = counts.get(modality, 0) + count
    return counts


def _price(raw, estimate, *, possibly_billed):
    inputs = _modalities(raw, "input_tokens_by_modality")
    outputs = _modalities(raw, "output_tokens_by_modality")
    input_total = _tokens(raw, "total_input_tokens")
    output_total = _tokens(raw, "total_output_tokens")
    thoughts = _tokens(raw, "total_thought_tokens") or outputs.get("thought", 0)
    if input_total is None and inputs:
        input_total = sum(inputs.values())
    if output_total is None and outputs:
        output_total = sum(count for name, count in outputs.items() if name != "thought")
    video = outputs.get("video")
    text = output_total - video if output_total is not None and video is not None else None
    completion = output_total + thoughts if output_total is not None else None
    total = _tokens(raw, "total_tokens")
    if total is None and input_total is not None and completion is not None:
        total = input_total + completion
    usage = {k: v for k, v in {"input_tokens": input_total, "output_tokens": completion, "total_tokens": total,
                              "reasoning_tokens": thoughts, "video_output_tokens": video, "text_output_tokens": text,
                              "input_tokens_by_modality": inputs, "output_tokens_by_modality": outputs}.items() if v is not None}
    if input_total is not None and text is not None and text >= 0:
        amount = (input_total * INPUT + (text + thoughts) * TEXT_AND_THOUGHT_OUT + video * VIDEO_OUT) / 1_000_000
        return usage, amount, "gemini_video_tokens"
    if possibly_billed or any((input_total, output_total, thoughts, total)):
        return {**usage, "estimated": True}, estimate, "gemini_video_duration"
    return usage, Decimal(0), "gemini_video_unbilled"


def _remaining(deadline, cancelled):
    if cancelled and cancelled():
        raise ImageGenerationCancelled("动图任务已取消")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GeminiGifError("timeout")
    return remaining


def _ffmpeg(executable, args, deadline, cancelled):
    result = _run_command([executable, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                           "-filter_threads", "1", "-filter_complex_threads", "1", *args],
                          timeout=_remaining(deadline, cancelled))
    if result.returncode:
        raise GeminiGifError("media")
    _remaining(deadline, cancelled)


@dataclass
class _VideoPlan:
    inputs: list[dict]
    task: str
    estimate_seconds: float
    trim_seconds: float
    aspect_ratio: str | None = None
    duration_seconds: int | None = None
    roi: tuple[float, float, float, float] | None = None


def _geometry(width, height, resolution):
    short = int(resolution.removesuffix("p"))
    long = short * 16 // 9
    canvas = (long, short) if width >= height else (short, long)
    scale = min(canvas[0] / width, canvas[1] / height)
    fitted = (max(1, round(width * scale)), max(1, round(height * scale)))
    offset = ((canvas[0] - fitted[0]) // 2, (canvas[1] - fitted[1]) // 2)
    roi = (offset[0] / canvas[0], offset[1] / canvas[1], fitted[0] / canvas[0], fitted[1] / canvas[1])
    aspect = "16:9" if width >= height else "9:16"
    return canvas, fitted, offset, roi, aspect


def _pad(image, canvas, fitted, offset):
    rgba = image.convert("RGBA")
    background = Image.new("RGBA", rgba.size, "#f4f4f4")
    background.alpha_composite(rgba)
    result = Image.new("RGB", canvas)
    result.paste(background.convert("RGB").resize(fitted, Image.Resampling.LANCZOS), offset)
    return result


def _inline(kind, data, mime):
    return {"type": kind, "data": base64.b64encode(data).decode("ascii"), "mime_type": mime}


def _inline_image(image):
    encoded = io.BytesIO()
    image.save(encoded, format="PNG")
    return _inline("image", encoded.getvalue(), "image/png")


def _reference_image(source, deadline, cancelled):
    _remaining(deadline, cancelled)
    with Image.open(io.BytesIO(source.data)) as image:
        rgba = ImageOps.exif_transpose(image).convert("RGBA")
    reference = Image.new("RGB", rgba.size, "white")
    reference.paste(rgba, mask=rgba.getchannel("A"))
    reference.thumbnail((REFERENCE_LONG_EDGE, REFERENCE_LONG_EDGE), Image.Resampling.LANCZOS)
    return _inline_image(reference)


def _prompt_in_roi(prompt, roi, *, preserve_border):
    if roi == (0, 0, 1, 1):
        return prompt
    x, y, w, h = roi
    area = f"画面的横向 {x:.1%}–{x+w:.1%}、纵向 {y:.1%}–{y+h:.1%}"
    guard = "保持区域外的黑边不动，别在黑边添加内容。" if preserve_border else "区域外会被裁切。"
    return f"{prompt}\n请把主体和动作完整保留在{area}内。{guard}"


def _gif_frames(image, max_duration, deadline, cancelled):
    """Read frame intervals up to the edit limit, retaining GIF timing."""
    intervals = []
    end_ms = 0
    for index in range(1000):
        _remaining(deadline, cancelled)
        try:
            image.seek(index)
        except EOFError:
            break
        end_ms += max(10, int(image.info.get("duration", 100) or 10))
        intervals.append(min(end_ms, max_duration * 1000))
        if end_ms >= max_duration * 1000:
            break
    else:
        raise GeminiGifError("media")
    return intervals


def _edit_mp4(image, intervals, repeats, geometry, scratch, ffmpeg, deadline, cancelled):
    canvas, fitted, offset = geometry
    lines = ["ffconcat version 1.0"]
    previous = 0
    for index, end in enumerate(intervals):
        _remaining(deadline, cancelled)
        image.seek(index)
        name = f"frame-{index:04}.png"
        _pad(image, canvas, fitted, offset).save(scratch / name)
        lines.extend((f"file {name}", "option framerate 100", f"duration {(end - previous) / 1000:.3f}"))
        previous = end
    manifest = scratch / "frames.ffconcat"
    manifest.write_text("\n".join([lines[0], *(lines[1:] * repeats),
                                   f"file {name}", "option framerate 100"]) + "\n", encoding="ascii")
    video = scratch / "reference.mp4"
    _ffmpeg(ffmpeg, ["-f", "concat", "-safe", "0", "-i", str(manifest), "-t",
                      f"{intervals[-1] * repeats / 1000:.3f}", "-vf", "fps=100",
                      "-an", "-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
                      "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(video)], deadline, cancelled)
    if video.stat().st_size > VIDEO_LIMIT:
        raise GeminiGifError("media")
    return _inline("video", video.read_bytes(), "video/mp4")


def _prepare(request, config, scratch, ffmpeg, deadline):
    if request.mask or request.markup or len(request.images) > MAX_REFERENCE_IMAGES + 1:
        raise GeminiGifError("unsupported")
    animation = None
    references = []
    for source in request.images:
        _remaining(deadline, request.cancelled)
        with Image.open(io.BytesIO(source.data)) as image:
            if image.format == "GIF" and image.is_animated:
                if animation is not None:
                    raise GeminiGifError("unsupported")
                animation = source
            else:
                references.append(source)
    if len(references) > MAX_REFERENCE_IMAGES:
        raise GeminiGifError("unsupported")

    params = request.parameters
    duration = max(3, min(8, params.get("duration_seconds", config.default_duration_seconds)))
    prompt = request.prompt
    if animation is None and len(references) != 1:
        size = params.get("size", "auto")
        dimensions = size.split("x") if size != "auto" else ("1", "1")
        width, height = map(int, params["aspect_ratio"].split(":") if "aspect_ratio" in params else dimensions)
        *_, roi, aspect = _geometry(width, height, config.resolution)
        inputs = [_reference_image(source, deadline, request.cancelled) for source in references]
        inputs.append({"type": "text", "text": _prompt_in_roi(prompt, roi, preserve_border=False)})
        task = "reference_to_video" if references else "text_to_video"
        return _VideoPlan(inputs, task, duration, duration, aspect, duration, roi)

    source = animation if animation is not None else references[0]
    with Image.open(io.BytesIO(source.data)) as image:
        if animation is None:
            image = ImageOps.exif_transpose(image)
        canvas, fitted, offset, roi, aspect = _geometry(*image.size, config.resolution)
        text = {"type": "text", "text": _prompt_in_roi(prompt, roi, preserve_border=True)}
        if animation is None:
            still = _inline_image(_pad(image, canvas, fitted, offset))
            return _VideoPlan([still, text], "image_to_video", duration, duration, aspect, duration, roi)
        intervals = _gif_frames(image, config.max_edit_duration_seconds, deadline, request.cancelled)
        period = intervals[-1] / 1000
        if params.get("edit_mode") == "reanimate":
            # Keep at least one source frame and retain reference order within the six-image limit.
            references = references[:MAX_REFERENCE_IMAGES - 1]
            frame_count = min(3, len(intervals), MAX_REFERENCE_IMAGES - len(references))
            indices = (0, len(intervals) // 2, len(intervals) - 1) if frame_count == 3 else (0, len(intervals) - 1)
            inputs = []
            for index in indices[:frame_count]:
                image.seek(index)
                inputs.append(_inline_image(_pad(image, canvas, fitted, offset)))
            inputs.extend(_reference_image(ref, deadline, request.cancelled) for ref in references)
            duration = max(3, math.ceil(period))
            return _VideoPlan([*inputs, text], "reference_to_video", duration, period, aspect, duration, roi)
        repeats = math.ceil(3000 / intervals[-1])
        video = _edit_mp4(image, intervals, repeats, (canvas, fitted, offset), scratch, ffmpeg,
                          deadline, request.cancelled)
    inputs = [_reference_image(ref, deadline, request.cancelled) for ref in references]
    return _VideoPlan([video, *inputs, text], "edit", period * repeats, period, roi=roi)


def _client_for_key(key):
    return httpx.Client(headers={"x-goog-api-key": key}, trust_env=True, follow_redirects=False)


def _http_error_payload(response, *, deadline=None, cancelled=None):
    try:
        if deadline is None:
            return response.json()
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > MAX_ERROR_BODY_BYTES or time.monotonic() >= deadline or (cancelled and cancelled()):
                return None
            data.extend(chunk)
        return json.loads(data)
    except (ValueError, httpx.HTTPError, httpx.StreamError):
        return None


def _download_video(client, uri, deadline, cancelled):
    if not isinstance(uri, str):
        return None
    # Older output shapes may contain a Gemini file resource name.
    if re.fullmatch(r"files/[a-zA-Z0-9_-]+", uri):
        uri = f"https://{API_HOST}/download/v1beta/{uri}:download?alt=media"
    try:
        url = httpx.URL(uri)
    except httpx.InvalidURL:
        return None
    if url.scheme != "https" or url.host != API_HOST or url.port not in (None, 443) or url.userinfo:
        return None
    data = bytearray()
    with client.stream("GET", url, timeout=_remaining(deadline, cancelled), follow_redirects=False) as response:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            response.extensions["gemini_error_payload"] = _http_error_payload(response, deadline=deadline, cancelled=cancelled)
            raise
        for chunk in response.iter_bytes():
            _remaining(deadline, cancelled)
            if len(data) + len(chunk) > VIDEO_LIMIT:
                return None
            data.extend(chunk)
    return bytes(data)


def _video_bytes(interaction, client, deadline, cancelled):
    videos = [item for step in _get(interaction, "steps") or [] if _get(step, "type") == "model_output"
              for item in _get(step, "content") or [] if _get(item, "type") == "video"]
    videos.append(_get(interaction, "output_video"))
    outputs = _get(interaction, "outputs") or []
    videos.extend(item for item in outputs if _get(item, "type") == "video")
    for video in videos:
        data = video if isinstance(video, (bytes, str)) else _get(video, "data")
        if isinstance(data, str) and len(data) <= (VIDEO_LIMIT + 2) // 3 * 4:
            try:
                data = base64.b64decode(data, validate=True)
            except ValueError:
                data = None
        if isinstance(data, bytes) and 0 < len(data) <= VIDEO_LIMIT:
            return data
        if (uri := _get(video, "uri")) and (data := _download_video(client, uri, deadline, cancelled)):
            return data
    raise GeminiGifError("provider")


def _error_details(result):
    # Inspect provider status and error metadata without persisting its text.
    return " ".join(str(_get(result, field) or "") for field in ("error", "errors", "message")).lower()


def _is_blocked(result):
    status = str(_get(result, "status") or "").lower()
    details = _error_details(result)
    return status in {"blocked", "safety_blocked"} or any(
        marker in details for marker in ("safety", "content_filter", "content policy", "prohibited_content", "responsible ai"))


def _key_rejected(error, code):
    if code in {400, 401, 403, 404, 429}:
        return True
    message = _error_details(error)
    return any(hint in message for hint in ("quota", "resource_exhausted", "rate limit", "free tier", "invalid api key"))


def _request_video(entry, key_index, plan, config, deadline, request, ledger, subject, estimate, logical_id):
    _remaining(deadline, request.cancelled)
    reservation = _reserve(config, ledger, estimate)
    started = time.monotonic()
    client = interaction = response = diagnostic_error = error_usage = None
    stage, failure = "submit", None
    attempted = possibly_billed = success = False
    try:
        client = _client_for_key(entry["value"])
        response_format = {"type": "video", "resolution": config.resolution, "delivery": "inline"}
        if plan.task != "edit":
            response_format.update(aspect_ratio=plan.aspect_ratio, duration=f"{plan.duration_seconds}s")
        payload = {
            "model": MODEL, "background": True, "input": plan.inputs,
            "generation_config": {"video_config": {"task": plan.task}},
            "response_format": response_format,
        }
        timeout = min(30, _remaining(deadline, request.cancelled))
        attempted = True
        response = client.post(INTERACTIONS_URL, headers={"Content-Type": "application/json"},
                               json=payload, timeout=timeout)
        interaction = response.raise_for_status().json()
        possibly_billed = True
        while str(_get(interaction, "status") or "").lower() in PENDING:
            stage = "poll"
            interaction_id = _get(interaction, "id")
            if not isinstance(interaction_id, str) or not interaction_id:
                raise GeminiGifError("provider")
            response = None
            time.sleep(min(1.0, _remaining(deadline, request.cancelled)))
            response = client.get(f"{INTERACTIONS_URL}/{quote(interaction_id, safe='')}",
                                  timeout=min(30, _remaining(deadline, request.cancelled)))
            interaction = response.raise_for_status().json()
        status = str(_get(interaction, "status") or "").lower()
        if _is_blocked(interaction):
            possibly_billed = False
            raise GeminiGifError("content_blocked")
        if status and status not in SUCCESS:
            possibly_billed = False
            raise _TryNextKey
        stage = "video_output"
        data = _video_bytes(interaction, client, deadline, request.cancelled)
        success = True
        return data
    except GeminiGifError as exc:
        failure = "missing_video" if stage == "video_output" and exc.reason == "provider" else exc.reason
        raise
    except _TryNextKey:
        failure = "interaction_failed"
        raise
    except ImageGenerationCancelled:
        raise
    except Exception as exc:
        code = error = None
        failure = type(exc).__name__
        if stage == "video_output" and isinstance(exc, httpx.HTTPError):
            stage = "download"
        if isinstance(exc, httpx.HTTPStatusError):
            response = exc.response
            code = response.status_code
            if "gemini_error_payload" in response.extensions:
                diagnostic_error = response.extensions["gemini_error_payload"]
            else:
                error = diagnostic_error = _http_error_payload(response)
        error_usage = _get(error, "usage")
        if _is_blocked(error):
            failure = "content_blocked"
            raise GeminiGifError("content_blocked") from None
        if not attempted or _key_rejected(error, code):
            raise _TryNextKey from None
        possibly_billed = attempted
        if isinstance(code, int) and 500 <= code <= 599:
            raise _TryNextKey from None
        timeout = isinstance(exc, (TimeoutError, httpx.TimeoutException))
        raise GeminiGifError("timeout" if timeout else "provider") from None
    finally:
        pending = None
        try:
            if failure:
                body = {**interaction} if isinstance(interaction, dict) else {}
                if isinstance(diagnostic_error, dict):
                    body.update(diagnostic_error)
                diagnostics = gemini_error_details(body, http_status=response.status_code if response is not None else None,
                    headers=response.headers if response is not None else None, private=(entry["value"], request.prompt))
                logger.warning("Gemini GIF call failed: key=%d stage=%s reason=%s", key_index, stage, failure,
                    extra={"event": "gemini.video.call.failed", "model": MODEL, "attempt": key_index,
                           "logical_id": logical_id, "failure_stage": stage, "reason": failure, **diagnostics})
            if attempted:
                usage, amount, source = _price(_get(interaction, "usage") or error_usage, estimate,
                                               possibly_billed=possibly_billed)
                pending = dict(task=TASK, subject=subject, model=MODEL, success=success, usage=usage,
                    duration=time.monotonic() - started, recorded_at=ledger.clock(), logical_id=logical_id,
                    reply_turn_id=request.reply_turn_id, provider_request_id=_get(interaction, "id"), pricing={"amount": str(amount), "currency": "USD",
                    "status": "estimated", "snapshot": {"source": source}})
                ledger.record(request_id=reservation, **pending)
                fields, pending = pending, None
                from app.services import llm_manager
                manager = llm_manager._llm_manager_instance
                if manager and manager.usage_service is ledger:
                    record_media_history(manager, reservation, fields, failure or "cancelled")
        except (sqlite3.Error, OSError):
            logger.warning("Gemini GIF usage write failed; retry before the next submission")
        finally:
            with _budget_lock:
                if pending:
                    _pending_usage[reservation] = pending
                _in_flight.pop(reservation)
            if client is not None:
                try:
                    client.close()
                except Exception as exc:
                    logger.debug("Could not close Gemini GIF client (%s)", type(exc).__name__)


def _crop(roi):
    if not roi or roi == (0, 0, 1, 1):
        return ""
    x, y, w, h = roi
    # Use the decoded dimensions. Two pixels inside each padded edge avoid
    # the resampling halo from the black border.
    inset_x, inset_y = 2 if w < 1 else 0, 2 if h < 1 else 0
    return (f"crop=max(2\\,round(iw*{w:.10f})-{2*inset_x}):max(2\\,round(ih*{h:.10f})-{2*inset_y}):"
            f"round(iw*{x:.10f})+{inset_x}:round(ih*{y:.10f})+{inset_y}:exact=1,")


def _encode_gif(video, plan, config, scratch, ffmpeg, ffprobe, deadline, cancelled):
    source, result = scratch / "response.mp4", scratch / "response.gif"
    source.write_bytes(video)
    duration = min(plan.trim_seconds, probe_video_duration(source, ffprobe_bin=ffprobe,
                                                          timeout=_remaining(deadline, cancelled)))
    fps = min(config.fps, math.floor(MAX_GIF_FRAMES / duration))
    fps = max(fps, math.ceil(2 / duration))

    def encode(rate, pixel_budget, *, per_frame):
        pixels = pixel_budget // max(2, math.ceil(duration * rate))
        filters = (f"{_crop(plan.roi)}fps={rate},"
                   f"scale=w='max(2,trunc(iw*min(1,sqrt({pixels}/(iw*ih)))))':h=-1:flags=lanczos")
        last_frame = (math.ceil(duration * rate - 1e-9) - 1) / rate
        final_delay = max(1, round(duration * 100) - round(last_frame * 100))
        # A different palette can give the same index a different color in the next frame.
        encoder_flags = ["-gifflags", "0"] if per_frame else []
        _ffmpeg(ffmpeg, ["-protocol_whitelist", "file,pipe", "-i", str(source), "-t", f"{duration:.3f}", "-an",
                          "-filter_complex", _gif_palette_filter(per_frame=per_frame, preprocess=filters), *encoder_flags,
                          "-loop", "0", "-final_delay", str(final_delay), str(result)], deadline, cancelled)
        return result.read_bytes() if result.stat().st_size <= GIF_LIMIT else None

    data = encode(fps, MAX_ANIMATION_PIXELS, per_frame=True)
    if data is None:
        data = encode(fps, MAX_ANIMATION_PIXELS, per_frame=False)
    if data is None:
        lower_fps = min(fps, max(12, math.ceil(2 / duration)))
        data = encode(lower_fps, 6_000_000, per_frame=False)
        if data is None:
            data = encode(lower_fps, 3_000_000, per_frame=False)
    if data is None:
        raise GeminiGifError("media")
    dimensions, animation = inspect_gif(data)
    return data, {"format": "gif", **animation, "width": dimensions[0], "height": dimensions[1]}


def _generate_video_gifs(config, request, output_dir, *, logical_id=None, paths, outputs):
    if config.monthly_budget_usd <= 0:
        raise GeminiGifError("budget")
    keys = _available_keys()
    if not keys:
        raise GeminiGifError("no_keys")
    ledger = _usage_ledger()
    with _budget_lock:
        _check_budget(config, ledger, _estimate(config, 3))
    deadline = time.monotonic() + min(request.timeout or 300, 300)
    subject = resolve_usage_subject({"chat_name": request.actor} if request.actor else None)
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gemini-gif-") as temporary:
        scratch = Path(temporary)
        ffmpeg, ffprobe = _resolve_media_tools()
        plan = _prepare(request, config, scratch, ffmpeg, deadline)
        estimate = _estimate(config, plan.estimate_seconds)
        for _ in range(request.count or 1):
            data = try_gemini_keys_in_order(keys,
                lambda entry, index: _request_video(entry, index, plan, config, deadline, request, ledger, subject, estimate, logical_id),
                retry_on=_TryNextKey, exhausted=GeminiGifError("keys_exhausted"))
            try:
                data, details = _encode_gif(data, plan, config, scratch, ffmpeg, ffprobe, deadline, request.cancelled)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, (ImageGenerationCancelled, GeminiGifError)):
                    raise
                raise GeminiGifError("media") from None
            path = output_dir / f"gemini-{uuid.uuid4().hex}.gif"
            _remaining(deadline, request.cancelled)
            path.write_bytes(data)
            paths.append(path)
            outputs.append(details)


def wants_gemini_gif(policy, parameters):
    return (parameters.get("output_format") == "gif"
            and bool((policy.get("gemini_video_gif") or {}).get("enabled")))


def generate_gif_with_fallback(policy, request, output_dir, api_generate, *, logical_id=None, progress=None, on_image=None):
    """Try Gemini first, then a compatible GIF API or a static-frame workflow."""
    try:
        request.check(gemini_gif=True)
    except ImageConfigError as exc:
        raise ImageGenerationError(str(exc)) from exc
    config = GeminiVideoGifConfig.model_validate(policy["gemini_video_gif"])
    output_dir = Path(output_dir)
    started = time.monotonic()
    paths, outputs = [], []
    reason = None
    attempt = {"channel_id": "gemini:video-gif", "channel": "Gemini", "model": MODEL, "protocol": "interactions",
               "operation": "edit" if request.images else "generate",
               "parameters": request.parameters, "images": 0, "outputs": outputs}
    if progress:
        progress({**attempt, "status": "running"})
    try:
        _generate_video_gifs(config, request, output_dir, logical_id=logical_id, paths=paths, outputs=outputs)
    except ImageGenerationCancelled as exc:
        raise ImageGenerationCancelled(str(exc), paths=paths, attempts=[{**attempt, "status": "cancelled"}]) from None
    except Exception as exc:
        reason = exc.reason if isinstance(exc, GeminiGifError) else "unavailable"
        error = _MESSAGES[reason]
        logger.info("Gemini GIF fallback: reason=%s error=%s image_count=%d (%s)",
                    reason, error, len(request.images), type(exc).__name__,
                    extra={"event": "gemini.video.fallback", "model": MODEL, "logical_id": logical_id, "reason": reason})
        attempt.update(error=error, gif_fallback_reason=reason)
    attempt.update(status="failed" if reason else "completed", images=len(paths),
                   elapsed=round(time.monotonic() - started, 2))
    if progress:
        progress(dict(attempt))
    for path in paths:
        if on_image:
            on_image(path)
    if not reason:
        return ImageResult(paths, [attempt])

    remaining_fallback = request.timeout - (time.monotonic() - started) if request.timeout else None
    if request.cancelled and request.cancelled():
        raise ImageGenerationCancelled("动图任务已取消", paths=paths, attempts=[attempt])
    fallback = replace(request, count=(request.count or 1) - len(paths), timeout=remaining_fallback,
        parameters={k: v for k, v in request.parameters.items() if k not in GEMINI_OPTIONS})
    attempts = [attempt]
    compatible = []
    if not fallback.images and not fallback.mask and not fallback.markup:
        for channel in policy["channels"]:
            if not channel.get("enabled"):
                continue
            try:
                _parameters(channel, fallback, fallback.count)
            except ImageConfigError:
                continue
            compatible.append(channel)
    if compatible and (remaining_fallback is None or remaining_fallback > 0):
        try:
            result = api_generate({**policy, "mode": "api", "channels": compatible}, fallback, output_dir)
            return ImageResult(paths + result.paths, attempts + result.attempts)
        except ImageGenerationError as exc:
            exc.paths = paths + exc.paths
            exc.attempts = attempts + exc.attempts
            if not isinstance(exc, ImageChannelsExhausted) or any(a.get("outcome_unknown") for a in exc.attempts):
                raise
            paths, attempts = exc.paths, exc.attempts
    raise ImageGenerationError(_MESSAGES[reason], paths=paths, attempts=attempts,
                               provider_details={"gif_fallback_reason": reason, "fallback_to_frames": True})
