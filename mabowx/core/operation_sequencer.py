"""Per-chat ordering for delayed stateful UI operations."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Hashable

from .locks import check_emergency_stop, interruptible_condition


@dataclass(eq=False)
class _PendingOperation:
    sequence: int
    ticket: int


class OrderedOperationSequencer:
    """Serialize operations per scope, preferring the oldest delivery.

    HTTP handlers can reach :meth:`Message.download` in a different order from
    the listener callbacks that created the messages.  A short coalescing
    window lets an older delivery enter first, while an active operation keeps
    all later work queued.  This belongs to the UI library because callers
    should not need to understand WeChat's stateful message list.
    """

    def __init__(
        self,
        *,
        reorder_window_seconds: float = 0.0,
        wait_timeout_seconds: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.reorder_window_seconds = max(0.0, float(reorder_window_seconds))
        self.wait_timeout_seconds = max(0.1, float(wait_timeout_seconds))
        self._clock = clock
        self._condition = interruptible_condition()
        self._pending: dict[Hashable, list[_PendingOperation]] = {}
        self._active: set[Hashable] = set()
        self._next_ticket = 0

    def run(
        self,
        scope: Hashable,
        sequence: int,
        operation: Callable[[], Any],
        *,
        deadline: float | None = None,
    ) -> Any:
        started_waiting = self._clock()
        with self._condition:
            self._next_ticket += 1
            pending = _PendingOperation(
                sequence=int(sequence or 0),
                ticket=self._next_ticket,
            )
            self._pending.setdefault(scope, []).append(pending)
            self._condition.notify_all()

            try:
                while True:
                    check_emergency_stop()
                    elapsed = self._clock() - started_waiting
                    remaining = self.wait_timeout_seconds - elapsed
                    if deadline is not None:
                        remaining = min(remaining, deadline - self._clock())
                    if remaining <= 0:
                        raise TimeoutError(f"等待有序 UI 操作超时: scope={scope!r} sequence={sequence!r}")

                    queue = self._pending[scope]
                    first = min(queue, key=lambda item: (
                        item.sequence if item.sequence > 0 else 2**63, item.ticket,
                    ))
                    if scope not in self._active and first is pending:
                        delay = self.reorder_window_seconds - elapsed
                        if delay <= 0 or len(queue) > 1:
                            self._active.add(scope)
                            break
                        remaining = min(remaining, delay)
                    self._condition.wait(remaining)
            finally:
                self._remove_pending_locked(scope, pending)
                self._condition.notify_all()

        try:
            check_emergency_stop()
            return operation()
        finally:
            with self._condition:
                self._active.discard(scope)
                self._condition.notify_all()

    def _remove_pending_locked(
        self,
        scope: Hashable,
        pending: _PendingOperation,
    ) -> None:
        queue = self._pending[scope]
        queue.remove(pending)
        if not queue:
            del self._pending[scope]
