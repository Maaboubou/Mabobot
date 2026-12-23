"""Leased generations, original-run control and bounded shared-account workers."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
import threading
import time
from typing import Callable

from app.services.execution_contracts import ExecutionError, TaskContext
from app.services.antigravity_input import OWNER_SOURCE, SCHEDULE_PURPOSE


class RunHandle:
    """Cancellation is a request until both native work and tools have drained."""
    def __init__(self, context, attempt_id, generation, *, persist_cancel, cancel, append=None, native_lease_id=""):
        self.context, self.attempt_id, self.generation = context, attempt_id, generation
        self.session_id = self.turn_id = ""
        self.native_lease_id = native_lease_id
        self._persist_cancel, self._cancel, self._append = persist_cancel, cancel, append
        self.cancel_requested = threading.Event()
        self.schedule_cancelled = None
        self._terminal, self._drained = threading.Event(), threading.Event()
        self._drained.set()
        self._lock = threading.RLock()
        self._tool_count = 0
        self.result = None
        self._teamwork_progress = None

    def bind(self, session_id, turn_id=""):
        with self._lock:
            self.session_id, self.turn_id = session_id, turn_id
            cancelled = self.cancel_requested.is_set()
        if cancelled:
            self._cancel(self)

    def cancel(self):
        with self._lock:
            if self.cancel_requested.is_set():
                return
            self._persist_cancel(self.context.run_id)
            self.cancel_requested.set()
        self._cancel(self)

    def append(self, text, *, input_id=None):
        if self.cancel_requested.is_set() or self._terminal.is_set():
            raise ExecutionError("invalid_state", "Cannot append to a cancelled or completed run")
        if self._append is None:
            raise ExecutionError("append_unsupported", "This engine requires a separately queued next turn")
        if self.native_lease_id:
            return self._append(self, text, input_id=input_id)
        return self._append(self, text)

    def record_teamwork_progress(self, sequence, text):
        with self._lock:
            previous = self._teamwork_progress
            if (self.cancel_requested.is_set() or self._terminal.is_set()
                    or previous and sequence <= previous["sequence"]):
                return False
            self._teamwork_progress = {"sequence": sequence, "text": text}
            return previous is None or text != previous["text"]

    @property
    def teamwork_progress(self):
        with self._lock:
            if self._teamwork_progress and not (self.cancel_requested.is_set() or self._terminal.is_set()):
                return self._teamwork_progress.copy()
            return None

    @contextmanager
    def tool(self):
        with self._lock:
            if self.cancel_requested.is_set() or self._terminal.is_set():
                raise ExecutionError("cancelled", "Run no longer accepts tools")
            self._tool_count += 1
            self._drained.clear()
        try:
            yield self.context
        finally:
            with self._lock:
                self._tool_count -= 1
                if self._tool_count == 0:
                    self._drained.set()

    def complete(self, result):
        with self._lock:
            self.result = result
            self._terminal.set()

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        if not self._terminal.wait(timeout):
            return False
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        return self._drained.wait(remaining)

    @property
    def status(self):
        if self._terminal.is_set() and self._drained.is_set():
            return "cancelled" if self.cancel_requested.is_set() else "completed"
        return "cancel_requested" if self.cancel_requested.is_set() else "running"


@dataclass
class _Generation:
    key: tuple
    factory: Callable
    runtime: object = None
    pins: int = 0
    leases: int = 0
    retiring: bool = False
    revoked: bool = False
    last_used: float = field(default_factory=time.monotonic)
    start_lock: threading.Lock = field(default_factory=threading.Lock)


class RuntimeLease:
    def __init__(self, registry, entry):
        self.registry, self.entry = registry, entry
        self.runtime = entry.runtime
        self.generation = entry.key[-1]
        self._released = False

    def release(self):
        with self.registry._lock:
            if self._released:
                return
            self._released = True
            self.entry.leases -= 1
            self.entry.last_used = time.monotonic()
        self.registry.reap()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()


class ConfigPin:
    def __init__(self, registry, entry):
        self.registry, self.entry, self._released = registry, entry, False

    def release(self):
        with self.registry._lock:
            if self._released:
                return
            self._released = True
            self.entry.pins -= 1
        self.registry.reap()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()


class RuntimeRegistry:
    def __init__(self, *, durable_pins=lambda *key: 0):
        self._lock = threading.RLock()
        self._entries = {}
        self._durable_pins = durable_pins

    def register(self, engine, profile_id, generation, factory, *, current=True):
        key = engine, profile_id, generation
        with self._lock:
            if key in self._entries:
                return
            if current:
                for old_key, entry in self._entries.items():
                    if old_key[:2] == key[:2]:
                        entry.retiring = True
            self._entries[key] = _Generation(key, factory, retiring=not current)
        self.reap()

    def pin(self, key):
        with self._lock:
            entry = self._entries[key]
            if entry.revoked or entry.retiring:
                raise ExecutionError("profile_unavailable", "Profile no longer accepts new bindings")
            entry.pins += 1
        return ConfigPin(self, entry)

    def acquire(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.revoked:
                raise ExecutionError("profile_unavailable", "Frozen profile generation is unavailable")
            entry.leases += 1  # protects a concurrent cold start from reaping
        try:
            with entry.start_lock:
                if entry.runtime is not None and hasattr(entry.runtime, 'is_alive') and not entry.runtime.is_alive():
                    if entry.leases > 1:
                        raise ExecutionError("interrupted_unknown", "Disconnected runtime is still draining original tasks")
                    entry.runtime.stop()
                    entry.runtime = None
                if entry.runtime is None:
                    runtime = entry.factory()
                    try:
                        runtime.start()
                    except BaseException:
                        runtime.stop()
                        raise
                    entry.runtime = runtime
                if entry.revoked:
                    raise ExecutionError("authorization_revoked", "Account authorization was revoked")
            return RuntimeLease(self, entry)
        except BaseException:
            with self._lock:
                entry.leases -= 1
            self.reap()
            raise

    def retire(self, engine, profile_id, *, revoke=False):
        to_stop = []
        with self._lock:
            for key, entry in self._entries.items():
                if key[:2] == (engine, profile_id):
                    entry.retiring = True
                    entry.revoked |= revoke
                    if revoke and entry.runtime:
                        to_stop.append(entry.runtime)
        for runtime in to_stop:
            getattr(runtime, "force_stop", runtime.stop)()
        self.reap()

    def shutdown(self):
        with self._lock:
            values = [entry.runtime for entry in self._entries.values() if entry.runtime]
            for entry in self._entries.values():
                entry.runtime = None
        for runtime in values:
            getattr(runtime, "force_stop", runtime.stop)()

    def reap(self, *, idle_seconds=None):
        stopping = []
        with self._lock:
            for key, entry in list(self._entries.items()):
                if entry.leases or entry.pins or self._durable_pins(*key):
                    continue
                if entry.retiring:
                    self._entries.pop(key)
                    if entry.runtime:
                        stopping.append(entry.runtime)
                elif idle_seconds is not None and time.monotonic() - entry.last_used >= idle_seconds:
                    if entry.runtime:
                        stopping.append(entry.runtime)
                        entry.runtime = None
        for runtime in stopping:
            runtime.stop()

    def status(self):
        with self._lock:
            return [{"engine": k[0], "profile_id": k[1], "generation": k[2],
                     "running": e.runtime is not None, "pins": e.pins + self._durable_pins(*k),
                     "leases": e.leases, "retiring": e.retiring, "revoked": e.revoked}
                    for k, e in self._entries.items()]

    def has_active_leases(self, engine, profile_id):
        with self._lock:
            return any(entry.leases for key, entry in self._entries.items() if key[:2] == (engine, profile_id))


@dataclass
class _Ticket:
    context: TaskContext
    account: str
    lane: str
    priority: int
    enqueued: float = field(default_factory=time.monotonic)
    sequence: int = 0
    future: Future = field(default_factory=Future)
    callback: object = None
    captured: object = None
    background_requested: bool = False
    background: bool = False

    @property
    def slot(self):
        return "native_schedule" if self.background else self.lane

    @property
    def chat_key(self):
        context = self.context
        purpose = context.purpose if self.lane == "native_schedule" else ""
        return self.account, self.lane, context.source_chat_id, purpose


class AccountScheduler:
    """Bounded foreground, child and native background workers, fair per chat.

    The reserved lane is reachable only with a registered parent context. The
    callback must use an independent native Session/worker, not the parent's.
    """
    def __init__(self, *, normal_slots=2, child_slots=1, total_slots=3, schedule_slots=2,
                 per_chat=1, max_queue=64, active_check=lambda ctx: None, pending_check=lambda ctx, account: None):
        if min(normal_slots, child_slots, schedule_slots, per_chat, max_queue) < 1 or normal_slots + child_slots > total_slots:
            raise ValueError("Nested execution requires reserved capacity inside the account limit")
        self.normal_slots, self.child_slots = normal_slots, child_slots
        self.per_chat, self.max_queue = per_chat, max_queue
        self._condition = threading.Condition(threading.RLock())
        self._queue, self._active, self._chats, self._running = [], Counter(), Counter(), {}
        self._sequence = 0
        self._closed = False
        self._active_check = active_check
        self._pending_check = pending_check
        self._capacities = {"normal": normal_slots, "child": child_slots, "native_schedule": schedule_slots}
        self._pools = {lane: ThreadPoolExecutor(capacity + (schedule_slots if lane == "normal" else 0),
                                                thread_name_prefix="model-" + lane)
                       for lane, capacity in self._capacities.items()}
        self._lane_active = Counter()
        self._backoff = {}
        self._dispatcher = threading.Thread(target=self._dispatch_loop, name="model-dispatch", daemon=True)
        self._dispatcher.start()

    def submit(self, context, account_key, callback, *, priority=0):
        self._active_check(context)
        with self._condition:
            if self._closed or len(self._queue) >= self.max_queue:
                raise ExecutionError("queue_full", "Model queue is full or closed")
            lane = "normal"
            if context.parent_run_id:
                parent_ticket = self._running.get(context.parent_run_id)
                parent = parent_ticket.context if parent_ticket else None
                if not parent or parent.depth or context.deadline > parent.deadline or context.source_chat_id != parent.source_chat_id or context.authorization_ref != parent.authorization_ref:
                    raise ExecutionError("invalid_parent", "Child capacity requires a live host parent")
                lane = "child"
            elif context.source_kind == OWNER_SOURCE and context.purpose.startswith(SCHEDULE_PURPOSE):
                lane = "native_schedule"
            ticket = _Ticket(context, account_key, lane, priority, sequence=self._sequence)
            self._sequence += 1
            ticket.callback, ticket.captured = callback, copy_context()
            self._queue.append(ticket)
            self._condition.notify_all()
        return ticket.future

    def native_background_ready(self, run_id):
        with self._condition:
            ticket = self._running.get(run_id)
            if ticket is not None and ticket.lane == "normal" and ticket.context.source_kind == OWNER_SOURCE:
                ticket.background_requested = True
                self._condition.notify_all()

    def _slot_available(self, account, slot):
        capacity = self._capacities[slot]
        return self._lane_active[slot] < capacity and self._active[account, slot] < capacity

    def _move_native_backgrounds(self):
        for ticket in self._running.values():
            if not ticket.background_requested or ticket.background or not self._slot_available(ticket.account, "native_schedule"):
                continue
            self._lane_active["normal"] -= 1
            self._active[ticket.account, "normal"] -= 1
            ticket.background = True
            self._lane_active[ticket.slot] += 1
            self._active[ticket.account, ticket.slot] += 1

    def notify(self):
        with self._condition:
            self._condition.notify_all()

    def _dispatch_loop(self):
        while True:
            with self._condition:
                self._move_native_backgrounds()
                if self._closed:
                    for ticket in self._queue:
                        ticket.future.cancel()
                    self._queue.clear()
                    return
                if not self._queue:
                    self._condition.wait()
                    continue
                pending = tuple(self._queue)
                sequence = self._sequence

            # Only the dispatcher removes tickets. Permission and quota reads must
            # never block submissions, completions or cancellation notifications.
            checked = []
            for ticket in pending:
                if ticket.future.cancelled():
                    continue
                try:
                    self._active_check(ticket.context)
                    waiting = self._pending_check(ticket.context, ticket.account)
                    checked.append((ticket, waiting))
                except Exception as exc:
                    if ticket.future.set_running_or_notify_cancel():
                        ticket.future.set_exception(exc)

            with self._condition:
                self._queue[:] = [t for t in self._queue if not t.future.done()]
                if self._closed:
                    continue
                eligible = []
                for ticket, waiting in checked:
                    if ticket.future.cancelled():
                        continue
                    ctx = ticket.context
                    error = None
                    if time.time() >= ctx.deadline:
                        error = ExecutionError("deadline_exceeded", "Task expired while queued")
                    elif ticket.lane == "child" and ctx.parent_run_id not in self._running:
                        error = ExecutionError("invalid_parent", "Parent finished before its child dispatched")
                    if error:
                        self._queue.remove(ticket)
                        if ticket.future.set_running_or_notify_cancel():
                            ticket.future.set_exception(error)
                    elif (not waiting and self._backoff.get(ticket.account, 0) <= time.monotonic()
                            and self._slot_available(ticket.account, ticket.slot)
                            and self._chats[ticket.chat_key] < self.per_chat):
                        eligible.append(ticket)
                if not eligible:
                    if self._queue and sequence == self._sequence:
                        self._condition.wait(0.75)
                    continue
                ticket = max(eligible, key=lambda t: (t.priority + (time.monotonic() - t.enqueued) / 10, -t.sequence))
                self._queue.remove(ticket)
                if not ticket.future.set_running_or_notify_cancel():
                    continue
                self._lane_active[ticket.lane] += 1
                self._active[ticket.account, ticket.lane] += 1
                self._chats[ticket.chat_key] += 1
                self._running[ticket.context.run_id] = ticket
                self._pools[ticket.lane].submit(ticket.captured.run, self._run, ticket)

    def _run(self, ticket):
        try:
            self._active_check(ticket.context)
            ticket.future.set_result(ticket.callback())
        except BaseException as exc:
            ticket.future.set_exception(exc)
        finally:
            with self._condition:
                self._lane_active[ticket.slot] -= 1
                self._active[ticket.account, ticket.slot] -= 1
                self._chats[ticket.chat_key] -= 1
                if not self._chats[ticket.chat_key]:
                    del self._chats[ticket.chat_key]
                if self._running.get(ticket.context.run_id) is ticket:
                    self._running.pop(ticket.context.run_id)
                self._condition.notify_all()

    def status(self):
        with self._condition:
            return {"queued": len(self._queue), "running": sum(self._active.values()),
                    "normal_slots": self.normal_slots, "child_slots": self.child_slots,
                    "native_schedule_slots": self._capacities["native_schedule"],
                    "native_schedules_running": sum(ticket.lane == "native_schedule" for ticket in self._running.values()),
                    "native_background_running": self._lane_active["native_schedule"],
                    "quota_remaining": None}

    def is_running(self, run_id):
        with self._condition:
            return run_id in self._running

    def is_queued(self, run_id):
        with self._condition:
            return any(ticket.context.run_id == run_id and not ticket.future.cancelled() for ticket in self._queue)

    def backoff(self, account_key, seconds, *, maximum=3600):
        with self._condition:
            self._backoff[account_key] = max(self._backoff.get(account_key, 0), time.monotonic() + min(maximum, max(1, seconds)))
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._dispatcher.join(timeout=5)
        for pool in self._pools.values():
            pool.shutdown(wait=True, cancel_futures=True)
