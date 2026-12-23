"""Host-owned Images/Responses calls, ordered failover and validated raster delivery."""
from __future__ import annotations

import base64
import binascii
from decimal import Decimal
import hashlib
import io
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx
from PIL import Image

from app.services.image_generation_config import (
    ImageAnimationRequiresFrames, ImageConfigError, PARAMETERS, image_model_version, validate_parameters,
)
from app.services.image_generation_media import inspect_gif, inspect_svg

logger = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_RESPONSE_BYTES = 160 * 1024 * 1024


class ImageGenerationError(RuntimeError):
    def __init__(self, message, *, paths=(), attempts=(), provider_details=None):
        super().__init__(message)
        self.paths = list(paths)
        self.attempts = list(attempts)
        self.provider_details = provider_details or {}


class ImageGenerationCancelled(ImageGenerationError):
    pass


class ImageGenerationDeadlineExceeded(ImageGenerationError):
    """A cumulative deadline, distinct from transport inactivity and size limits."""

    def __init__(self, message="生图任务超时，服务端结果未知", *, outcome_unknown=True, **kwargs):
        super().__init__(message, **kwargs)
        self.outcome_unknown = outcome_unknown


class ImageDeliveryError(ImageGenerationError):
    pass


class ImageDownloadError(ImageDeliveryError):
    """An API result exists; a failed asset fetch must not start another generation."""

    def __init__(self, message, *, code="download_failed", diagnostics=None):
        super().__init__(message, provider_details={
            **(diagnostics or {}),
            "failure_stage": "download", "download_error_code": code,
        })


class ImageChannelsExhausted(ImageGenerationError):
    """The allowed API queue finished; callers may fill missing images natively."""


def native_fallback_count(policy, request, error):
    """Return the missing count when global policy and queue exhaustion allow fallback."""
    if not policy.get("allow_native_fallback", True) or not isinstance(error, ImageChannelsExhausted):
        return 0
    # A queue rejected entirely before HTTP is a request/configuration error,
    # not authorization to start a different, potentially billed generator.
    if error.attempts and all(a.get("error_type") in {
            ImageConfigError.__name__, ImageAnimationRequiresFrames.__name__,
    } for a in error.attempts):
        return 0
    channels = [c for c in policy["channels"] if c.get("enabled") is True]
    target = request.count if request.count is not None else int(
        channels[0].get("parameters", {}).get("n", 1) if channels else 1)
    return max(0, target - len(error.paths))


def inspect_image(data):
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ImageGenerationError("图片为空或超过大小限制")
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in {"PNG", "JPEG", "WEBP"} or image.width * image.height > 40_000_000:
                raise ValueError()
            kind, size = image.format.lower(), image.size
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
        return kind, size
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageGenerationError("返回内容不是有效的 PNG、JPEG 或 WebP 图片") from exc


def inspect_output(data, expected_format):
    try:
        if expected_format == "gif":
            size, animation = inspect_gif(data)
            return "gif", size, {"format": "gif", **animation}
        if expected_format == "svg":
            return "svg", inspect_svg(data), {"format": "svg"}
        kind, size = inspect_image(data)
        return kind, size, {"format": kind}
    except ValueError as exc:
        raise ImageGenerationError(str(exc)) from exc


@dataclass(frozen=True)
class ImageInput:
    data: bytes = field(repr=False)
    name: str = "reference.png"
    format: str = field(init=False)
    size: tuple[int, int] = field(init=False)
    mime: str = field(init=False)

    def __post_init__(self):
        data = bytes(self.data)
        if data.startswith((b"GIF87a", b"GIF89a")):
            try:
                with Image.open(io.BytesIO(data)) as image:
                    if len(data) > MAX_IMAGE_BYTES or image.width * image.height > 40_000_000:
                        raise ImageGenerationError("参考图片过大")
                    size = image.size
                    image.verify()
            except (OSError, Image.DecompressionBombError) as exc:
                raise ImageGenerationError("参考图片格式无效") from exc
            kind = "gif"
        else:
            kind, size = inspect_image(data)
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "format", kind)
        object.__setattr__(self, "size", size)
        object.__setattr__(self, "mime", "image/" + kind)

    @classmethod
    def from_bytes(cls, data, name="reference.png", *, preserve_animation=False):
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise ImageGenerationError("参考图片为空或过大")
        try:
            with Image.open(io.BytesIO(data)) as im:
                if im.width * im.height > 40_000_000:
                    raise ImageGenerationError("参考图片分辨率过大")
                if preserve_animation and im.format == "GIF" and im.is_animated:
                    return cls(data, Path(name).stem + ".gif")
                if im.format not in {"PNG", "JPEG", "WEBP"}:
                    output = io.BytesIO()
                    im.convert("RGBA").save(output, format="PNG")
                    data, name = output.getvalue(), Path(name).stem + ".png"
                else:
                    name = Path(name).stem + "." + im.format.lower()
        except (OSError, Image.DecompressionBombError) as exc:
            raise ImageGenerationError("参考图片格式无效") from exc
        return cls(data, name)

    def reference(self):
        return {"image_url": f"data:{self.mime};base64,{base64.b64encode(self.data).decode()}"}


@dataclass
class ImageRequest:
    prompt: str
    images: list[ImageInput] = field(default_factory=list)
    mask: ImageInput | None = None
    markup: ImageInput | None = None
    count: int | None = None
    parameters: dict = field(default_factory=dict)
    timeout: float | None = None
    cancelled: Callable[[], bool] | None = None
    actor: str = ""
    reply_turn_id: str = ""

    def check(self, *, gemini_gif=False):
        if not isinstance(self.prompt, str) or not self.prompt.strip() or len(self.prompt) > 32000:
            raise ImageGenerationError("图片描述应为 1–32000 个字符")
        if self.count is not None and (type(self.count) is not int or not 1 <= self.count <= 10):
            raise ImageGenerationError("单次生成数量应为 1–10")
        if len(self.images) > 16:
            raise ImageGenerationError("最多支持 16 张参考图")
        if not gemini_gif and any(image.format == "gif" for image in self.images):
            raise ImageGenerationError("参考图需要 PNG、JPEG 或 WebP")
        if self.mask and self.markup or (self.mask or self.markup) and not self.images:
            raise ImageGenerationError("蒙版和标注不能同时使用，且需要参考图")
        overlay = self.mask or self.markup
        if overlay:
            if overlay.format != "png" or overlay.size != self.images[0].size:
                raise ImageGenerationError("蒙版或标注需要与首张参考图等大的 PNG")
            with Image.open(io.BytesIO(overlay.data)) as im:
                if "A" not in im.getbands() or im.getchannel("A").getextrema()[0] == 255:
                    raise ImageGenerationError("蒙版或标注需要包含透明区域")
        validate_parameters(self.parameters, gemini_gif=gemini_gif)


@dataclass
class ImageResult:
    paths: list[Path]
    attempts: list[dict]


def _connection(channel):
    if channel.get("profile_id"):
        from app.services.codex_profile_service import get_codex_profile_service
        result = get_codex_profile_service().image_api_connection(channel["profile_id"])
        url, key = result["base_url"], result["api_key"]
    else:
        url, key = channel["base_url"], channel["api_key"]
    if channel["provider"] == "openai" and url.rstrip("/") != "https://api.openai.com/v1":
        raise ImageGenerationError("官方渠道的连接地址已变化")
    headers = {"Authorization": "Bearer " + key} if key else {}
    # Case-insensitive replacement permits a custom authentication scheme.
    headers = httpx.Headers(headers)
    headers.update(channel.get("headers") or {})
    return url.rstrip("/"), headers


def _parameters(channel, request, count):
    params = {**channel.get("parameters", {}), **request.parameters, "n": count}
    fmt = params.get("output_format", "png")
    if "output_format" in request.parameters and fmt != channel.get("parameters", {}).get("output_format", "png"):
        # A task changing format should not inherit incompatible defaults from
        # the previous format. Explicit task values still undergo validation.
        irrelevant = {"frame_count", "frame_duration_ms"} if fmt != "gif" else set()
        if fmt not in {"jpeg", "webp"}:
            irrelevant.add("output_compression")
        if fmt in {"gif", "svg"}:
            irrelevant |= {"stream", "partial_images"}
        for name in irrelevant - request.parameters.keys():
            params.pop(name, None)
        if (fmt == "gif" or channel.get("parameters", {}).get("output_format") == "gif") and "size" not in request.parameters:
            params["size"] = "auto"
    if not request.images:
        params.pop("input_fidelity", None)
    if not params.get("stream"):
        params.pop("partial_images", None)
    validate_parameters(params, official=channel["provider"] == "openai", model=channel["model"],
                        protocol=channel["protocol"], editing=bool(request.images))
    if fmt in {"gif", "svg"}:
        params.pop("stream", None)
    if fmt in {"gif", "svg"} and "prompt_rewriter" in (channel.get("extra_body") or {}):
        raise ImageConfigError("GIF / SVG 不支持 prompt_rewriter")
    if request.markup and channel["provider"] == "openai" and image_model_version(channel["model"]) < (2, 5):
        raise ImageConfigError("该模型不支持标注输入")
    return params


def _request_body(channel, request, count):
    params = _parameters(channel, request, count)
    extras = channel.get("extra_body") or {}
    if channel["protocol"] == "responses":
        params.pop("n", None)
        stream = params.pop("stream", False)
        content = [{"type": "input_text", "text": request.prompt}]
        content += [{"type": "input_image", **im.reference()} for im in request.images]
        tool = {"type": "image_generation", "model": channel["model"],
                "action": "edit" if request.images else "generate", **params}
        if request.mask:
            tool["input_image_mask"] = request.mask.reference()
        if request.markup:
            # Markup is an Images API capability, not a Responses tool parameter.
            raise ImageConfigError("标注输入需要 Images 接口")
        body = {**extras, "model": channel["response_model"], "input": [{"role": "user", "content": content}],
                "tools": [tool], "tool_choice": {"type": "image_generation"}, "stream": stream, "store": False}
        if request.actor and channel["provider"] == "openai":
            body["safety_identifier"] = hashlib.sha256(request.actor.encode()).hexdigest()
        return "/responses", {"json": body}
    body = {**extras, **params, "model": channel["model"], "prompt": request.prompt}
    if request.actor and channel["provider"] == "openai":
        body["safety_identifier"] = hashlib.sha256(request.actor.encode()).hexdigest()
    if not request.images:
        return "/images/generations", {"json": body}
    if channel.get("edit_transport") == "json":
        body["images"] = [im.reference() for im in request.images]
        if request.mask:
            body["mask"] = request.mask.reference()
        if request.markup:
            body["markup"] = request.markup.reference()
        return "/images/edits", {"json": body}
    files = [("image[]", (im.name, im.data, im.mime)) for im in request.images]
    if request.mask:
        files.append(("mask", (request.mask.name, request.mask.data, request.mask.mime)))
    if request.markup:
        files.append(("markup", (request.markup.name, request.markup.data, request.markup.mime)))
    data = {k: v if isinstance(v, str) else json.dumps(v, separators=(",", ":")) for k, v in body.items()}
    return "/images/edits", {"data": data, "files": files}


def _cancelled(request):
    if request.cancelled and request.cancelled():
        raise ImageGenerationCancelled("生图任务已取消")


def _outputs(payload):
    """Normalize complete outputs only; previews never become delivered files."""
    kind = payload.get("type", "")
    if kind in {"error", "response.failed", "response.incomplete"} or payload.get("error"):
        raise ImageGenerationError("接口返回生成失败")
    if kind in {"image_generation.completed", "image_edit.completed"}:
        yield payload
    elif kind == "response.output_item.done":
        item = payload.get("item") or {}
        if item.get("type") == "image_generation_call" and item.get("status") == "completed" and item.get("result"):
            yield {"b64_json": item["result"]}
    elif kind == "response.completed":
        yield from _outputs(payload.get("response") or {})
    elif not kind:
        if payload.get("status") in {"failed", "incomplete", "cancelled"}:
            raise ImageGenerationError("接口未完成图片生成")
        for item in payload.get("data") or []:
            if isinstance(item, dict):
                yield item
        for item in payload.get("output") or []:
            if item.get("type") == "image_generation_call" and item.get("status") == "completed" and item.get("result"):
                yield {"b64_json": item["result"]}


def _read_payloads(response, request, deadline):
    streaming = "text/event-stream" in response.headers.get("content-type", "")
    total = 0
    buffer = b""
    if not streaming:
        chunks = []
        for chunk in response.iter_bytes():
            _cancelled(request)
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise ImageGenerationError("响应超过大小限制")
            if time.monotonic() > deadline:
                raise ImageGenerationDeadlineExceeded()
            chunks.append(chunk)
        yield json.loads(b"".join(chunks))
        return
    data_lines = []
    for chunk in response.iter_bytes():
        _cancelled(request)
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ImageGenerationError("响应超过大小限制")
        if time.monotonic() > deadline:
            raise ImageGenerationDeadlineExceeded()
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if line.startswith(b"data:"):
                data_lines.append(line[5:].lstrip())
            elif not line and data_lines:
                data = b"\n".join(data_lines)
                data_lines = []
                if data != b"[DONE]":
                    yield json.loads(data)
    if buffer.startswith(b"data:"):
        data_lines.append(buffer[5:].strip())
    if data_lines and b"\n".join(data_lines) != b"[DONE]":
        yield json.loads(b"\n".join(data_lines))


def _download_url_diagnostics(url):
    """Expose an asset origin and shape, never a signed path, query or payload."""
    raw = str(url or "").strip()
    details = {"download_url_length": len(raw)}
    if raw.lower().startswith("data:"):
        match = re.match(r"data:(image/(?:png|jpe?g|webp|gif|bmp|svg\+xml))(?:;|,)", raw[:100], re.I)
        media = match[1].lower() if match else "[类型已隐藏]"
        details["download_url"] = "data:" + media + ";[图片数据已隐藏]"
        return details
    try:
        # The authority is enough for diagnosis. Bound parsing even when a
        # provider accidentally places a large encoded image in its url field.
        parsed = urlsplit(raw[:4096])
        host = (parsed.hostname or "").encode("idna").decode("ascii")
        if parsed.scheme.lower() not in {"http", "https"} or not host or len(host) > 253 or not re.fullmatch(r"[A-Za-z0-9._:-]+", host):
            raise ValueError()
        authority = "[" + host + "]" if ":" in host else host
        try:
            port = parsed.port
            if port is not None:
                authority += ":" + str(port)
        except ValueError:
            authority += ":[端口无效]"
        masked = parsed.scheme.lower() + "://" + authority
        if parsed.path and parsed.path != "/":
            masked += "/[路径已隐藏]"
        elif parsed.path:
            masked += "/"
        if "?" in raw:
            masked += "?[参数已隐藏]"
        if "#" in raw:
            masked += "#[片段已隐藏]"
        details["download_url"] = masked
    except (ValueError, UnicodeError):
        details["download_url"] = "[无法识别的 HTTP(S) 图片链接]"
    return details


def _download_image(url, request, timeout):
    from app.services.codex_browser_tool import CodexBrowserToolError

    try:
        return _download_public_image(url, request, timeout)
    except ImageGenerationCancelled:
        raise
    except CodexBrowserToolError as exc:
        # Guard messages may contain a hostname or signed URL. Classify only
        # known reasons, and never copy the original message into receipts.
        reason = str(exc)
        url = getattr(exc, "_image_download_url", url)
        raw = str(url or "").strip()
        if raw.lower().startswith("data:"):
            code, detail = "embedded_image_data", "返回值是 data: 内嵌图片数据，当前链接下载入口不支持此格式"
        elif not raw:
            code, detail = "url_empty", "图片链接为空"
        elif len(raw) > 4096:
            code, detail = "url_too_long", "图片链接长度超过当前 4096 字符限制"
        elif reason == "only public HTTP(S) URLs are allowed":
            code, detail = "url_scheme_invalid", "图片链接未使用 HTTP 或 HTTPS 协议"
        elif reason == "URLs containing credentials are blocked":
            code, detail = "url_contains_credentials", "图片链接带有用户名或密码，已拒绝下载"
        elif reason == "URL hostname is required":
            code, detail = "url_hostname_missing", "图片链接缺少域名"
        elif reason == "URL port is invalid":
            code, detail = "url_port_invalid", "图片链接端口格式无效"
        elif reason == "URL hostname did not resolve to a valid address":
            code, detail = "dns_address_invalid", "图片域名解析结果不是有效 IP 地址"
        elif "synthetic DNS" in reason or "HTTPS DNS" in reason:
            code, detail = "dns_verification_failed", "图片域名的公网 DNS 校验失败"
        elif reason.startswith("public hostname"):
            code, detail = "dns_resolution_failed", "图片域名无法解析为可验证的公网地址"
        elif "private, local, reserved" in reason or "local hostnames" in reason:
            code, detail = "non_public_address", "图片链接指向非公网地址，已拒绝下载"
        elif "standard public web ports" in reason:
            code, detail = "port_not_allowed", "图片链接使用了不支持的端口"
        else:
            code, detail = "url_rejected", "图片链接未通过公网地址校验"
        diagnostics = {**_download_url_diagnostics(url), "download_rejection_reason": detail}
        raise ImageDownloadError(
            "接口已返回图片链接，但" + detail + "；可尝试让渠道返回 Base64 图片（response_format=b64_json）",
            code=code, diagnostics=diagnostics,
        ) from exc
    except (ImageGenerationDeadlineExceeded, httpx.TimeoutException, TimeoutError) as exc:
        raise ImageDownloadError("接口已返回图片链接，但下载超时；未重新生成图片", code="download_timeout",
                                 diagnostics=_download_url_diagnostics(url)) from exc
    except ImageGenerationError as exc:
        raise ImageDownloadError("接口已返回图片链接，但" + str(exc), code="download_failed",
                                 diagnostics=_download_url_diagnostics(url)) from exc
    except Exception as exc:
        raise ImageDownloadError("接口已返回图片链接，但下载未完成；请检查图片存储服务或改用 Base64 返回",
                                 code="download_connection_failed", diagnostics=_download_url_diagnostics(url)) from exc


def _validate_download_url(guard, url):
    from app.services.codex_browser_tool import CodexBrowserToolError

    try:
        guard.validate_public_url(url)
    except CodexBrowserToolError as exc:
        # A redirect's rejected target can differ from the original asset URL.
        # Keep it only in the in-flight exception; receipts get the masked form.
        exc._image_download_url = url
        raise


def _download_public_image(url, request, timeout):
    # Returned asset URLs are untrusted. Reuse the public, DNS-pinned downloader;
    # never forward the upstream API credentials to an asset host.
    from app.services.codex_browser_proxy import PinnedPublicProxy
    from app.services.codex_browser_tool import PublicUrlGuard
    _cancelled(request)
    guard = PublicUrlGuard()
    _validate_download_url(guard, url)
    deadline = time.monotonic() + min(60, timeout)
    with PinnedPublicProxy(guard.resolve_public_endpoint) as proxy:
        with httpx.Client(proxy=proxy.playwright_settings["server"], trust_env=False,
                          timeout=min(60, timeout), follow_redirects=False) as client:
            for _ in range(5):
                _cancelled(request)
                with client.stream("GET", url) as response:
                    if response.is_redirect:
                        url = str(response.url.join(response.headers["location"]))
                        _validate_download_url(guard, url)
                        continue
                    if response.status_code != 200:
                        raise ImageGenerationError("图片下载失败")
                    chunks, length = [], 0
                    for chunk in response.iter_bytes():
                        _cancelled(request)
                        if time.monotonic() > deadline:
                            raise ImageGenerationDeadlineExceeded("图片下载超时，服务端结果未知")
                        length += len(chunk)
                        if length > MAX_IMAGE_BYTES:
                            raise ImageGenerationError("图片下载超过大小限制")
                        chunks.append(chunk)
                    return b"".join(chunks)
    raise ImageGenerationError("图片下载重定向过多")


def _decode_image_base64(encoded):
    if not isinstance(encoded, str) or len(encoded) > MAX_IMAGE_BYTES * 4 // 3 + 4:
        raise ImageGenerationError("图片数据超过大小限制")
    data = base64.b64decode(encoded, validate=True)
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageGenerationError("图片数据超过大小限制")
    return data


def _image_bytes(item, request, timeout):
    if item.get("b64_json"):
        return _decode_image_base64(item["b64_json"])
    if item.get("url"):
        value = item["url"]
        if isinstance(value, str) and value.strip().lower().startswith("data:"):
            # Some compatible gateways place the image itself in data[].url,
            # despite naming that field like a network location. Decode it
            # locally, then keep the same image-content checks as b64_json.
            value = value.strip()
            header = re.match(r"data:image/(?:png|jpe?g|webp|gif|svg\+xml);base64,", value[:100], re.I)
            if header is None:
                raise ImageGenerationError("图片链接字段返回了不支持的内嵌图片格式")
            if len(value) - header.end() > MAX_IMAGE_BYTES * 4 // 3 + 4:
                raise ImageGenerationError("图片数据超过大小限制")
            return _decode_image_base64(value[header.end():])
        return _download_image(value, request, timeout)
    raise ImageGenerationError("接口未返回图片数据")


def _provider_http_error(response, request, deadline):
    # Error messages can echo prompts, credentials or signed URLs. Persist only
    # recognized machine codes/parameter names and a shaped request identifier.
    details = {}
    request_id = response.headers.get("x-request-id", "")
    if re.fullmatch(r"req_[a-fA-F0-9]{16,64}", request_id):
        details["provider_request_id"] = request_id
    codes = {"moderation_blocked", "content_policy_violation", "invalid_request_error", "image_generation_user_error",
             "invalid_value", "unsupported_value", "invalid_image", "invalid_image_format", "invalid_image_url",
             "model_not_found", "invalid_api_key", "insufficient_quota", "rate_limit_exceeded",
             "billing_hard_limit_reached", "server_error", "permission_denied",
             "unsupported_parameter", "parameter_conflict"}
    types = {"invalid_request_error", "image_generation_user_error", "authentication_error",
             "permission_error", "rate_limit_error", "server_error"}
    try:
        data = bytearray()
        for chunk in response.iter_bytes(chunk_size=8192):
            _cancelled(request)
            if len(data) + len(chunk) > 64 * 1024 or time.monotonic() > deadline:
                break
            data.extend(chunk)
        payload = json.loads(data)
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            for field, allowed in (("code", codes), ("type", types),
                                   ("param", PARAMETERS | {"model", "prompt", "image", "images", "mask", "markup", "input",
                                                           "response_format", "aspect_ratio", "resolution", "style"})):
                value = error.get(field)
                if isinstance(value, str) and value in allowed:
                    details["provider_error_" + field] = value
    except (ValueError, TypeError, httpx.HTTPError):
        pass
    message = f"接口 HTTP {response.status_code}"
    if details.get("provider_error_code") or details.get("provider_error_type"):
        message += "（" + (details.get("provider_error_code") or details["provider_error_type"]) + "）"
    return ImageGenerationError(message, provider_details=details)


def _extract_usage(payload):
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if isinstance(usage, dict) and usage:
        return dict(usage)
    resp = payload.get("response")
    if isinstance(resp, dict) and isinstance(resp.get("usage"), dict) and resp["usage"]:
        return dict(resp["usage"])
    return None


def _normalize_image_usage(usage_records):
    merged = {}
    for item in usage_records or ():
        if not isinstance(item, dict):
            continue
        for src, dst in (
            ("input_tokens", "prompt_tokens"),
            ("prompt_tokens", "prompt_tokens"),
            ("output_tokens", "completion_tokens"),
            ("completion_tokens", "completion_tokens"),
            ("total_tokens", "total_tokens"),
        ):
            val = item.get(src)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                merged[dst] = merged.get(dst, 0) + int(val)
        details = item.get("input_tokens_details") or item.get("prompt_tokens_details")
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
            if isinstance(cached, (int, float)) and not isinstance(cached, bool) and cached >= 0:
                merged["cached_tokens"] = merged.get("cached_tokens", 0) + int(cached)
    if "total_tokens" not in merged and "prompt_tokens" in merged and "completion_tokens" in merged:
        merged["total_tokens"] = merged["prompt_tokens"] + merged["completion_tokens"]
    return merged


def record_media_history(manager, request_id, fields, error):
    """Mirror an existing ledger attempt without storing prompts, media or provider errors."""
    if manager is None:
        return
    try:
        usage = dict(fields["usage"] or {})
        for src, dst in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
            if src in usage:
                usage[dst] = usage[src]
        subject = fields["subject"]
        manager._record_call_history(
            "assistant", fields["task"].split(".", 1)[1], fields["model"], [], "",
            fields["duration"], fields["model"], usage.get("total_tokens"), fields["success"],
            error="" if fields["success"] else error, token_usage=usage,
            metadata={"history_mode": "summary", "trace_id": request_id, "pricing": fields["pricing"],
                      "chat_name": subject["name"] if subject["key"] not in {"system", "unknown"} else ""})
    except Exception:
        logger.warning("Could not record media call history")


def _record_image_attempt_usage(
    channel,
    attempt,
    *,
    usage_records=(),
    logical_id=None,
    provider_request_id="",
    actor="", reply_turn_id="",
    record_usage=False,
):
    try:
        import app.services.llm_manager as llm_mgr_mod

        if not record_usage and getattr(llm_mgr_mod, "_llm_manager_instance", None) is None:
            return
        from app.services import llm_pricing
        from app.services.llm_usage_context import resolve_usage_subject

        model = str(channel.get("model") or "image-unknown")
        billing_mode = str(channel.get("billing_mode") or "auto")
        if billing_mode not in {"auto", "free", "included", "unknown"}:
            billing_mode = "auto"
        images_count = int(attempt.get("images") or 0)
        norm_usage = _normalize_image_usage(usage_records)
        if billing_mode in {"free", "included"}:
            pricing = {
                "amount": "0",
                "currency": channel.get("cost_currency") or "USD",
                "status": billing_mode,
                "snapshot": {"billing_mode": billing_mode, "source": "image_channel_config"},
            }
        elif channel.get("cost_per_image") is not None and images_count > 0:
            unit = Decimal(str(channel["cost_per_image"]))
            pricing = {
                "amount": str(unit * Decimal(images_count)),
                "currency": channel.get("cost_currency") or "USD",
                "status": "estimated",
                "snapshot": {
                    "source": "image_channel_per_image",
                    "unit_cost": str(unit),
                    "images": images_count,
                },
            }
        else:
            pricing = None
            catalog = {}
            catalog_version = None
            try:
                from importlib.metadata import version as package_version
                from app.utils.network_env import get_litellm
                litellm = get_litellm()

                catalog = getattr(litellm, "model_cost", None) or {}
                catalog_version = package_version("litellm")
            except Exception:
                catalog = {}
                catalog_version = None
            entry = (catalog or {}).get(model)
            if isinstance(entry, dict) and images_count > 0 and entry.get("output_cost_per_image") is not None:
                unit = Decimal(str(entry["output_cost_per_image"]))
                pricing = {
                    "amount": str(unit * Decimal(images_count)),
                    "currency": "USD",
                    "status": "estimated",
                    "snapshot": {
                        "source": "litellm_catalog",
                        "version": catalog_version or "unknown",
                        "per_image": str(unit),
                        "images": images_count,
                    },
                }
            elif norm_usage and (norm_usage.get("prompt_tokens") is not None or norm_usage.get("completion_tokens") is not None):
                pricing = llm_pricing.price_usage(
                    {"model": model, "base_url": channel.get("base_url") or "", "billing_mode": billing_mode},
                    model,
                    {**norm_usage, "valid_for_pricing": True},
                    catalog=catalog or None,
                    catalog_version=catalog_version,
                )
            if pricing is None:
                pricing = {
                    "amount": None,
                    "currency": None,
                    "status": "unknown",
                    "snapshot": {"billing_mode": billing_mode, "source": "image_channel"},
                }
        manager = llm_mgr_mod.get_llm_manager()
        request_id = uuid.uuid4().hex
        fields = dict(
            task="assistant.image_generation",
            subject=resolve_usage_subject({"chat_name": actor} if actor else None),
            reply_turn_id=reply_turn_id,
            model=model,
            success=attempt.get("status") == "completed" or (attempt.get("status") == "partial" and images_count > 0),
            usage=norm_usage or None,
            duration=attempt.get("elapsed"),
            pricing=pricing,
            logical_id=logical_id,
            provider_request_id=provider_request_id or attempt.get("provider_request_id") or None,
        )
        manager.usage_service.record(request_id=request_id, **fields)
        record_media_history(manager, request_id, fields, attempt.get("error_type") or attempt["status"])
    except Exception:
        logger.debug("Could not record image generation usage telemetry", exc_info=True)


def _call(channel, request, count, timeout, client_factory, *, usage_out=None):
    deadline = time.monotonic() + timeout
    base, headers = _connection(channel)
    endpoint, kwargs = _request_body(channel, request, count)
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise ImageGenerationDeadlineExceeded("渠道超时", outcome_unknown=False)
    with client_factory(timeout=httpx.Timeout(timeout, connect=min(20, timeout)), follow_redirects=False) as client:
        with client.stream("POST", base + endpoint, headers=headers, **kwargs) as response:
            if response.status_code >= 300:
                raise _provider_http_error(response, request, deadline)
            if isinstance(usage_out, dict):
                req_id = response.headers.get("x-request-id", "")
                if req_id and "request_id" not in usage_out:
                    usage_out["request_id"] = req_id
            for payload in _read_payloads(response, request, deadline):
                if not isinstance(payload, dict):
                    raise ImageGenerationError("接口响应格式无效")
                found_usage = _extract_usage(payload)
                if isinstance(usage_out, dict) and found_usage:
                    usage_out["usage"] = found_usage
                for item in _outputs(payload):
                    yield _image_bytes(item, request, max(1, deadline - time.monotonic()))


def _failure_details(exc):
    """Classify failures without persisting exception text, URLs or response bodies."""
    categories = (
        (httpx.ProxyError, "代理连接失败", False),
        (httpx.ConnectError, "无法连接生图接口，请检查网络、代理或 TLS 连接", False),
        ((httpx.ReadError, httpx.RemoteProtocolError), "接收接口响应时连接中断，服务端结果未知", True),
        (httpx.WriteError, "发送请求时连接中断，服务端结果未知", True),
        (httpx.DecodingError, "接口响应解压失败", True),
        (httpx.LocalProtocolError, "请求协议或请求头格式无效", False),
        (httpx.RequestError, "接口传输失败，服务端结果未知", True),
        (json.JSONDecodeError, "接口返回的内容不是有效 JSON", True),
        (UnicodeDecodeError, "接口响应文字编码无效", True),
        (binascii.Error, "接口返回的图片编码无效", True),
        (OSError, "本地图片文件处理失败", True),
    )
    details = {"error": "图片请求处理失败", "error_type": type(exc).__name__}
    for kinds, message, unknown in categories:
        if isinstance(exc, kinds):
            details["error"] = message
            if unknown:
                details["outcome_unknown"] = True
            break
    return details


def generate_images(policy, request: ImageRequest, output_dir: Path, *, on_image=None,
                    progress=None, client_factory=httpx.Client, logical_id: str | None = None,
                    record_usage: bool = False):
    """Each enabled channel is attempted once; only incomplete work falls through."""
    paths, attempts = [], []
    try:
        return _generate_images(policy, request, output_dir, paths=paths, attempts=attempts,
                                on_image=on_image, progress=progress, client_factory=client_factory,
                                logical_id=logical_id, record_usage=record_usage)
    except ImageGenerationError as exc:
        # Cancellation can occur between channels or while receiving a stream.
        # Every exit must retain complete files already written by this request.
        exc.paths = list(paths)
        exc.attempts = list(attempts)
        raise
    except ImageConfigError as exc:
        raise ImageGenerationError(str(exc), paths=paths, attempts=attempts) from exc
    except Exception as exc:
        # In particular, callback/storage failures outside a channel must not
        # hide completed files or expose secret-bearing exception messages.
        raise ImageGenerationError(_failure_details(exc)["error"], paths=paths, attempts=attempts) from exc


def _generate_images(policy, request, output_dir, *, paths, attempts, on_image, progress, client_factory,
                     logical_id=None, record_usage=False):
    request.check()
    if policy["mode"] != "api":
        raise ImageGenerationError("当前为 Codex 内置模式")
    channels = [c for c in policy["channels"] if c.get("enabled") is True]
    if not channels:
        _cancelled(request)
        raise ImageChannelsExhausted("没有已启用的生图 API 渠道")
    _cancelled(request)
    target = request.count if request.count is not None else int(channels[0].get("parameters", {}).get("n", 1))
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    hashes = set()
    deadline = time.monotonic() + request.timeout if request.timeout else float("inf")
    for channel in channels:
        _cancelled(request)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ImageGenerationDeadlineExceeded(
                "生图任务总时限已到", outcome_unknown=any(a.get("outcome_unknown") for a in attempts))
        started = time.monotonic()
        attempt = {"channel_id": channel["id"], "channel": channel["name"], "model": channel["model"],
                   "protocol": channel["protocol"], "operation": "edit" if request.images else "generate",
                   "status": "running", "images": 0, "output_sizes": [], "outputs": []}
        attempts.append(attempt)
        usage_records = []
        provider_request_id = ""
        try:
            # These validated standard parameters reflect task overrides, not just
            # the current saved defaults. Never record custom bodies or headers.
            attempt["parameters"] = _parameters(channel, request, target - len(paths))
            if progress:
                progress(dict(attempt))
            calls = target - len(paths) if channel["protocol"] == "responses" else 1
            channel_deadline = min(deadline, started + channel["timeout"])
            for _ in range(calls):
                _cancelled(request)
                timeout = channel_deadline - time.monotonic()
                if timeout <= 0:
                    raise ImageGenerationDeadlineExceeded("渠道超时", outcome_unknown=False)
                call_usage = {}
                try:
                    for data in _call(channel, request, target - len(paths), timeout, client_factory, usage_out=call_usage):
                        _cancelled(request)
                        kind, size, details = inspect_output(data, attempt["parameters"].get("output_format", "png"))
                        digest = hashlib.sha256(data).hexdigest()
                        if digest in hashes:
                            continue
                        path = output_dir / f"image-{uuid.uuid4().hex}.{kind}"
                        path.write_bytes(data)
                        paths.append(path)
                        hashes.add(digest)
                        attempt["images"] += 1
                        attempt["output_sizes"].append(f"{size[0]}x{size[1]}")
                        attempt["outputs"].append({**details, "width": size[0], "height": size[1]})
                        if on_image:
                            # Delivery errors must never trigger another billed generation.
                            try:
                                on_image(path)
                            except Exception as exc:
                                raise ImageDeliveryError("图片已保存，但交付失败", paths=paths, attempts=attempts) from exc
                        if len(paths) >= target:
                            break
                finally:
                    if call_usage.get("request_id") and not provider_request_id:
                        provider_request_id = call_usage["request_id"]
                    if call_usage.get("usage"):
                        usage_records.append(call_usage["usage"])
                if len(paths) >= target:
                    break
            attempt["status"] = "completed" if len(paths) >= target else "partial"
            if len(paths) < target:
                attempt["error"] = "返回图片数量不足"
        except ImageGenerationCancelled:
            attempt["status"] = "cancelled"
            raise
        except ImageDownloadError as exc:
            attempt.update(status="failed", error=str(exc), error_type=type(exc).__name__, **exc.provider_details)
            raise
        except ImageDeliveryError:
            attempt.update(status="failed", error="图片已保存，但交付失败")
            raise
        except ImageGenerationDeadlineExceeded as exc:
            attempt.update(status="failed", error=str(exc), error_type=type(exc).__name__)
            if exc.outcome_unknown:
                attempt["outcome_unknown"] = True
        except (httpx.TimeoutException, TimeoutError) as exc:
            attempt.update(status="failed", error="请求超时，服务端结果未知", outcome_unknown=True,
                           error_type=type(exc).__name__)
        except (ImageGenerationError, ImageConfigError) as exc:
            attempt.update(status="failed", error=str(exc), error_type=type(exc).__name__)
            if isinstance(exc, ImageGenerationError):
                attempt.update(exc.provider_details)
        except Exception as exc:
            # No raw request, response or secret-bearing exception is recorded.
            attempt.update(status="failed", **_failure_details(exc))
        finally:
            attempt["elapsed"] = round(time.monotonic() - started, 3)
            logger.info("Image API channel=%s model=%s status=%s images=%s elapsed=%s size=%s quality=%s error_type=%s error=%s provider_request_id=%s failure_stage=%s download_error_code=%s download_url=%s download_url_length=%s download_rejection_reason=%s",
                        channel["id"], channel["model"], attempt["status"], attempt["images"], attempt["elapsed"],
                        attempt.get("parameters", request.parameters).get("size", "auto"),
                        attempt.get("parameters", {}).get("quality", "auto"),
                        attempt.get("error_type", ""), attempt.get("error", ""), attempt.get("provider_request_id", ""),
                        attempt.get("failure_stage", ""), attempt.get("download_error_code", ""),
                        attempt.get("download_url", ""), attempt.get("download_url_length", ""),
                        attempt.get("download_rejection_reason", ""))
            _record_image_attempt_usage(
                channel,
                attempt,
                actor=request.actor, reply_turn_id=request.reply_turn_id, usage_records=usage_records,
                logical_id=logical_id,
                provider_request_id=provider_request_id,
                record_usage=record_usage,
            )
            if progress:
                progress(dict(attempt))
        if len(paths) >= target:
            return ImageResult(paths, attempts)
        if policy.get("unknown_policy") == "pause" and attempt.get("outcome_unknown"):
            raise ImageGenerationDeadlineExceeded("生图结果未知，请先核对已有任务", paths=paths, attempts=attempts, outcome_unknown=True)
    errors = "；".join(f"{a['channel']}：{a.get('error', '失败')}" for a in attempts)
    message = f"生图未完成（{len(paths)}/{target}）" + (f"：{errors}" if errors else "：任务超时")
    if time.monotonic() >= deadline:
        raise ImageGenerationDeadlineExceeded(message, paths=paths, attempts=attempts,
                                              outcome_unknown=any(a.get("outcome_unknown") for a in attempts))
    raise ImageChannelsExhausted(message, paths=paths, attempts=attempts)
