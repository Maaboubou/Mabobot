"""Owner-authorized host tools bound to the current native lease."""
from __future__ import annotations

import base64
import json
from pathlib import Path

from app.services.execution_contracts import ExecutionError, digest
from app.services.host_mcp import HostMCPDispatcher, SessionBinding


HISTORY_TOOLS = frozenset({"history__research", "history__search", "history__range", "history__read", "history__people"})
BROWSER_TOOL = "wx_browser__open"
ARTIFACT_TOOL = "workspace__deliver"


def configured_tools(options):
    tools = {ARTIFACT_TOOL}
    if options.get("history_tools") is True:
        tools.update(HISTORY_TOOLS)
    if options.get("browser_tools") is True:
        tools.add(BROWSER_TOOL)
    return tools


class AntigravityHostTools:
    def __init__(self, service, request, handle):
        from app.history.tools import dynamic_tool_specs

        self.service, self.request, self.handle = service, request, handle
        self.binding = None
        catalog = []
        if ARTIFACT_TOOL in request.route.tools:
            catalog.append({"name": ARTIFACT_TOOL,
                "description": "Select one file from this task's workspace for delivery to the user after the task closes. "
                               "Use only for a file the user asked to receive.",
                "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 1024}},
                                "required": ["path"], "additionalProperties": False}})
        for tool in dynamic_tool_specs()[0]["tools"]:
            name = "history__" + tool["name"]
            if name in HISTORY_TOOLS and name in request.route.tools:
                catalog.append({"name": name, "description": tool["description"], "inputSchema": tool["inputSchema"]})
        if BROWSER_TOOL in request.route.tools and self._browser_access() is not None:
            from app.services.codex_browser_tool import CodexBrowserToolService
            spec = next(tool for tool in CodexBrowserToolService.dynamic_tool_specs()[0]["tools"] if tool["name"] == "open")
            schema = spec["inputSchema"]
            fields = {key: value for key, value in schema["properties"].items() if key != "verify_image_ref"}
            catalog.append({"name": BROWSER_TOOL, "description": "Read a public page using this private chat's Chromium profile. "
                            "Returns the rendered text and can include a screenshot.",
                            "inputSchema": {**schema, "properties": fields}})
        self.dispatcher = HostMCPDispatcher(catalog, self.authorize)

    def authorize(self, context):
        try:
            self.service.require_active(context)
        except ExecutionError:
            return False
        candidate = self.request.candidate
        current = self.service.config.read()[1]["profiles"].get(candidate.profile_id, {})
        frozen = json.loads(candidate.profile_config_json)
        options = current.get("runtime_options", {})
        return (current.get("engine") == "antigravity" and current.get("auth_ref") == candidate.auth_ref
                and options.get("permission_revision") == frozen.get("permission_revision")
                and options.get("workspace_generation") == frozen.get("workspace_generation")
                and not current.get("revoked"))

    def bind(self, root):
        from app.history.tools import HistorySession
        from app.services.execution_authority import chat_name

        context, candidate = self.request.context, self.request.candidate
        history = None
        if HISTORY_TOOLS.intersection(self.dispatcher.specs):
            history = HistorySession(chat_name(context), self.request.attempt_id, max_calls=40, max_bytes=512 * 1024)

        def execute(name, arguments):
            if name == BROWSER_TOOL:
                return self._open_browser(arguments)
            if name == ARTIFACT_TOOL:
                return {"selection_confirmed": True}
            return history.execute(name.split("__", 1)[1], arguments)

        self.binding = SessionBinding(candidate.generation, candidate.profile_id, root, self.handle,
                                      frozenset(self.dispatcher.specs), execute)

    def _browser_access(self):
        from app.services.codex_access_service import codex_access_service
        from app.services.execution_authority import chat_name
        from app.services.engine_permissions import host_tool_support

        settings = codex_access_service.for_chat(chat_name(self.request.context), ensure=False, support=host_tool_support())
        permissions = settings.permissions
        if permissions.online_research and permissions.browser_allowed and permissions.workspace_access == "read_write":
            return settings
        return None

    def _open_browser(self, arguments):
        from tempfile import TemporaryDirectory

        from app.history.image_reader import AttachmentImageResult
        from app.services.antigravity_workspace import host_export_root
        from app.services.codex_browser_tool import BrowserToolContext, get_codex_browser_tool

        access = self._browser_access()
        if access is None:
            raise ExecutionError("permission_denied", "Antigravity 浏览器权限已撤回")
        ctx, candidate = self.request.context, self.request.candidate
        scratch = (host_export_root(ctx.run_id).parent / "browser-results").absolute()
        scratch.mkdir(parents=True, exist_ok=True)
        profile_key = [ctx.source_chat_id, candidate.profile_id]
        binding = json.loads(candidate.profile_config_json).get("workspace_generation")
        if binding:
            profile_key.append(binding)
        profile = Path("data/antigravity-browser").absolute() / digest(profile_key)
        with TemporaryDirectory(dir=scratch) as temp:
            root = Path(temp)
            browser = BrowserToolContext(request_id=self.request.attempt_id, chat_id=ctx.source_chat_id,
                access_mode=access.mode, workdir=root, request_dir=root, output_dir=root, scratch_root=root,
                runtime_workdir=temp, runtime_request_dir=temp, runtime_output_dir=temp,
                online_research_allowed=True, download_allowed=False, permission_chat_id=access.user_id,
                policy_signature=access.permissions.policy_signature, cancelled=self.handle.cancel_requested.is_set,
                private_browser_profile=profile)
            result = get_codex_browser_tool().execute(namespace="wx_browser", tool="open", arguments=arguments, context=browser)
            metadata = {key: result[key] for key in ("title", "status", "preview", "browser_backend") if key in result}
            name = (result.get("files") or {}).get("screenshot")
            if name:
                path = Path(name)
                if (path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve())
                        and path.stat().st_size <= 1024 * 1024):
                    raw = base64.b64encode(path.read_bytes()).decode("ascii")
                    return AttachmentImageResult(metadata, "data:image/png;base64," + raw)
                metadata["screenshot_status"] = "size_limit"
            return metadata

    def _is_current(self, binding):
        with self.service.store.connect() as db:
            row = db.execute("""SELECT l.phase,l.released_at,l.native_session_id,l.generation,l.profile_id
                FROM engine_run_leases l WHERE l.lease_id=? AND l.run_id=? AND l.attempt_id=?""",
                (self.handle.native_lease_id, binding.handle.context.run_id, binding.handle.attempt_id)).fetchone()
        return bool(row and row["released_at"] is None and row["phase"] in {"active", "background", "waiting_input", "quiescing"}
                    and (row["native_session_id"], row["generation"], row["profile_id"]) ==
                    (binding.session_id, binding.runtime_generation, binding.profile_id))

    def dispatch(self, params):
        if self.binding is None or self.handle.cancel_requested.is_set():
            return self.dispatcher.error("Antigravity tool lease is not writable")
        return self.dispatcher.dispatch_bound(self.binding, params, is_current=self._is_current)
