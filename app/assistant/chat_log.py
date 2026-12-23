"""Assistant 聊天记录管理器。"""

import atexit
import os
import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import List, Dict, Any, Optional
from pathlib import Path

logger = logging.getLogger(__name__)

# Managers in different plugins share the same projection and chat ordering.
_CHAT_LOCKS = {}
_COUNT_HIGH_WATER = {}
_CACHE_LOCK = threading.RLock()
_FLUSH_LOCK = threading.Lock()
_pending = set()
_flush_timer = None


def _chat_lock(chat_name):
    with _CACHE_LOCK:
        if chat_name not in _CHAT_LOCKS:
            _CHAT_LOCKS[chat_name] = threading.RLock()
        return _CHAT_LOCKS[chat_name]


def _replace_lines(path, lines):
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as target:
            target.writelines(lines)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def flush_counts():
    """Coalesce counter writes. The committed archive carries the durable cursor."""
    global _flush_timer
    with _FLUSH_LOCK:
        with _CACHE_LOCK:
            if _flush_timer:
                _flush_timer.cancel()
                _flush_timer = None
            snapshots = {p: dict(_COUNT_HIGH_WATER[p]) for p in _pending if p in _COUNT_HIGH_WATER}
            _pending.clear()
        for path, counts in snapshots.items():
            try:
                _replace_lines(path, [json.dumps(counts, ensure_ascii=False, indent=2)])
            except OSError as exc:
                logger.warning("保存聊天累计计数失败: %s", exc)


atexit.register(flush_counts)


def local_message_time(value: str | float = "") -> tuple[str, str]:
    """Return the host-local display time and an unambiguous archive time."""
    if isinstance(value, (int, float)):
        # A naive local datetime can make Windows probe a negative timestamp
        # around the Unix epoch when resolving DST. Start from the known instant.
        moment = datetime.fromtimestamp(value, timezone.utc).astimezone()
    else:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.now()
    local = moment.astimezone()
    return local.strftime("%Y-%m-%d %H:%M:%S"), (moment if moment.tzinfo else local).isoformat()


class ChatLogManager:
    """聊天记录管理器"""

    INTERNAL_ACTION_MARKERS = {"[发送文件]", "[文件回复]"}

    def __init__(self):
        self.log_dir = Path("data/chat_logs")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.counts_path = Path("data/chat_log_counts.json")
        logger.info(f"📝 ChatLogManager初始化，日志目录: {self.log_dir}")

    @property
    def archive(self):
        from app.history.store import shared_archive
        return shared_archive((self.log_dir.parent / "chat_archive").absolute())

    def _read_counts(self) -> Dict[str, int]:
        try:
            with self.counts_path.open(encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("聊天累计计数文件不是 JSON object")
            return {str(k): max(0, int(v)) for k, v in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            logger.warning(f"⚠️ 读取聊天累计计数失败，将使用进程内高水位和日志行数兜底: {exc}")
            return {}

    def _counts(self):
        path = self.counts_path.absolute()
        with _CACHE_LOCK:
            if path not in _COUNT_HIGH_WATER:
                _COUNT_HIGH_WATER[path] = self._read_counts()
            return _COUNT_HIGH_WATER[path]

    def _set_count(self, chat_name, value):
        global _flush_timer
        with _CACHE_LOCK:
            counts = self._counts()
            if value is None:
                counts.pop(chat_name, None)
            else:
                counts[chat_name] = value
            _pending.add(self.counts_path.absolute())
            if _flush_timer is None:
                _flush_timer = threading.Timer(2, flush_counts)
                _flush_timer.daemon = True
                _flush_timer.start()

    def _count_log_lines(self, chat_name: str) -> int:
        log_path = self.log_dir / f"{chat_name}.jsonl"
        if not log_path.exists():
            return 0
        try:
            with open(log_path, "rb") as f:
                return sum(1 for line in f if line.strip())
        except Exception as e:
            logger.error(f"❌ 统计聊天记录行数失败: {e}")
            return 0

    def _retained_sequence_high_water(self, chat_name: str) -> int:
        """Recover the latest stored sequence even if the counter file was stale.

        Only a bounded tail is read. New-format rows always carry their own
        sequence, so a crash between the JSONL append and counter-file replace
        cannot cause a sequence number to be reused after restart.
        """
        log_path = self.log_dir / f"{chat_name}.jsonl"
        if not log_path.exists():
            return 0
        try:
            with open(log_path, "rb") as stream:
                stream.seek(0, os.SEEK_END)
                remaining = stream.tell()
                tail = b""
                while remaining > 0 and len(tail) < 1024 * 1024:
                    chunk_size = min(65536, remaining)
                    remaining -= chunk_size
                    stream.seek(remaining)
                    tail = stream.read(chunk_size) + tail
                    for raw_line in reversed(tail.splitlines()):
                        try:
                            row = json.loads(raw_line.decode("utf-8"))
                            sequence = int(row.get("log_sequence") or 0)
                        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                            continue
                        if sequence > 0:
                            return sequence
            return 0
        except Exception as exc:
            logger.warning(f"⚠️ 恢复聊天消息序号失败: {exc}")
            return 0

    def _message_count_floor(self, chat_name: str) -> int:
        with _chat_lock(chat_name):
            cached = self._counts().get(chat_name, 0)
            archived = self.archive.live_high_water(chat_name)
            if cached and archived:
                return max(cached, archived)
            return max(cached, archived, self._retained_sequence_high_water(chat_name),
                       self._count_log_lines(chat_name))

    def ensure_minimum_count(self, chat_name: str, minimum: int) -> int:
        """Persist a known cumulative-count floor without decrementing it."""
        with _chat_lock(chat_name):
            count = max(self._message_count_floor(chat_name), int(minimum or 0))
            if count > self._counts().get(chat_name, 0):
                self._set_count(chat_name, count)
            return count

    def save_message(
        self,
        chat_name: str,
        sender: str,
        content: str,
        *,
        sender_id: str = "",
        sender_remark: str = "",
        is_bot: bool = False,
        message_type: str = "",
        source_message_id: str = "",
        source_id_namespace: str = "wx_action",
        occurred_at: str = "",
        received_at: str | float = "",
        metadata: Optional[Dict[str, Any]] = None,
        image_enrichment: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """保存获准记录的新消息；不影响历史查询或手动导入。"""
        from app.services.chat_logging_policy import is_chat_logging_enabled
        if not is_chat_logging_enabled(chat_name):
            return None
        log_path = self.log_dir / f"{chat_name}.jsonl"
        row_id = uuid.uuid4().hex

        with _chat_lock(chat_name):
            try:
                timestamp, received_iso = local_message_time(received_at)
                archive_time = local_message_time(occurred_at)[1] if occurred_at else received_iso
                log_sequence = self._message_count_floor(chat_name) + 1
                with open(log_path, "a", encoding="utf-8") as f:
                    row = {
                        "id": row_id,
                        "time": timestamp,
                        "sender": sender,
                        "content": content,
                        # Unlike a physical line number, this sequence survives
                        # retention cleanup and lets the assistant request the
                        # exact A->B suffix without relying on a tail-length
                        # guess.
                        "log_sequence": log_sequence,
                    }
                    if str(sender_id or "").strip():
                        row["sender_id"] = str(sender_id).strip()
                    if str(sender_remark or "").strip():
                        row["sender_remark"] = str(sender_remark).strip()
                    if is_bot:
                        row["is_bot"] = True
                    if str(message_type or "").strip():
                        row["message_type"] = str(message_type).strip()
                    if str(source_message_id or "").strip():
                        row["source_message_id"] = str(source_message_id).strip()
                        row["source_id_namespace"] = source_id_namespace
                    if metadata:
                        row["metadata"] = dict(metadata)
                    if image_enrichment:
                        row["image_enrichment"] = dict(image_enrichment)
                    if occurred_at:
                        row["occurred_at"] = occurred_at
                    row["time_source"] = "platform" if occurred_at else "received"
                    # Archive is authoritative. The legacy JSONL remains a
                    # compatibility projection for existing cursor consumers.
                    self.archive.append(chat_name, {**row, "occurred_at": archive_time})
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                    f.flush()

                self._set_count(chat_name, log_sequence)
                logger.debug(f"📝 保存聊天记录成功: {chat_name} - {sender}")
                return row_id
            except Exception as e:
                logger.error(f"❌ 保存聊天记录失败: {e}")
                return None

    def update_attachment(self, chat_name: str, row_id: str, attachment: Dict) -> bool:
        """Revise attachment metadata without replacing image observations or order."""
        return self.archive.revise_attachment(chat_name, row_id, attachment) is not None

    def update_image_enrichment(
        self,
        chat_name: str,
        row_id: str,
        *,
        description: str = "",
        status: str = "completed",
        error: str = "",
    ) -> bool:
        """Write a revision to the archive without rewriting the legacy projection."""
        if not row_id:
            return False
        return self.archive.revise(chat_name, row_id, image_enrichment={
            "description": str(description or "").strip(),
            "status": str(status or "completed").strip() or "completed",
            "error": str(error or "").strip()[:1000],
        })

    def _is_internal_action_message(self, message: Dict[str, Any]) -> bool:
        """Return whether a legacy log row is an internal action, not chat text."""
        content = str(message.get("content") or "").strip()
        return content in self.INTERNAL_ACTION_MARKERS

    def remove_emoji_from_last_message(self, chat_name: str, emoji: str = " ⛓️💥") -> None:
        """剥离最新一条记录中附加的特定表情符号（用于清理搜索失败等显示用的临时标记）"""
        log_path = self.log_dir / f"{chat_name}.jsonl"
        if not log_path.exists():
            return

        with _chat_lock(chat_name):
            try:
                with open(log_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()

                if not lines:
                    return

                last_line = lines[-1].strip()
                if not last_line:
                    return

                msg_data = json.loads(last_line)
                content = msg_data.get("content", "")

                if content.endswith(emoji):
                    msg_data["content"] = content[:-len(emoji)]
                    lines[-1] = json.dumps(msg_data, ensure_ascii=False) + "\n"

                    _replace_lines(log_path, lines)
                    logger.debug(f"📝 成功清理聊天记录中的表情标记: {chat_name}")

            except Exception as e:
                logger.error(f"❌ 清理聊天记录表情失败: {e}")

    def get_context_messages(self, chat_name: str, limit: int = 100, *, wait_attachments: bool = False) -> List[Dict]:
        """获取上下文消息"""
        if wait_attachments:
            from app.history.attachments import wait_for_attachments
            wait_for_attachments(chat_name)
        archived = self.archive.recent(chat_name, limit)
        if archived:
            from app.history.context import message_content, collapse_assistant_log_pairs

            for row in archived:
                row["content"] = message_content(row)
            return collapse_assistant_log_pairs([row for row in archived if not self._is_internal_action_message(row)])
        log_path = self.log_dir / f"{chat_name}.jsonl"

        if not log_path.exists():
            logger.debug(f"📝 聊天记录文件不存在: {chat_name}")
            return []

        try:
            # 尝试多种编码方式读取文件
            encodings = ['utf-8', 'gbk', 'gb2312', 'cp936']
            content = None

            for encoding in encodings:
                try:
                    with open(log_path, encoding=encoding) as f:
                        content = f.readlines()[-limit:]
                        break
                except (UnicodeDecodeError, LookupError):
                    continue

            if content is None:
                # 如果所有编码都失败，使用错误替换模式
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    content = f.readlines()[-limit:]
                    logger.warning(f"⚠️ 使用错误替换模式读取聊天记录: {chat_name}")

            # 解析 JSON，跳过损坏的行
            messages = []
            for line in content:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                    if self._is_internal_action_message(message):
                        continue
                    messages.append(message)
                except json.JSONDecodeError as e:
                    logger.warning(f"⚠️ 跳过损坏的聊天记录行: {e}")
                    continue

            logger.debug(f"📝 获取聊天上下文成功: {chat_name}, 消息数: {len(messages)}")
            from app.history.context import collapse_assistant_log_pairs
            return collapse_assistant_log_pairs(messages)

        except Exception as e:
            logger.error(f"❌ 读取聊天记录失败: {e}")
            return []

    def get_messages_after_sequence(
        self,
        chat_name: str,
        *,
        after_sequence: int,
        through_sequence: Optional[int] = None,
        limit: int = 20000,
    ) -> List[Dict]:
        """Read the retained messages in a durable per-chat sequence range.

        Rows created before ``log_sequence`` was introduced are assigned a
        deterministic sequence from the cumulative high-water mark and their
        physical position.  This keeps persisted anchors created by older
        versions resumable after an upgrade and after normal retention cleanup.
        """
        log_path = self.log_dir / f"{chat_name}.jsonl"
        if not log_path.exists() or limit <= 0:
            return []

        start = max(0, int(after_sequence or 0))
        end = (
            max(start, int(through_sequence))
            if through_sequence is not None
            else self.count_messages(chat_name)
        )
        if end <= start:
            return []

        with _chat_lock(chat_name):
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    raw_lines = [line for line in f if line.strip()]

                cumulative = max(self.count_messages(chat_name), len(raw_lines))
                legacy_base = max(0, cumulative - len(raw_lines))
                messages: List[Dict[str, Any]] = []
                for index, line in enumerate(raw_lines, start=1):
                    try:
                        message = json.loads(line)
                    except json.JSONDecodeError as exc:
                        logger.warning(f"⚠️ 跳过损坏的聊天记录行: {exc}")
                        continue

                    try:
                        sequence = int(message.get("log_sequence") or 0)
                    except (TypeError, ValueError):
                        sequence = 0
                    if sequence <= 0:
                        sequence = legacy_base + index
                    if sequence <= start or sequence > end:
                        continue
                    if self._is_internal_action_message(message):
                        continue
                    message["_log_sequence"] = sequence
                    # Memory consumers historically read ``_log_cursor``.
                    # Keep that field as a compatibility alias, but give it
                    # the durable sequence value rather than a physical line
                    # number that can be reused after retention cleanup.
                    message["_log_cursor"] = sequence
                    messages.append(message)
                    if len(messages) >= limit:
                        break
                return messages
            except Exception as exc:
                logger.error(f"❌ 按消息序号读取聊天记录失败: {exc}")
                return []

    def count_log_messages(self, chat_name: str) -> int:
        """Return the physical JSONL cursor, independent of cumulative counters."""
        return self._count_log_lines(chat_name)

    def get_messages_range(
        self,
        chat_name: str,
        *,
        start_cursor: int,
        end_cursor: int,
        limit: int,
    ) -> List[Dict]:
        """Read a contiguous physical-log range and annotate each row cursor."""
        log_path = self.log_dir / f"{chat_name}.jsonl"
        if not log_path.exists() or end_cursor <= start_cursor or limit <= 0:
            return []

        start = max(0, int(start_cursor or 0))
        end = max(start, int(end_cursor or 0))
        messages: List[Dict[str, Any]] = []
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                for zero_index, line in enumerate(islice(f, start, end), start=start):
                    value = line.strip()
                    if not value:
                        continue
                    try:
                        message = json.loads(value)
                    except json.JSONDecodeError as e:
                        logger.warning(f"⚠️ 跳过损坏的聊天记录行: {e}")
                        continue
                    if self._is_internal_action_message(message):
                        continue
                    message["_log_cursor"] = zero_index + 1
                    messages.append(message)
                    if len(messages) >= limit:
                        break
            return messages
        except Exception as e:
            logger.error(f"❌ 按游标读取聊天记录失败: {e}")
            return []

    def count_messages(self, chat_name: str) -> int:
        """统计指定聊天的累计消息数，不受日志清理影响。"""
        return self._message_count_floor(chat_name)

    def format_context(self, messages: List[Dict]) -> str:
        """格式化上下文消息"""
        if not messages:
            return "（无历史消息）"

        formatted = []
        for msg in messages:
            if self._is_internal_action_message(msg):
                continue
            formatted.append(f"[{msg['sender']}]: {msg['content']}")

        context = "\n".join(formatted)
        logger.debug(f"📝 格式化上下文完成，长度: {len(context)}")
        return context

    def _sanitize_name(self, name: str) -> str:
        """将发送者名字转换为符合OpenAI规范的格式

        OpenAI API 对 name 字段的要求:
        - 只能包含字母、数字、下划线和连字符
        - 长度不超过64字符

        策略:
        1. 如果是纯英文/数字,直接使用
        2. 如果包含中文,转换为拼音
        3. 其他字符替换为下划线
        """
        import re

        # 检查是否包含中文字符
        has_chinese = bool(re.search(r'[\u4e00-\u9fff]', name))

        if has_chinese:
            try:
                # 尝试导入pypinyin进行拼音转换
                from pypinyin import lazy_pinyin, Style
                # 转换为拼音,首字母大写
                pinyin_parts = lazy_pinyin(name, style=Style.NORMAL)
                # 将拼音首字母大写并连接
                sanitized = ''.join([p.capitalize() for p in pinyin_parts])
            except ImportError:
                # 如果pypinyin未安装,使用hash作为后备方案
                import hashlib
                # 使用名字的hash值前8位作为唯一标识
                name_hash = hashlib.md5(name.encode()).hexdigest()[:8]
                sanitized = f"user_{name_hash}"
        else:
            # 移除非法字符,只保留字母数字下划线连字符
            sanitized = re.sub(r'[^a-zA-Z0-9_-]', '_', name)

        # 如果清理后为空,使用默认值
        if not sanitized or sanitized == '_' * len(sanitized):
            return "user"

        # 限制长度
        return sanitized[:64]

    def format_messages_array(self, messages: List[Dict], bot_name: str = None) -> List[Dict]:
        """将历史消息转换为OpenAI消息格式的数组

        Args:
            messages: 原始消息列表
            bot_name: 机器人名称，用于识别是否为助手消息
        """
        if not messages:
            return []

        formatted_messages = []
        for msg in messages:
            if self._is_internal_action_message(msg):
                continue
            sender = msg['sender']
            content = msg['content']

            if msg.get("is_bot") or (bot_name and sender == bot_name):
                # 机器人自己的消息 -> assistant
                formatted_messages.append({
                    "role": "assistant",
                    "content": content
                })
            else:
                # 用户的消息 -> user，并在内容前加名字以便区分
                formatted_messages.append({
                    "role": "user",
                    "name": self._sanitize_name(sender),  # 使用清理后的真实发送者名字
                    "content": f"[{sender}]: {content}"
                })

        logger.debug(f"📝 格式化消息数组完成，消息数: {len(formatted_messages)}")
        return formatted_messages

    def clear_chat_log(self, chat_name: str) -> bool:
        """清除指定聊天的记录"""
        log_path = self.log_dir / f"{chat_name}.jsonl"
        with _chat_lock(chat_name):
            try:
                if log_path.exists():
                    log_path.unlink()
                    self._set_count(chat_name, None)
                    logger.info(f"📝 清除聊天记录成功: {chat_name}")
                    return True
                else:
                    logger.warning(f"📝 聊天记录文件不存在: {chat_name}")
                    return False
            except Exception as e:
                logger.error(f"❌ 清除聊天记录失败: {e}")
                return False

    def get_chat_list(self) -> List[str]:
        """获取所有有聊天记录的聊天名称"""
        try:
            chat_files = list(self.log_dir.glob("*.jsonl"))
            chat_names = [f.stem for f in chat_files]
            logger.debug(f"📝 获取聊天列表: {len(chat_names)} 个聊天")
            return chat_names
        except Exception as e:
            logger.error(f"❌ 获取聊天列表失败: {e}")
            return []

    def cleanup_logs(self, max_days: int = None, max_size_mb: int = None) -> None:
        """清理过期的聊天记录

        Args:
            max_days: 保留的天数，None表示不限制
            max_size_mb: 单个文件最大大小(MB)，None表示不限制
        """
        cutoff = datetime.now() - timedelta(days=max_days) if max_days is not None else None
        for path in self.log_dir.glob("*.jsonl"):
            with _chat_lock(path.stem):
                try:
                    if not path.exists():
                        continue
                    with path.open(encoding="utf-8") as source:
                        lines = source.readlines()
                    # Never remove a legacy row before its archive import commits.
                    retained, batch = [], []
                    for index, line in enumerate(lines, 1):
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        row["_source_record_id"] = str(row.get("id") or f"{path.name}:{index}")
                        batch.append(row)
                        if len(batch) >= 1000:
                            self.archive.append_many(path.stem, batch, source="legacy_chat_log")
                            batch = []
                        if cutoff is None or datetime.strptime(row["time"], "%Y-%m-%d %H:%M:%S") >= cutoff:
                            retained.append(line)
                    if batch:
                        self.archive.append_many(path.stem, batch, source="legacy_chat_log")
                    if max_size_mb is not None:
                        remaining = max_size_mb * 1024 * 1024
                        for index in range(len(retained) - 1, -1, -1):
                            remaining -= len(retained[index].encode("utf-8"))
                            if remaining < 0:
                                retained = retained[index + 1:]
                                break
                    if len(retained) != len(lines):
                        _replace_lines(path, retained)
                        logger.info("清理聊天记录 %s，保留 %d 条", path.name, len(retained))
                except Exception:
                    logger.exception("清理聊天记录失败: %s", path.name)
