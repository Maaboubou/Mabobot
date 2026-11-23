"""Ordered completion state of one native Antigravity run."""
from __future__ import annotations

from dataclasses import dataclass


# agy 1.5.14 emits this for a normally completed model invocation.
NORMAL_STOP_REASONS = frozenset({"NO_TOOL_CALL"})
TOOL_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})


@dataclass(frozen=True)
class NativeStop:
    execution: int
    reason: str
    fully_idle: bool
    error: bool = False

    @classmethod
    def from_hook(cls, event):
        execution, reason = event.get("executionNum"), event.get("terminationReason")
        idle, error = event.get("fullyIdle"), event.get("has_error")
        if (type(execution) is not int or execution < 0 or not isinstance(reason, str)
                or not 1 <= len(reason) <= 80 or type(idle) is not bool or type(error) is not bool):
            return None
        return cls(execution, reason, idle, error)


class RunLifecycle:
    """One reader owns state. Its synchronous methods reserve the close boundary."""

    def __init__(self, root_id):
        if not root_id:
            raise ValueError("A root conversation ID is required")
        self.root_id = root_id
        self.phase = "active"
        self.prompt_pending = False
        self.prompt_reason = ""
        self.steering = False
        self.steer_reason = ""
        self.last_stop = None
        self.stop_revision = None
        self.idle = None
        self.activity_revision = 0
        self.closing_revision = None
        self.pending_tools = set()
        self.finished_tools = set()
        self.pending_requests = set()
        self.timers = set()
        self.conflict = False
        self.cancelled = False
        self.cancel_requires_prompt_ack = False

    def _new_activity(self):
        if self.phase in {"closing", "completed", "cancelled", "interrupted_unknown"}:
            self.conflict = True
            return
        self.activity_revision += 1
        self.idle = None
        if not self.cancelled:
            self.phase = "active" if self.prompt_pending or self.steering else "background"

    def prompt_sent(self):
        if self.prompt_pending or self.cancelled or self.phase in {"closing", "completed", "interrupted_unknown"}:
            raise RuntimeError("The native run no longer accepts a new prompt")
        self.prompt_pending = True
        self.prompt_reason = ""
        self._new_activity()

    def prompt_returned(self, reason):
        if not self.prompt_pending:
            self.conflict = True
            return
        self.prompt_pending = False
        self.prompt_reason = reason
        self._refresh()

    def steer_started(self):
        foreground = self.phase == "active" and self.prompt_pending
        if (not (foreground or self.confirmed_background) or self.steering or self.cancelled or self.conflict
                or self.steer_reason not in {"", "end_turn"}):
            return False
        self.steering = True
        self._new_activity()
        return True

    def steer_returned(self, reason):
        self.steering = False
        if reason is not None:
            self.steer_reason = reason
        self._refresh()

    @property
    def final_prompt_reason(self):
        return self.steer_reason if self.prompt_reason == "end_turn" and self.steer_reason else self.prompt_reason

    def invoked(self, session_id):
        if session_id == self.root_id:
            self._new_activity()

    def invalidate_idle(self):
        if self.idle != self.activity_revision:
            return False
        self._new_activity()
        return True

    def tool(self, session_id, tool_id, status):
        if session_id != self.root_id or not tool_id or tool_id in self.finished_tools:
            return
        if status in TOOL_TERMINAL_STATES:
            self.pending_tools.discard(tool_id)
            self.finished_tools.add(tool_id)
            self._refresh()
        elif tool_id not in self.pending_tools:
            self._new_activity()
            self.pending_tools.add(tool_id)

    def request_started(self, request_id):
        if self.cancelled or self.phase in {"closing", "completed", "cancelled", "interrupted_unknown"}:
            if not self.cancelled:
                self.conflict = True
            return False
        if request_id in self.pending_requests:
            return False
        self._new_activity()
        self.pending_requests.add(request_id)
        self._refresh()
        return True

    def request_finished(self, request_id):
        self.pending_requests.discard(request_id)
        self._refresh()

    def set_timer(self, timer_id, active):
        if active and timer_id not in self.timers:
            self._new_activity()
            self.timers.add(timer_id)
        elif not active:
            self.timers.discard(timer_id)
            self._refresh()

    def stop(self, session_id, evidence):
        if session_id != self.root_id:
            return False
        if self.last_stop is not None:
            if evidence.execution < self.last_stop.execution:
                return False
            # A later invocation may report the same background state within one
            # native execution. A repeated idle record cannot prove a new stop.
            if evidence == self.last_stop and (evidence.fully_idle or self.stop_revision == self.activity_revision):
                return False
        if self.phase == "closing" and evidence != self.last_stop:
            self.conflict = True
            return False
        self.last_stop = evidence
        self.stop_revision = self.activity_revision
        self.idle = self.activity_revision if evidence.fully_idle and not evidence.error else None
        self._refresh()
        return True

    @property
    def confirmed_background(self):
        return (self.phase == "background" and self.final_prompt_reason == "end_turn"
                and self.last_stop is not None and self.stop_revision == self.activity_revision
                and not self.last_stop.fully_idle and not self.last_stop.error
                and self.last_stop.reason in NORMAL_STOP_REASONS)

    @property
    def has_current_idle(self):
        return (not self.prompt_pending and not self.steering and self.final_prompt_reason == "end_turn" and not self.conflict
                and not self.pending_tools and not self.pending_requests and not self.timers
                and self.idle == self.activity_revision)

    @property
    def ready_to_close(self):
        return self.has_current_idle and self.last_stop.reason in NORMAL_STOP_REASONS

    @property
    def policy_stopped(self):
        return not self.cancelled and self.has_current_idle and self.last_stop.reason == "TERMINAL_CUSTOM_HOOK"

    def _refresh(self):
        if self.cancelled or self.phase in {"closing", "completed", "interrupted_unknown"}:
            return
        if self.pending_requests:
            self.phase = "waiting_input"
        elif self.ready_to_close:
            self.phase = "quiescing"
        else:
            self.phase = "active" if self.prompt_pending or self.steering else "background"

    def begin_close(self):
        if self.phase != "quiescing" or not self.ready_to_close:
            return False
        self.phase = "closing"
        self.closing_revision = self.activity_revision
        return True

    def cancel(self):
        if self.phase in {"closing", "completed", "cancelled", "interrupted_unknown"}:
            return False
        if not self.cancelled:
            self.cancel_requires_prompt_ack = self.prompt_pending or self.steering
        self.cancelled = True
        self.phase = "cancelling"
        return True

    def finish(self, *, protocol_drained, close_confirmed, graceful_exit, scope_empty):
        resources_closed = protocol_drained and close_confirmed and graceful_exit and scope_empty
        if (self.cancelled and not self.steering and resources_closed
                and (not self.cancel_requires_prompt_ack or self.final_prompt_reason == "cancelled")):
            self.phase = "cancelled"
        elif (self.phase == "closing" and resources_closed and self.ready_to_close
              and self.closing_revision == self.activity_revision):
            self.phase = "completed"
        else:
            self.phase = "interrupted_unknown"
        return self.phase
