"""Capture, sanitize, and budget-pack Codex execution traces and visual evidence for Gemini final replies."""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import logging
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any, Iterable
import warnings

logger = logging.getLogger(__name__)

TRACE_TTL_SECONDS = 600.0
MAX_STORED_TRACES = 64
MAX_ITEMS_PER_TRACE = 40
MAX_RAW_ITEM_BYTES = 48 * 1024
MAX_RAW_COMMAND_BYTES = 20 * 1024
MAX_ARG_BYTES = 4 * 1024

MAX_GEMINI_IMAGES = 6
MAX_SOURCE_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_GEMINI_IMAGE_DIM = 1280
MAX_GEMINI_SINGLE_IMAGE_BYTES = 1_500_000
MAX_GEMINI_TOTAL_IMAGE_BYTES = 5_500_000

API_TEXT_BUDGET_BYTES = 768 * 1024
API_HARD_TEXT_LIMIT_BYTES = 1024 * 1024
AGY_TEXT_BUDGET_BYTES = 240 * 1024
AGY_HARD_TEXT_LIMIT_BYTES = 256 * 1024

_HIGH_PRIORITY_TOOLS = (
    "history.",
    "wx_browser.",
    "news.",
    "wx_lens.",
    "jr_inventory.",
)
_ALLOWED_IMAGE_FORMATS = {"PNG", "JPEG", "WEBP", "GIF"}
_ALLOWED_WIRE_MIMES = {"image/jpeg", "image/png", "image/webp"}
_DATA_IMAGE_RE = re.compile(r"^data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)

# Credential patterns to mask in commands, tool arguments, outputs, and reasoning.
_SECRET_PATTERNS = (
    (re.compile(r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|password|passwd|secret|client[_-]?secret)\b\s*[=:]\s*)([^\s\"',;}\]]+)"), r"\1[已隐藏]"),
    (re.compile(r"(?i)(--(?:api[_-]?key|token|password|secret)\s+)([^\s\"']+)"), r"\1[已隐藏]"),
    (re.compile(r"(?i)((?:authorization|x-goog-api-key)\s*:\s*(?:bearer\s+)?)([^\s\"',;}\]]+)"), r"\1[已隐藏]"),
    (re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]{6,})"), r"\1[已隐藏]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[已隐藏]"),
    (re.compile(r"\bAQ\.[0-9A-Za-z._-]{16,}\b"), "[已隐藏]"),
    (re.compile(r"\bsk-(?:proj-)?[0-9A-Za-z_-]{16,}\b"), "[已隐藏]"),
)
_SENSITIVE_KEY_RE = re.compile(r"(?i)(?:api[_-]?key|token|password|passwd|secret|authorization|cookie)")

# Host filesystem path patterns (never matching URLs with ://).
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9:/])[A-Za-z]:\\(?:[^\s\"'<>|*?]+\\)+([^\s\"'<>|*?\\/]+)")
_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9:/.])/(?:mnt/[a-z]|home|Users|private|tmp|var|etc|opt|root)/(?:[^\s\"'<>|*?]+/)*([^\s\"'<>|*?/\n]+)"
)
_BARE_POSIX_DIR_RE = re.compile(
    r"(?<![A-Za-z0-9:/.])/(?:mnt/[a-z]|home|Users|private|tmp|var|etc|opt|root)(?:/[^\s\"'<>|*?/\n]+)*/?"
)

_LOCK = threading.RLock()
_TRACES: dict[str, dict[str, Any]] = {}


def redact_sensitive_text(value: Any) -> str:
    """Redact credentials and host filesystem paths without corrupting URLs."""
    text = str(value or "")
    if not text:
        return ""
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    text = _WIN_PATH_RE.sub(lambda m: m.group(1), text)
    text = _POSIX_PATH_RE.sub(lambda m: m.group(1), text)
    text = _BARE_POSIX_DIR_RE.sub("[local-path]", text)
    return text


def redact_structure(value: Any, *, max_depth: int = 6) -> Any:
    """Recursively redact strings inside JSON-like structures."""
    if max_depth <= 0:
        return redact_sensitive_text(value)
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {
            str(k): ("[已隐藏]" if _SENSITIVE_KEY_RE.search(str(k)) else redact_structure(v, max_depth=max_depth - 1))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_structure(v, max_depth=max_depth - 1) for v in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_sensitive_text(value)


def truncate_head_tail(text: str, max_bytes: int) -> str:
    """Truncate a UTF-8 string cleanly by byte budget, keeping both head and tail."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes < 160:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    marker_reserve = 48
    keep = max(32, max_bytes - marker_reserve)
    head_bytes = int(keep * 0.72)
    tail_bytes = max(16, keep - head_bytes)
    head = encoded[:head_bytes].decode("utf-8", errors="ignore").rstrip()
    tail = encoded[-tail_bytes:].decode("utf-8", errors="ignore").lstrip()
    omitted = max(0, len(encoded) - len(head.encode("utf-8")) - len(tail.encode("utf-8")))
    return f"{head}\n…[已省略约 {omitted} 字节]…\n{tail}"


def _prune_locked(now: float) -> None:
    expired = [k for k, v in _TRACES.items() if now - float(v.get("updated_at") or 0.0) > TRACE_TTL_SECONDS]
    for key in expired:
        _TRACES.pop(key, None)
    if len(_TRACES) > MAX_STORED_TRACES:
        ordered = sorted(_TRACES.items(), key=lambda kv: float(kv[1].get("updated_at") or 0.0))
        for key, _ in ordered[: len(_TRACES) - MAX_STORED_TRACES]:
            _TRACES.pop(key, None)


def _entry_locked(job_id: str) -> dict[str, Any]:
    now = time.monotonic()
    _prune_locked(now)
    entry = _TRACES.get(job_id)
    if entry is None:
        entry = {
            "updated_at": now,
            "reasoning": [],
            "commentary": [],
            "evidence": [],
            "images": [],
        }
        _TRACES[job_id] = entry
    else:
        entry["updated_at"] = now
    return entry


def clear_traces() -> None:
    with _LOCK:
        _TRACES.clear()


def discard_trace(job_id: str) -> None:
    if not job_id:
        return
    with _LOCK:
        _TRACES.pop(str(job_id), None)


def get_trace(job_id: str | None) -> dict[str, Any] | None:
    if not job_id:
        return None
    with _LOCK:
        _prune_locked(time.monotonic())
        entry = _TRACES.get(str(job_id))
        if entry is None:
            return None
        return copy.deepcopy(entry)


def _full_tool_name(namespace: Any, tool: Any) -> str:
    ns = str(namespace or "").strip()
    name = str(tool or "").strip()
    if ns and name and not name.startswith(ns + "."):
        return f"{ns}.{name}"
    return name or ns or "tool"


def _compact_args(arguments: Any) -> Any:
    if arguments is None:
        return None
    sanitized = redact_structure(arguments)
    serialized = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(serialized.encode("utf-8")) <= MAX_ARG_BYTES:
        return sanitized
    return truncate_head_tail(serialized, MAX_ARG_BYTES)


def _dynamic_tool_image_label(tool_name: str, metadata: dict[str, Any] | None, index: int) -> str:
    meta = metadata or {}
    if tool_name == "history.read_attachment":
        att_id = str(meta.get("attachment_id") or "").strip()
        animated = "（动图首帧）" if meta.get("animated") else ""
        return f"Codex 查历史记录时查看的图片{animated}" + (f"（attachment_id={att_id[:24]}）" if att_id else "")
    if tool_name.startswith("images."):
        asset_id = str(meta.get("asset_id") or "").strip()
        return f"Codex 通过 {tool_name} 查看的图片" + (f"（#{index}）" if index > 1 else "") + (
            f"（asset={asset_id[:16]}）" if asset_id else ""
        )
    return f"Codex 执行 {tool_name} 查看的图片 #{index}"


def record_dynamic_tool(
    job_id: str,
    *,
    namespace: Any,
    tool: Any,
    arguments: Any,
    success: bool,
    output_text: str = "",
    image_urls: Iterable[str] = (),
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record a completed dynamic tool call and any visual outputs inspected by Codex."""
    if not job_id:
        return
    tool_name = _full_tool_name(namespace, tool)
    item_limit = MAX_RAW_ITEM_BYTES if success else 4096
    raw_text = output_text
    if not raw_text and metadata is not None:
        raw_text = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), default=str)
    sanitized_output = truncate_head_tail(redact_sensitive_text(raw_text), item_limit)
    record: dict[str, Any] = {
        "seq": time.monotonic(),
        "kind": "tool",
        "tool": tool_name,
        "ok": bool(success),
    }
    args = _compact_args(arguments)
    if args not in (None, {}, []):
        record["args"] = args
    if sanitized_output:
        record["output"] = sanitized_output

    captured_images = []
    for idx, url in enumerate(image_urls or (), 1):
        if isinstance(url, str) and url.startswith("data:image/"):
            captured_images.append({
                "role": "codex_inspected",
                "source_tool": tool_name,
                "label": _dynamic_tool_image_label(tool_name, metadata, idx),
                "data_url": url,
            })

    with _LOCK:
        entry = _entry_locked(str(job_id))
        if len(entry["evidence"]) < MAX_ITEMS_PER_TRACE:
            entry["evidence"].append(record)
        for img in captured_images:
            if len(entry["images"]) < MAX_GEMINI_IMAGES * 2:
                entry["images"].append(img)


def extract_codex_item_evidence(item: dict[str, Any]) -> dict[str, Any] | None:
    """Extract sanitized evidence from a Codex App Server completed item."""
    if not isinstance(item, dict):
        return None
    item_type = str(item.get("type") or "")
    if item_type == "webSearch":
        query = redact_sensitive_text(item.get("query") or "").strip()
        action = item.get("action") if isinstance(item.get("action"), dict) else {}
        results = item.get("results") if isinstance(item.get("results"), list) else []
        cleaned_results = []
        for res in results[:12]:
            if not isinstance(res, dict):
                continue
            row = {}
            for key in ("title", "url", "snippet", "text", "content", "publishedDate", "published_date"):
                val = res.get(key)
                if isinstance(val, str) and val.strip():
                    row[key] = truncate_head_tail(redact_sensitive_text(val.strip()), 2400)
            if row:
                cleaned_results.append(row)
        record: dict[str, Any] = {
            "seq": time.monotonic(),
            "kind": "web_search",
            "ok": str(item.get("status") or "completed").lower() != "failed",
        }
        if query:
            record["query"] = truncate_head_tail(query, 600)
        if action.get("type"):
            record["action"] = str(action["type"])
        if action.get("url"):
            record["url"] = redact_sensitive_text(action["url"])
        if cleaned_results:
            record["results"] = cleaned_results
        if len(record) <= 3:
            return None
        return record

    if item_type == "commandExecution":
        command = truncate_head_tail(redact_sensitive_text(item.get("command") or "").strip(), 800)
        exit_code = item.get("exitCode") if isinstance(item.get("exitCode"), int) else None
        raw_out = ""
        for key in ("aggregatedOutput", "output", "stdout"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                raw_out = val
                break
        stderr = item.get("stderr") if isinstance(item.get("stderr"), str) else ""
        if stderr.strip() and stderr.strip() not in raw_out:
            raw_out = (raw_out + "\n[stderr]\n" + stderr).strip() if raw_out else stderr
        ok = (exit_code == 0) if exit_code is not None else str(item.get("status") or "").lower() != "failed"
        limit = MAX_RAW_COMMAND_BYTES if ok else 4096
        output = truncate_head_tail(redact_sensitive_text(raw_out.strip()), limit) if raw_out.strip() else ""
        if not command and not output:
            return None
        record = {
            "seq": time.monotonic(),
            "kind": "command",
            "ok": ok,
        }
        if command:
            record["command"] = command
        if exit_code is not None:
            record["exit_code"] = exit_code
        if output:
            record["output"] = output
        return record

    if item_type == "mcpToolCall":
        server = str(item.get("server") or "").strip()
        tool = str(item.get("tool") or "").strip()
        name = "/".join(p for p in (server, tool) if p) or "mcp"
        error = item.get("error") if isinstance(item.get("error"), dict) else {}
        err_msg = redact_sensitive_text(error.get("message") or "").strip()
        ok = not bool(err_msg) and str(item.get("status") or "").lower() != "failed"
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        content = result.get("content") if isinstance(result.get("content"), list) else []
        texts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip():
                texts.append(part["text"].strip())
            elif isinstance(part, str) and part.strip():
                texts.append(part.strip())
        output = truncate_head_tail(redact_sensitive_text("\n".join(texts)), MAX_RAW_COMMAND_BYTES if ok else 4096)
        record = {
            "seq": time.monotonic(),
            "kind": "mcp",
            "tool": name,
            "ok": ok,
        }
        args = _compact_args(item.get("arguments"))
        if args not in (None, {}, []):
            record["args"] = args
        if output:
            record["output"] = output
        if err_msg:
            record["error"] = truncate_head_tail(err_msg, 1000)
        return record

    return None


def finalize_turn_trace(
    job_id: str,
    *,
    reasoning: Iterable[str] = (),
    commentary: Iterable[str] = (),
    items: Iterable[dict[str, Any]] = (),
) -> None:
    """Merge Codex turn reasoning, commentary, and built-in tool items into the handoff trace."""
    if not job_id:
        return
    clean_reasoning = []
    for part in reasoning or ():
        text = redact_sensitive_text(part).strip()
        if text and text not in clean_reasoning:
            clean_reasoning.append(truncate_head_tail(text, 8000))
    clean_commentary = []
    for part in commentary or ():
        text = redact_sensitive_text(part).strip()
        if text and text not in clean_commentary:
            clean_commentary.append(truncate_head_tail(text, 4000))
    extra_items = [copy.deepcopy(item) for item in (items or ()) if isinstance(item, dict)]

    with _LOCK:
        entry = _entry_locked(str(job_id))
        for text in clean_reasoning:
            if text not in entry["reasoning"]:
                entry["reasoning"].append(text)
        for text in clean_commentary:
            if text not in entry["commentary"]:
                entry["commentary"].append(text)
        combined = [*entry["evidence"], *extra_items]
        combined.sort(key=lambda row: float(row.get("seq") or 0.0))
        entry["evidence"] = combined[:MAX_ITEMS_PER_TRACE]


def _is_safe_regular_file(path: Path) -> bool:
    try:
        for part in (path, *path.parents):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
                return False
        info = path.stat()
        return stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_SOURCE_IMAGE_BYTES
    except OSError:
        return False


def _decode_source_image(source: str | Path) -> tuple[bytes, str] | None:
    if isinstance(source, Path):
        if not _is_safe_regular_file(source):
            return None
        try:
            with source.open("rb") as fh:
                raw = fh.read(MAX_SOURCE_IMAGE_BYTES + 1)
            if not raw or len(raw) > MAX_SOURCE_IMAGE_BYTES:
                return None
            return raw, ""
        except OSError:
            return None
    if isinstance(source, str):
        match = _DATA_IMAGE_RE.match(source.strip())
        if not match:
            return None
        mime = match.group(1).lower()
        b64 = re.sub(r"\s+", "", match.group(2))
        if len(b64) > int(MAX_SOURCE_IMAGE_BYTES * 1.4):
            return None
        try:
            raw = base64.b64decode(b64, validate=True)
        except ValueError:
            return None
        if not raw or len(raw) > MAX_SOURCE_IMAGE_BYTES:
            return None
        return raw, mime
    return None


def _normalize_image_bytes(raw: bytes, hint_mime: str = "") -> dict[str, Any] | None:
    """Validate and resize an image safely for Gemini inlineData transport."""
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:
        if hint_mime in _ALLOWED_WIRE_MIMES and len(raw) <= MAX_GEMINI_SINGLE_IMAGE_BYTES:
            return {
                "mime_type": hint_mime,
                "bytes": raw,
                "width": None,
                "height": None,
                "animated": False,
            }
        return None

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as img:
                fmt = str(img.format or "").upper()
                if fmt not in _ALLOWED_IMAGE_FORMATS:
                    return None
                if img.width * img.height > MAX_IMAGE_PIXELS:
                    return None
                animated = bool(getattr(img, "is_animated", False))
                img.seek(0)
                frame = img.copy()
        frame = ImageOps.exif_transpose(frame)
        width, height = frame.size
        if max(width, height) > MAX_GEMINI_IMAGE_DIM:
            frame.thumbnail((MAX_GEMINI_IMAGE_DIM, MAX_GEMINI_IMAGE_DIM), Image.Resampling.LANCZOS)
            width, height = frame.size
        has_alpha = frame.mode in {"RGBA", "LA"} or (frame.mode == "P" and "transparency" in frame.info)
        out_bytes = b""
        out_mime = "image/jpeg"
        if has_alpha:
            buf = io.BytesIO()
            frame.convert("RGBA").save(buf, format="PNG", optimize=True)
            if len(buf.getvalue()) <= MAX_GEMINI_SINGLE_IMAGE_BYTES:
                out_bytes = buf.getvalue()
                out_mime = "image/png"
            else:
                # Flatten large transparent PNG onto white background as JPEG.
                bg = Image.new("RGB", frame.size, (255, 255, 255))
                rgba = frame.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[3])
                frame = bg
                has_alpha = False
        if not has_alpha:
            rgb = frame.convert("RGB")
            for quality in (85, 72, 58):
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                if len(buf.getvalue()) <= MAX_GEMINI_SINGLE_IMAGE_BYTES:
                    out_bytes = buf.getvalue()
                    out_mime = "image/jpeg"
                    break
        if not out_bytes or len(out_bytes) > MAX_GEMINI_SINGLE_IMAGE_BYTES:
            return None
        return {
            "mime_type": out_mime,
            "bytes": out_bytes,
            "width": width,
            "height": height,
            "animated": animated,
        }
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None


def extract_user_input_images(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract inline images attached to current user messages."""
    found = []
    idx = 0
    for message in messages or ():
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            url = None
            ptype = part.get("type")
            if ptype == "image_url":
                img_obj = part.get("image_url")
                if isinstance(img_obj, dict):
                    url = img_obj.get("url")
                elif isinstance(img_obj, str):
                    url = img_obj
            elif ptype in {"input_image", "image"}:
                url = part.get("image_url") or part.get("url")
            if isinstance(url, str) and url.startswith("data:image/"):
                idx += 1
                found.append({
                    "role": "user_input",
                    "label": f"用户本轮发送或引用的图片 #{idx}",
                    "data_url": url,
                })
    return found


def prepare_gemini_images(
    messages: Iterable[dict[str, Any]],
    attachments: Iterable[dict[str, Any]],
    trace: dict[str, Any] | None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Collect, validate, resize, and deduplicate images for Gemini API inlineData."""
    candidates: list[dict[str, Any]] = []
    # Priority 1: User input / quoted images
    candidates.extend(extract_user_input_images(messages))
    # Priority 2: Final deliverable images generated in this turn
    for att in attachments or ():
        if not isinstance(att, dict):
            continue
        raw_path = att.get("path")
        if not raw_path:
            continue
        path = Path(str(raw_path))
        is_image = att.get("type") == "image" or path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        if is_image:
            candidates.append({
                "role": "generated_deliverable",
                "label": f"本轮最终生成的交付图片（文件名：{path.name}）",
                "path": path,
            })
    # Priority 3: Historical/asset images inspected by Codex tools
    for item in (trace or {}).get("images") or ():
        if isinstance(item, dict) and item.get("data_url"):
            candidates.append(item)

    wire_images: list[dict[str, str]] = []
    manifest: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    total_bytes = 0

    for cand in candidates:
        if len(wire_images) >= MAX_GEMINI_IMAGES:
            break
        source = cand.get("path") if "path" in cand else cand.get("data_url")
        decoded = _decode_source_image(source)
        if decoded is None:
            continue
        raw_bytes, hint_mime = decoded
        raw_hash = hashlib.sha256(raw_bytes).hexdigest()
        if raw_hash in seen_hashes:
            continue
        normalized = _normalize_image_bytes(raw_bytes, hint_mime)
        if normalized is None:
            continue
        norm_bytes = normalized["bytes"]
        norm_hash = hashlib.sha256(norm_bytes).hexdigest()
        if norm_hash in seen_hashes:
            continue
        if total_bytes + len(norm_bytes) > MAX_GEMINI_TOTAL_IMAGE_BYTES:
            continue
        seen_hashes.add(raw_hash)
        seen_hashes.add(norm_hash)
        total_bytes += len(norm_bytes)

        index = len(wire_images) + 1
        label = redact_sensitive_text(cand.get("label") or f"附图 #{index}")
        if normalized.get("animated") and "首帧" not in label:
            label += "（动图首帧）"
        wire_images.append({
            "mime_type": normalized["mime_type"],
            "data": base64.b64encode(norm_bytes).decode("ascii"),
            "label": f"[img_{index}] {label}",
        })
        entry: dict[str, Any] = {
            "id": f"img_{index}",
            "role": str(cand.get("role") or "reference"),
            "label": label,
        }
        if normalized.get("width") and normalized.get("height"):
            entry["size"] = f"{normalized['width']}x{normalized['height']}"
        manifest.append(entry)

    return wire_images, manifest


def _is_high_priority_evidence(item: dict[str, Any]) -> bool:
    kind = str(item.get("kind") or "")
    if kind == "web_search":
        return True
    if kind == "tool":
        tool = str(item.get("tool") or "")
        return tool.startswith(_HIGH_PRIORITY_TOOLS)
    return False


def _strip_internal_fields(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned = []
    for row in evidence:
        item = {k: v for k, v in row.items() if k != "seq"}
        cleaned.append(item)
    return cleaned


def _packet_size(system_instruction: str, packet: dict[str, Any]) -> int:
    return len(system_instruction.encode("utf-8")) + len(json.dumps(packet, ensure_ascii=False).encode("utf-8"))


def _trim_evidence_outputs(evidence: list[dict[str, Any]], *, predicate, limit: int) -> None:
    for item in evidence:
        if not predicate(item):
            continue
        if isinstance(item.get("output"), str):
            item["output"] = truncate_head_tail(item["output"], limit)
        if isinstance(item.get("results"), list):
            for res in item["results"]:
                if isinstance(res, dict):
                    for key in ("snippet", "text", "content"):
                        if isinstance(res.get(key), str):
                            res[key] = truncate_head_tail(res[key], max(300, limit // 4))


def pack_handoff_packet(
    packet: dict[str, Any],
    *,
    system_instruction: str,
    trace: dict[str, Any] | None,
    byte_budget: int,
) -> dict[str, Any]:
    """Attach trace reasoning and raw evidence to packet, progressively trimming to stay within budget."""
    packed = copy.deepcopy(packet)
    if not trace:
        return packed

    thinking = [t for t in (trace.get("reasoning") or ()) if isinstance(t, str) and t.strip()]
    commentary = [c for c in (trace.get("commentary") or ()) if isinstance(c, str) and c.strip()]
    evidence = _strip_internal_fields(list(trace.get("evidence") or ()))

    if thinking or commentary:
        reasoning_block: dict[str, Any] = {}
        if thinking:
            reasoning_block["thinking"] = thinking
        if commentary:
            reasoning_block["commentary"] = commentary
        packed["execution_reasoning"] = reasoning_block
    if evidence:
        packed["execution_evidence"] = evidence

    if _packet_size(system_instruction, packed) <= byte_budget:
        return packed

    # Step 1: Trim failed / noisy tool calls aggressively first.
    if "execution_evidence" in packed:
        _trim_evidence_outputs(packed["execution_evidence"], predicate=lambda x: not x.get("ok", True), limit=1500)
        if _packet_size(system_instruction, packed) <= byte_budget:
            return packed

        # Step 2: Shrink lower-priority evidence (commands, mcp, misc tools).
        for limit in (10000, 4000, 1500):
            _trim_evidence_outputs(
                packed["execution_evidence"],
                predicate=lambda x: not _is_high_priority_evidence(x),
                limit=limit,
            )
            if _packet_size(system_instruction, packed) <= byte_budget:
                return packed

        # Step 3: Shrink high-priority research evidence (history, browser, web_search, news).
        for limit in (32000, 16000, 8000, 4000):
            _trim_evidence_outputs(
                packed["execution_evidence"],
                predicate=_is_high_priority_evidence,
                limit=limit,
            )
            if _packet_size(system_instruction, packed) <= byte_budget:
                return packed

    # Step 4: Compact reasoning while keeping the latest synthesis steps.
    if "execution_reasoning" in packed:
        for cap in (4000, 1500):
            rb = packed["execution_reasoning"]
            if "thinking" in rb:
                rb["thinking"] = [truncate_head_tail(t, cap) for t in rb["thinking"][-4:]]
            if "commentary" in rb:
                rb["commentary"] = [truncate_head_tail(c, cap // 2) for c in rb["commentary"][-4:]]
            if _packet_size(system_instruction, packed) <= byte_budget:
                return packed

    # Step 5: Drop oldest evidence entries, preserving the most recent discoveries.
    if "execution_evidence" in packed:
        omitted = 0
        while packed["execution_evidence"] and _packet_size(system_instruction, packed) > byte_budget:
            packed["execution_evidence"].pop(0)
            omitted += 1
        if omitted:
            packed["execution_evidence"].insert(0, {"kind": "truncated", "omitted_entries": omitted})
        if not packed["execution_evidence"] or (
            len(packed["execution_evidence"]) == 1 and packed["execution_evidence"][0].get("kind") == "truncated"
        ):
            packed.pop("execution_evidence", None)
        if _packet_size(system_instruction, packed) <= byte_budget:
            return packed

    # Step 6: Last resort before touching core conversation/execution: drop reasoning.
    packed.pop("execution_reasoning", None)
    return packed
