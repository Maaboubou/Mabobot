"""
Weekly 周报插件
- 每周定时读取开启 Weekly#push 的群过去 7 天聊天记录
- 由 Codex 先做多页周报规划，再由主线程逐页生成 4:3 图片
- 将每页图片压缩合并为多页 PDF，并推送 PDF 文件
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import pytz
from PIL import Image, JpegImagePlugin  # noqa: F401 - registers JPEG PDF encoder

from app.core.event_bus import Event, EventType
from app.services.codex_profile_service import get_codex_runtime_registry
from app.utils.plugin_config import get_config

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


class WeeklyGenerationError(RuntimeError):
    """周报生成失败时抛出的业务异常。"""


class WeeklyPlugin:
    def __init__(self, context):
        self.context = context
        self.log_dir = Path("data/chat_logs")
        migration_notes = context.storage.migrate_legacy_directory(
            Path("data/weekly_reports"), storage_class="generated", relative="reports"
        )
        self.output_root = context.storage.generated_root / "reports"
        self.state_path = context.storage.persistent_path("weekly_state.json")
        migrated_state = self.output_root / "weekly_state.json"
        if migrated_state.exists() and not self.state_path.exists():
            os.replace(migrated_state, self.state_path)
            migration_notes.append(f"{migrated_state} -> {self.state_path}")
        # 任务可能跨越插件热重载继续运行。临时目录会在运行时上下文关闭时被
        # 自动清理，锁文件放在那里会让新插件实例误以为没有任务在执行。
        # machine_bound 存储不会随热重载清空，同时也不会进入可迁移备份。
        self.task_lock_path = context.storage.machine_bound_path("weekly_task.lock")
        self.output_root.mkdir(parents=True, exist_ok=True)
        if migration_notes:
            context.audit.record(
                "storage_migration",
                summary="Weekly 已迁移到插件标准存储目录",
                details={"moved_files": len(migration_notes)},
            )
        logger.info("🗞️ Weekly 插件初始化完成")

    def handle_text(self, event: Event):
        return _handle_admin_text(event)


plugin: Optional[WeeklyPlugin] = None
_scheduler_started = False
_scheduler_lock = threading.Lock()
_scheduler_thread = None
_execution_lock = threading.Lock()
_state_lock = threading.Lock()


def _cfg_str(key: str, default: str) -> str:
    value = get_config(key, default, plugin_name="Weekly")
    return str(value if value is not None else default).strip()


def _editor_name() -> str:
    return _cfg_str("WEEKLY_EDITOR_NAME", "微信助手") or "微信助手"


def _cfg_int(key: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        value = int(get_config(key, default, plugin_name="Weekly"))
    except Exception:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _cfg_bool(key: str, default: bool) -> bool:
    value = get_config(key, default, plugin_name="Weekly")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on", "y"}:
            return True
        if normalized in {"0", "false", "no", "off", "n"}:
            return False
    return default


def _parse_hhmm(value: str) -> tuple[int, int]:
    try:
        parts = (value or "09:00").strip().split(":")
        hh = int(parts[0])
        mm = int(parts[1]) if len(parts) > 1 else 0
        return max(0, min(23, hh)), max(0, min(59, mm))
    except Exception:
        return 9, 0


def _parse_weekday(value: str) -> int:
    text = str(value or "MON").strip().upper()
    aliases = {
        "MON": 0,
        "MONDAY": 0,
        "周一": 0,
        "TUE": 1,
        "TUESDAY": 1,
        "周二": 1,
        "WED": 2,
        "WEDNESDAY": 2,
        "周三": 2,
        "THU": 3,
        "THURSDAY": 3,
        "周四": 3,
        "FRI": 4,
        "FRIDAY": 4,
        "周五": 4,
        "SAT": 5,
        "SATURDAY": 5,
        "周六": 5,
        "SUN": 6,
        "SUNDAY": 6,
        "周日": 6,
        "周天": 6,
    }
    if text in aliases:
        return aliases[text]
    try:
        number = int(text)
        if 1 <= number <= 7:
            return number - 1
        if 0 <= number <= 6:
            return number
    except Exception:
        pass
    return 0


def _seconds_until_beijing_weekly(target_weekday: int, target_hh: int, target_mm: int) -> float:
    target = _next_beijing_weekly_run(target_weekday, target_hh, target_mm)
    now_bj = datetime.now(pytz.timezone("Asia/Shanghai"))
    return (target - now_bj).total_seconds()


def _next_beijing_weekly_run(target_weekday: int, target_hh: int, target_mm: int) -> datetime:
    tz = pytz.timezone("Asia/Shanghai")
    now_bj = datetime.now(tz)
    days_ahead = (target_weekday - now_bj.weekday()) % 7
    target = (now_bj + timedelta(days=days_ahead)).replace(
        hour=target_hh,
        minute=target_mm,
        second=0,
        microsecond=0,
    )
    if target <= now_bj:
        target += timedelta(days=7)
    return target


def _safe_filename(value: str) -> str:
    text = re.sub(r'[\\/:*?"<>|\r\n]+', "_", value or "").strip(" ._")
    return text[:80] or "chat"


def _get_push_enabled_chats() -> Set[str]:
    try:
        from app.models.base import SessionLocal
        from app.models.user_permission import WeChatUser

        db = SessionLocal()
        try:
            users = db.query(WeChatUser).all()
            enabled: Set[str] = set()
            for user in users:
                try:
                    plugin_keys = {p.plugin_name for p in user.permissions}
                    if "Weekly#push" in plugin_keys:
                        if user.chat_name:
                            enabled.add(user.chat_name)
                        continue
                    for key in plugin_keys:
                        if key.rsplit("/", 1)[-1] == "Weekly#push" and user.chat_name:
                            enabled.add(user.chat_name)
                            break
                except Exception:
                    continue
            return enabled
        finally:
            db.close()
    except Exception as e:
        logger.error("🗞️ Weekly: 获取启用列表失败: %s", e, exc_info=True)
        return set()


_PLACEHOLDER_VALUES = {
    "[图片]",
    "[表情]",
    "[视频]",
    "[语音]",
    "[文件]",
}


def _is_placeholder_content(content: str) -> bool:
    text = (content or "").strip()
    if not text:
        return True
    if text in _PLACEHOLDER_VALUES:
        return True
    return bool(re.fullmatch(r"(?:\[[^\]]+\]\s*)+", text))


def _extract_last_7d_logs(chat_name: str) -> tuple[list[dict[str, str]], dict[str, Any]]:
    log_path = Path("data/chat_logs") / f"{chat_name}.jsonl"
    if not log_path.exists():
        return [], {"reason": "log_not_found", "path": str(log_path)}

    tz = pytz.timezone("Asia/Shanghai")
    end_time = datetime.now(tz).replace(tzinfo=None)
    start_time = end_time - timedelta(days=7)

    excluded: Dict[str, int] = {}
    records: list[dict[str, str]] = []
    raw_count = 0
    unique_senders: set[str] = set()

    with log_path.open("r", encoding="utf-8") as f:
        for line in f:
            try:
                item = json.loads(line)
                log_time = datetime.strptime(str(item.get("time")), "%Y-%m-%d %H:%M:%S")
            except Exception:
                excluded["parse_error"] = excluded.get("parse_error", 0) + 1
                continue
            if not (start_time <= log_time <= end_time):
                continue
            raw_count += 1
            sender = str(item.get("sender") or "未知").strip()
            content = str(item.get("content") or "").strip()
            if sender == "OCR":
                excluded["OCR"] = excluded.get("OCR", 0) + 1
                continue
            if sender == "链接摘要":
                excluded["链接摘要"] = excluded.get("链接摘要", 0) + 1
                continue
            if _is_placeholder_content(content):
                excluded["placeholder"] = excluded.get("placeholder", 0) + 1
                continue
            unique_senders.add(sender)
            records.append(
                {
                    "time": log_time.strftime("%Y-%m-%d %H:%M:%S"),
                    "sender": sender,
                    "content": content,
                }
            )

    meta = {
        "start_time": start_time.strftime("%Y-%m-%d %H:%M:%S"),
        "end_time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
        "raw_count": raw_count,
        "kept_count": len(records),
        "unique_senders": len(unique_senders),
        "excluded": excluded,
    }
    return records, meta


_REACTION_MARKERS = (
    "哈哈",
    "笑死",
    "卧槽",
    "绷不住",
    "离谱",
    "牛逼",
    "绝了",
    "好笑",
    "太狠",
    "逆天",
    "666",
    "乐了",
)


def _load_chat_persona(chat_name: str) -> dict[str, str] | None:
    """加载该群聊绑定的 Bot 人设提示词；未绑定或异常时返回 None。"""
    normalized = str(chat_name or "").strip()
    if not normalized:
        return None
    try:
        from app.models.base import SessionLocal
        from app.models.chatbot_role import ChatBotRole, UserChatBotRole
        from app.models.user_permission import WeChatUser

        with SessionLocal() as db:
            user = db.query(WeChatUser).filter_by(chat_name=normalized).first()
            if user is None:
                return None
            binding = db.query(UserChatBotRole).filter_by(user_id=user.id).first()
            if binding is None:
                return None
            role = db.query(ChatBotRole).filter_by(id=binding.role_id).first()
            if role is None:
                return None
            prompt = str(getattr(role, "prompt", "") or "").strip()
            if not prompt:
                return None
            return {
                "name": str(getattr(role, "name", "") or "").strip(),
                "display_name": str(getattr(role, "display_name", "") or "").strip(),
                "prompt": prompt,
            }
    except Exception as exc:
        logger.debug("🗞️ Weekly: 加载群聊人设失败 chat=%s error=%s", chat_name, exc)
        return None


def _load_chat_avatars(chat_name: str) -> dict[str, Path]:
    """读取群聊工作区中已缓存的群友头像目录，返回 {sender: Path}。"""
    normalized = str(chat_name or "").strip()
    if not normalized:
        return {}
    try:
        from app.services.chat_avatar_service import get_chat_avatar_service
        from app.services.codex_access_service import _is_link_like

        avatars_dir = get_chat_avatar_service().resolve_chat_avatars_dir(normalized)
        if avatars_dir is None or _is_link_like(avatars_dir) or not avatars_dir.is_dir():
            return {}
        index_path = avatars_dir / "index.json"
        if _is_link_like(index_path) or not index_path.is_file():
            return {}
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("🗞️ Weekly: 加载群友头像索引失败 chat=%s error=%s", chat_name, exc)
        return {}

    raw_avatars = payload.get("avatars") if isinstance(payload, dict) else None
    if not isinstance(raw_avatars, dict):
        return {}

    catalog: dict[str, Path] = {}
    for key, entry in raw_avatars.items():
        if not isinstance(entry, dict):
            continue
        sender = str(entry.get("sender") or key or "").strip()
        rel_file = str(entry.get("file") or "").strip()
        if not sender or not rel_file:
            continue
        if Path(rel_file).name != rel_file or "/" in rel_file or "\\" in rel_file or rel_file in {".", ".."}:
            continue
        file_path = avatars_dir / rel_file
        if _is_link_like(file_path) or not file_path.is_file():
            continue
        catalog[sender] = file_path
    return catalog


def _load_avatar_png_bytes(path: Path, *, min_size: int = 256) -> bytes | None:
    """安全读取头像图片并在过小时平滑放大为高清 PNG 字节。"""
    try:
        from app.services.codex_access_service import _is_link_like
    except Exception:
        def _is_link_like(target: Path) -> bool:  # type: ignore[misc]
            return target.is_symlink()

    try:
        if path.is_symlink() or _is_link_like(path) or not path.is_file():
            return None
        with Image.open(path) as im:
            converted = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            width, height = converted.size
            if min(width, height) < min_size:
                converted = converted.resize((min_size, min_size), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            converted.save(buf, format="PNG")
            return buf.getvalue()
    except Exception as exc:
        logger.warning("🗞️ Weekly: 读取头像图片失败 path=%s error=%s", path, exc)
        return None


def _load_avatar_data_uri(path: Path) -> str | None:
    data = _load_avatar_png_bytes(path)
    if not data:
        return None
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _resolve_page_avatar_inputs(
    page: dict[str, Any],
    avatar_catalog: dict[str, Path],
    *,
    max_avatars: int = 4,
) -> tuple[list[str], list[Any]]:
    """根据 page.avatar_refs 解析出存在的头像 ImageInput 列表（最多 max_avatars 张）。"""
    raw_refs = page.get("avatar_refs")
    if not isinstance(raw_refs, list) or not avatar_catalog:
        return [], []

    candidates: list[str] = []
    seen: set[str] = set()
    for item in raw_refs:
        sender = str(item or "").strip()
        if not sender or sender in seen or sender not in avatar_catalog:
            continue
        seen.add(sender)
        candidates.append(sender)
        if len(candidates) >= max_avatars:
            break

    if not candidates:
        return [], []

    from app.services.image_generation_service import ImageInput

    resolved_senders: list[str] = []
    image_inputs: list[ImageInput] = []
    for sender in candidates:
        png_bytes = _load_avatar_png_bytes(avatar_catalog[sender])
        if not png_bytes:
            continue
        try:
            image_input = ImageInput.from_bytes(png_bytes, name=f"avatar_{len(image_inputs) + 1}.png")
        except Exception as exc:
            logger.warning("🗞️ Weekly: 构造头像参考图失败 sender=%s error=%s", sender, exc)
            continue
        resolved_senders.append(sender)
        image_inputs.append(image_input)
    return resolved_senders, image_inputs


def _format_record_line(item: dict[str, str]) -> str:
    content = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()
    if len(content) > 500:
        content = content[:500] + "..."
    return f"{item.get('time', '')} | {item.get('sender', '未知')} | {content}"


def _record_day_key(item: dict[str, str]) -> str:
    raw_time = str(item.get("time") or "").strip()
    if len(raw_time) >= 10 and raw_time[4:5] == "-" and raw_time[7:8] == "-":
        return raw_time[:10]
    return "unknown"


def _analyze_weekly_signals(records: list[dict[str, str]]) -> dict[str, Any]:
    """扫描全周 15 分钟窗口能量与每天活跃分布，定位不被截断漏掉的高潮时段。"""
    daily_counts: dict[str, int] = {}
    buckets: dict[str, dict[str, Any]] = {}

    for idx, item in enumerate(records):
        time_str = str(item.get("time") or "").strip()
        sender = str(item.get("sender") or "未知").strip()
        content = str(item.get("content") or "").strip()
        day_key = _record_day_key(item)
        daily_counts[day_key] = daily_counts.get(day_key, 0) + 1

        bucket_key = time_str[:16]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(time_str, fmt)
                minute_slot = (dt.minute // 15) * 15
                bucket_key = dt.strftime(f"%Y-%m-%d %H:{minute_slot:02d}")
                break
            except Exception:
                continue

        bucket = buckets.get(bucket_key)
        if bucket is None:
            bucket = {
                "bucket_key": bucket_key,
                "day": day_key,
                "start_time": time_str,
                "end_time": time_str,
                "indices": [],
                "senders": Counter(),
                "quote_replies": 0,
                "reaction_hits": 0,
                "samples": [],
            }
            buckets[bucket_key] = bucket

        bucket["end_time"] = time_str
        bucket["indices"].append(idx)
        bucket["senders"][sender] += 1
        if "「" in content or "- - - - - - - - - - - - - - -" in content:
            bucket["quote_replies"] += 1
        if any(marker in content for marker in _REACTION_MARKERS):
            bucket["reaction_hits"] += 1
        if len(bucket["samples"]) < 4:
            clean_snippet = re.sub(r"\s+", " ", content).strip()
            if clean_snippet:
                if len(clean_snippet) > 65:
                    clean_snippet = clean_snippet[:65] + "…"
                bucket["samples"].append(f"{sender}: {clean_snippet}")

    scored_buckets: list[dict[str, Any]] = []
    for bucket in buckets.values():
        msg_count = len(bucket["indices"])
        unique_senders = len(bucket["senders"])
        score = (
            msg_count * (1.0 + 0.35 * unique_senders)
            + 1.5 * bucket["quote_replies"]
            + 1.0 * bucket["reaction_hits"]
        )
        scored_buckets.append({
            "bucket_key": bucket["bucket_key"],
            "day": bucket["day"],
            "start_time": bucket["start_time"],
            "end_time": bucket["end_time"],
            "msg_count": msg_count,
            "unique_senders": unique_senders,
            "top_senders": [name for name, _ in bucket["senders"].most_common(4)],
            "record_indices": bucket["indices"],
            "samples": bucket["samples"][:3],
            "score": round(score, 2),
        })

    # 先保底选出每个活跃日最炸裂的 1 个窗口，避免周末/后半周高潮被前半周盖住
    selected_by_key: dict[str, dict[str, Any]] = {}
    day_best: dict[str, dict[str, Any]] = {}
    for entry in scored_buckets:
        prev = day_best.get(entry["day"])
        if prev is None or entry["score"] > prev["score"]:
            day_best[entry["day"]] = entry

    max_windows = 12
    for day in daily_counts:
        best = day_best.get(day)
        if best is not None and len(selected_by_key) < max_windows:
            selected_by_key[best["bucket_key"]] = best

    for entry in sorted(scored_buckets, key=lambda item: (-item["score"], item["bucket_key"])):
        if len(selected_by_key) >= max_windows:
            break
        selected_by_key.setdefault(entry["bucket_key"], entry)

    top_windows = sorted(selected_by_key.values(), key=lambda item: item["bucket_key"])
    return {
        "daily_counts": daily_counts,
        "top_windows": top_windows,
        "summary": {
            "total_records": len(records),
            "active_days": len(daily_counts),
            "top_window_count": len(top_windows),
        },
    }


def _format_signal_radar(signals: dict[str, Any]) -> str:
    daily_counts = signals.get("daily_counts") or {}
    top_windows = signals.get("top_windows") or []
    if not daily_counts:
        return ""

    parts = [
        "每日活跃度分布："
        + " / ".join(f"{day}({cnt}条)" for day, cnt in daily_counts.items())
    ]
    if top_windows:
        parts.append("高能热区（按时间先后，覆盖全部活跃日）：")
        for idx, win in enumerate(top_windows, start=1):
            senders_text = "、".join(win.get("top_senders") or [])
            samples_text = " ｜ ".join(win.get("samples") or [])
            line = (
                f"{idx}. {win.get('start_time')}~{str(win.get('end_time') or '')[-8:]} "
                f"[{win.get('msg_count')}条/{win.get('unique_senders')}人 · {senders_text}]"
            )
            if samples_text:
                line += f" 片段：{samples_text}"
            parts.append(line)

    radar = "\n".join(parts)
    if len(radar) > 2800:
        radar = radar[:2780].rstrip() + "\n..."
    return radar


def _dyadic_sample_order(length: int) -> list[int]:
    """按二等分均匀步长返回 [0..length-1] 的索引，使任意配额都能全天均匀覆盖。"""
    if length <= 0:
        return []
    order: list[int] = []
    queue: list[tuple[int, int]] = [(0, length - 1)]
    while queue:
        next_queue: list[tuple[int, int]] = []
        for lo, hi in queue:
            if lo > hi:
                continue
            mid = (lo + hi) // 2
            order.append(mid)
            if lo <= mid - 1:
                next_queue.append((lo, mid - 1))
            if mid + 1 <= hi:
                next_queue.append((mid + 1, hi))
        queue = next_queue
    return order


def _select_records_for_budget(
    records: list[dict[str, str]],
    max_chars: int,
) -> tuple[list[tuple[int, dict[str, str]]], dict[str, Any]]:
    """超预算时优先完整保留每天高能热区并按天均匀采样，绝不硬砍周末尾部。"""
    if not records:
        return [], {"truncated": False, "raw": 0, "kept": 0, "dropped": 0, "days_covered": 0}

    lines = [_format_record_line(item) for item in records]
    total_chars = sum(len(line) + 1 for line in lines)
    all_days = {_record_day_key(item) for item in records}
    if total_chars <= max_chars:
        return list(enumerate(records)), {
            "truncated": False,
            "raw": len(records),
            "kept": len(records),
            "dropped": 0,
            "days_covered": len(all_days),
        }

    reserve = min(2000, max(200, int(max_chars * 0.05)))
    char_budget = max(500, max_chars - reserve)
    selected: set[int] = set()
    used_chars = 0

    def _try_add(idx: int, limit: int) -> bool:
        nonlocal used_chars
        if idx in selected:
            return True
        cost = len(lines[idx]) + 1
        if used_chars + cost > limit:
            return False
        selected.add(idx)
        used_chars += cost
        return True

    # Phase A: 先保留高能热区窗口（向前后各扩 2 条保留上下文），按每日最强窗口轮流优先
    burst_budget = max(300, int(char_budget * 0.55))
    signals = _analyze_weekly_signals(records)
    top_windows = list(signals.get("top_windows") or [])
    by_day_windows: dict[str, list[dict[str, Any]]] = {}
    for win in sorted(top_windows, key=lambda item: (-float(item.get("score") or 0), item["bucket_key"])):
        by_day_windows.setdefault(str(win.get("day") or "unknown"), []).append(win)

    prioritized_windows: list[dict[str, Any]] = []
    day_queues = [list(wins) for wins in by_day_windows.values()]
    while any(day_queues):
        for q in day_queues:
            if q:
                prioritized_windows.append(q.pop(0))

    for win in prioritized_windows:
        if used_chars >= burst_budget:
            break
        indices = list(win.get("record_indices") or [])
        if not indices:
            continue
        start_idx = max(0, min(indices) - 2)
        end_idx = min(len(records) - 1, max(indices) + 2)
        for idx in range(start_idx, end_idx + 1):
            if not _try_add(idx, burst_budget):
                break

    # Phase B: 剩余预算按天均匀采样（安静天数拿满后自动把余量分给热闹天数）
    day_buckets: dict[str, list[int]] = {}
    for idx, item in enumerate(records):
        if idx not in selected:
            day_buckets.setdefault(_record_day_key(item), []).append(idx)

    day_streams: list[list[int]] = []
    for day in sorted(day_buckets.keys()):
        raw_indices = day_buckets[day]
        order = _dyadic_sample_order(len(raw_indices))
        day_streams.append([raw_indices[pos] for pos in order])

    stream_offsets = [0] * len(day_streams)
    while used_chars < char_budget:
        progressed = False
        for s_idx, stream in enumerate(day_streams):
            while stream_offsets[s_idx] < len(stream):
                candidate = stream[stream_offsets[s_idx]]
                stream_offsets[s_idx] += 1
                if candidate in selected:
                    continue
                if _try_add(candidate, char_budget):
                    progressed = True
                    break
        if not progressed:
            break

    if not selected:
        for idx in range(len(records)):
            if _try_add(idx, max_chars):
                break
        if not selected:
            selected.add(0)

    ordered = sorted(selected)
    days_covered = len({_record_day_key(records[idx]) for idx in ordered})
    return [(idx, records[idx]) for idx in ordered], {
        "truncated": True,
        "raw": len(records),
        "kept": len(ordered),
        "dropped": len(records) - len(ordered),
        "days_covered": days_covered,
    }


def _format_logs_for_codex(records: list[dict[str, str]], max_chars: int) -> str:
    chosen, stats = _select_records_for_budget(records, max_chars)
    if not stats.get("truncated"):
        return "\n".join(_format_record_line(item) for _, item in chosen)

    lines: list[str] = []
    prev_idx = -1
    for idx, item in chosen:
        skipped = idx - prev_idx - 1
        if prev_idx >= 0 and skipped >= 5:
            lines.append(f"[... 略去 {skipped} 条常规闲聊 ...]")
        lines.append(_format_record_line(item))
        prev_idx = idx
    lines.append(
        f"[系统智能精选说明] 原始 {stats['raw']} 条超出 WEEKLY_MAX_LOG_CHARS 限制，"
        f"已完整保留本周高能爆发时段并按天均衡采样，保留 {stats['kept']} 条覆盖全部 {stats['days_covered']} 天。"
    )
    return "\n".join(lines)


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"chats": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("chats", {})
            return data
    except Exception as e:
        logger.warning("🗞️ Weekly: 读取期数状态失败，将使用默认状态: %s", e)
    return {"chats": {}}


def _save_state(state_path: Path, data: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(state_path)


def _next_issue_for_chat(state_path: Path, chat_name: str) -> int:
    with _state_lock:
        state = _load_state(state_path)
        chat_state = state.get("chats", {}).get(chat_name)
        initial_issue = _cfg_int("WEEKLY_INITIAL_ISSUE", 1, minimum=1)
        if isinstance(chat_state, dict) and isinstance(chat_state.get("last_issue"), int):
            return int(chat_state["last_issue"]) + 1
        return initial_issue


def _load_recent_styles(state_path: Path, chat_name: str, limit: int = 3) -> list[dict[str, Any]]:
    with _state_lock:
        state = _load_state(state_path)
    chat_state = (state.get("chats") or {}).get(chat_name)
    if not isinstance(chat_state, dict):
        return []
    raw_styles = chat_state.get("recent_styles")
    if not isinstance(raw_styles, list):
        return []
    items = [entry for entry in raw_styles if isinstance(entry, dict) and entry.get("visual_style")]
    return items[-max(1, limit):]


def _extract_plan_style_summary(pdf_path: Path, issue: int) -> tuple[str, str]:
    candidates: list[Path] = []
    direct = pdf_path.parent / "weekly_page_plan.json"
    if direct.is_file():
        candidates.append(direct)
    else:
        matched = sorted(
            pdf_path.parent.glob(f"issue_{issue:04d}_*/weekly_page_plan.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        candidates.extend(matched)

    for plan_file in candidates:
        try:
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(plan, dict):
            continue
        title = str(plan.get("title") or "").strip()
        concept = plan.get("editorial_concept") or {}
        visual_style = str((concept.get("visual_style") if isinstance(concept, dict) else "") or "").strip()
        if title or visual_style:
            return title, visual_style
    return "", ""


def _mark_issue_success(
    state_path: Path,
    chat_name: str,
    issue: int,
    pdf_path: Path,
    *,
    visual_style: str = "",
    title: str = "",
) -> None:
    if not visual_style and not title:
        extracted_title, extracted_style = _extract_plan_style_summary(pdf_path, issue)
        title = extracted_title
        visual_style = extracted_style

    with _state_lock:
        state = _load_state(state_path)
        chats = state.setdefault("chats", {})
        prev_entry = chats.get(chat_name)
        recent_styles: list[dict[str, Any]] = []
        if isinstance(prev_entry, dict) and isinstance(prev_entry.get("recent_styles"), list):
            recent_styles = [
                item for item in prev_entry["recent_styles"]
                if isinstance(item, dict) and item.get("visual_style")
            ]
        if visual_style:
            recent_styles = [item for item in recent_styles if item.get("issue") != issue]
            recent_styles.append({
                "issue": issue,
                "title": title,
                "visual_style": visual_style,
            })
            recent_styles = recent_styles[-5:]

        chat_payload: dict[str, Any] = {
            "last_issue": issue,
            "last_pdf": str(pdf_path),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if recent_styles:
            chat_payload["recent_styles"] = recent_styles
        chats[chat_name] = chat_payload
        failures = state.get("failures")
        if isinstance(failures, dict):
            failures.pop(chat_name, None)
        _save_state(state_path, state)


def _record_weekly_failure(
    state_path: Path,
    chat_name: str,
    issue: int,
    stage: str,
    error: str,
    run_dir: str | None = None,
    triggered_by: str = "schedule",
) -> dict[str, Any]:
    failure = {
        "issue": issue,
        "stage": stage,
        "error": error[:2000],
        "run_dir": run_dir or "",
        "triggered_by": triggered_by,
        "failed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _state_lock:
        state = _load_state(state_path)
        failures = state.setdefault("failures", {})
        failures[chat_name] = failure
        _save_state(state_path, state)
    return failure


def _load_failures(state_path: Path) -> dict[str, dict[str, Any]]:
    with _state_lock:
        state = _load_state(state_path)
        failures = state.get("failures")
        if not isinstance(failures, dict):
            return {}
        return {
            str(chat_name): failure
            for chat_name, failure in failures.items()
            if isinstance(failure, dict)
        }


def _latest_failure_chat(state_path: Path) -> str | None:
    failures = _load_failures(state_path)
    if not failures:
        return None
    return max(
        failures.items(),
        key=lambda item: str(item[1].get("failed_at") or ""),
    )[0]


def _scheduler_run_key_text(run_key: tuple[str, int, int, int]) -> str:
    date_text, weekday, hh, mm = run_key
    return f"{date_text}|{weekday}|{hh:02d}:{mm:02d}"


def _has_scheduler_run(state_path: Path, run_key: tuple[str, int, int, int]) -> bool:
    with _state_lock:
        state = _load_state(state_path)
        runs = state.get("scheduler_runs")
        return isinstance(runs, dict) and _scheduler_run_key_text(run_key) in runs


def _claim_scheduler_run(state_path: Path, run_key: tuple[str, int, int, int]) -> bool:
    """在提交托管任务前登记本次调度，避免等待任务结束期间重复提交。"""

    with _state_lock:
        state = _load_state(state_path)
        runs = state.setdefault("scheduler_runs", {})
        key = _scheduler_run_key_text(run_key)
        if key in runs:
            return False
        runs[key] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if len(runs) > 50:
            for old_key in sorted(runs.keys())[:-50]:
                runs.pop(old_key, None)
        _save_state(state_path, state)
        return True


def _acquire_task_file_lock(lock_path: Path) -> bool:
    stale_seconds = _cfg_int("WEEKLY_TASK_LOCK_STALE_SECONDS", 7200, minimum=600)
    now = time.time()
    try:
        if lock_path.exists():
            try:
                payload = json.loads(lock_path.read_text(encoding="utf-8"))
                started_at = float(payload.get("started_at") or 0)
            except Exception:
                started_at = 0
            age = now - started_at if started_at else stale_seconds + 1
            if age < stale_seconds:
                logger.warning(
                    "🗞️ Weekly: 检测到已有任务锁，跳过本次执行 lock=%s age=%.1fs stale_seconds=%s",
                    lock_path,
                    age,
                    stale_seconds,
                )
                return False
            logger.warning("🗞️ Weekly: 清理过期任务锁 lock=%s age=%.1fs", lock_path, age)
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass

        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "pid": os.getpid(),
                    "started_at": now,
                    "started_at_text": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
        return True
    except FileExistsError:
        logger.warning("🗞️ Weekly: 任务锁竞争失败，跳过本次执行 lock=%s", lock_path)
        return False
    except Exception as e:
        logger.error("🗞️ Weekly: 创建任务锁失败 lock=%s error=%s", lock_path, e, exc_info=True)
        return False


def _release_task_file_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink()
        logger.info("🗞️ Weekly: 已释放任务锁 lock=%s", lock_path)
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("🗞️ Weekly: 释放任务锁失败 lock=%s error=%s", lock_path, e, exc_info=True)


def _build_plan_prompt(
    chat_name: str,
    issue: int,
    page_count: int,
    meta: dict[str, Any],
    logs_text: str,
    *,
    persona: dict[str, str] | None = None,
    available_avatars: list[str] | None = None,
    signal_radar: str = "",
    recent_styles: list[dict[str, Any]] | None = None,
) -> str:
    issue_label = f"第{issue}期"
    editor_name = _editor_name()
    now_bj = datetime.now(pytz.timezone("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S %Z")
    persona_name = (persona or {}).get("display_name") or editor_name

    sections: list[str] = []
    if persona and persona.get("prompt"):
        persona_prompt = str(persona["prompt"]).strip()
        if len(persona_prompt) > 1800:
            persona_prompt = persona_prompt[:1800].rstrip() + "…"
        sections.append(
            f"""【本群主编人设与语气基线（{persona_name}）】
下面是本群日常使用的角色人设。请用这个角色对熟人的了解度、幽默感、吐槽节奏和语气来主编本期杂志；但禁止编造不存在的聊天事件、禁止恶意人身攻击、严禁碰触国内敏感政治红线：
{persona_prompt}"""
        )

    if signal_radar:
        sections.append(
            f"""【本周高能热区雷达（覆盖全部 7 天，避免漏掉后半周高潮）】
{signal_radar}"""
        )

    if recent_styles:
        style_lines = [
            f"- 第{item.get('issue')}期《{item.get('title') or ''}》：{item.get('visual_style')}"
            for item in recent_styles
            if item.get("visual_style")
        ]
        if style_lines:
            sections.append(
                "【往期已用风格（本期请主动换一种明显不同的视觉风格与版式，严禁千篇一律）】\n"
                + "\n".join(style_lines)
            )

    clean_avatars = [str(name).strip() for name in (available_avatars or []) if str(name).strip()]
    if clean_avatars:
        sections.append(
            f"""【已缓存的群友头像参考库（支持多图传入生图模型）】
当前可用的群友头像名单：{json.dumps(clean_avatars, ensure_ascii=False)}
使用规则（avatar_refs）：
- 每页可在 `avatar_refs` 中填写 0~4 个上列精确群友名，仅当把该群友的真实头像特征/形象融进该页画面能明显增强笑点、人物辨识度或戏剧感时才传；不需要每一页都用。
- 禁止把参考头像直接糊成生硬方框贴图！必须在 `image_prompt` 里明确写出各参考图（如“参考头像对应群友A、B”）如何被自然重绘或融合进本期画风（例如漫画角色造型/复古版画/街机立绘/微缩头像徽章/通缉令肖像等）。
- 严格禁止填写名单之外的名字。"""
        )
    else:
        sections.append("【头像参考】当前无可用本地头像缓存，所有页面的 `avatar_refs` 留空数组 `[]` 即可。")

    extra_context_block = ("\n\n" + "\n\n".join(sections) + "\n") if sections else "\n"

    return f"""
你是{editor_name}，现在要为群聊「{chat_name}」主编一期只属于这 7 天的群聊杂志。

它不是工作周报、会议纪要、AI 流水账摘要，更不是端着文艺腔掉书袋的散文集。你要从真实聊天里打捞本周最有梗、最有火药味、最离谱、最反转、最能让人会心一笑或拍案叫绝的名场面，编成一期群友一打开就想截屏发群里继续调侃的专属特刊。
最终会生成固定 {page_count} 张横版 4:3 纯图像生成成品，然后每张直接拼成 PDF 的一页（不经过 HTML/CSS 拼接，全页构图和文字一次生图完成）。
当前北京时间：{now_bj}。如果页面中出现年份、日期、统计周期或“本周/今年”的判断，必须以这个当前时间和下面的统计周期为准；不要沿用旧年份、旧截图或历史 run 的日期。

你不是在直接生成图片，而是在担任总编、猛料侦探、视觉艺术总监与分镜导演。
{extra_context_block}
先在内部完成选题判断，不要输出分析过程：
1. 扫完高能雷达和全周 7 天聊天记录，绝不能只抓前半周或消息最多的一天，周末压轴大戏和深夜反转同样重要。
2. 允许“一条硬核主线 + 2~3 条野味支线 + 零星神级回旋镖/冷吐槽”，不强求把毫无关系的所有碎聊硬揉进同一句文艺主旨。
3. 识别真正的喜剧锚点：前后打脸/回旋镖、一人一句话把话题带偏到外太空、严肃讨论里的荒谬细节、真人群友围绕机器人搞的整活或互怼名场面、某位群友脱口而出的神句。
4. 根据素材浓度决定取舍：活跃周要挑最带劲的冲突与高光，删掉凑数温水；安静周要放大少数妙趣细节，不要假装热闹。
5. 由你亲手根据本周聊天的气质与主题，为**这一期**量身定做一套独特的 `visual_style`（视觉风格）、`palette_and_texture`（色彩与介质质感）和 `layout_rhythm`（版面节奏），下周再换一套，彻底打破固定模板。

标题原则：
1. 总标题必须从本周最响亮的名场面、反差或一句带画面感的真话里长出来，像八卦杂志头版、B级片海报或编辑部爆款专题标题，简短抓人。
2. 禁止把“群聊周报”“本周回顾”“一周总结”“群聊那些事”“本周热点”这类通用词直接当总标题或页面标题。
3. 不要为了点名把群友昵称强行生硬拼成标题列表，也不要因为谁水得多就把整期做成单人传记。

内容组织原则：
1. 只有首页承担封面功能；其余页面没有固定栏目。不要默认套用“热点榜、群友金句、活跃人物、数据统计、未完待续”等栏目，只有本周素材真的需要时才使用。
2. 可以采用但不限于：大字报式头版、四格/多格条漫小剧场、前后对比打脸现场、群友关系/跑题漂流图、证物墙拼贴、双人对峙分屏、街头小报快讯、奇葩排行榜（仅限好玩维度，如离谱借口/翻车瞬间）、虚拟电影海报、复古说明书。它们只是灵感，不是栏目清单，更不能每期照搬。
3. 各页版式随内容自由变形！严禁把 8 页画成清一色的“上方一块小插画 + 下方一块长文字”的 PPT 排版；跨页要有大满版海报、多格分镜、拼贴简报、对话气泡图、分屏对撞等丰富节奏变化。
4. 允许生动的角色/卡通/漫画人物和对话气泡入画（如传了 `avatar_refs` 就融合对应头像特征），告别毫无生气的空房间/纯静物配散文。
5. 所有页合起来节奏紧实有爽点，最后一页收得漂亮利落或留个好笑的悬念/回响即可，**不要强行煽情、不要升华到人生哲理、不要硬写“未完待续”**。

语言与气质：
1. 整体鲜活、毒辣、有熟人局的损友感和幽默张力，不要严肃风，不要政务宣传口吻，不要企业汇报腔，也不要无病呻吟的“文艺小清新感叹句”。
2. 笑点必须来自本周真实聊天内容与反差；可以恰如其分地损人/玩梗/自嘲，但不搞恶意羞辱，不编造不存在的态度或剧情。
3. 画面上出现的所有中文文本（`visible_text`）必须极度精炼上头：**每页核心可见中文严格控制在 25~80 字以内**（1 句炸裂主标 + 1~3 句原汁原味短引或气泡/标签），宁少勿多、字大清晰，绝不能堆小字墙导致图片模型吞字或乱码！

硬性规则：
1. 必须生成 exactly {page_count} 页，不多不少。
2. 不要使用固定模板，不要预设固定栏目，不要预设固定视觉风格；不同期之间视觉风格要明显拉开差异，本期内部各页版式随内容自由变化，但整体材质/调性保持可读的编辑呼应。
3. 不要把用户名、昵称、头像、群名里的词自动当成本周主题。
4. 纯“OCR”、纯“链接摘要”、纯系统工具回执如果不涉及群友互动则忽略；**但如果是真人群友围绕机器人展开吐槽、整活、斗嘴或起哄，属于真实群聊剧情，应当保留并入选**。
5. 不得编造聊天中没有发生的事件、结论、关系或人物态度；创意表达只能建立在真实素材之上。
6. 如果使用“用户名：聊天内容”或对话气泡的直接引用，核心台词必须逐字来自原始记录（可做不改原意的精简断句）。
7. 如果不是逐字原话，就必须写成编辑口吻，不要伪装成聊天截图。
8. 每页都要适合单独生成一张 4:3 横版整体视觉作品。
9. 周报期数「{issue_label}」只允许出现在首页。
10. 「编辑：{editor_name}」只允许出现在首页。
11. 第 2 页到第 {page_count} 页不要出现期数、不要出现“编辑：{editor_name}”。
12. `image_prompt` 必须是一段直接给 AI 图像模型看的画面分镜指令：写清**画面主体场景 + 构图排版形式（如何打破 PPT 排版）+ 本期指定画风与色彩材质 + 人物动作与气泡/标题摆位 + 若使用 `avatar_refs` 时的融合重绘方式 + 全部需画出的精确中文文案**。
13. `image_prompt` 里不要要求把“Prompt:”“Title:”“Guard:”“visible_text:”“avatar_refs”等任务字段名画到图上。

统计口径：
- 统计周期：{meta.get("start_time")} 至 {meta.get("end_time")}
- 原始记录：{meta.get("raw_count")}
- 入选真人文本：{meta.get("kept_count")}
- 发言人数：{meta.get("unique_senders")}
- 已过滤：{json.dumps(meta.get("excluded", {}), ensure_ascii=False)}

输出严格 JSON，不要 Markdown，不要解释。格式如下：
{{
  "title": "从本周具体名场面或反差中长出来的本期总标题，禁止通用周报标题",
  "issue": {issue},
  "issue_label": "{issue_label}",
  "period": "统计周期",
  "page_count": {page_count},
  "push_teaser": "可选，1-2 句符合编辑口吻的发群吊胃口导语，可留空",
  "editorial_concept": {{
    "theme": "本期核心看点与情绪主轴（允许主线+野味支线，拒绝假大空文艺）",
    "cover_hook": "让群友一眼点开大笑或追看的第一钩子",
    "tone_keywords": ["3-4个精准概括本周气场的词"],
    "visual_style": "本期由你根据聊天内容选定的独特艺术/插画/平面风格（例如：美式地下漫画×街头丝网印刷、90年代香港八卦小报×胶片拼贴、赛博街机像素手册、昭和怀旧杂志、黑白硬派版画配高饱和荧光点缀等，每期必须换风格）",
    "palette_and_texture": "本期主色盘与纸张/画面介质质感",
    "layout_rhythm": "全期8页的构图节奏变化规划（说明封面、分镜页、对峙页、拼贴页等如何交替，避免重复PPT板式）",
    "story_arc": "从开场炸裂到结尾利落收束的节奏推进",
    "selection_reason": "为什么只有这7天的聊天能催生这一套选题和视觉风格"
  }},
  "overall_design_intent": "一句话总结本期整体美学执行要求（包含上述 visual_style 与 palette_and_texture 核心指令，供生图阶段统一执行）",
  "pages": [
    {{
      "page_no": 1,
      "page_role": "这一页在整期杂志里的节奏定位",
      "content_form": "本页自由选定的视觉载体/形式（如：大字报封面/四格条漫/双栏辩论/证据拼贴墙/图鉴卡片等）",
      "editorial_angle": "本页独有的笑点或切入角度",
      "title": "本页大标题",
      "subtitle": "可选短副标题，没有就留空",
      "avatar_refs": ["仅从可用头像名单中选0-4个对本页真正有戏的群友名，不需要就填[]"],
      "visible_text": ["本页可见文案列表，总字数严格控制在25-80中文字以内，句短有力"],
      "source_basis": ["支撑本页内容的真实聊天事实、时间戳或逐字短引，不会直接画到图片上"],
      "layout_intent": "本页具体的自由排版与镜头构图方案（禁止上方插画下方字块的PPT模板）",
      "image_prompt": "用于生成这一页 4:3 横版视觉作品的完整提示词。必须写清画风、构图分镜、人物造型与气泡位置、以及 title / 非空 subtitle / visible_text 中所有要清晰印出的中文字。若 avatar_refs 非空，说明各头像参考如何融入该画风重绘。source_basis 只作事实校验绝不画出；首页必须包含 {issue_label} 和 编辑：{editor_name}，其他页严禁出现；不要把提示词标签画进图里。"
    }}
  ]
}}

聊天记录：
{logs_text}
""".strip()


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except Exception:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            return json.loads(raw[start : end + 1])
        raise


async def _codex_chat_async(prompt: str, *, timeout: int) -> dict[str, Any]:
    return await asyncio.to_thread(_codex_chat, prompt, timeout=timeout)


def _codex_chat(
    prompt: str,
    *,
    timeout: int,
    image_page_count: int | None = None,
    input_images: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    runtime, profile = get_codex_runtime_registry().resolve()
    model = str((profile or {}).get("model") or "").strip()
    if not model:
        raise WeeklyGenerationError("默认 Codex Profile 未配置模型")
    messages: list[dict[str, Any]] = []
    if image_page_count is not None:
        messages.append({
            "role": "developer",
            "content": (
                "Weekly 图片交付约束：必须由当前主 Codex 线程按页序直接调用原生 imagegen，"
                "不要委派子代理生图。附件校验只认可当前请求主线程的成功生图事件。"
                f"恰好生成 {image_page_count} 张最终图片；在最终交付协议的 _mabobot_files 中"
                "使用 artifacts.list 返回的原生生图 delivery_ref，按 generation_index 对应的页序交付。"
                "如果查询工具不可用，使用各次成功工具调用返回的原始 savedPath。"
                "不要把图片复制到项目目录，也不要以子代理回复中的路径作为附件。"
                "本次只使用内置生图；失败即结束，不要调用任何生图 API 或再次生成已完成页面。"
            ),
        })
    valid_input_images = [
        item for item in (input_images or [])
        if isinstance(item, dict) and str(item.get("data_uri") or "").strip()
    ]
    if valid_input_images:
        user_content: Any = [{"type": "text", "text": prompt}]
        for item in valid_input_images:
            user_content.append({
                "type": "image_url",
                "image_url": {"url": str(item["data_uri"]).strip()},
            })
        messages.append({"role": "user", "content": user_content})
    else:
        messages.append({"role": "user", "content": prompt})

    payload: dict[str, Any] = {
        "model": model,
        "timeout": timeout,
        "messages": messages,
        "mabobot_image_plugin": "Weekly",
        "mabobot_native_image_generation": image_page_count is not None,
        "extra_body": {
            "reasoning_effort": "high",
            "web_search": True,
        },
    }
    if valid_input_images:
        payload["mabobot_allow_image_input"] = True
    return runtime.run(payload, profile_name="weekly")


def _create_weekly_plan(
    chat_name: str,
    issue: int,
    page_count: int,
    records: list[dict[str, str]],
    meta: dict[str, Any],
    run_dir: Path,
    *,
    state_path: Path | None = None,
) -> dict[str, Any]:
    max_log_chars = _cfg_int("WEEKLY_MAX_LOG_CHARS", 360000, minimum=20000)
    persona = _load_chat_persona(chat_name)
    avatar_catalog = _load_chat_avatars(chat_name)
    available_avatars = list(avatar_catalog.keys())
    signals = _analyze_weekly_signals(records)
    signal_radar = _format_signal_radar(signals)
    recent_styles = _load_recent_styles(state_path, chat_name) if state_path else []
    prompt = _build_plan_prompt(
        chat_name=chat_name,
        issue=issue,
        page_count=page_count,
        meta=meta,
        logs_text=_format_logs_for_codex(records, max_chars=max_log_chars),
        persona=persona,
        available_avatars=available_avatars,
        signal_radar=signal_radar,
        recent_styles=recent_styles,
    )
    prompt_path = run_dir / "plan_prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    logger.info(
        "🗞️ Weekly: 调用 Codex 生成页计划 chat=%s issue=%s page_count=%s prompt_chars=%s avatars=%s",
        chat_name,
        issue,
        page_count,
        len(prompt),
        len(available_avatars),
    )
    timeout = _cfg_int("WEEKLY_CODEX_TIMEOUT_SECONDS", 900, minimum=60)
    response = _codex_chat(prompt, timeout=timeout)
    content = response["choices"][0]["message"].get("content") or ""
    (run_dir / "plan_response.txt").write_text(content, encoding="utf-8")
    plan = _extract_json_object(content)
    plan["chat_name"] = chat_name
    plan["page_count"] = page_count
    plan["issue"] = issue
    plan["issue_label"] = f"第{issue}期"
    pages = plan.get("pages")
    if not isinstance(pages, list) or len(pages) != page_count:
        raise WeeklyGenerationError(f"Codex 计划页数异常: expected={page_count}, actual={len(pages) if isinstance(pages, list) else 'N/A'}")
    _normalize_plan_pages(plan, page_count, available_avatars=available_avatars if available_avatars else None)
    (run_dir / "weekly_page_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logger.info("🗞️ Weekly: 页计划生成完成 chat=%s issue=%s pages=%s", chat_name, issue, page_count)
    return plan


def _normalize_plan_pages(
    plan: dict[str, Any],
    page_count: int,
    *,
    available_avatars: list[str] | None = None,
) -> None:
    issue_label = str(plan.get("issue_label") or "")
    editor_label = f"编辑：{_editor_name()}"
    ascii_editor_label = editor_label.replace("：", ":", 1)
    allowed_avatars = {str(name).strip() for name in available_avatars if str(name).strip()} if available_avatars is not None else None
    for idx, page in enumerate(plan.get("pages") or [], start=1):
        page["page_no"] = idx
        title = str(page.get("title") or f"第{idx}页")
        page["title"] = title
        visible = page.get("visible_text")
        if not isinstance(visible, list):
            visible = [str(visible or title)]
        clean_visible = []
        for item in visible:
            text = str(item or "").strip()
            if not text:
                continue
            if idx != 1 and (editor_label in text or ascii_editor_label in text or issue_label in text):
                continue
            clean_visible.append(text)
        if idx == 1:
            if issue_label and not any(issue_label in item for item in clean_visible):
                clean_visible.insert(0, issue_label)
            if not any(editor_label in item or ascii_editor_label in item for item in clean_visible):
                clean_visible.append(editor_label)
        page["visible_text"] = clean_visible

        raw_avatar_refs = page.get("avatar_refs")
        clean_refs: list[str] = []
        seen_refs: set[str] = set()
        if isinstance(raw_avatar_refs, list):
            for ref in raw_avatar_refs:
                sender = str(ref or "").strip()
                if not sender or sender in seen_refs:
                    continue
                if allowed_avatars is not None and sender not in allowed_avatars:
                    continue
                seen_refs.add(sender)
                clean_refs.append(sender)
                if len(clean_refs) >= 4:
                    break
        page["avatar_refs"] = clean_refs

        prompt = str(page.get("image_prompt") or "")
        if idx != 1:
            prompt = prompt.replace(editor_label, "").replace(ascii_editor_label, "")
            if issue_label:
                prompt = prompt.replace(issue_label, "")
            prompt += f"\n本页不是首页，不要显示周报期数，不要显示“{editor_label}”。"
        else:
            prompt += f"\n首页必须清晰显示：{issue_label}；{editor_label}。"
        page["image_prompt"] = prompt.strip()


def _extract_image_attachments(response: dict[str, Any]) -> list[dict[str, Any]]:
    message = response.get("choices", [{}])[0].get("message", {}) if isinstance(response.get("choices"), list) else {}
    attachments = response.get("attachments") or message.get("attachments") or []
    return [
        item for item in attachments
        if isinstance(item, dict) and item.get("type") == "image" and item.get("path")
    ]


def _copy_image_attachment(src: Path, dst: Path) -> Path:
    if not src.exists():
        raise WeeklyGenerationError(f"图片附件不存在: {src}")
    dst = dst.with_suffix(src.suffix.lower() if src.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} else ".png")
    shutil.copy2(src, dst)
    return dst


def _compose_page_image_prompt(
    plan: dict[str, Any],
    page: dict[str, Any],
    resolved_avatar_senders: list[str] | None = None,
) -> str:
    """拼装单页纯生图提示词：含本期动态风格、版式意图与可选多图头像映射。"""
    concept = plan.get("editorial_concept") or {}
    if not isinstance(concept, dict):
        concept = {}

    header_parts: list[str] = []
    visual_style = str(concept.get("visual_style") or "").strip()
    palette = str(concept.get("palette_and_texture") or "").strip()
    overall = str(plan.get("overall_design_intent") or "").strip()
    layout_intent = str(page.get("layout_intent") or "").strip()
    content_form = str(page.get("content_form") or "").strip()

    if visual_style:
        header_parts.append(f"本期视觉风格：{visual_style}")
    if palette:
        header_parts.append(f"色彩与材质：{palette}")
    if overall:
        header_parts.append(overall)
    if content_form or layout_intent:
        form_line = "｜".join(part for part in (content_form, layout_intent) if part)
        header_parts.append(f"本页版式构图：{form_line}")

    parts: list[str] = []
    if header_parts:
        parts.append("\n".join(header_parts))
    page_prompt = str(page.get("image_prompt") or "").strip()
    if page_prompt:
        parts.append(page_prompt)

    senders = [str(s).strip() for s in (resolved_avatar_senders or []) if str(s).strip()]
    if senders:
        mapping_lines = [f"- 参考图 #{idx} 对应群友「{sender}」的真实头像" for idx, sender in enumerate(senders, start=1)]
        parts.append(
            "人物头像参考说明（必须结合上述画风对头像人物/特征进行自然重绘融入画面，严禁生硬贴方框截图）：\n"
            + "\n".join(mapping_lines)
        )

    parts.append(
        "生成要求：输出一张完整的 4:3 横版整页纯视觉作品，构图随内容自由变化，禁止套用“上方插画+下方文字块”的 PPT 固定板式，"
        "禁止把 Prompt/Title/Guard/visible_text 等任务字段名画到图上。"
    )
    return "\n\n".join(parts)


def _build_batch_image_prompt(
    plan: dict[str, Any],
    *,
    referenced_avatar_senders: list[str] | None = None,
) -> str:
    pages = sorted(plan["pages"], key=lambda item: int(item.get("page_no") or 0))
    editor_name = _editor_name()
    now_bj = datetime.now(pytz.timezone("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S %Z")
    concept = plan.get("editorial_concept") or {}
    if not isinstance(concept, dict):
        concept = {}
    avatar_index_map = {
        str(sender): idx
        for idx, sender in enumerate(referenced_avatar_senders or [], start=1)
        if str(sender).strip()
    }

    page_blocks = []
    for page in pages:
        page_no = int(page.get("page_no") or 0)
        guard = f"首页必须显示周报期数和“编辑：{editor_name}”。" if page_no == 1 else f"本页不是首页，不要显示周报期数，不要显示“编辑：{editor_name}”。"
        ref_notes = []
        for sender in (page.get("avatar_refs") or []):
            s_name = str(sender or "").strip()
            if s_name in avatar_index_map:
                ref_notes.append(f"附图#{avatar_index_map[s_name]}={s_name}")
        avatar_line = f"\nReference Avatars: {', '.join(ref_notes)}" if ref_notes else ""
        layout_line = f"\nLayout Intent: {page.get('layout_intent')}" if page.get("layout_intent") else ""
        page_blocks.append(
            f"""
PAGE {page_no:02d}
Title: {page.get("title") or f"第{page_no}页"}
Filename: page_{page_no:02d}.png
Guard: {guard}{layout_line}{avatar_line}
Prompt:
{page.get("image_prompt") or ""}
""".strip()
        )

    avatar_header = ""
    if avatar_index_map:
        mapped = "\n".join(f"- 附图 #{idx}：群友「{sender}」头像参考" for sender, idx in avatar_index_map.items())
        avatar_header = (
            "\n\n随本消息附带的群友头像参考图（请仅在标注了 Reference Avatars 的页面中按编号对应参考，并按本期画风自然重绘融入画面，严禁生硬拼贴）：\n"
            + mapped
        )

    style_line = f"\n本期选定视觉风格：{concept.get('visual_style') or '随本周内容自由定制'}" if concept.get("visual_style") else ""
    palette_line = f"\n色彩与介质质感：{concept.get('palette_and_texture')}" if concept.get("palette_and_texture") else ""
    rhythm_line = f"\n全期构图节奏：{concept.get('layout_rhythm')}" if concept.get('layout_rhythm') else ""

    return f"""
你是{editor_name}，现在要把一期根据本周聊天动态选题的群聊杂志生成成图片。

当前北京时间：{now_bj}。涉及年份、日期或“本周”的画面文字必须以当前时间和计划中的统计周期为准，不要生成 2025 或其他旧年份。

请生成 exactly {len(pages)} 张横版 4:3 周报页面图片，并把最终图片作为本次调用的文件附件输出。

执行方式：
1. 必须由当前主 Codex 线程亲自调用原生图片生成工具，严格按下面列出的 PAGE 页码顺序逐页生成，只生成列出的页面。不要使用子代理；子代理的生图结果无法通过本次请求的附件校验。
2. 每页只保留一张最终图片。若需重做某页，只交付重做后的版本；最终交付列表必须严格按页序列出 {len(pages)} 个原生生图工具返回的 savedPath。
3. 每张图必须是真实图像模型生成的高质量 raster image 文件；不要用 PIL/Canvas/SVG/HTML 截图等本地工具临时拼字排版来冒充成品。如果当前 Codex 环境没有可用的真实图片生成能力，必须明确失败，不要交付占位图或脚本生成图。
4. 严禁复制、重命名、复用项目目录、历史 run、tmp 或 mabowx文件下载中的任何既有图片、微信截图、聊天截图或上次失败产物。
5. PAGE 与交付列表按顺序一一对应，周报插件会将图片保存为这些文件名：{", ".join(f"page_{int(page.get('page_no') or 0):02d}.png" for page in pages)}。不要自行复制或重命名原生图片。
6. 不要额外生成封面、索引、说明图、草稿图或中间图。
7. 如果某一页内置生图失败，直接结束并报告已完成页面，不要重试、切回 API 或重新生成已完成页面。
8. 每页保持横版 4:3；中文要尽量清晰，字号大、对比高、不要密密麻麻的小字。
9. 不要添加二维码、水印、无关话题。
10. 只能使用下面每页 prompt 指定的内容，不要自行补充不存在的聊天记录。
11. 保持开放式创作：严格执行每期不同的动态视觉风格，并根据每页内容自由选择全页构图、分镜、色彩与文字排布（绝不画成“上方小图+下方文字”的千篇一律 PPT 板式）。
12. 画面里只应出现每页需要读者看到的标题/短句，不要把任务标签或提示词文本画进去，例如不要出现“Prompt:”“Title:”“Guard:”“visible_text”“Reference Avatars”“生成 4:3 横版图片”等字样。
13. 每个 page_XX.png 必须是独立生成的不同页面；不要复用同一张图改名，不要让两页内容或构图重复。
14. 整期应是一本有性格、有视觉张力的纯图像出版物（可以是漫画册、独立杂志或 zine、复古小报、电影海报集或本期选定的任意风格），不要做成政务宣传册、企业工作汇报、会议纪要、数据大屏或刻板 HTML 卡片模板。
15. 允许各页视觉语言随内容变化；用少量色彩、字体气质或视觉小元素形成整期呼应即可，不要牺牲每页的独特性去追求完全统一。
16. 幽默感应来自页面 prompt 中的真实内容和反差，不要擅自添加网络热梗、鸡汤口号、宏大结论或不存在的人物评价。

本期杂志标题：{plan.get("title") or "本期群聊杂志"}
本期编辑概念：{json.dumps(concept, ensure_ascii=False)}{style_line}{palette_line}{rhythm_line}
整体设计意图：{plan.get("overall_design_intent") or ""}{avatar_header}

页面任务：

{chr(10).join(page_blocks)}

正常回复部分只用一句话说明已生成；交付编号只放在最终交付协议的 _mabobot_files 列表中。
""".strip()


def _map_batch_attachments_to_pages(image_attachments: list[dict[str, Any]], pages: list[dict[str, Any]], run_dir: Path) -> dict[int, Path]:
    by_page: dict[int, dict[str, Any]] = {}
    unused: list[dict[str, Any]] = []
    for attachment in image_attachments:
        name = str(attachment.get("name") or Path(str(attachment.get("path"))).name)
        match = re.search(r"page[_-]?(\d{1,2})", name, flags=re.IGNORECASE)
        if match:
            page_no = int(match.group(1))
            by_page.setdefault(page_no, attachment)
        else:
            unused.append(attachment)

    results: dict[int, Path] = {}
    sorted_pages = sorted(pages, key=lambda item: int(item.get("page_no") or 0))
    sorted_unused = iter(unused)
    for page in sorted_pages:
        page_no = int(page["page_no"])
        attachment = by_page.get(page_no)
        if attachment is None:
            try:
                attachment = next(sorted_unused)
            except StopIteration:
                continue
        src = Path(str(attachment["path"]))
        dst = _copy_image_attachment(src, run_dir / f"page_{page_no:02d}.png")
        results[page_no] = dst
        logger.info(
            "🗞️ Weekly: 批量生图收集 page=%s file=%s size=%s source=%s",
            page_no,
            dst,
            dst.stat().st_size,
            attachment.get("name") or src.name,
        )
    return results


def _generate_pages_with_codex(plan: dict[str, Any], run_dir: Path, *, timeout=None, cancelled=None) -> list[Path]:
    if cancelled and cancelled():
        raise WeeklyGenerationError("周报图片生成已取消，已完成页面已保留")
    pages = sorted(plan["pages"], key=lambda item: int(item.get("page_no") or 0))
    referenced_senders: list[str] = []
    input_images: list[dict[str, str]] = []
    chat_name = str(plan.get("chat_name") or "").strip()
    if chat_name and any(page.get("avatar_refs") for page in pages):
        avatar_catalog = _load_chat_avatars(chat_name)
        seen_senders: set[str] = set()
        for page in pages:
            for raw_sender in (page.get("avatar_refs") or []):
                sender = str(raw_sender or "").strip()
                if not sender or sender in seen_senders or sender not in avatar_catalog:
                    continue
                seen_senders.add(sender)
                data_uri = _load_avatar_data_uri(avatar_catalog[sender])
                if not data_uri:
                    continue
                referenced_senders.append(sender)
                input_images.append({"sender": sender, "data_uri": data_uri})
                if len(input_images) >= 12:
                    break
            if len(input_images) >= 12:
                break

    prompt = _build_batch_image_prompt(
        plan,
        referenced_avatar_senders=referenced_senders or None,
    )
    (run_dir / "batch_image_prompt.txt").write_text(prompt, encoding="utf-8")
    timeout = timeout if timeout is not None else _cfg_int("WEEKLY_IMAGE_BATCH_TIMEOUT_SECONDS", 3600, minimum=300)
    if timeout < 1:
        raise WeeklyGenerationError("周报图片生成超时，已完成页面已保留")
    logger.info(
        "🗞️ Weekly: 启动 Codex 主线程逐页生图 pages=%s prompt_chars=%s avatar_refs=%s timeout=%ss",
        len(pages),
        len(prompt),
        len(input_images),
        timeout,
    )
    codex_kwargs: dict[str, Any] = {"timeout": timeout, "image_page_count": len(pages)}
    if input_images:
        codex_kwargs["input_images"] = input_images
    response = _codex_chat(prompt, **codex_kwargs)
    if cancelled and cancelled():
        raise WeeklyGenerationError("周报图片生成已取消，已完成页面已保留")
    text = response["choices"][0]["message"].get("content") or ""
    (run_dir / "batch_image_response.txt").write_text(text, encoding="utf-8")
    image_attachments = _extract_image_attachments(response)
    logger.info("🗞️ Weekly: Codex 批量生图返回附件 count=%s", len(image_attachments))
    if len(image_attachments) != len(pages):
        raise WeeklyGenerationError(
            f"Codex 生图附件数量不匹配: got={len(image_attachments)} expected={len(pages)}"
        )
    results = _map_batch_attachments_to_pages(image_attachments, pages, run_dir)

    missing_pages = [int(page["page_no"]) for page in pages if int(page["page_no"]) not in results]
    if missing_pages:
        raise WeeklyGenerationError(f"Codex 生图缺页: missing={missing_pages}")

    return [results[int(page["page_no"])] for page in pages]


def _validate_generated_pages(image_paths: list[Path], expected_count: int) -> None:
    import hashlib

    if len(image_paths) != expected_count:
        raise WeeklyGenerationError(f"图片数量不匹配: got={len(image_paths)} expected={expected_count}")
    hashes: list[str] = []
    for path in image_paths:
        data = path.read_bytes()
        if len(data) < 20_000:
            raise WeeklyGenerationError(f"图片疑似异常过小: {path} size={len(data)}")
        hashes.append(hashlib.sha256(data).hexdigest())
    if len(set(hashes)) != expected_count:
        duplicate_count = expected_count - len(set(hashes))
        raise WeeklyGenerationError(f"图片存在完全重复文件，拒绝生成 PDF: duplicates={duplicate_count}")


def _generate_pages(plan: dict[str, Any], run_dir: Path, *, cancelled=None, chat_name: str | None = None) -> list[Path]:
    pages = sorted(plan["pages"], key=lambda item: int(item.get("page_no") or 0))
    from app.services.image_generation_config import resolve_policy
    policy = resolve_policy(plugin_name="Weekly")
    if policy["mode"] == "api":
        from app.services.image_generation_service import (
            ImageRequest, ImageGenerationError, generate_images, native_fallback_count,
        )
        from app.services.image_generation_history import ImageReceipt
        effective_chat = str(chat_name or plan.get("chat_name") or "").strip()
        avatar_catalog = (
            _load_chat_avatars(effective_chat)
            if effective_chat and any(page.get("avatar_refs") for page in pages)
            else {}
        )
        deadline = time.monotonic() + _cfg_int("WEEKLY_IMAGE_BATCH_TIMEOUT_SECONDS", 3600, minimum=300)
        image_paths = []
        attempts = []
        for index, page in enumerate(pages):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WeeklyGenerationError("周报图片生成超时，已完成页面已保留")
            resolved_senders, page_images = _resolve_page_avatar_inputs(page, avatar_catalog)
            prompt = _compose_page_image_prompt(plan, page, resolved_senders)
            receipt = ImageReceipt("Weekly")
            request = ImageRequest(
                prompt,
                images=page_images,
                count=1,
                parameters={"output_format": "png"},
                timeout=remaining,
                cancelled=cancelled,
            )
            def record_attempt(attempt):
                receipt.progress(attempt)
                attempts.append({"page": page["page_no"], **attempt})
                (run_dir / "image_api_attempts.json").write_text(
                    json.dumps(attempts, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                # PDF pages need still raster images even if this shared channel
                # defaults to GIF or SVG for chat requests.
                result = generate_images(policy, request,
                                         run_dir / "api_images", progress=record_attempt,
                                         logical_id=f"weekly-page-{page.get('page_no')}", record_usage=True)
                receipt.finish("completed")
            except ImageGenerationError as exc:
                receipt.finish("partial" if exc.paths else "failed")
                remaining = deadline - time.monotonic()
                if (not native_fallback_count(policy, request, exc) or remaining < 1
                        or (cancelled and cancelled())):
                    raise
                pending_plan = {**plan, "pages": pages[index:]}
                if effective_chat and not pending_plan.get("chat_name"):
                    pending_plan["chat_name"] = effective_chat
                logger.info("🗞️ Weekly: API 渠道已耗尽，内置补齐剩余 %d 页", len(pending_plan["pages"]))
                image_paths.extend(_generate_pages_with_codex(
                    pending_plan, run_dir, timeout=remaining, cancelled=cancelled))
                break
            except Exception:
                receipt.finish("failed")
                raise
            path = _copy_image_attachment(result.paths[0], run_dir / f"page_{int(page['page_no']):02d}.png")
            image_paths.append(path)
        _validate_generated_pages(image_paths, len(pages))
        return image_paths
    logger.info("🗞️ Weekly: 使用 Codex 主线程逐页生图模式")
    image_paths = _generate_pages_with_codex(plan, run_dir, **({"cancelled": cancelled} if cancelled else {}))
    _validate_generated_pages(image_paths, len(pages))
    return image_paths


def _fit_to_4_3(im: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    target_w, target_h = target_size
    src = im.convert("RGB")
    src_w, src_h = src.size
    scale = min(target_w / src_w, target_h / src_h)
    new_w = max(1, round(src_w * scale))
    new_h = max(1, round(src_h * scale))
    resized = src.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), (18, 18, 18))
    canvas.paste(resized, ((target_w - new_w) // 2, (target_h - new_h) // 2))
    return canvas


def _make_pdf_under_size(image_paths: list[Path], pdf_path: Path) -> Path:
    max_mb = _cfg_int("WEEKLY_PDF_MAX_MB", 10, minimum=1)
    initial_quality = _cfg_int("WEEKLY_PDF_JPEG_QUALITY", 72, minimum=35, maximum=95)
    opened = [Image.open(path).convert("RGB") for path in image_paths]
    try:
        max_width = max(image.width for image in opened)
    finally:
        for image in opened:
            image.close()

    candidates: list[tuple[tuple[int, int], int]] = []
    base_widths = [max_width, 1448, 1200, 1100, 1024, 900]
    qualities = [initial_quality, 68, 62, 56, 48]
    seen: set[tuple[int, int, int]] = set()
    for width in base_widths:
        width = min(max_width, int(width))
        height = round(width * 3 / 4)
        for quality in qualities:
            key = (width, height, quality)
            if key not in seen:
                seen.add(key)
                candidates.append(((width, height), quality))

    last_size_mb = 0.0
    for size, quality in candidates:
        pages: list[Image.Image] = []
        try:
            for path in image_paths:
                with Image.open(path) as im:
                    pages.append(_fit_to_4_3(im, size))
            first, *rest = pages
            first.save(pdf_path, save_all=True, append_images=rest, quality=quality, resolution=144.0)
        finally:
            for page in pages:
                page.close()
        last_size_mb = pdf_path.stat().st_size / 1024 / 1024
        logger.info(
            "🗞️ Weekly: PDF 压缩尝试 file=%s pages=%s size=%s quality=%s size_mb=%.2f",
            pdf_path,
            len(image_paths),
            size,
            quality,
            last_size_mb,
        )
        if last_size_mb <= max_mb:
            return pdf_path

    raise WeeklyGenerationError(f"PDF 体积仍超过限制: {last_size_mb:.2f}MB > {max_mb}MB")


def _generate_weekly_pdf_for_chat(chat_name: str, active_plugin: WeeklyPlugin | None = None, *, cancelled=None) -> tuple[Path, int]:
    active_plugin = active_plugin or plugin
    if active_plugin is None:
        raise WeeklyGenerationError("Weekly plugin 尚未初始化")
    from app.services.engine_image_jobs import images_enabled
    if images_enabled("Weekly"):
        from app.plugins.Weekly.engine_pipeline import generate_weekly_pdf
        return generate_weekly_pdf(chat_name, active_plugin, cancelled=cancelled)

    stage = "prepare"
    run_dir: Path | None = None
    try:
        issue = _next_issue_for_chat(active_plugin.state_path, chat_name)
        issue_label = f"第{issue}期"
        page_count = _cfg_int("WEEKLY_PAGE_COUNT", 8, minimum=1, maximum=20)
        if page_count < 6 or page_count > 10:
            logger.warning("🗞️ Weekly: WEEKLY_PAGE_COUNT=%s 不在建议范围 6-10 内，将按配置继续执行", page_count)

        stage = "extract_logs"
        records, meta = _extract_last_7d_logs(chat_name)
        logger.info(
            "🗞️ Weekly: 日志提取完成 chat=%s issue=%s raw=%s kept=%s senders=%s excluded=%s range=%s~%s",
            chat_name,
            issue,
            meta.get("raw_count"),
            meta.get("kept_count"),
            meta.get("unique_senders"),
            meta.get("excluded"),
            meta.get("start_time"),
            meta.get("end_time"),
        )
        if not records:
            raise WeeklyGenerationError(f"{chat_name} 过去 7 天无可用真人文本记录")

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        chat_dir = active_plugin.output_root / _safe_filename(chat_name)
        run_dir = chat_dir / f"issue_{issue:04d}_{timestamp}"
        run_dir.mkdir(parents=True, exist_ok=True)

        stage = "plan"
        plan = _create_weekly_plan(
            chat_name,
            issue,
            page_count,
            records,
            meta,
            run_dir,
            state_path=active_plugin.state_path,
        )
        stage = "image_batch"
        image_paths = _generate_pages(
            plan,
            run_dir,
            chat_name=chat_name,
            **({"cancelled": cancelled} if cancelled else {}),
        )

        stage = "pdf"
        pdf_name = f"群聊周报_{issue_label}.pdf"
        pdf_path = chat_dir / pdf_name
        _make_pdf_under_size(image_paths, pdf_path)
        logger.info(
            "🗞️ Weekly: PDF 生成完成 chat=%s issue=%s pdf=%s size_mb=%.2f pages=%s",
            chat_name,
            issue,
            pdf_path,
            pdf_path.stat().st_size / 1024 / 1024,
            len(image_paths),
        )
        return pdf_path, issue
    except Exception as e:
        setattr(e, "weekly_stage", stage)
        if run_dir is not None:
            setattr(e, "weekly_run_dir", str(run_dir))
        raise


def _send_file(wx: Any, chat_name: str, file_path: Path) -> bool:
    if hasattr(wx, "send_files"):
        return bool(wx.send_files(chat_name, [str(file_path)]))
    if hasattr(wx, "SendFiles"):
        return bool(wx.SendFiles(str(file_path), chat_name))
    logger.error("🗞️ Weekly: wx 实例缺少 send_files/SendFiles，无法发送 PDF")
    return False


def _send_text(wx: Any, chat_name: str, message: str) -> bool:
    if wx is None or not chat_name.strip():
        return False
    if hasattr(wx, "send_message"):
        try:
            return bool(wx.send_message(chat_name, message, silent=True))
        except TypeError:
            return bool(wx.send_message(chat_name, message))
    if hasattr(wx, "SendMsg"):
        return bool(wx.SendMsg(message, chat_name))
    logger.error("🗞️ Weekly: wx 实例缺少 send_message/SendMsg，无法发送文本")
    return False


def _failure_stage_label(stage: str) -> str:
    labels = {
        "prepare": "准备任务",
        "extract_logs": "读取聊天记录",
        "plan": "生成页计划",
        "image_batch": "逐页生图",
        "pdf": "生成 PDF",
        "send": "发送 PDF",
        "admin_retry": "手动重试",
    }
    return labels.get(stage or "", stage or "未知阶段")


def _admin_chat_name() -> str:
    return _cfg_str("WEEKLY_ADMIN_CHAT", "")


def _notify_failure(wx: Any, chat_name: str, issue: int, failure: dict[str, Any]) -> None:
    if not _cfg_bool("WEEKLY_NOTIFY_FAILURE", False):
        return
    admin_chat = _admin_chat_name()
    if not admin_chat:
        return
    message = (
        "Weekly 周报生成失败\n\n"
        f"群聊：{chat_name}\n"
        f"期数：第{issue}期\n"
        f"阶段：{_failure_stage_label(str(failure.get('stage') or ''))}\n"
        f"错误：{failure.get('error') or ''}\n"
        f"时间：{failure.get('failed_at') or ''}\n"
        f"目录：{failure.get('run_dir') or '无'}\n\n"
        "可回复：\n"
        "周报重试\n"
        f"周报重试 {chat_name}\n"
        "周报失败\n"
        "周报状态"
    )
    ok = _send_text(wx, admin_chat, message[:3500])
    logger.info("🗞️ Weekly: 失败通知发送 admin=%s chat=%s ok=%s", admin_chat, chat_name, ok)


def _format_failures_for_admin(state_path: Path) -> str:
    failures = _load_failures(state_path)
    if not failures:
        return "当前没有 Weekly 失败记录。"
    lines = ["Weekly 失败记录："]
    for chat_name, failure in sorted(failures.items(), key=lambda item: str(item[1].get("failed_at") or ""), reverse=True):
        issue = failure.get("issue")
        stage = _failure_stage_label(str(failure.get("stage") or ""))
        failed_at = failure.get("failed_at") or ""
        error = str(failure.get("error") or "").replace("\n", " ")
        if len(error) > 180:
            error = error[:180] + "..."
        lines.append(f"- {chat_name}｜第{issue}期｜{stage}｜{failed_at}｜{error}")
    lines.append("")
    lines.append("回复：周报重试 群名")
    return "\n".join(lines)[:3500]


def _format_status_for_admin(active_plugin: WeeklyPlugin) -> str:
    state = _load_state(active_plugin.state_path)
    failures = state.get("failures") if isinstance(state.get("failures"), dict) else {}
    chats = state.get("chats") if isinstance(state.get("chats"), dict) else {}
    lock_exists = active_plugin.task_lock_path.exists()
    execution_busy = _execution_lock.locked()
    lines = [
        "Weekly 状态：",
        f"执行中：{'是' if execution_busy else '否'}",
        f"任务锁：{'存在' if lock_exists else '无'}",
        f"失败记录：{len(failures)} 条",
        f"成功群数：{len(chats)}",
    ]
    if failures:
        lines.append("")
        lines.append(_format_failures_for_admin(active_plugin.state_path))
    return "\n".join(lines)[:3500]


def _admin_help_text() -> str:
    return (
        "Weekly 管理命令：\n"
        "周报失败 - 查看失败记录\n"
        "周报状态 - 查看任务状态\n"
        "周报重试 - 重试最近一次失败的群\n"
        "周报重试 群名 - 重试指定失败群\n"
        "周报帮助 - 查看命令"
    )


def _execute_one_chat_task(
    chat_name: str,
    wx: Any,
    active_plugin: WeeklyPlugin,
    *,
    triggered_by: str,
    notify_admin: bool = True,
    cancelled=None,
) -> bool:
    state_path = active_plugin.state_path
    issue_for_log = _next_issue_for_chat(state_path, chat_name)
    from app.services.plugin_activity import record_plugin_trigger

    record_plugin_trigger("Weekly")
    try:
        logger.info("🗞️ Weekly: 开始处理 chat=%s issue=%s triggered_by=%s", chat_name, issue_for_log, triggered_by)
        pdf_path, issue = _generate_weekly_pdf_for_chat(chat_name, active_plugin, **({"cancelled": cancelled} if cancelled else {}))
        if cancelled and cancelled():
            from app.services.runtime_operations import OperationCancelled
            raise OperationCancelled("操作已取消")
        if wx is None:
            error = WeeklyGenerationError("wx 实例不可用，PDF 已生成但未发送")
            setattr(error, "weekly_stage", "send")
            setattr(error, "weekly_run_dir", str(pdf_path))
            raise error
        if _send_file(wx, chat_name, pdf_path):
            from app.plugins.Weekly.engine_pipeline import record_delivery
            record_delivery(pdf_path, 'sent')
            _mark_issue_success(state_path, chat_name, issue, pdf_path)
            logger.info("🗞️ Weekly: 成功推送并更新期数 chat=%s issue=%s", chat_name, issue)
            if triggered_by == "admin_retry":
                _send_text(wx, _admin_chat_name(), f"Weekly 重试成功：{chat_name} 第{issue}期已发送。")
            return True

        stage = "send"
        from app.plugins.Weekly.engine_pipeline import record_delivery
        record_delivery(pdf_path, 'uncertain')
        error = f"PDF 发送失败: {pdf_path}"
        failure = _record_weekly_failure(state_path, chat_name, issue, stage, error, str(pdf_path), triggered_by)
        logger.error("🗞️ Weekly: PDF 发送失败，不更新期数 chat=%s issue=%s pdf=%s", chat_name, issue, pdf_path)
        if notify_admin:
            _notify_failure(wx, chat_name, issue, failure)
        return False
    except Exception as e:
        if cancelled and cancelled():
            from app.services.runtime_operations import OperationCancelled
            raise OperationCancelled("操作已取消") from e
        stage = str(getattr(e, "weekly_stage", "") or "unknown")
        run_dir = str(getattr(e, "weekly_run_dir", "") or "")
        failure = _record_weekly_failure(state_path, chat_name, issue_for_log, stage, str(e), run_dir, triggered_by)
        logger.error("🗞️ Weekly: 处理失败 chat=%s issue=%s error=%s", chat_name, issue_for_log, e, exc_info=True)
        if notify_admin:
            _notify_failure(wx, chat_name, issue_for_log, failure)
        return False


def _parse_admin_command(message: str) -> tuple[str, str | None] | None:
    text = re.sub(r"\s+", " ", (message or "").strip())
    if not text.startswith("周报"):
        return None
    if text in {"周报帮助", "周报 help", "周报 ?"}:
        return "help", None
    if text == "周报失败":
        return "failures", None
    if text == "周报状态":
        return "status", None
    if text == "周报重试":
        return "retry", None
    prefix = "周报重试 "
    if text.startswith(prefix):
        chat_name = text[len(prefix):].strip()
        return ("retry", chat_name) if chat_name else ("retry", None)
    return None


def _start_admin_retry(chat_name: str, wx: Any, active_plugin: WeeklyPlugin) -> bool:
    if _execution_lock.locked():
        _send_text(wx, _admin_chat_name(), "当前已有 Weekly 任务在执行，稍后再试。")
        logger.warning("🗞️ Weekly: 管理员重试被拒绝，已有任务执行 chat=%s", chat_name)
        return False

    task_lock_path = active_plugin.task_lock_path

    def _runner(operation) -> Dict[str, Any]:
        if not _execution_lock.acquire(blocking=False):
            raise WeeklyGenerationError("当前已有 Weekly 任务在执行")
        lock_acquired = False
        try:
            operation.progress(5, f"准备重试 {chat_name}")
            lock_acquired = _acquire_task_file_lock(task_lock_path)
            if not lock_acquired:
                _send_text(wx, _admin_chat_name(), "当前已有 Weekly 任务锁，无法开始重试。")
                return
            _send_text(wx, _admin_chat_name(), f"已开始重试 Weekly：{chat_name}")
            from app.services.plugin_config_context import chat_config_scope

            with chat_config_scope(chat_name):
                if chat_name not in _get_push_enabled_chats():
                    raise WeeklyGenerationError("目标聊天已关闭周报推送")
                succeeded = _execute_one_chat_task(
                    chat_name,
                    wx,
                    active_plugin,
                    triggered_by="admin_retry",
                    notify_admin=True,
                    cancelled=lambda: bool(operation.cancelled),
                )
            if not succeeded:
                raise WeeklyGenerationError(f"{chat_name} 周报重试失败")
            operation.progress(100, "周报重试完成")
            return {"chat_name": chat_name, "succeeded": bool(succeeded)}
        finally:
            if lock_acquired:
                _release_task_file_lock(task_lock_path)
            try:
                _execution_lock.release()
            except Exception:
                pass

    active_plugin.context.tasks.submit(
        "weekly_retry",
        f"Weekly · 重试 {chat_name}",
        _runner,
        details={"chat_name": chat_name, "triggered_by": "admin_retry"},
    )
    logger.info("🗞️ Weekly: 管理员重试托管任务已提交 chat=%s", chat_name)
    return True


def _handle_admin_text(event: Event) -> bool:
    active_plugin = plugin
    if active_plugin is None:
        return False

    admin_chat = _admin_chat_name()
    chat_name = str(event.data.get("chat_name") or "").strip()
    chat_type = str(event.data.get("chat_type") or "").strip()
    message = str(event.data.get("message") or event.data.get("content") or "").strip()
    if not admin_chat or chat_name != admin_chat:
        return False
    if chat_type and chat_type != "user":
        return False

    parsed = _parse_admin_command(message)
    if parsed is None:
        return False

    wx = event.context.get("wx")
    command, arg = parsed
    logger.info("🗞️ Weekly: 收到管理员命令 command=%s arg=%s chat=%s", command, arg, chat_name)

    if command == "help":
        _send_text(wx, admin_chat, _admin_help_text())
        return True
    if command == "failures":
        _send_text(wx, admin_chat, _format_failures_for_admin(active_plugin.state_path))
        return True
    if command == "status":
        _send_text(wx, admin_chat, _format_status_for_admin(active_plugin))
        return True
    if command == "retry":
        failures = _load_failures(active_plugin.state_path)
        retry_chat = arg or _latest_failure_chat(active_plugin.state_path)
        if not retry_chat:
            _send_text(wx, admin_chat, "当前没有可重试的 Weekly 失败记录。")
            return True
        if retry_chat not in failures:
            _send_text(wx, admin_chat, f"没有找到该群的失败记录：{retry_chat}")
            return True
        _start_admin_retry(retry_chat, wx, active_plugin)
        return True

    return False


def _execute_weekly_task(event_bus, target_chat=None, operation=None) -> None:
    active_plugin = plugin
    if not active_plugin:
        return
    task_lock_path = active_plugin.task_lock_path
    if not _acquire_task_file_lock(task_lock_path):
        return
    logger.info("🗞️ Weekly: 开始执行每周推送任务")
    try:
        enabled_chats = _get_push_enabled_chats()
        if target_chat is not None:
            enabled_chats &= {target_chat}
        if not enabled_chats:
            logger.info("🗞️ Weekly: 没有群组开启此功能，跳过")
            return

        try:
            wx = event_bus.context.get("wx")
        except Exception:
            wx = None
        if wx is None:
            logger.warning("🗞️ Weekly: wx 实例不可用，本次只会生成文件但无法推送")

        for chat_name in sorted(enabled_chats):
            _execute_one_chat_task(
                chat_name,
                wx,
                active_plugin,
                triggered_by="schedule",
                notify_admin=True,
                **({"cancelled": lambda: bool(operation.cancelled) or active_plugin.context.workers.stop_event.is_set()}
                   if operation else {}),
            )
    finally:
        _release_task_file_lock(task_lock_path)


def _start_weekly_scheduler(event_bus, context):
    global _scheduler_started, _scheduler_thread
    from app.services.plugin_chat_schedule import start_chat_schedule

    if not _scheduler_started:
        _scheduler_started = True
        _scheduler_thread = start_chat_schedule(
            context, event_bus, time_key="WEEKLY_PUSH_TIME", weekday_key="WEEKLY_PUSH_WEEKDAY", weekday_parser=_parse_weekday,
            execution_lock=_execution_lock,
            callback=lambda chat_name, operation: _execute_weekly_task(event_bus, target_chat=chat_name, operation=operation),
        )


def register(event_bus, subscribe, context):
    global plugin
    logger.info("🗞️ 注册 Weekly 插件...")
    plugin = WeeklyPlugin(context)
    subscribe(
        event_type=EventType.TEXT_MESSAGE_RECEIVED,
        handler=plugin.handle_text,
    )
    _start_weekly_scheduler(event_bus, context)
    context.health.register(lambda: {
        "status": "healthy" if plugin is not None and _scheduler_thread is not None and _scheduler_thread.is_alive() else "degraded",
        "message": "周报调度器运行正常" if plugin is not None and _scheduler_thread is not None and _scheduler_thread.is_alive() else "周报调度器未运行",
        "scheduler_alive": bool(_scheduler_thread and _scheduler_thread.is_alive()),
    })
    context.register_cleanup(unregister)
    logger.info("✅ Weekly 插件注册成功")


def unregister():
    global plugin, _scheduler_started
    plugin = None
    _scheduler_started = False
    logger.info("✅ Weekly 插件卸载完成")
