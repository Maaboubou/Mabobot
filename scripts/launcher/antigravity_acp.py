"""ACP v1 stdio transport for the Linux Antigravity worker."""
from __future__ import annotations

import asyncio
import json
import os
import signal


class ACPError(RuntimeError):
    def __init__(self, code, message, *, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


class ACPClient:
    FRAME_LIMIT = 8 * 1024 * 1024

    def __init__(self, process, on_update, on_request):
        self.process = process
        self.on_update = on_update
        self.on_request = on_request
        self.pending = {}
        self.callbacks = {}
        self.callback_failed = False
        self.sequence = 0
        self.write_lock = asyncio.Lock()
        self.reader = asyncio.create_task(self._read())
        self.stderr = asyncio.create_task(self._discard(self.process.stderr))

    @classmethod
    async def start(cls, argv, *, cwd, env, on_update, on_request, pass_fds=()):
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=cls.FRAME_LIMIT, start_new_session=True, pass_fds=pass_fds,
        )
        return cls(process, on_update, on_request)

    @staticmethod
    async def _discard(stream):
        # Native diagnostics can contain credentials or prompt data.
        while await stream.read(65536):
            pass

    async def _send(self, frame):
        data = (json.dumps({"jsonrpc": "2.0", **frame}, ensure_ascii=False, allow_nan=False) + "\n").encode()
        if len(data) > self.FRAME_LIMIT:
            raise ACPError("frame_too_large", "ACP request exceeds the frame limit")
        async with self.write_lock:
            if self.reader.done():
                raise ACPError("transport_closed", "Antigravity ACP is disconnected")
            self.process.stdin.write(data)
            await self.process.stdin.drain()

    async def request(self, method, params, *, timeout=25):
        if self.reader.done():
            raise ACPError("transport_closed", "Antigravity ACP is disconnected")
        self.sequence += 1
        request_id = self.sequence
        response = self.pending[request_id] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout):
                await self._send({"id": request_id, "method": method, "params": params})
                return await response
        except TimeoutError as exc:
            raise ACPError("deadline", f"Antigravity timed out at {method}") from exc
        except (OSError, ConnectionError) as exc:
            raise ACPError("transport_closed", "Antigravity ACP disconnected while writing") from exc
        finally:
            self.pending.pop(request_id, None)
            if not response.done():
                response.cancel()
            elif not response.cancelled():
                response.exception()

    async def notify(self, method, params):
        await self._send({"method": method, "params": params})

    async def _answer(self, identifier, method, params):
        try:
            value = await self.on_request(method, params)
            reply = {"result": value}
        except ACPError as exc:
            if type(exc.code) is int:
                reply = {"error": {"code": exc.code, "message": str(exc)}}
            else:
                self.callback_failed = True
                reply = {"error": {"code": -32603, "message": "Mabobot ACP handler could not complete"}}
        except Exception:
            self.callback_failed = True
            reply = {"error": {"code": -32603, "message": "Mabobot ACP handler could not complete"}}
        await self._send({"id": identifier, **reply})

    def _callback_finished(self, identifier, task):
        self.callbacks.pop(identifier, None)
        if task.cancelled() or task.exception() is not None:
            self.callback_failed = True

    def _dispatch(self, frame):
        if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
            raise ValueError("Invalid ACP frame")
        identifier = frame.get("id")
        has_id = "id" in frame
        if has_id and type(identifier) not in {int, str}:
            raise ValueError("Invalid ACP identifier")
        if "method" in frame:
            method, params = frame["method"], frame.get("params", {})
            if not isinstance(method, str) or not method or not isinstance(params, dict) or {"result", "error"} & frame.keys():
                raise ValueError("Invalid ACP method")
            if not has_id:
                self.on_update(method, params)
                return
            if len(self.callbacks) >= 32 or identifier in self.callbacks:
                raise ValueError("Invalid pending ACP request identity")
            task = self.callbacks[identifier] = asyncio.create_task(self._answer(identifier, method, params))
            task.add_done_callback(lambda done: self._callback_finished(identifier, done))
            return
        if not has_id or ("error" in frame) == ("result" in frame):
            raise ValueError("Invalid ACP response")
        error = None
        if "error" in frame:
            error = frame["error"]
            if not isinstance(error, dict) or type(error.get("code")) is not int or not isinstance(error.get("message"), str):
                raise ValueError("Invalid ACP error")
        elif not isinstance(frame["result"], dict):
            raise ValueError("Invalid ACP result")
        response = self.pending.get(identifier)
        if response is None or response.done():
            return
        if error is not None:
            response.set_exception(ACPError(error["code"], error["message"], data=error.get("data")))
            return
        response.set_result(frame["result"])

    async def _read(self):
        failure = ACPError("transport_closed", "Antigravity ACP closed its stdout")
        try:
            while line := await self.process.stdout.readline():
                if len(line) > self.FRAME_LIMIT or not line.endswith(b"\n"):
                    raise ValueError("Incomplete or oversized ACP frame")
                self._dispatch(json.loads(line))
        except (ValueError, TypeError, KeyError, AttributeError, OSError):
            failure = ACPError("protocol_error", "Antigravity sent an invalid or oversized ACP frame")
            raise failure from None
        finally:
            for response in self.pending.values():
                if not response.done():
                    response.set_exception(failure)

    async def shutdown(self):
        self.process.stdin.close()
        graceful = False
        reaped = asyncio.create_task(self.process.wait())
        discarded = None
        try:
            async with asyncio.timeout(8):
                await asyncio.shield(self.reader)
                await asyncio.shield(self.stderr)
                await asyncio.shield(reaped)
                if self.callbacks:
                    await asyncio.gather(*tuple(self.callbacks.values()), return_exceptions=True)
            graceful = self.process.returncode == 0 and not self.callback_failed
        except (TimeoutError, ACPError):
            if self.reader.done():
                # A rejected frame can leave stdout paused with unread bytes.
                # Drain without parsing so asyncio can reap the process.
                discarded = asyncio.create_task(self._discard(self.process.stdout))
            if self.process.returncode is None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            async with asyncio.timeout(5):
                await asyncio.shield(reaped)
        finally:
            tasks = [self.reader, self.stderr, reaped, *self.callbacks.values()]
            if discarded is not None:
                tasks.append(discarded)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return graceful
