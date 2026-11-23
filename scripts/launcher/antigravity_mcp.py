"""Run-scoped Linux transport for Antigravity's official stdio MCP client."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import struct
import sys

from antigravity_sandbox import NAMESPACE_PYTHON


MAX_FRAME = 2 * 1024 * 1024
TOKEN_ENV = "MABOBOT_AGY_MCP_CAPABILITY"


def catalog_subset(value):
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("Invalid native MCP catalog")
    tools = {}
    for spec in value:
        if not isinstance(spec, dict) or set(spec) != {"name", "description", "inputSchema"}:
            raise ValueError("Invalid native MCP tool")
        name = spec["name"]
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
                or name in tools or not isinstance(spec["description"], str)
                or not isinstance(spec["inputSchema"], dict) or spec["inputSchema"].get("type") != "object"):
            raise ValueError("Invalid native MCP tool")
        tools[name] = spec
    return tools


class NativeMCP:
    def __init__(self, path, scope, tools, invoke):
        self.path, self.scope = path, scope
        self.tools, self.invoke = tools, invoke
        self._token = secrets.token_hex(32)
        self._client = None
        self._server = None
        self._closed = False
        self._used_ids = set()

    async def start(self, script, socket_path):
        self._server = await asyncio.start_unix_server(self._accept, path=self.path, limit=MAX_FRAME)
        self.path.chmod(0o600)
        return {"name": "mabobot", "command": NAMESPACE_PYTHON, "args": [str(script), "mcp-stdio", str(socket_path)],
                "env": [{"name": TOKEN_ENV, "value": self._token}]}

    def _peer_in_scope(self, writer):
        peer = writer.get_extra_info("socket")
        pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if uid != os.getuid() or self.scope.events is None:
            return False
        path = "/" + str(self.scope.events.parent.relative_to("/sys/fs/cgroup"))
        memberships = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
        return any(line == "0::" + path or line.startswith("0::" + path + "/") for line in memberships)

    async def _accept(self, reader, writer):
        try:
            if self._closed or self._client is not None or not self._peer_in_scope(writer):
                return
            token = await asyncio.wait_for(reader.readline(), timeout=4)
            if not hmac.compare_digest(token, (self._token + "\n").encode()):
                return
            if self._closed or self._client is not None:
                return
            self._client = writer
            while not self._closed and (frame := await reader.readline()):
                message = json.loads(frame)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    break
                if "id" not in message:
                    continue
                identifier = message["id"]
                if type(identifier) not in (int, str) or len(str(identifier)) > 128:
                    break
                response = await self._dispatch(identifier, message.get("method"), message.get("params", {}))
                encoded = (json.dumps({"jsonrpc": "2.0", "id": identifier, **response}, ensure_ascii=False,
                                      allow_nan=False) + "\n").encode()
                if len(encoded) > MAX_FRAME or self._closed:
                    break
                writer.write(encoded)
                await asyncio.wait_for(writer.drain(), timeout=5)
        except (ValueError, TypeError, OSError, TimeoutError):
            return
        finally:
            if self._client is writer:
                self._client = None
            writer.close()
            await asyncio.gather(writer.wait_closed(), return_exceptions=True)

    async def _dispatch(self, identifier, method, params):
        if not isinstance(params, dict):
            return {"error": {"code": -32602, "message": "Invalid tool parameters"}}
        if method == "initialize":
            protocol = params.get("protocolVersion")
            if protocol not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
                protocol = "2025-06-18"
            return {"result": {"protocolVersion": protocol, "capabilities": {"tools": {}},
                               "serverInfo": {"name": "mabobot-host", "version": "1.0.0"}}}
        if method == "ping":
            return {"result": {}}
        if method == "tools/list":
            return {"result": {"tools": list(self.tools.values())}}
        if method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            if (isinstance(name, str) and name in self.tools and isinstance(arguments, dict)
                    and identifier not in self._used_ids and len(self._used_ids) < 2048):
                self._used_ids.add(identifier)
                try:
                    return {"result": await self.invoke(name, arguments)}
                except (ValueError, TimeoutError):
                    pass
            return {"result": {"isError": True, "content": [{"type": "text", "text": "Mabobot 拒绝了本次工具请求"}]}}
        return {"error": {"code": -32601, "message": "Unsupported MCP request"}}

    async def close(self):
        self._closed = True
        self._token = ""
        if self._server is not None:
            self._server.close()
            if self._client is not None:
                self._client.close()
            await self._server.wait_closed()
            self.path.unlink(missing_ok=True)


def stdio(path):
    token = os.environ.pop(TOKEN_ENV, "")
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        return 1
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(path))
            connection.sendall((token + "\n").encode())
            connection.settimeout(None)
            source = sys.stdin.fileno()
            while True:
                ready, _, _ = select.select((source, connection), (), ())
                if connection in ready:
                    data = connection.recv(65536)
                    if not data:
                        break
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                if source in ready:
                    data = os.read(source, 65536)
                    if not data:
                        break
                    connection.sendall(data)
    except (OSError, ValueError):
        return 1
    return 0
