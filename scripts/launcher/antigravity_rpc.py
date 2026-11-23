"""Versioned private stdio RPC served by the Linux controller."""
from __future__ import annotations

import asyncio
import json
import sys

from antigravity_acp import ACPError


PROTOCOL_VERSION = 1
MAX_FRAME = 8 * 1024 * 1024


class WorkerBridge:
    def __init__(self, dispatch, *, input_stream=None, output_stream=None):
        self.dispatch = dispatch
        self.input = input_stream if input_stream is not None else sys.stdin.buffer
        self.output = output_stream if output_stream is not None else sys.stdout.buffer
        self.write_lock = asyncio.Lock()
        self.pending = {}
        self.callbacks = {}
        self.callback_sequence = 0

    def _write(self, encoded):
        self.output.write(encoded)
        self.output.flush()

    async def send(self, message):
        encoded = (json.dumps({"protocol_version": PROTOCOL_VERSION, **message},
                              ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        if len(encoded) > MAX_FRAME:
            raise ValueError("Antigravity worker frame exceeds the limit")
        async with self.write_lock:
            await asyncio.to_thread(self._write, encoded)

    async def ask(self, event, params):
        if len(self.callbacks) >= 32:
            raise ValueError("Native callback limit was reached")
        self.callback_sequence += 1
        callback_id = self.callback_sequence
        future = self.callbacks[callback_id] = asyncio.get_running_loop().create_future()
        try:
            await self.send({"event": event, "callback_id": callback_id, "params": params})
            reply = await future
            if "error" in reply:
                raise ValueError("Host callback was denied")
            return reply["result"]
        finally:
            self.callbacks.pop(callback_id, None)

    async def handle(self, request_id, method, params):
        try:
            try:
                result = await self.dispatch(method, params)
                reply = {"result": result}
            except ACPError as exc:
                descriptions = {"antigravity_disk_full": "Antigravity WSL 存储空间不足",
                                "artifact_missing": "Antigravity 原成果文件已不存在",
                                "workspace_unavailable": "Antigravity 工作区不可用，请在 AI 中心检查工作区配置"}
                code = exc.code if exc.code in descriptions else "invalid_request"
                reply = {"error": {"code": code, "message": descriptions.get(code, "Invalid Antigravity worker request")}}
            except (TypeError, ValueError, KeyError):
                reply = {"error": {"code": "invalid_request", "message": "Invalid Antigravity worker request"}}
            await self.send({"id": request_id, **reply})
        except OSError:
            pass
        finally:
            self.pending.pop(request_id, None)

    async def serve(self):
        try:
            while True:
                raw = await asyncio.to_thread(self.input.readline, MAX_FRAME + 1)
                if not raw or len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
                    break
                message = json.loads(raw)
                if not isinstance(message, dict) or message.get("protocol_version") != PROTOCOL_VERSION:
                    break
                if "callback_id" in message:
                    callback_id = message["callback_id"]
                    outcome = self.callbacks.get(callback_id) if type(callback_id) is int else None
                    if outcome is not None and not outcome.done():
                        outcome.set_result(message)
                    continue
                request_id = message.get("id")
                method, params = message.get("method"), message.get("params")
                if type(request_id) is not int or not isinstance(method, str) or not isinstance(params, dict):
                    break
                if request_id in self.pending:
                    break
                if len(self.pending) >= 16:
                    await self.send({"id": request_id, "error": {"code": "busy", "message": "Antigravity worker queue is full"}})
                    continue
                self.pending[request_id] = asyncio.create_task(self.handle(request_id, method, params))
        except (OSError, ValueError):
            pass
        finally:
            for future in self.callbacks.values():
                future.cancel()
            tasks = tuple(self.pending.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
