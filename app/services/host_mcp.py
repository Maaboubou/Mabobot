"""Business MCP dispatch for a binding determined by its transport."""
from __future__ import annotations

from dataclasses import dataclass

from app.services.execution_contracts import ExecutionError, canonical, execution_context


@dataclass(frozen=True)
class SessionBinding:
    runtime_generation: str
    profile_id: str
    session_id: str
    handle: object
    tools: frozenset
    executor: object


class HostMCPDispatcher:
    def __init__(self, catalog, authorize):
        self.catalog = tuple(catalog)
        self.authorize = authorize
        self.specs = {tool["name"]: tool for tool in self.catalog}

    def list_tools(self, allowed=None):
        return {"tools": [tool for tool in self.catalog if allowed is None or tool["name"] in allowed]}

    @staticmethod
    def initialize(params):
        return {"protocolVersion": params.get("protocolVersion", "2024-11-05"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "mabobot-host", "version": "1.0.0"}}

    @staticmethod
    def error(message):
        return {"content": [{"type": "text", "text": message}], "isError": True}

    def dispatch_bound(self, binding, params, *, is_current):
        context = binding.handle.context
        name = params.get("name")
        try:
            if (not isinstance(name, str) or name not in binding.tools or not is_current(binding)
                    or not self.authorize(context)):
                raise ExecutionError("permission_denied", "Tool is not currently authorized")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be an object")
            from jsonschema import validate
            validate(arguments, self.specs[name]["inputSchema"])
            with binding.handle.tool(), execution_context(context):
                # The binding may have been retired during validation.
                if not is_current(binding) or not self.authorize(context):
                    raise ExecutionError("permission_denied", "Tool is not currently authorized")
                result = binding.executor(name, arguments)
                if not is_current(binding) or binding.handle.cancel_requested.is_set() or not self.authorize(context):
                    raise ExecutionError("cancelled", "Tool completed after its authorization or Session ended")
            from app.history.image_reader import AttachmentImageResult
            if isinstance(result, AttachmentImageResult):
                header, data = result.image_url.split(',', 1)
                mime = header.removeprefix('data:').removesuffix(';base64')
                return {"content": [{"type": "text", "text": canonical(result.metadata)},
                                    {"type": "image", "mimeType": mime, "data": data}], "isError": False}
            if name in {"images__export", "images__read"} and isinstance(result, dict):
                from app.services.codex_image_tool import ImageToolResult
                image = result.get("result", result)
                if type(image) is ImageToolResult:
                    content = [{"type": "text", "text": canonical(result)}]
                    for preview in image._previews:
                        content.append({"type": "image", "mimeType": "image/png", "data": preview.split(",", 1)[1]})
                    return {"content": content, "isError": False}
            return {"content": [{"type": "text", "text": canonical(result)}], "isError": False}
        except Exception as exc:
            # Keep native requests and credential details out of host errors.
            return self.error(str(exc) if isinstance(exc, ExecutionError) else "Tool input or execution failed")
