"""Atomic media publication shared by clipboard downloads and sticker caches."""

from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, TypeVar
from weakref import WeakValueDictionary

from mabowx.core.locks import check_emergency_stop, poll_wait
from mabowx.logger import wxlog


_T = TypeVar("_T")
_media_copy_locks = WeakValueDictionary()
_media_copy_locks_guard = threading.Lock()


def require_media_budget(deadline: float) -> None:
    check_emergency_stop()
    if time.monotonic() >= deadline:
        raise TimeoutError("媒体操作总预算已用尽")


def is_media_file_lock_error(error: OSError) -> bool:
    return isinstance(error, PermissionError) or getattr(error, "winerror", None) in {32, 33}


def retry_media_file_io(operation: Callable[[], _T], deadline: float) -> _T:
    delay = 0.025
    while True:
        require_media_budget(deadline)
        try:
            return operation()
        except OSError as exc:
            if not is_media_file_lock_error(exc) or time.monotonic() >= deadline:
                raise
            poll_wait(deadline, delay)
            delay = min(0.2, delay * 2)


def commit_media_file(
    target: Path, stage: Callable[[Path], None], *, deadline: float,
    reuse_existing: Callable[[], bool] | None = None,
) -> Path:
    """Serialize writes to a target and publish only after staging succeeds."""
    require_media_budget(deadline)
    directory = retry_media_file_io(target.parent.resolve, deadline)
    key = os.path.normcase(str(directory / target.name))
    with _media_copy_locks_guard:
        lock = _media_copy_locks.setdefault(key, threading.Lock())
    if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise TimeoutError(f"等待媒体文件写入超时: {target.name}")
    temporary = None
    try:
        if reuse_existing is not None and retry_media_file_io(reuse_existing, deadline):
            return target
        retry_media_file_io(lambda: target.parent.mkdir(parents=True, exist_ok=True), deadline)
        staging = retry_media_file_io(
            lambda: tempfile.NamedTemporaryFile(
                dir=target.parent, prefix=".mabowx-", suffix=".tmp", delete=False,
            ),
            deadline,
        )
        with staging:
            temporary = Path(staging.name)

        retry_media_file_io(lambda: stage(temporary), deadline)
        retry_media_file_io(lambda: os.replace(temporary, target), deadline)
        return target
    finally:
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        except OSError as exc:
            wxlog.warning(f"无法清理媒体临时文件 {temporary.name}: {exc}")
        finally:
            lock.release()
