"""Shared ACP configuration, process scope and managed Antigravity runner."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlsplit

from antigravity_acp import ACPClient, ACPError
from antigravity_browser import prepare_browser
from antigravity_customizations import runtime_view
from antigravity_customizations import DIRECTORIES as CUSTOMIZATION_DIRECTORIES
from antigravity_lifecycle import NativeStop, RunLifecycle, TOOL_TERMINAL_STATES
from antigravity_mcp import NativeMCP
from antigravity_sandbox import NAMESPACE_PYTHON, namespace_command, teamwork_scratch
from antigravity_workflow import review_script
from antigravity_workspace import _open_export, _private_directory, storage_full


ACP_PROTOCOL_FAULTS = frozenset({"protocol_version", "protocol_error", "session_capability"})
HOOK_PROTOCOL_FAULTS = frozenset({"hook_protocol", "hook_missing"})
PROTOCOL_FAULTS = ACP_PROTOCOL_FAULTS | HOOK_PROTOCOL_FAULTS
HOOK_STOP_GRACE_SECONDS = 15


PINNED_VERSION = "1.5.14"
CLIENT_INFO = {"name": "mabobot", "title": "Mabobot", "version": "0.1.0"}
AUTH_ENV = (
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA", "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_REGION", "CLOUDSDK_AUTH_ACCESS_TOKEN",
)
PROFILE_TIER = "g1-pro-tier"
FILE_TOOLS = {"read_file": "Path", "view_file": "AbsolutePath", "write_file": "Path", "write_to_file": "TargetFile",
              "replace_file_content": "TargetFile",
              "multi_replace_file_content": "TargetFile", "list_dir": "DirectoryPath",
              "find_by_name": "SearchDirectory", "grep_search": "SearchPath"}
WRITE_TOOLS = {"write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}


def agy_environment():
    allowed = {"HOME", "USER", "LOGNAME", "PATH", "SHELL", "LANG", "LANGUAGE",
               "SSL_CERT_FILE", "SSL_CERT_DIR", "DBUS_SESSION_BUS_ADDRESS", "TERM"}
    prefixes = ("LC_", "XDG_")
    proxies = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    env = {k: v for k, v in os.environ.items()
           if (k in allowed or k.startswith(prefixes) or k.upper() in proxies) and k not in AUTH_ENV}
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def boot_id():
    value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value):
        raise ValueError("Linux boot identity is unavailable")
    return value


TERMINAL_PROBE_SCRIPT = "mabobot_terminal_probe.py"
TERMINAL_PROBE_COMMAND = f"{NAMESPACE_PYTHON} -B {TERMINAL_PROBE_SCRIPT}"


def hook_config(installed_worker, workspace, event_file, run_id, *, read_only=False,
                trusted_customizations=False, teamwork=False, terminal_probe=False):
    config = {"mabobot": {}}
    for event in ("SessionStart", "PreInvocation", "Stop"):
        command = shlex.join([NAMESPACE_PYTHON, str(installed_worker), "hook", event, str(event_file)])
        config["mabobot"][event] = [{"type": "command", "command": command, "timeout": 5}]
    argv = [NAMESPACE_PYTHON, str(installed_worker), "hook", "PreToolUse", str(event_file),
            "--workspace", str(workspace), "--run-id", run_id]
    if read_only:
        argv.append("--read-only")
    if trusted_customizations:
        argv.append("--trusted-customizations")
    if teamwork:
        argv.append("--teamwork")
    if terminal_probe:
        argv.append("--terminal-probe")
    command = shlex.join(argv)
    config["mabobot"]["PreToolUse"] = [{"matcher": "*", "hooks": [{"type": "command", "command": command, "timeout": 5}]}]
    return config


def install_hook(installed_worker, workspace, event_file, *, exclusive=False, run_id="", read_only=False,
                 trusted_customizations=False, teamwork=False, terminal_probe=False):
    settings = workspace / ".agents" / "hooks.json"
    if settings.parent.is_symlink():
        raise ACPError("customization_conflict", "Workspace customization directory is redirected")
    settings.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        with settings.open("x" if exclusive else "w", encoding="utf-8") as target:
            json.dump(hook_config(installed_worker, workspace, event_file, run_id, read_only=read_only,
                                  trusted_customizations=trusted_customizations, teamwork=teamwork,
                                  terminal_probe=terminal_probe), target)
    except FileExistsError as exc:
        raise ACPError("customization_conflict", "Workspace has a hook that requires review") from exc
    return settings


def clear_reclaimed_hook(installed_worker, workspace, lease_id, run_id):
    hook = workspace / ".agents" / "hooks.json"
    if any(path.is_symlink() for path in (hook, *hook.parents)):
        return "retained"
    if not hook.exists():
        return "absent"
    try:
        fd = os.open(hook, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > 16384:
                return "retained"
            current = json.load(file)
        stop = shlex.split(current["mabobot"]["Stop"][0]["command"])
        event_file = Path(stop[4])
        event_pattern = rf"/tmp/mabobot-agy-run-{lease_id}-[a-z0-9_]{{8}}/hooks\.jsonl"
        current_path = Path(f"/run/mabobot-agy-{lease_id}/hooks.jsonl")
        if ((event_file != current_path and not re.fullmatch(event_pattern, str(event_file)))
                or not any(current == hook_config(installed_worker, workspace, event_file, run_id, read_only=readonly,
                                                   trusted_customizations=trusted, teamwork=teamwork)
                           for readonly in (False, True) for trusted in (False, True) for teamwork in (False, True))):
            return "retained"
        latest = hook.lstat()
        if (latest.st_dev, latest.st_ino, latest.st_ctime_ns) != (info.st_dev, info.st_ino, info.st_ctime_ns):
            return "retained"
        hook.unlink()
        return "removed"
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return "retained"


def permitted_path(workspace, value, *, run_id="", write=False, trusted_customizations=False):
    if not isinstance(value, str) or not value or value.startswith("~") or "\x00" in value:
        return False
    path = Path(value)
    try:
        target = (workspace / path).resolve()
        relative = target.relative_to(workspace)
        original = (workspace / path).relative_to(workspace)
    except (ValueError, OSError, RuntimeError):
        return False
    for parts in (relative.parts, original.parts):
        if ".." in parts or any(part in {".git", ".mcp.json", ".gemini"} for part in parts):
            return False
        if ".agents" in parts and (write or not trusted_customizations or len(parts) < 3
                                  or parts[0] != ".agents" or parts[1] not in CUSTOMIZATION_DIRECTORIES):
            return False
        if ".mabobot-input" in parts:
            if write or not run_id or parts[:2] != (".mabobot-input", run_id) or len(parts) < 3:
                return False
    return bool(relative.parts) or not write


def permitted_teamwork_document(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    target = Path(value)
    try:
        relative = target.relative_to(teamwork_scratch())
        return (len(relative.parts) in {4, 5}
                and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", relative.parts[0]) is not None
                and relative.parts[1:3] == (".agents", "teamwork")
                and all(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", part) for part in relative.parts[3:-1])
                and re.fullmatch(r"[A-Za-z0-9_-]{1,120}\.md", relative.name) is not None
                and target.resolve() == target)
    except (ValueError, OSError, RuntimeError):
        return False


def tool_policy(frame, workspace, run_id, *, read_only=False, trusted_customizations=False, teamwork=False,
                terminal_probe=False):
    tool = frame.get("toolCall")
    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not isinstance(tool.get("args"), dict):
        return False
    name, args = tool["name"], tool["args"]
    if terminal_probe and (name != "run_command" or args.get("CommandLine") != TERMINAL_PROBE_COMMAND
                           or args.get("Cwd", str(workspace)) not in (str(workspace), ".")):
        return False
    if name in FILE_TOOLS:
        if read_only and name in WRITE_TOOLS:
            return False
        path = args.get(FILE_TOOLS[name])
        if teamwork and name in WRITE_TOOLS | {"read_file", "view_file"} and permitted_teamwork_document(path):
            return True
        return permitted_path(workspace, path, run_id=run_id, write=name in WRITE_TOOLS,
                              trusted_customizations=trusted_customizations)
    if name == "run_command":
        cwd = args.get("Cwd", str(workspace))
        return (isinstance(args.get("CommandLine"), str) and bool(args["CommandLine"].strip())
                and not args.get("RunPersistent") and args.get("BypassSandbox", False) is False
                and permitted_path(workspace, cwd, run_id=run_id))
    if name == "schedule" and args.get("IsDaemon") is True:
        return False
    if name == "run_workflow":
        return bool(review_script(args))
    if name == "ask_permission" and args.get("Action") in ("read_file", "write_file"):
        if read_only and args["Action"] == "write_file":
            return False
        target = args.get("Target")
        return (teamwork and permitted_teamwork_document(target)
                or permitted_path(workspace, target, run_id=run_id, write=args["Action"] == "write_file"))
    return True


def write_hook(event, event_file, *, workspace=None, run_id="", read_only=False, trusted_customizations=False,
               teamwork=False, terminal_probe=False):
    frame = sys.stdin.buffer.read(1024 * 1024 + 1)
    if len(frame) > 1024 * 1024:
        if event == "PreToolUse":
            print('{"decision":"deny","reason":"Tool arguments exceed the managed limit"}')
            return 0
        return 1
    try:
        value = json.loads(frame)
        if not isinstance(value, dict):
            raise ValueError("Expected a hook object")
    except (ValueError, UnicodeError):
        if event == "PreToolUse":
            print('{"decision":"deny","reason":"Tool request could not be validated"}')
            return 0
        return 1
    reduced = {key: value.get(key) for key in (
        "conversationId", "executionNum", "terminationReason", "fullyIdle", "modelName"
    )}
    reduced.update(event=event, has_error=bool(value.get("error")))
    decision = {}
    if event == "Stop":
        decision = {"decision": "stop"}
    elif event == "PreToolUse":
        allowed = workspace is not None and tool_policy(value, workspace, run_id, read_only=read_only,
                                                         trusted_customizations=trusted_customizations, teamwork=teamwork,
                                                         terminal_probe=terminal_probe)
        tool = value.get("toolCall")
        name = tool.get("name") if isinstance(tool, dict) else ""
        reduced.update(tool=name if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", name) else "",
                       denied=not allowed)
        decision = {"decision": "allow"} if allowed else {
            "decision": "deny", "reason": "This action is outside the assigned Mabobot workspace or tool policy"}
    data = (json.dumps(reduced, ensure_ascii=False) + "\n").encode()
    try:
        with event_file.open("ab", buffering=0) as file:
            file.write(data)
            os.fsync(file.fileno())
    except OSError:
        if event != "PreToolUse":
            return 1
        decision = {"decision": "deny", "reason": "Managed tool audit is unavailable"}
    print(json.dumps(decision))
    return 0


def choices(config_options):
    visible = {}
    for entry in config_options:
        category, option_id = entry.get("category"), entry.get("id")
        if not isinstance(option_id, str) or category not in {"model", "thought_level", "mode"}:
            continue
        if entry.get("type") != "select":
            continue
        values = []
        for option in entry.get("options") or []:
            for item in option.get("options", [option]):
                if isinstance(item.get("value"), str):
                    values.append({"value": item["value"], "name": str(item.get("name") or item["value"])[:160]})
        visible[category] = {"id": option_id, "current": entry.get("currentValue"), "options": values[:128]}
    return visible


async def configure(client, session_id, options, model="", effort=""):
    for category, requested in (("mode", "default"), ("model", model), ("thought_level", effort)):
        if not requested:
            continue
        entry = options.get(category, {})
        if requested not in {row["value"] for row in entry.get("options", [])}:
            raise ACPError("option_unavailable", f"Antigravity session does not offer the requested {category}")
        if entry["current"] == requested:
            continue
        response = await client.request("session/set_config_option", {
            "sessionId": session_id, "configId": entry["id"], "value": requested,
        })
        options = choices(response.get("configOptions", []))
        if options.get(category, {}).get("current") != requested:
            raise ACPError("option_unconfirmed", f"Antigravity did not confirm the requested {category}")
    return options


@contextmanager
def scope_launch_lock(root, workspace_id, *, exclusive=False):
    control = _private_directory(root / ".mabobot-scope-guards")
    directory = _private_directory(control / workspace_id)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def require_scope_launch(fd, lease_id):
    try:
        os.stat(lease_id, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ACPError("scope_reclaimed", "The original Antigravity scope launch has been revoked")


def revoke_scope_launch(fd, lease_id):
    try:
        marker = os.open(lease_id, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    except FileExistsError:
        return
    os.close(marker)


def enter_scope(fd, lease_id, argv):
    if not re.fullmatch(r"[a-f0-9]{32}", lease_id) or not argv or not Path(argv[0]).is_absolute():
        raise ValueError("Invalid Antigravity scope entry")
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Invalid Antigravity scope launch lock")
    unit = f"mabobot-agy-{lease_id}.scope"
    if not any(line.startswith("0::/user.slice/") and line.rsplit("/", 1)[-1] == unit
               for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()):
        raise ValueError("Antigravity launch is outside its assigned scope")
    require_scope_launch(fd, lease_id)
    # The inherited lock covers the transition into the cgroup even if the
    # original controller has exited. Close it before running the namespace.
    os.close(fd)
    os.execv(argv[0], argv)


class RunScope:
    def __init__(self, environment, *, lease_id=None):
        if lease_id is not None and not re.fullmatch(r"[a-f0-9]{32}", lease_id):
            raise ValueError("Invalid native writer identity")
        self.unit = f"mabobot-agy-{lease_id or secrets.token_hex(12)}.scope"
        self.environment = dict(environment)
        user_runtime = Path("/run/user") / str(os.getuid())
        if (user_runtime / "bus").is_socket():
            self.environment.setdefault("XDG_RUNTIME_DIR", str(user_runtime))
            self.environment.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={user_runtime / 'bus'}")
        self.events = None

    def command(self, argv):
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit", self.unit, "--", *argv]

    def _control(self, *args):
        return subprocess.run(["systemctl", "--user", *args], env=self.environment,
                              capture_output=True, text=True, timeout=8, check=False)

    def observe(self):
        result = self._control("show", "--property=ControlGroup", "--value", self.unit)
        path = result.stdout.strip()
        if result.returncode or not path.startswith("/user.slice/") or path.rsplit("/", 1)[-1] != self.unit:
            raise ACPError("scope_unverified", "Antigravity run scope was not established")
        self.events = Path("/sys/fs/cgroup") / path.lstrip("/") / "cgroup.events"
        if not self.events.is_file():
            raise ACPError("scope_unverified", "Antigravity run scope cgroup is unavailable")

    def close(self, *, allow_missing=True):
        if self.events is None:
            try:
                self.observe()
            except ACPError:
                state = self._control("show", "--property=LoadState", "--value", self.unit)
                return allow_missing and state.stdout.strip() == "not-found"
        self._control("stop", self.unit)
        state = self._control("show", "--property=ActiveState", "--value", self.unit)
        if state.stdout.strip() not in {"inactive", "failed"}:
            return False
        try:
            return "populated 0" in self.events.read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            return True


def _string(value, limit=160):
    return value[:limit] if isinstance(value, str) else ""


def artifact_path(content, workspace):
    raw = content.get("uri")
    if not isinstance(raw, str) or len(raw) > 4096:
        return None
    try:
        uri = urlsplit(raw)
        if uri.scheme != "file" or uri.netloc or uri.query or uri.fragment:
            return None
        path = Path(unquote(uri.path, errors="strict"))
        relative = path.relative_to(workspace)
    except (ValueError, UnicodeError):
        return None
    if not relative.parts or any(part.startswith(".") or "\x00" in part for part in relative.parts):
        return None
    return relative.as_posix()


class NativeRunner:
    """Own one root ACP session, across its prompt and autonomous background activity."""

    MAX_REPLY_BYTES = 2 * 1024 * 1024
    MAX_HOOK_BYTES = 1024 * 1024
    MAX_EVENTS = 1024

    def __init__(self, binary, workspace, *, lease_id, run_id, notify, interaction, mcp_tools, mcp_call,
                 settings, workspace_mode, browser_bundle=None, browser_origins=(), customization=None, teamwork=False,
                 teamwork_key="", report_progress=None, terminal_probe=False):
        self.binary, self.workspace = binary, Path(workspace)
        self.lease_id = lease_id
        self.run_id = run_id
        self.settings, self.workspace_mode = settings, workspace_mode
        self.browser_bundle, self.browser_origins = browser_bundle, browser_origins
        self.customization = customization
        self.teamwork = teamwork
        self.teamwork_key = teamwork_key
        self.terminal_probe = terminal_probe
        self.report_progress = report_progress
        self.progress_task = None
        self.progress_checkpoint = None
        self.background_reported = False
        self.progress_sequence = 0
        self.progress_offset = 0
        self.notify, self.interaction = notify, interaction
        self.scope = RunScope(agy_environment(), lease_id=lease_id)
        self.private = tempfile.TemporaryDirectory(prefix=f"mabobot-agy-run-{lease_id}-", dir="/tmp")
        self.native_runtime = Path(f"/run/mabobot-agy-{lease_id}")
        self.event_file = Path(self.private.name) / "hooks.jsonl"
        self.hook_path = None
        self.hook_digest = ""
        self.hook_offset = 0
        self.hook_invalid = False
        self.client = self.life = None
        self.session_id = ""
        self.supports_close = False
        self.scope_started = False
        self.started = self.prompt_used = self.closed = False
        self.close_task = None
        self.close_protocol_fault = ""
        self.prompt_task = self.steer_task = None
        self.accepted_inputs = {}
        self.prompt_deadline = 0
        self.cancel_pending = self.cancel_sent = False
        self.cancel_for_deadline = False
        self.cancel_signal = asyncio.Event()
        self.changed = asyncio.Event()
        self.events = []
        self.event_sequence = 0
        self.phase_sent = ""
        self.root_stop = None
        self.commands = []
        self.text = []
        self.artifacts = []
        self.reply_bytes = 0
        self.request_index = 0
        self.permission_declines = {}
        self.denied_stop_revision = None
        self.seen_url_elicitations = set()
        self.accepted_url_elicitations = {}
        self.mcp = NativeMCP(Path(self.private.name) / "mcp.sock", self.scope, mcp_tools,
                             self.invoke_mcp) if mcp_tools else None
        self.mcp_call = mcp_call
        self.mcp_sequence = 0
        self.observed_children = set()
        self.expected_model = ""
        self.prompt_usage = None
        self.prompt_capabilities = {}

    def event(self, channel, kind, summary=None):
        if len(self.events) >= self.MAX_EVENTS:
            if self.life is not None:
                self.life.conflict = True
            raise ValueError("Native event buffer exceeds the limit")
        self.event_sequence += 1
        event = {"lease_id": self.lease_id, "sequence": self.event_sequence,
                 "channel": channel, "kind": kind, "summary": summary or {}}
        if self.life and self.life.phase != self.phase_sent:
            event["phase"] = self.phase_sent = self.life.phase
        self.events.append(event)
        self.changed.set()

    async def flush(self):
        while self.events:
            update, self.events = self.events[:64], self.events[64:]
            await self.notify({"lease_id": self.lease_id, "events": update})

    async def notify_fault(self, code, retry_after_seconds=None):
        if code == "rate_limited":
            channel, kind, summary = "acp", "rate_limited", {"retry_after_seconds": retry_after_seconds}
        elif code == "antigravity_disk_full":
            channel, kind, summary = "acp", "storage_fault", {"code": code}
        elif code in PROTOCOL_FAULTS:
            channel = "hook" if code in HOOK_PROTOCOL_FAULTS else "acp"
            kind, summary = "protocol_fault", {"code": code}
        else:
            return
        try:
            self.event(channel, kind, summary)
            await self.flush()
        except (OSError, ValueError):
            # A disconnected host still requires local cleanup.
            pass

    async def invoke_mcp(self, name, arguments):
        if not self.life or not self.prompt_used or self.closed or self.cancel_pending or self.life.phase == "closing":
            raise ValueError("Native tool lease is not writable")
        self.mcp_sequence += 1
        call = f"mcp:{self.mcp_sequence}"
        self.life.tool(self.session_id, call, "in_progress")
        self.event("mcp", "call_started", {"tool": name})
        try:
            await self.flush()
            async with asyncio.timeout(150):
                answer = await self.mcp_call(self, name, arguments)
            if self.cancel_pending or self.closed or not isinstance(answer, dict):
                raise ValueError("Native tool lease expired")
            if name == "workspace__deliver" and not answer.get("isError"):
                try:
                    path = arguments["path"]
                    with _open_export(self.workspace, path):
                        pass
                    if path not in self.artifacts:
                        if len(self.artifacts) >= 20:
                            raise ValueError("Native artifact selection limit")
                        self.artifacts.append(path)
                        self.event("mcp", "artifact_selected")
                except (ValueError, KeyError, TypeError, OSError):
                    return {"content": [{"type": "text", "text": "The selected workspace file is unavailable."}],
                            "isError": True}
            return answer
        finally:
            self.life.tool(self.session_id, call, "completed")
            self.event("mcp", "call_finished", {"tool": name})

    def on_update(self, method, params):
        if method == "elicitation/complete":
            identifier = params.get("elicitationId")
            request_id = self.accepted_url_elicitations.pop(identifier, None) if isinstance(identifier, str) else None
            if request_id is not None:
                self.event("acp", "elicitation_completed", {"request_id": request_id})
            return
        if method != "session/update" or not self.life or params.get("sessionId") != self.session_id:
            return
        update = params["update"]
        kind = update.get("sessionUpdate")
        if kind == "available_commands_update":
            self.commands = [{"name": _string(row.get("name"), 80),
                              "description": _string(row.get("description"), 240)}
                             for row in (update.get("availableCommands") or [])[:128] if isinstance(row, dict)]
        if not self.prompt_used:
            return
        if kind == "agent_message_chunk":
            content = update.get("content", {})
            value = content.get("text")
            if content.get("type") == "text" and isinstance(value, str):
                if not self.reply_bytes and value:
                    self.event("acp", "text_output")
                self.reply_bytes += len(value.encode("utf-8"))
                if self.reply_bytes > self.MAX_REPLY_BYTES:
                    raise ValueError("Native output exceeds its byte limit")
                self.text.append(value)
                self.changed.set()
            elif content.get("type") == "resource_link":
                selected = artifact_path(content, self.workspace)
                if selected and selected not in self.artifacts:
                    if len(self.artifacts) >= 20:
                        raise ValueError("Native artifact count exceeds its limit")
                    self.artifacts.append(selected)
                    self.event("acp", "artifact")
            return
        if kind in {"tool_call", "tool_call_update"}:
            tool_id = _string(update.get("toolCallId"))
            status = _string(update.get("status"), 40)
            if kind == "tool_call_update" and not status:
                return
            status = status or "pending"
            self.life.tool(self.session_id, tool_id, status)
            if status in TOOL_TERMINAL_STATES:
                declined_at = self.permission_declines.pop(tool_id, None)
                if status != "completed" and declined_at == self.life.activity_revision:
                    self.denied_stop_revision = declined_at
            self.event("acp", kind, {"tool_id": tool_id, "status": status})
        elif kind == "available_commands_update":
            names = [item["name"] for item in self.commands if re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", item["name"])]
            self.event("acp", kind, {"names": names[:90]})
        elif kind == "usage_update":
            size, used = update.get("size"), update.get("used")
            if all(type(value) is int and 0 <= value < 2 ** 53 for value in (size, used)):
                self.event("acp", kind, {"size": size, "used": used})
        elif kind in {"plan", "config_option_update"}:
            self.event("acp", kind)

    async def on_request(self, method, params):
        cancelled = {"outcome": {"outcome": "cancelled"}}
        if method not in {"session/request_permission", "elicitation/create"}:
            raise ACPError(-32601, "Mabobot does not advertise this client capability")
        if not self.life or not self.prompt_used:
            return cancelled if method == "session/request_permission" else {"action": "cancel"}
        session = params.get("sessionId")
        if session != self.session_id:
            # ACP exposes only this run on the private pipe. Require the exact
            # ID from the managed hook before answering an observed descendant.
            try:
                self.consume_hooks()
            except (ACPError, OSError, ValueError, TypeError, KeyError):
                self.life.conflict = True
                return cancelled if method == "session/request_permission" else {"action": "cancel"}
            if not isinstance(session, str) or session not in self.observed_children:
                return cancelled if method == "session/request_permission" else {"action": "cancel"}
            child = hashlib.sha256(session.encode()).hexdigest()[:16]
        else:
            child = ""
        identifier = None
        if method == "elicitation/create":
            mode = params.get("mode")
            if mode not in ("form", "url"):
                raise ACPError(-32602, "Mabobot does not advertise this elicitation mode")
            if mode == "url":
                identifier = params.get("elicitationId")
                if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 256
                        or identifier in self.seen_url_elicitations or len(self.seen_url_elicitations) >= 128):
                    raise ACPError(-32602, "Invalid or repeated Antigravity elicitation ID")
        self.request_index += 1
        request_id = str(self.request_index)
        if not self.life.request_started(request_id):
            return cancelled if method == "session/request_permission" else {"action": "cancel"}
        if identifier is not None:
            self.seen_url_elicitations.add(identifier)
        self.event("acp", "permission" if method == "session/request_permission" else "question",
                   {"observed_child": child} if child else None)
        try:
            async with asyncio.timeout(120):
                decision = await self.interaction(self, request_id, method, params)
            if self.cancel_pending or self.cancel_signal.is_set():
                return cancelled if method == "session/request_permission" else {"action": "cancel"}
            if method == "session/request_permission" and session == self.session_id and isinstance(decision, dict):
                outcome = decision.get("outcome", {})
                tool = params.get("toolCall")
                tool_id = tool.get("toolCallId") if isinstance(tool, dict) else None
                if (isinstance(tool_id, str) and tool_id in self.life.pending_tools
                        and isinstance(outcome, dict) and outcome.get("outcome") == "selected"
                        and any(option.get("kind") == "reject_once" and option.get("optionId") == outcome.get("optionId")
                                for option in (params.get("options") or []) if isinstance(option, dict))):
                    self.permission_declines[tool_id] = self.life.activity_revision
            if identifier is not None and decision.get("action") == "accept":
                self.accepted_url_elicitations[identifier] = request_id
                self.event("acp", "elicitation_url_accepted", {"request_id": request_id})
            return decision
        except (TimeoutError, ACPError, ValueError):
            return cancelled if method == "session/request_permission" else {"action": "cancel"}
        finally:
            self.life.request_finished(request_id)
            self.event("host", "interaction_finished")

    def consume_hooks(self):
        if not self.event_file.exists():
            return
        with self.event_file.open("rb") as events:
            events.seek(self.hook_offset)
            data = events.read(self.MAX_HOOK_BYTES + 1 - self.hook_offset)
        if self.hook_offset + len(data) > self.MAX_HOOK_BYTES:
            raise ACPError("hook_overflow", "Antigravity hook event limit was reached")
        end = data.rfind(b"\n") + 1
        self.hook_offset += end
        for line in data[:end].splitlines():
            try:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("Expected a managed hook record")
            except ValueError as exc:
                raise ACPError("hook_protocol", "Antigravity emitted an invalid managed Hook record") from exc
            if not self.life:
                continue
            event = value.get("event")
            conversation_id = value.get("conversationId")
            stop = NativeStop.from_hook(value) if event == "Stop" else None
            if conversation_id != self.session_id:
                if isinstance(conversation_id, str) and re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", conversation_id):
                    if len(self.observed_children) < 128 and event in {"SessionStart", "PreInvocation", "PreToolUse"}:
                        self.observed_children.add(conversation_id)
                    observed = hashlib.sha256(conversation_id.encode()).hexdigest()[:16]
                    if stop is not None:
                        model = value.get("modelName")
                        self.event("hook", "child_stop", {"observed_child": observed,
                            "fully_idle": stop.fully_idle, "error": stop.error,
                            "actual_model": model if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9_./:-]{1,128}", model) else None})
                    elif event == "PreInvocation":
                        self.event("hook", "child_invocation", {"observed_child": observed,
                                                                "invalidates_idle": self.life.invalidate_idle()})
                    elif event == "PreToolUse":
                        self.event("hook", "child_tool_policy", {"observed_child": observed,
                            "tool": value.get("tool"), "denied": value.get("denied") is True,
                            "invalidates_idle": self.life.invalidate_idle()})
                continue
            if event == "PreInvocation":
                self.life.invoked(self.session_id)
                self.event("hook", "invocation")
            elif event == "PreToolUse":
                self.event("hook", "tool_policy", {"tool": value.get("tool"), "denied": value.get("denied") is True,
                                                  "invalidates_idle": self.life.invalidate_idle()})
            elif event == "Stop":
                if stop is None:
                    execution = value.get("executionNum")
                    if (self.life.last_stop is None or type(execution) is not int
                            or execution >= self.life.last_stop.execution):
                        self.life.invoked(self.session_id)
                        self.event("hook", "invalid_stop")
                        self.hook_invalid = True
                    continue
                if not self.life.stop(self.session_id, stop):
                    continue
                self.root_stop = {"conversationId": self.session_id, "executionNum": stop.execution,
                                  "terminationReason": stop.reason, "fullyIdle": stop.fully_idle, "error": stop.error,
                                  "modelName": _string(value.get("modelName"))}
                self.event("hook", "stop", {"execution": stop.execution, "fully_idle": stop.fully_idle,
                                            "reason": stop.reason, "error": stop.error})
                if self.teamwork and not stop.fully_idle and not stop.error:
                    self.progress_checkpoint = (self.event_sequence, self.life.activity_revision)

    async def start(self, *, native_session_id="", model="", effort="", launch_lock_fd=None):
        self.hook_path = install_hook(Path(__file__).with_name("antigravity_worker.py").resolve(),
                                      self.workspace, self.native_runtime / self.event_file.name,
                                      exclusive=True, run_id=self.run_id,
                                      read_only=self.workspace_mode == "read_only",
                                      trusted_customizations=self.customization is not None, teamwork=self.teamwork,
                                      terminal_probe=self.terminal_probe)
        self.hook_digest = hashlib.sha256(self.hook_path.read_bytes()).hexdigest()
        if self.cancel_pending:
            raise ACPError("cancelled", "The run was cancelled before the native session was opened")
        private = Path(self.private.name)
        script = Path(__file__).with_name("antigravity_worker.py").resolve()
        browser = (prepare_browser(self.browser_bundle, self.workspace, private, script, self.browser_origins)
                   if self.browser_origins else None)
        agents = runtime_view(self.customization, self.hook_path, private)
        mcp_servers = [await self.mcp.start(script, self.native_runtime / self.mcp.path.name)] if self.mcp else []
        # Each host lease already starts a distinct ACP process and scope.
        # agy 1.5.14 confirms root idle for child completion on default stdio.
        launch = [self.binary, "acp", "--sandbox", "--log-file", str(self.native_runtime / "acp.log")]
        isolated = namespace_command(launch, workspace=self.workspace, runtime=private, package=script.parent,
                                     native_runtime=self.native_runtime,
                                     settings=self.settings, read_only=self.workspace_mode == "read_only",
                                     browser=browser, agents_view=agents, teamwork=self.teamwork,
                                     teamwork_key=self.teamwork_key)
        pass_fds = ()
        if launch_lock_fd is not None:
            pass_fds = (launch_lock_fd,)
            isolated = [sys.executable, "-B", str(script), "scope-enter", str(launch_lock_fd), self.lease_id, *isolated]
        self.client = await ACPClient.start(self.scope.command(isolated), cwd=self.workspace, env=self.scope.environment,
                                            on_update=self.on_update, on_request=self.on_request, pass_fds=pass_fds)
        self.scope_started = True
        response = await self.client.request("initialize", {
            "protocolVersion": 1, "clientCapabilities": {"elicitation": {"form": {}, "url": {}}}, "clientInfo": CLIENT_INFO,
        })
        agent = response.get("agentInfo")
        if (type(response.get("protocolVersion")) is not int or response["protocolVersion"] != 1
                or not isinstance(agent, dict) or agent.get("version") != PINNED_VERSION):
            raise ACPError("protocol_version", "Antigravity did not negotiate pinned ACP v1")
        await asyncio.to_thread(self.scope.observe)
        caps = response.get("agentCapabilities", {})
        if not isinstance(caps, dict):
            raise ACPError("protocol_error", "Antigravity returned invalid agent capabilities")
        self.prompt_capabilities = caps.get("promptCapabilities", {})
        session_caps = caps.get("sessionCapabilities", {})
        if not isinstance(self.prompt_capabilities, dict) or not isinstance(session_caps, dict):
            raise ACPError("protocol_error", "Antigravity returned invalid session capabilities")
        self.supports_close = "close" in session_caps
        if not self.supports_close:
            raise ACPError("session_capability", "Antigravity does not support session/close")
        params = {"cwd": str(self.workspace), "mcpServers": mcp_servers}
        if native_session_id:
            params["sessionId"] = native_session_id
            if "resume" in session_caps:
                method = "session/resume"
            elif caps.get("loadSession") is True:
                method = "session/load"
            else:
                raise ACPError("session_capability", "Antigravity does not support resuming this session")
        else:
            method = "session/new"
        session = await self.client.request(method, params)
        self.session_id = session.get("sessionId") or native_session_id
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ACPError("protocol_error", "Antigravity did not return a root session ID")
        if native_session_id and self.session_id != native_session_id:
            raise ACPError("session_identity", "Antigravity returned an unexpected root session ID")
        self.life = RunLifecycle(self.session_id)
        self.phase_sent = "active"
        tier = (session.get("_meta", {}).get("antigravity", {}).get("tier") or {}).get("id")
        if tier != PROFILE_TIER:
            raise ACPError("plan_unverified", "Antigravity did not confirm this subscription binding")
        selected = await configure(self.client, self.session_id, choices(session.get("configOptions", [])), model, effort)
        model = selected.get("model", {}).get("current")
        level = selected.get("thought_level", {}).get("current")
        if not isinstance(model, str) or not model:
            raise ACPError("model_unavailable", "Antigravity did not confirm a selected model")
        variants = {item.get("modelId") for item in session.get("models", {}).get("availableModels", [])
                    if isinstance(item, dict)}
        resolved = f"{model}-{level}"
        self.expected_model = resolved if level and resolved in variants else model
        self.started = True
        return {"native_session_id": self.session_id, "tier": tier, "expected_model": self.expected_model,
                "model": model, "reasoning_effort": level, "prompt_capabilities": self.prompt_capabilities}

    def request_cancel(self):
        if self.closed or self.life and self.life.phase == "closing":
            return False
        self.cancel_pending = True
        self.cancel_signal.set()
        self.changed.set()
        return True

    def request_steer(self, input_id, text):
        signature = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if input_id in self.accepted_inputs:
            return self.accepted_inputs[input_id] == signature
        if self.closed or self.cancel_pending or self.prompt_task is None or time.time() >= self.prompt_deadline:
            return False
        self.consume_hooks()
        if (self.prompt_task.done() and self.life.prompt_pending) or not self.life.steer_started():
            return False
        self.accepted_inputs[input_id] = signature
        self.event("host", "steer_submitted", {"input_ref": input_id})
        self.steer_task = asyncio.create_task(self.send_steer(input_id, text))
        return True

    async def send_steer(self, input_id, text):
        reason = None
        event = "steer_unknown"
        try:
            result = await self.client.request("session/prompt", {
                "sessionId": self.session_id, "prompt": [{"type": "text", "text": text}],
            }, timeout=max(1, self.prompt_deadline - time.time()) + 8)
            reason = _string(result.get("stopReason"), 80) or "unverified"
            event = "steer_returned"
        except ACPError as exc:
            if exc.code == -32603 and "the running prompt is waiting for a permission or question answer" in str(exc):
                event = "steer_rejected"
            else:
                self.life.conflict = True
        finally:
            self.life.steer_returned(reason)
            self.event("acp", event, {"input_ref": input_id, "reason": reason})

    async def send_cancel(self):
        if self.cancel_sent or self.client is None or not self.session_id:
            return
        self.cancel_sent = True
        self.life.cancel()
        self.event("host", "cancel_requested")
        await self.client.notify("session/cancel", {"sessionId": self.session_id})

    def _assign_stop(self, task):
        result = task.result()
        reason = result.get("stopReason")
        if not isinstance(reason, str) or not reason:
            raise ACPError("protocol_error", "Antigravity ACP did not return a prompt stop reason")
        self.life.prompt_returned(reason)
        usage = result.get("usage")
        if isinstance(usage, dict):
            self.prompt_usage = {key: usage[key] for key in ("inputTokens", "outputTokens", "cachedReadTokens", "totalTokens")
                                 if type(usage.get(key)) is int and usage[key] >= 0} or None
        self.event("acp", "prompt_returned", {"reason": _string(reason, 80)})

    def publish_teamwork_progress(self):
        if (not self.teamwork or self.report_progress is None or self.progress_checkpoint is None
                or self.cancel_pending or not self.life.confirmed_background
                or (self.progress_task and not self.progress_task.done())):
            return
        sequence, revision = self.progress_checkpoint
        if sequence <= self.progress_sequence or revision != self.life.activity_revision:
            return
        text = "".join(self.text[self.progress_offset:]).strip()
        if not text:
            return
        self.progress_sequence, self.progress_offset = sequence, len(self.text)
        if len(text) > 1600:
            text = "…" + text[-1599:]
        self.progress_task = asyncio.create_task(self._report_teamwork_progress(sequence, text))

    async def _report_teamwork_progress(self, sequence, text):
        try:
            async with asyncio.timeout(35):
                await self.report_progress(self, sequence, text)
        except (TimeoutError, OSError, ValueError):
            # A failed notice cannot change native execution or replay a send.
            pass

    async def monitor(self, task, deadline):
        acknowledged = False
        stop_wait_until = None
        hook_wait = None
        while True:
            self.changed.clear()
            if task.done() and not acknowledged:
                self._assign_stop(task)
                acknowledged = True
            self.consume_hooks()
            if self.hook_invalid:
                raise ACPError("hook_protocol", "Antigravity root Stop did not match the managed Hook schema")
            if self.cancel_pending or time.time() >= deadline:
                if not self.cancel_pending:
                    self.cancel_for_deadline = True
                    self.request_cancel()
                await self.send_cancel()
                if stop_wait_until is None:
                    stop_wait_until = time.monotonic() + 6
            if self.life.cancelled and ((acknowledged and not self.life.steering)
                                        or time.monotonic() >= stop_wait_until):
                return
            if acknowledged and not self.life.steering and self.life.final_prompt_reason != "end_turn":
                return
            if self.life.policy_stopped:
                return
            if self.life.begin_close():
                self.event("host", "closing")
                return
            if self.client.reader.done():
                if not self.client.reader.cancelled() and (error := self.client.reader.exception()) is not None:
                    raise error
                raise ACPError("interrupted_unknown", "Antigravity ended before its completion boundary")
            if self.life.conflict:
                raise ACPError("interrupted_unknown", "Antigravity ended before its completion boundary")
            life = self.life
            if (acknowledged and not self.cancel_pending and not life.steering
                    and not (life.pending_tools or life.pending_requests or life.timers or self.accepted_url_elicitations)
                    and life.stop_revision != life.activity_revision):
                now = time.monotonic()
                if hook_wait is None or hook_wait[0] != life.activity_revision:
                    hook_wait = (life.activity_revision, now + HOOK_STOP_GRACE_SECONDS)
                elif now >= hook_wait[1]:
                    if any(shutil.disk_usage(path).free == 0 for path in (self.workspace, Path("/tmp"))):
                        raise ACPError("antigravity_disk_full", "Antigravity WSL storage is full")
                    if self.denied_stop_revision == life.activity_revision:
                        raise ACPError("native_denial_unverified", "Antigravity did not report root Stop after rejecting the tool")
                    raise ACPError("hook_missing", "Antigravity root Stop was not received after ACP end_turn")
            else:
                hook_wait = None
            if not self.background_reported and self.life.confirmed_background:
                self.background_reported = True
                self.event("host", "background_ready")
            await self.flush()
            self.publish_teamwork_progress()
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=0.05)
            except TimeoutError:
                pass

    async def run(self, prompt, deadline):
        if not self.started or self.prompt_used or self.closed:
            raise ValueError("The native runner cannot accept another prompt")
        self.prompt_used = True
        self.prompt_deadline = deadline
        task = None
        fault = ""
        retry_after = None
        if self.cancel_pending:
            await self.send_cancel()
        else:
            self.life.prompt_sent()
            self.event("host", "prompt_sent")
            self.prompt_task = task = asyncio.create_task(self.client.request(
                "session/prompt", {"sessionId": self.session_id, "prompt": prompt},
                timeout=max(1, deadline - time.time()) + 20))
            try:
                await self.monitor(task, deadline)
            except ACPError as exc:
                error = report_error(exc)
                fault, retry_after = error["error_code"], error.get("retry_after_seconds")
                self.cancel_signal.set()
                await self.notify_fault(fault, retry_after)
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                fault = "antigravity_disk_full" if storage_full(exc) else "interrupted_unknown"
                self.cancel_signal.set()
                await self.notify_fault(fault)
        early_fault = fault
        try:
            released = await self.close()
        finally:
            tasks = [pending for pending in (task, self.steer_task, self.progress_task) if pending is not None]
            for pending in tasks:
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            self.consume_hooks()
        except (ACPError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if not fault:
                fault = report_error(exc)["error_code"] if isinstance(exc, ACPError) else "interrupted_unknown"
            self.life.conflict = True
        if not fault:
            fault = "hook_protocol" if self.hook_invalid else self.close_protocol_fault
        if not fault and not self.client.reader.cancelled() and self.client.reader.done():
            reader_error = self.client.reader.exception()
            if isinstance(reader_error, ACPError) and reader_error.code == "protocol_error":
                fault = reader_error.code
        if fault in PROTOCOL_FAULTS and fault != early_fault:
            await self.notify_fault(fault)
        await self.flush()
        outcome = self.life.finish(**released)
        if fault in PROTOCOL_FAULTS or fault in {"interrupted_unknown", "antigravity_disk_full"}:
            outcome = "interrupted_unknown"
        reason = self.life.final_prompt_reason
        model = (self.root_stop or {}).get("modelName")
        if self.cancel_for_deadline and fault not in PROTOCOL_FAULTS:
            fault = "deadline_exceeded"
        elif self.life.policy_stopped and all(released.values()) and not fault:
            outcome, fault = "failed", "native_policy_stop"
        elif (reason in {"max_tokens", "max_turn_requests", "refusal"} and all(released.values()) and not fault
              and not self.life.conflict and not (self.life.pending_tools or self.life.pending_requests or self.life.timers)):
            outcome, fault = "failed", "native_" + reason
        if outcome == "completed" and model != self.expected_model:
            outcome, fault = "failed", "model_mismatch"
        return {"outcome": outcome, "error_code": fault, "text": "".join(self.text),
                "usage": self.prompt_usage, "actual_model": model, "root_stop": self.root_stop,
                "fence": released, "commands": self.commands, "artifacts": self.artifacts,
                **({"retry_after_seconds": retry_after} if retry_after and fault == "rate_limited" else {})}

    async def close(self):
        if self.close_task is None:
            self.closed = True
            self.close_task = asyncio.create_task(self._close())
        return await asyncio.shield(self.close_task)

    async def _close(self):
        self.cancel_signal.set()
        close_confirmed = graceful_exit = False
        scope_empty = not self.scope_started
        try:
            if self.mcp is not None:
                try:
                    await self.mcp.close()
                except OSError:
                    if self.life is not None:
                        self.life.conflict = True
            if self.client is not None:
                try:
                    if self.session_id and self.supports_close:
                        await self.client.request("session/close", {"sessionId": self.session_id}, timeout=8)
                        close_confirmed = True
                except ACPError as exc:
                    if exc.code == -32601:
                        self.close_protocol_fault = "session_capability"
                except OSError:
                    pass
                finally:
                    try:
                        graceful_exit = await self.client.shutdown()
                    except (ACPError, TimeoutError, OSError):
                        pass
        finally:
            if self.scope_started:
                try:
                    scope_empty = await asyncio.to_thread(self.scope.close)
                except (OSError, subprocess.SubprocessError):
                    scope_empty = False
            if scope_empty and self.hook_path is not None:
                try:
                    if not self.hook_path.is_symlink() and hashlib.sha256(self.hook_path.read_bytes()).hexdigest() == self.hook_digest:
                        self.hook_path.unlink()
                except OSError:
                    pass
            self.fence = {"scope_empty": scope_empty, "protocol_drained": graceful_exit,
                          "close_confirmed": close_confirmed, "graceful_exit": graceful_exit}
        return self.fence


def report_error(exc):
    provider = exc.data if isinstance(exc.data, dict) else {}
    if isinstance(provider.get("error"), dict):
        provider = provider["error"]
    if isinstance(exc.code, str):
        code = exc.code
    elif exc.code == -32000 or provider.get("status") == "UNAUTHENTICATED" or "authentication required" in str(exc).lower():
        code = "auth_required"
    elif (exc.code == 429 or provider.get("status") == "RESOURCE_EXHAUSTED"
          or re.search(r"\b(?:429|quota|rate[ _-]?limit(?:ed|ing)?|resource_exhausted)\b", str(exc), re.I)):
        code = "rate_limited"
    elif "operation not permitted" in str(exc).lower():
        code = "launch_restricted"
    else:
        code = "acp_error"
    report = {"error_code": code}
    details = provider.get("details")
    if code == "rate_limited" and isinstance(details, list):
        delays = []
        for detail in details:
            if not isinstance(detail, dict) or detail.get("@type") != "type.googleapis.com/google.rpc.RetryInfo":
                continue
            delay = detail.get("retryDelay")
            if isinstance(delay, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,9})?s", delay):
                seconds = math.ceil(float(delay[:-1]))
                if 0 < seconds <= 7 * 24 * 60 * 60:
                    delays.append(seconds)
        if delays:
            report["retry_after_seconds"] = max(delays)
    return report
