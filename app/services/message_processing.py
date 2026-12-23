"""One persistent switch shared by the local Web workers and WeChat bridge."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import threading
import time
import uuid


class MessageProcessing:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._scope = ContextVar("message_generation", default=None)
        self._cached = None

    def state(self):
        # A new generation on *both* transitions invalidates work still waiting
        # on a provider, a UI lock or a thread pool when the switch was pressed.
        with self._lock:
            try:
                stamp = self.path.stat().st_mtime_ns
                if self._cached and self._cached[0] == stamp and time.monotonic() < self._cached[1]:
                    return self._cached[2]
                mode, generation = self.path.read_text(encoding="ascii").split(":", 1)
                state = mode == "running", int(generation)
                self._cached = stamp, time.monotonic() + 1, state
                return state
            except FileNotFoundError:
                self._cached = None
                return True, 0
            except (OSError, ValueError):
                return False, -1

    def set_enabled(self, enabled):
        with self._lock:
            current, generation = self.state()
            if current == enabled and generation >= 0:
                return current, generation
            generation = max(time.time_ns(), generation + 1)
            mode = "running" if enabled else "paused"
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_text(f"{mode}:{generation}", encoding="ascii")
                os.replace(tmp, self.path)
                self._cached = None
            finally:
                tmp.unlink(missing_ok=True)
            return enabled, generation

    def allowed(self, generation=None):
        enabled, current = self.state()
        bound = self._scope.get()
        return enabled and generation in (None, current) and bound in (None, current)

    def accept(self, event):
        if not event.data.get("chat_name"):
            return True
        enabled, current = self.state()
        bound = event.context.setdefault("_message_generation", current)
        return enabled and bound == current and self._scope.get() in (None, current)

    @contextmanager
    def scope(self, generation):
        token = self._scope.set(generation)
        try:
            yield
        finally:
            self._scope.reset(token)


processing = MessageProcessing(os.getenv("MABOBOT_MESSAGE_STATE") or
                               Path(__file__).resolve().parents[2] / "data" / "message-processing.state")
