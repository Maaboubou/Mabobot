"""Automatic per-chat WeChat avatar caching into each chat's workspace."""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import logging
import os
import tempfile
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image, ImageStat

from app.models.assistant_policy import AssistantChatPolicy
from app.models.base import SessionLocal
from app.models.chatbot_role import ChatBotRole, UserChatBotRole
from app.models.user_permission import WeChatUser
from app.services.codex_access_service import (
    _ensure_unlinked_directory,
    _is_link_like,
    _scope_base,
    chat_scope_path,
)
from app.services.wechat_file_store import safe_path_component

logger = logging.getLogger(__name__)

AVATAR_TTL_SECONDS = 7 * 24 * 3600
FAILURE_COOLDOWN_SECONDS = 600.0
MIN_CAPTURE_INTERVAL_SECONDS = 1.0
ELIGIBILITY_CACHE_SECONDS = 60.0
_MAX_PENDING_WRITES = 8
SKIP_SENDERS = frozenset({"系统", "公众号", "OCR", "链接摘要"})
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _safe_avatar_stem(sender: str) -> str:
    stem = safe_path_component(sender, fallback="member", max_length=80)
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    return stem


def is_valid_avatar_image(image: Any) -> bool:
    """Validate dimensions, near-square aspect ratio, and non-blank pixel variance."""
    if image is None:
        return False
    try:
        width, height = image.size
    except Exception:
        return False
    if width < 20 or height < 20 or width > 512 or height > 512:
        return False
    ratio = width / float(height)
    if ratio < 0.80 or ratio > 1.25:
        return False

    try:
        rgb = image.convert("RGB")
        thumb = rgb.resize((32, 32), Image.Resampling.BILINEAR)
        stddev = ImageStat.Stat(thumb).stddev
        if not stddev or max(stddev) < 4.0:
            return False
        pixels = list(
            thumb.get_flattened_data()
            if hasattr(thumb, "get_flattened_data")
            else thumb.getdata()
        )
        buckets = Counter((r >> 4, g >> 4, b >> 4) for r, g, b in pixels)
        dominant_count = buckets.most_common(1)[0][1] if buckets else 0
        if pixels and (dominant_count / float(len(pixels))) > 0.96:
            return False
    except Exception:
        return False
    return True


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}_", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _validate_scope_key(scope_key: str) -> bool:
    return bool(
        scope_key
        and Path(scope_key).name == scope_key
        and scope_key not in {".", ".."}
        and "/" not in scope_key
        and "\\" not in scope_key
    )


@dataclass(frozen=True)
class _AvatarChat:
    directory: Path
    is_group: bool
    detected_name: str
    role_name: str

    def bot_sender(self, fallback: str) -> str:
        if self.is_group and self.detected_name:
            return self.detected_name
        if fallback and fallback != "__SELF__" and (not self.is_group or fallback != "我"):
            return fallback
        return (self.role_name if self.is_group else "") or "我"


class ChatAvatarService:
    """Thread-safe, zero-interference avatar cache scoped per bot-enabled chat."""

    def __init__(
        self,
        *,
        scope_root: Optional[Path] = None,
        session_factory: Optional[Callable[[], Any]] = None,
        ttl_seconds: float = AVATAR_TTL_SECONDS,
        failure_cooldown_seconds: float = FAILURE_COOLDOWN_SECONDS,
        min_capture_interval_seconds: float = MIN_CAPTURE_INTERVAL_SECONDS,
        eligibility_cache_seconds: float = ELIGIBILITY_CACHE_SECONDS,
    ) -> None:
        self._scope_root = Path(scope_root).absolute() if scope_root is not None else None
        self._session_factory = session_factory or SessionLocal
        self._ttl_seconds = float(ttl_seconds)
        self._failure_cooldown_seconds = float(failure_cooldown_seconds)
        self._min_capture_interval_seconds = float(min_capture_interval_seconds)
        self._eligibility_cache_seconds = float(eligibility_cache_seconds)

        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._eligibility_cache: dict[str, tuple[float, Optional[_AvatarChat]]] = {}
        self._hydrated_chats: set[str] = set()
        self._captured_at: dict[tuple[str, str], float] = {}
        self._captured_size: dict[tuple[str, str], tuple[int, int]] = {}
        self._bot_entries: set[tuple[str, str]] = set()
        self._mirrored: set[tuple[str, str]] = set()
        self._writing: set[tuple[str, str]] = set()
        self._failed_at: dict[tuple[str, str], float] = {}
        self._last_chat_capture_at: dict[str, float] = {}
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="chat-avatar-writer",
        )
        self._pending: set[concurrent.futures.Future[Any]] = set()

    def _effective_scope_root(self) -> Path:
        return self._scope_root if self._scope_root is not None else _scope_base()

    def clear_cache(self) -> None:
        """Reset in-memory caches (primarily for tests)."""
        with self._lock:
            self._eligibility_cache.clear()
            self._hydrated_chats.clear()
            self._captured_at.clear()
            self._captured_size.clear()
            self._bot_entries.clear()
            self._mirrored.clear()
            self._failed_at.clear()
            self._last_chat_capture_at.clear()

    def resolve_chat_avatars_dir(self, chat_name: str) -> Optional[Path]:
        """Return ``<scope_root>/workspace/avatars`` if ``chat_name`` has bot enabled."""
        chat = self._resolve_chat(chat_name)
        return chat.directory if chat else None

    def _resolve_chat(self, chat_name: str) -> Optional[_AvatarChat]:
        normalized = str(chat_name or "").strip()
        if not normalized:
            return None
        now = time.time()
        with self._lock:
            cached = self._eligibility_cache.get(normalized)
            if cached is not None and (now - cached[0]) < self._eligibility_cache_seconds:
                return cached[1]

        settings = None
        try:
            with self._session_factory() as db:
                row = (
                    db.query(WeChatUser, ChatBotRole.display_name)
                    .join(AssistantChatPolicy, AssistantChatPolicy.user_id == WeChatUser.id)
                    .outerjoin(UserChatBotRole, UserChatBotRole.user_id == WeChatUser.id)
                    .outerjoin(ChatBotRole, ChatBotRole.id == UserChatBotRole.role_id)
                    .filter(WeChatUser.listening_enabled.is_(True), AssistantChatPolicy.enabled.is_(True))
                    .filter(WeChatUser.chat_name == normalized)
                    .first()
                )
                if row is not None:
                    user, role_name = row
                    scope_base = self._effective_scope_root()
                    raw_key = str(getattr(user, "codex_scope_key", None) or "").strip()
                    if raw_key:
                        if not _validate_scope_key(raw_key):
                            raise RuntimeError(f"Invalid codex_scope_key for chat {normalized!r}")
                        chat_scope = scope_base / raw_key
                    else:
                        chat_scope = chat_scope_path(normalized, root=scope_base)
                    candidate = chat_scope / "workspace" / "avatars"
                    if not any(
                        _is_link_like(p)
                        for p in (scope_base, chat_scope, chat_scope / "workspace", candidate)
                        if p.exists() or _is_link_like(p)
                    ):
                        settings = _AvatarChat(candidate, bool(user.is_group),
                                              str(user.bot_group_nickname_detected or "").strip(),
                                              str(role_name or "").strip())
                    else:
                        logger.warning("头像目录路径包含符号链接或联接点，已跳过: %s", candidate)
        except Exception as exc:
            logger.warning("查询聊天头像缓存资格失败: chat=%r error=%s", normalized, exc, exc_info=True)
            return None

        with self._lock:
            self._eligibility_cache[normalized] = (now, settings)
        return settings

    def _hydrate_chat_locked(self, chat_name: str, avatars_dir: Path) -> None:
        if chat_name in self._hydrated_chats:
            return
        self._hydrated_chats.add(chat_name)
        index_path = avatars_dir / "index.json"
        if not index_path.is_file() or _is_link_like(index_path):
            return
        try:
            payload = json.loads(index_path.read_text(encoding="utf-8"))
        except Exception:
            return
        avatars = payload.get("avatars") if isinstance(payload, dict) else None
        if not isinstance(avatars, dict):
            return
        for entry in avatars.values():
            if not isinstance(entry, dict):
                continue
            sender = str(entry.get("sender") or "").strip()
            rel_file = str(entry.get("file") or "").strip()
            captured_at = entry.get("captured_at")
            if not sender or not rel_file:
                continue
            file_path = avatars_dir / rel_file
            if not file_path.is_file() or _is_link_like(file_path):
                continue
            try:
                ts = float(captured_at) if captured_at is not None else file_path.stat().st_mtime
            except Exception:
                ts = file_path.stat().st_mtime
            self._captured_at[(chat_name, sender)] = ts
            if entry.get("is_bot") is True:
                self._bot_entries.add((chat_name, sender))
            if entry.get("source") == "wechat_bot_avatar_mirror":
                self._mirrored.add((chat_name, sender))
            width, height = entry.get("width"), entry.get("height")
            if isinstance(width, int) and isinstance(height, int) and min(width, height) > 0:
                self._captured_size[(chat_name, sender)] = (width, height)

    def needs_capture(self, chat_name: str, sender: str, *,
                      expected_size: tuple[int, int] | None = None, is_bot: bool = False) -> bool:
        """Fast O(1) memory check determining whether ``(chat_name, sender)`` needs capture."""
        chat = str(chat_name or "").strip()
        who = str(sender or "").strip()
        if not is_bot and (not who or who in SKIP_SENDERS):
            return False

        settings = self._resolve_chat(chat)
        if settings is None:
            return False
        if is_bot:
            who = settings.bot_sender(who)

        now = time.time()
        with self._lock:
            self._hydrate_chat_locked(chat, settings.directory)
            if (chat, who) in self._writing or len(self._pending) >= _MAX_PENDING_WRITES:
                return False
            last_chat = self._last_chat_capture_at.get(chat)
            if last_chat is not None and (now - last_chat) < self._min_capture_interval_seconds:
                return False
            last_fail = self._failed_at.get((chat, who))
            if last_fail is not None and (now - last_fail) < self._failure_cooldown_seconds:
                return False
            last_ok = self._captured_at.get((chat, who))
            if last_ok is not None and (now - last_ok) < self._ttl_seconds:
                if is_bot and ((chat, who) not in self._bot_entries or (chat, who) in self._mirrored):
                    return True
                cached_size = self._captured_size.get((chat, who))
                return bool(expected_size and (not cached_size or min(expected_size) >= min(cached_size) + 8))
            return True

    def record_capture_failure(self, chat_name: str, sender: str, reason: str = "", *, is_bot: bool = False) -> None:
        chat = str(chat_name or "").strip()
        who = str(sender or "").strip()
        if is_bot:
            settings = self._resolve_chat(chat)
            if settings is None:
                return
            who = settings.bot_sender(who)
        if not chat or not who:
            return
        with self._lock:
            self._failed_at[(chat, who)] = time.time()
        if reason:
            logger.debug("跳过本轮头像采集: chat=%r sender=%r reason=%s", chat, who, reason)

    def submit_captured_avatar(self, chat_name: str, sender: str, image: Any, *, is_bot: bool = False) -> bool:
        """Validate cropped avatar synchronously and persist to workspace asynchronously."""
        chat = str(chat_name or "").strip()
        who = str(sender or "").strip()
        if not is_bot and (not who or who in SKIP_SENDERS):
            return False
        settings = self._resolve_chat(chat)
        if settings is None:
            return False
        if is_bot:
            who = settings.bot_sender(who)
        if not is_valid_avatar_image(image):
            self.record_capture_failure(chat, who, "invalid_image")
            return False

        try:
            rgb_copy = image.convert("RGB")
        except Exception:
            self.record_capture_failure(chat, who, "image_copy_failed")
            return False

        now = time.time()
        with self._lock:
            if (chat, who) in self._writing or len(self._pending) >= _MAX_PENDING_WRITES:
                return False
            future = self._executor.submit(
                self._persist_avatar_safe,
                chat,
                who,
                rgb_copy,
                settings.directory,
                now,
                is_bot,
            )
            self._writing.add((chat, who))
            self._last_chat_capture_at[chat] = now
            self._pending.add(future)
        future.add_done_callback(self._on_future_done)
        return True

    def _on_future_done(self, future: concurrent.futures.Future[Any]) -> None:
        with self._lock:
            self._pending.discard(future)

    def _persist_avatar_safe(
        self,
        chat_name: str,
        sender: str,
        image: Image.Image,
        avatars_dir: Path,
        captured_at: float,
        is_bot: bool,
    ) -> None:
        try:
            self._persist_avatar(chat_name, sender, image, avatars_dir, captured_at, is_bot=is_bot)
            with self._lock:
                key = (chat_name, sender)
                self._captured_at[key] = captured_at
                self._captured_size[key] = image.size
                self._mirrored.discard(key)
                if is_bot:
                    self._bot_entries.add(key)
                else:
                    self._bot_entries.discard(key)
                self._failed_at.pop(key, None)
            if is_bot:
                self._mirror_bot_to_known_groups(chat_name, image, captured_at)
        except Exception as exc:
            logger.warning(
                "保存群成员头像失败: chat=%r sender=%r error=%s",
                chat_name,
                sender,
                exc,
            )
            self.record_capture_failure(chat_name, sender, f"persist_error:{type(exc).__name__}")
        finally:
            with self._lock:
                self._writing.discard((chat_name, sender))

    def _mirror_bot_to_known_groups(self, source_chat: str, image: Image.Image, captured_at: float) -> None:
        # One wx_bot instance listens through one logged-in account. Group
        # aliases belong to the destination. Never propagate the source alias.
        try:
            with self._session_factory() as db:
                groups = db.query(WeChatUser.chat_name).join(
                    AssistantChatPolicy, AssistantChatPolicy.user_id == WeChatUser.id
                ).filter(WeChatUser.chat_name != source_chat, WeChatUser.is_group.is_(True),
                         WeChatUser.listening_enabled.is_(True), AssistantChatPolicy.enabled.is_(True),
                         WeChatUser.bot_group_nickname_detected.isnot(None)).all()
        except Exception:
            logger.warning("无法查询可同步 Bot 头像的群聊", exc_info=True)
            return
        for (chat,) in groups:
            try:
                settings = self._resolve_chat(chat)
                if not settings or not settings.detected_name:
                    continue
                key = (chat, settings.detected_name)
                with self._lock:
                    self._hydrate_chat_locked(chat, settings.directory)
                    if key in self._writing:
                        continue
                    if key in self._captured_at:
                        # Preserve independently identified members and newer
                        # or larger local portraits.
                        if key not in self._bot_entries or self._captured_at[key] >= captured_at:
                            continue
                        cached = self._captured_size.get(key)
                        if cached and (min(cached) > min(image.size) or (
                            min(cached) == min(image.size) and
                            captured_at - self._captured_at[key] < self._ttl_seconds
                        )):
                            continue
                self._persist_avatar(chat, key[1], image, settings.directory, captured_at,
                                     is_bot=True, mirrored_from=source_chat)
                with self._lock:
                    self._captured_size[key] = image.size
                    self._captured_at[key] = captured_at
                    self._bot_entries.add(key)
                    self._mirrored.add(key)
            except Exception:
                logger.warning("同步 Bot 头像失败: chat=%r", chat, exc_info=True)

    def _persist_avatar(
        self,
        chat_name: str,
        sender: str,
        image: Image.Image,
        avatars_dir: Path,
        captured_at: float,
        *,
        is_bot: bool = False,
        mirrored_from: str = "",
    ) -> None:
        with self._write_lock:
            scope_base = self._effective_scope_root()
            workspace_dir = avatars_dir.parent
            chat_scope = workspace_dir.parent
            for parent in (scope_base, chat_scope, workspace_dir):
                if _is_link_like(parent):
                    raise RuntimeError(f"Avatar parent directory cannot be a link: {parent}")
            _ensure_unlinked_directory(chat_scope)
            _ensure_unlinked_directory(workspace_dir)
            _ensure_unlinked_directory(avatars_dir)

            index_path = avatars_dir / "index.json"
            if _is_link_like(index_path):
                raise RuntimeError(f"Avatar index cannot be a link: {index_path}")
            index_data: dict[str, Any] = {
                "version": 1,
                "chat_name": chat_name,
                "ttl_days": int(round(self._ttl_seconds / 86400)),
                "updated_at": "",
                "avatars": {},
            }
            if index_path.is_file():
                try:
                    loaded = json.loads(index_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("avatars"), dict):
                        index_data = loaded
                except Exception:
                    pass

            avatars = index_data.setdefault("avatars", {})
            used_by_others = {
                str(entry.get("file") or "").casefold()
                for owner, entry in avatars.items()
                if owner != sender and isinstance(entry, dict) and entry.get("file")
            }
            existing_entry = avatars.get(sender) if isinstance(avatars.get(sender), dict) else None
            chosen_file = ""
            if existing_entry and existing_entry.get("file"):
                candidate_file = str(existing_entry["file"])
                if (
                    Path(candidate_file).name == candidate_file
                    and candidate_file.casefold() not in used_by_others
                ):
                    chosen_file = candidate_file
            if not chosen_file:
                stem = _safe_avatar_stem(sender)
                candidate_file = f"{stem}.png"
                if candidate_file.casefold() in used_by_others:
                    suffix = hashlib.sha256(sender.encode("utf-8")).hexdigest()[:6]
                    candidate_file = f"{stem}_{suffix}.png"
                chosen_file = candidate_file

            target_path = avatars_dir / chosen_file
            if _is_link_like(target_path):
                raise RuntimeError(f"Avatar file cannot be a link: {target_path}")

            buf = io.BytesIO()
            image.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            digest = hashlib.sha256(png_bytes).hexdigest()

            unchanged = False
            if target_path.is_file():
                try:
                    unchanged = hashlib.sha256(target_path.read_bytes()).hexdigest() == digest
                except Exception:
                    unchanged = False
            if not unchanged:
                _atomic_write_bytes(target_path, png_bytes)
                logger.info(
                    "🖼️ 已更新聊天头像缓存: chat=%r sender=%r file=%s size=%dx%d",
                    chat_name,
                    sender,
                    chosen_file,
                    image.size[0],
                    image.size[1],
                )

            iso_now = datetime.fromtimestamp(captured_at, tz=timezone.utc).isoformat()
            width, height = image.size
            avatars[sender] = {
                "sender": sender,
                "is_bot": is_bot,
                "file": chosen_file,
                "width": width,
                "height": height,
                "sha256": digest,
                "captured_at": round(captured_at, 3),
                "captured_at_iso": iso_now,
                "source": "wechat_bot_avatar_mirror" if mirrored_from else "wechat_uia_crop",
            }
            index_data["version"] = 1
            index_data["chat_name"] = chat_name
            index_data["ttl_days"] = int(round(self._ttl_seconds / 86400))
            index_data["updated_at"] = iso_now
            index_bytes = json.dumps(index_data, ensure_ascii=False, indent=2).encode("utf-8")
            _atomic_write_bytes(index_path, index_bytes)

    def flush(self, timeout: float = 5.0) -> None:
        """Wait for currently queued background avatar writes (useful for tests/shutdown)."""
        with self._lock:
            pending = list(self._pending)
        if pending:
            concurrent.futures.wait(pending, timeout=timeout)


_default_service: Optional[ChatAvatarService] = None
_service_lock = threading.Lock()


def get_chat_avatar_service() -> ChatAvatarService:
    global _default_service
    if _default_service is None:
        with _service_lock:
            if _default_service is None:
                _default_service = ChatAvatarService()
    return _default_service
