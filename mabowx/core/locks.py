"""进程内可重入、交互优先的 UI 事务和紧急停止开关。"""

from __future__ import annotations

import functools
import logging
import math
import sys
import threading
import time
import weakref
from collections import deque
from contextlib import contextmanager
from typing import Iterator

from mabowx.param import WxParam


class EmergencyStopError(RuntimeError):
    """The operator stopped WeChat automation."""


_stop = threading.Event()
_stop_lock = threading.Lock()
_reason: str | None = None
_conditions = weakref.WeakSet()


def interruptible_condition() -> threading.Condition:
    condition = threading.Condition()
    with _stop_lock:
        _conditions.add(condition)
    return condition


def trigger_emergency_stop(reason: str = "emergency_stop") -> None:
    global _reason
    with _stop_lock:
        _reason = reason
        _stop.set()
        conditions = list(_conditions)
    for condition in conditions:
        with condition:
            condition.notify_all()


def clear_emergency_stop() -> None:
    global _reason
    with _stop_lock:
        _stop.clear()
        _reason = None


def is_emergency_stopped() -> bool:
    return _stop.is_set()


def emergency_stop_reason() -> str | None:
    with _stop_lock:
        return _reason


def check_emergency_stop() -> None:
    if _stop.is_set():
        raise EmergencyStopError(emergency_stop_reason() or "emergency_stop")


def interruptible_sleep(seconds: float) -> None:
    if _stop.wait(seconds):
        raise EmergencyStopError(emergency_stop_reason() or "emergency_stop")


class _PriorityRLock:
    def __init__(self) -> None:
        self._condition = interruptible_condition()
        self._owner: int | None = None
        self._depth = 0
        self._high_queue: deque[object] = deque()
        self._low_queue: deque[object] = deque()

    def acquire(self, blocking: bool = True, timeout: float = -1, *, priority: str = "high") -> bool:
        if priority not in ("high", "low"):
            raise ValueError(f"Invalid UI lock priority: {priority!r}")
        if not blocking and timeout != -1:
            raise ValueError("can't specify a timeout for a non-blocking call")
        if timeout > threading.TIMEOUT_MAX:
            raise OverflowError("timeout exceeds threading.TIMEOUT_MAX")
        if timeout != -1 and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be non-negative or -1")

        ident = threading.get_ident()
        if self._owner == ident:
            # 只有持有锁的线程会修改自己的重入深度。
            self._depth += 1
            return True

        deadline = None if timeout == -1 else time.monotonic() + timeout
        with self._condition:
            queue = self._high_queue if priority == "high" else self._low_queue
            waiter = object()
            queue.append(waiter)
            try:
                while (
                    self._owner is not None
                    or queue[0] is not waiter
                    or (priority == "low" and self._high_queue)
                ):
                    check_emergency_stop()
                    if not blocking:
                        return False
                    remaining = _remaining(deadline)
                    if remaining == 0 or not self._condition.wait(remaining):
                        return False
                check_emergency_stop()
                self._owner = ident
                self._depth = 1
                return True
            finally:
                queue.remove(waiter)
                if self._owner != ident:
                    self._condition.notify_all()

    def release(self) -> None:
        with self._condition:
            if self._owner != threading.get_ident():
                raise RuntimeError("cannot release un-acquired lock")
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._condition.notify_all()


_thread_lock = _PriorityRLock()
_polling_context = threading.local()
_transaction_timing = threading.local()
# Compatibility with applications that previously patched this private hook.
_open_named_mutex = None


def _remaining(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def current_ui_deadline() -> float | None:
    return getattr(_transaction_timing, "deadline", None)


def deadline_after(timeout: float, deadline: float | None = None) -> float:
    local = time.monotonic() + max(0.0, timeout)
    return min(limit for limit in (local, deadline, current_ui_deadline()) if limit is not None)


def poll_wait(deadline: float, interval: float = 0.025) -> None:
    check_emergency_stop()
    remaining = min(interval, _remaining(deadline))
    if remaining > 0:
        time.sleep(remaining)
    check_emergency_stop()


class UITransactionTimeout(TimeoutError):
    """The UI transaction could not acquire its lock within the budget."""


@contextmanager
def background_ui_polling() -> Iterator[None]:
    """将当前线程中未指定优先级的 UI 事务设为低优先级。"""
    previous = getattr(_polling_context, "active", False)
    _polling_context.active = True
    try:
        yield
    finally:
        _polling_context.active = previous


def last_lock_wait_ms() -> float | None:
    """Lock acquisition time of this thread's most recently completed transaction."""
    return getattr(_transaction_timing, "wait_ms", None)


def reset_lock_wait_ms() -> None:
    _transaction_timing.wait_ms = None


@contextmanager
def ui_transaction(
    timeout: float | None = 30.0, *, deadline: float | None = None,
    priority: str | None = None, operation: str | None = None,
) -> Iterator[None]:
    """把一段 UI 操作串行化。"""
    if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
        raise ValueError("UI transaction timeout must be a finite non-negative number")

    check_emergency_stop()
    started_at = time.perf_counter()
    previous_deadline = current_ui_deadline()
    if previous_deadline is not None:
        deadline = previous_deadline if deadline is None else min(deadline, previous_deadline)
    lock_deadline = deadline if timeout is None else deadline_after(timeout, deadline)
    remaining = _remaining(lock_deadline)
    if priority is None:
        priority = "low" if getattr(_polling_context, "active", False) else "high"
    if not _thread_lock.acquire(timeout=-1 if remaining is None else remaining, priority=priority):
        check_emergency_stop()
        raise UITransactionTimeout("等待 mabowx UI 事务锁超时")

    acquired = time.perf_counter()
    outer = _thread_lock._depth == 1
    _transaction_timing.deadline = deadline
    try:
        check_emergency_stop()
        yield
    finally:
        _transaction_timing.deadline = previous_deadline
        held = time.perf_counter() - acquired
        _transaction_timing.wait_ms = (acquired - started_at) * 1000
        _thread_lock.release()
        if outer and held >= WxParam.UI_LOCK_WARN_SECONDS:
            if operation is None:
                # contextlib.__exit__ resumes this generator from the with statement.
                operation = sys._getframe(2).f_code.co_name
            logging.getLogger("mabowx").warning("UI 交互锁长时间持有 operation=%s held_sec=%.3f",
                                                operation, held)


def uilock(func=None, *, budget: float | None = None):
    """Serialize UI work, optionally starting its deadline before lock acquisition."""
    if func is None:
        return functools.partial(uilock, budget=budget)

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        deadline = kwargs.get("deadline")
        if budget is not None and deadline is None:
            deadline = kwargs["deadline"] = deadline_after(budget)
        with ui_transaction(deadline=deadline, operation=func.__qualname__):
            return func(*args, **kwargs)

    return wrapper
