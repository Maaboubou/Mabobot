"""Private, multiplexed stdio transport to a Linux worker (no TCP forwarding)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import queue
import subprocess
import threading

from app.services.execution_contracts import ExecutionError, canonical
from app.utils.subprocess_utils import apply_hidden_process_defaults

MAX_FRAME = 8 * 1024 * 1024


class ProcessBridge:
    def __init__(self, command, *, name, callback=lambda *_: None, env=None, protocol_version=None):
        self.callback = callback
        self.name = name
        self.protocol_version = protocol_version
        self._lock, self._write = threading.RLock(), threading.Lock()
        self._close_lock, self._closed = threading.Lock(), False
        self._pending, self._counter = {}, 0
        self._reader_closed = threading.Event()
        self._read_error = {"code": "interrupted_unknown", "message": f"{name} Linux worker disconnected"}
        self._callback_slots = threading.BoundedSemaphore(32)
        self._callbacks = ThreadPoolExecutor(8, thread_name_prefix=f"{name.lower()}-host-tools")
        self.process = subprocess.Popen(command, **apply_hidden_process_defaults(dict(
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env)))
        self.reader = threading.Thread(target=self._read, name=f"{name.lower()}-linux-bridge", daemon=True)
        self.reader.start()

    def send(self, value):
        if self.protocol_version is not None:
            value = {**value, "protocol_version": self.protocol_version}
        encoded = (canonical(value) + "\n").encode("utf-8")
        if len(encoded) > MAX_FRAME:
            raise ExecutionError("input_limit", f"{self.name} bridge frame exceeds its limit")
        with self._write:
            if self._reader_closed.is_set():
                raise ExecutionError(self._read_error["code"], self._read_error["message"])
            if self.process.poll() is not None:
                raise ExecutionError("interrupted_unknown", f"{self.name} Linux worker disconnected")
            try:
                self.process.stdin.write(encoded)
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise ExecutionError("interrupted_unknown", f"{self.name} Linux worker disconnected") from exc

    def request(self, method, params=None, timeout=40):
        with self._lock:
            self._counter += 1
            identifier = self._counter
            target = self._pending[identifier] = queue.Queue(maxsize=1)
        try:
            self.send({"id": identifier, "method": method, "params": params or {}})
            result = target.get(timeout=timeout)
            if "error" in result:
                raise ExecutionError(result["error"].get("code", "native_error"), result["error"]["message"])
            return result["result"]
        except queue.Empty as exc:
            raise ExecutionError("interrupted_unknown", f"{self.name} Linux worker confirmation timed out") from exc
        finally:
            with self._lock:
                self._pending.pop(identifier, None)

    def _callback(self, message):
        try:
            result = self.callback(message["event"], message.get("params", {}))
            if "callback_id" in message:
                self.send({"callback_id": message["callback_id"], "result": result})
        except Exception:
            if "callback_id" in message:
                try:
                    self.send({"callback_id": message["callback_id"], "error": "Host tool denied or disconnected"})
                except Exception:
                    pass

    def _read(self):
        try:
            while True:
                line = self.process.stdout.readline(MAX_FRAME + 1)
                if not line or len(line) > MAX_FRAME or not line.endswith(b"\n"):
                    break
                message = json.loads(line)
                if not isinstance(message, dict) or (self.protocol_version is not None
                        and (type(message.get("protocol_version")) is not int
                             or message["protocol_version"] != self.protocol_version)):
                    raise ValueError("Unexpected Linux worker protocol version")
                if "event" in message:
                    if self.protocol_version is not None and (not isinstance(message["event"], str)
                            or not isinstance(message.get("params", {}), dict)):
                        raise ValueError("Invalid Linux worker event")
                    # The reader must remain free for cancellation/responses while
                    # a tool waits on a nested model request.
                    if message["event"] == "update":
                        self._callback(message)
                    else:
                        if self._callback_slots.acquire(blocking=False):
                            callback = self._callbacks.submit(self._callback, message)
                            callback.add_done_callback(lambda _: self._callback_slots.release())
                        elif "callback_id" in message:
                            self.send({"callback_id": message["callback_id"], "error": "Host callback queue is full"})
                else:
                    with self._lock:
                        target = self._pending.get(message.get("id"))
                    if target:
                        if self.protocol_version is not None:
                            error = message.get("error")
                            if (("error" in message) == ("result" in message) or ("error" in message
                                    and (not isinstance(error, dict) or not isinstance(error.get("message"), str)
                                         or not isinstance(error.get("code"), str)))):
                                raise ValueError("Invalid Linux worker response")
                        self._offer(target, message)
        except (ValueError, TypeError):
            if self.protocol_version is not None:
                self._read_error = {"code": "worker_protocol", "message": f"{self.name} Linux Worker 协议不兼容"}
        except (OSError, ExecutionError):
            pass
        finally:
            self._reader_closed.set()
            with self._lock:
                for target in self._pending.values():
                    self._offer(target, {"error": self._read_error})

    @staticmethod
    def _offer(target, message):
        try:
            target.put_nowait(message)
        except queue.Full:
            pass

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            try:
                self._close()
            finally:
                self._closed = True

    def _close(self):
        # EOF requests supervisor cleanup before the host terminates the bridge.
        with self._write:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        self.reader.join(timeout=2)
        self.process.stdout.close()
        self._callbacks.shutdown(wait=False, cancel_futures=True)
