"""主窗口 HWND/PID 缓存。缓存必须经过验证才可以使用。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULT_CACHE_DIR = Path.home() / ".mabowx" / "runtime"
DEFAULT_CACHE_FILE = DEFAULT_CACHE_DIR / "window_cache.json"
DEFAULT_TTL = 300.0


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    # Lock a stable sidecar since replacing the data file changes its identity.
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield


class WindowCache:
    """支持多线程和多实例的 JSON 窗口缓存。"""

    def __init__(
        self,
        cache_file: Path | str | None = None,
        ttl: float = DEFAULT_TTL,
        validator: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self.cache_file = Path(cache_file) if cache_file else DEFAULT_CACHE_FILE
        self.ttl = ttl
        self.validator = validator or (lambda entry: True)
        self._lock = threading.RLock()
        self._lock_file = self.cache_file.with_name(f"{self.cache_file.name}.lock")

    def _read_entries(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, key: str) -> dict[str, Any] | None:
        try:
            with self._lock:
                if not self.cache_file.exists():
                    return None
                with _file_lock(self._lock_file):
                    entry = self._read_entries().get(key)
        except OSError:
            return None
        if not isinstance(entry, dict):
            return None
        try:
            timestamp = float(entry.get("timestamp", 0))
        except (TypeError, ValueError, OverflowError):
            return None
        if self.ttl > 0 and time.time() - timestamp > self.ttl:
            return None
        return entry if self.validator(entry) else None

    def put(self, key: str, **fields: Any) -> None:
        try:
            with self._lock:
                self.cache_file.parent.mkdir(parents=True, exist_ok=True)
                with _file_lock(self._lock_file):
                    entries = self._read_entries()
                    entries[key] = {"timestamp": time.time(), **fields}
                    self._save(entries)
        except (OSError, TypeError, ValueError, RecursionError):
            # The cache is best effort. A failed write keeps the previous file.
            pass

    def clear(self) -> None:
        try:
            with self._lock:
                if not self.cache_file.parent.is_dir():
                    return
                with _file_lock(self._lock_file):
                    self.cache_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _save(self, entries: dict[str, Any]) -> None:
        pending = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.cache_file.parent,
                prefix=f".{self.cache_file.name}.", suffix=".tmp", delete=False,
            ) as stream:
                pending = Path(stream.name)
                json.dump(entries, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, self.cache_file)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
