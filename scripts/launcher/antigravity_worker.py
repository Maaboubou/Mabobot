"""Linux-side doctor and explicit Antigravity ACP smoke test."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

from antigravity_acp import ACPClient, ACPError
from antigravity_backup import WorkspaceBackup
from antigravity_browser import stdio as browser_stdio, verify_bundle
from antigravity_customizations import verify as verify_customizations
from antigravity_lifecycle import NativeStop, RunLifecycle
from antigravity_mcp import catalog_subset, stdio
from antigravity_native import (
    CLIENT_INFO, PINNED_VERSION, PROFILE_TIER, TERMINAL_PROBE_COMMAND, TERMINAL_PROBE_SCRIPT,
    NativeRunner, RunScope, agy_environment,
    boot_id, choices, clear_reclaimed_hook, configure, enter_scope, install_hook,
    report_error, require_scope_launch, revoke_scope_launch, scope_launch_lock, write_hook,
)
from antigravity_review import review_revision
from antigravity_rpc import PROTOCOL_VERSION, WorkerBridge
from antigravity_sandbox import PERSONAL_AUTH, namespace_command, require_bubblewrap
from antigravity_workflow import review_script
from antigravity_workspace import (DEFAULT_WORKSPACE_ROOT, WorkspaceTransfers, _open_export, storage_full,
                                   workspace_root as validated_workspace_root)


WORKER_MODULES = ("acp", "backup", "browser", "customizations", "lifecycle", "mcp", "native", "review", "rpc",
                  "sandbox", "workflow", "workspace", "worker")


def worker_revision(sources, modules=WORKER_MODULES):
    manifest = hashlib.sha256()
    for name in modules:
        manifest.update(hashlib.sha256((sources / f"antigravity_{name}.py").read_bytes()).digest())
    if review := review_revision(sources):
        manifest.update(b"teamwork-review\0")
        manifest.update(bytes.fromhex(review))
    return manifest.hexdigest()


def read_stop(event_file, session_id):
    if not event_file.exists():
        return None
    with event_file.open("rb") as file:
        raw = file.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise ACPError("hook_overflow", "Antigravity hook evidence exceeds the limit")
    stop = None
    for line in raw.splitlines():
        event = json.loads(line)
        if event.get("conversationId") != session_id:
            continue
        if event["event"] == "PreInvocation":
            stop = None
        elif event["event"] == "Stop":
            stop = event if NativeStop.from_hook(event) is not None else None
    return stop


def _capability_declarations(value, depth=0):
    if not isinstance(value, dict) or depth >= 5:
        return {}
    return {key: child if isinstance(child, bool) else _capability_declarations(child, depth + 1)
            for key, child in list(value.items())[:48]
            if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9-]{0,63}", key) and isinstance(child, (bool, dict))}


async def wait_for_idle(event_file, session_id):
    try:
        async with asyncio.timeout(5):
            while True:
                stop = read_stop(event_file, session_id)
                if stop and stop["fullyIdle"] is True:
                    return stop
                await asyncio.sleep(0.05)
    except TimeoutError:
        return None


async def diagnostic_session(binary, workspace, private, report, *, model, effort, session_id="", prompt=""):
    root_id = ""
    chunks, updates, commands = [], set(), []
    size = 0
    collecting = False
    replayed = False

    def on_update(method, params):
        nonlocal size, replayed
        if method != "session/update" or params.get("sessionId") != (root_id or session_id):
            return
        update = params["update"]
        kind = update.get("sessionUpdate")
        if kind in {"agent_message_chunk", "user_message_chunk"} and not collecting:
            replayed = True
        if collecting and kind in {"agent_message_chunk", "tool_call", "tool_call_update"}:
            updates.add(kind)
        if kind == "available_commands_update":
            commands[:] = [row["name"][:80] for row in update.get("availableCommands", [])[:100]
                           if isinstance(row.get("name"), str)]
        if collecting and kind == "agent_message_chunk" and update.get("content", {}).get("type") == "text":
            chunk = update["content"].get("text", "")
            size += len(chunk)
            if size > 65536:
                raise ValueError("Diagnostic output exceeds limit")
            chunks.append(chunk)

    async def on_request(method, _params):
        if method == "session/request_permission":
            updates.add(method)
            return {"outcome": {"outcome": "cancelled"}}
        raise ACPError(-32601, "Diagnostic client does not provide this method")

    lease_id = secrets.token_hex(16)
    scope = RunScope(agy_environment(), lease_id=lease_id)
    runtime = Path(tempfile.mkdtemp(prefix="probe-", dir=private))
    native_runtime = Path(f"/run/mabobot-agy-{lease_id}")
    event_file = runtime / "hooks.jsonl"
    if prompt:
        install_hook(Path(__file__).resolve(), workspace, native_runtime / event_file.name,
                     run_id=lease_id, read_only=True)
    argv = namespace_command([binary, "acp", "--sandbox", "--log-file", str(native_runtime / "acp.log")],
                             workspace=workspace, runtime=runtime, native_runtime=native_runtime,
                             package=Path(__file__).resolve().parent, settings={}, read_only=True)
    report["managed_credits_enabled"] = False
    try:
        client = await ACPClient.start(scope.command(argv), cwd=workspace, env=scope.environment,
                                       on_update=on_update, on_request=on_request)
    except BaseException:
        report["scope_empty"] = await asyncio.to_thread(scope.close)
        raise
    supports_close = False
    idle_before_close = None
    lifecycle = None
    close_confirmed = False
    try:
        response = await client.request("initialize", {
            "protocolVersion": 1, "clientCapabilities": {}, "clientInfo": CLIENT_INFO,
        })
        if (type(response.get("protocolVersion")) is not int or response["protocolVersion"] != 1
                or response.get("agentInfo", {}).get("version") != PINNED_VERSION):
            raise ACPError("protocol_version", "Antigravity did not negotiate pinned ACP v1")
        await asyncio.to_thread(scope.observe)
        caps = response.get("agentCapabilities", {})
        lifecycle = caps.get("sessionCapabilities", {})
        if not session_id:
            methods = response.get("authMethods") or []
            report.update(acp_version=1, acp_declarations=_capability_declarations(caps),
                          auth_method_ids=[row["id"] for row in methods[:20] if isinstance(row, dict)
                                           and isinstance(row.get("id"), str)
                                           and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", row["id"])])
        supports_close = "close" in lifecycle
        if not supports_close or (session_id and "resume" not in lifecycle):
            raise ACPError("session_capability", "Antigravity does not advertise the required session lifecycle")
        params = {"cwd": str(workspace), "mcpServers": []}
        if session_id:
            params["sessionId"] = session_id
        session = await client.request("session/resume" if session_id else "session/new", params)
        root_id = session.get("sessionId") or session_id
        if not isinstance(root_id, str) or not root_id or (session_id and root_id != session_id):
            raise ACPError("session_identity", "Antigravity returned an unexpected session ID")
        tier = session.get("_meta", {}).get("antigravity", {}).get("tier", {})
        if not session_id:
            report.update(
                resume="resume" in lifecycle, load=bool(caps.get("loadSession")),
                image=bool(caps.get("promptCapabilities", {}).get("image")),
                embedded_context=bool(caps.get("promptCapabilities", {}).get("embeddedContext")),
                tier={"id": tier.get("id"), "name": tier.get("name"), "source": "acp_session_new"} if tier else None,
            )
            report["authentication"] = "native_session_ready"
        if prompt and not session_id and tier.get("id") != PROFILE_TIER:
            raise ACPError("plan_unverified", "ACP session did not report Google AI Pro")
        options = await configure(client, root_id, choices(session.get("configOptions", [])), model, effort)
        report["config_options"] = options
        if prompt:
            collecting = True
            lifecycle = RunLifecycle(root_id)
            lifecycle.prompt_sent()
            try:
                result = await client.request("session/prompt", {
                    "sessionId": root_id, "prompt": [{"type": "text", "text": prompt}],
                }, timeout=75)
            except ACPError as exc:
                if exc.code == "deadline":
                    await client.notify("session/cancel", {"sessionId": root_id})
                raise
            report["stop_reason"] = result.get("stopReason")
            lifecycle.prompt_returned(report["stop_reason"])
            if report["stop_reason"] == "end_turn":
                idle_before_close = await wait_for_idle(event_file, root_id)
                if idle_before_close:
                    lifecycle.stop(root_id, NativeStop.from_hook(idle_before_close))
                lifecycle.begin_close()
    finally:
        try:
            if root_id and supports_close:
                await client.request("session/close", {"sessionId": root_id})
                close_confirmed = True
        finally:
            try:
                report["graceful_exit"] = await client.shutdown()
            finally:
                report["scope_empty"] = await asyncio.to_thread(scope.close)
    report["commands"] = commands
    report["history_replayed"] = replayed
    report["close_confirmed"] = close_confirmed
    if prompt:
        stop = read_stop(event_file, root_id)
        report["root_stop"] = {k: stop[k] for k in ("fullyIdle", "terminationReason", "executionNum")} if stop else None
        report["actual_model"] = stop.get("modelName") if stop else None
        if stop != idle_before_close:
            lifecycle.conflict = True
        outcome = lifecycle.finish(protocol_drained=report["graceful_exit"], close_confirmed=close_confirmed,
                                   graceful_exit=report["graceful_exit"], scope_empty=report["scope_empty"])
        if (outcome != "completed"
                or updates & {"tool_call", "tool_call_update", "session/request_permission"}):
            raise ACPError("completion_unverified", "Antigravity did not confirm a clean, idle text turn")
    elif not (report["graceful_exit"] and close_confirmed and report["scope_empty"]):
        raise ACPError("close_unverified", "Antigravity did not close its diagnostic session cleanly")
    if (not session_id and (report.get("tier") or {}).get("id") == PROFILE_TIER
            and PERSONAL_AUTH in report.get("auth_method_ids", [])):
        report["auth_method"] = PERSONAL_AUTH
    return root_id, "".join(chunks).strip()


def binary_details(configured, *, expected_sha256=None, expected_version=PINNED_VERSION):
    path = shutil.which(configured, path=agy_environment().get("PATH", os.defpath))
    if path is None and configured == "agy":
        path = shutil.which(str(Path.home() / ".local" / "bin" / "agy"))
    if path is None:
        raise ACPError("binary_missing", "Antigravity CLI is missing for this Linux user")
    path = str(Path(path).resolve())
    with open(path, "rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected_sha256 is not None and checksum != expected_sha256:
        raise ACPError("installation_changed", "Antigravity CLI binary checksum did not match")
    env = agy_environment()
    result = subprocess.run([path, "--version"], env=env, capture_output=True, timeout=8, check=False)
    version = result.stdout.decode("ascii", errors="replace").strip()
    if result.returncode or version != expected_version:
        raise ACPError("binary_version", f"Antigravity CLI {expected_version} is required")
    return path, version, checksum


def native_settings():
    settings = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    if settings.is_symlink():
        raise ACPError("customization_conflict", "Antigravity settings are redirected")
    with settings.open(encoding="utf-8") as file:
        contents = file.read(1024 * 1024 + 1)
    if len(contents) > 1024 * 1024:
        raise ValueError("Antigravity settings exceed the read limit")
    value = json.loads(contents)
    if not isinstance(value, dict):
        raise ValueError("Invalid Antigravity settings")
    return value


def credits_setting(settings=None):
    value = (native_settings() if settings is None else settings).get("useG1Credits")
    return value if isinstance(value, bool) else None


async def diagnostic_terminal(binary, root, report, *, model, effort):
    evidence = report["terminal_workspace"] = {"verified": False, "command_observed": False}
    lease_id = secrets.token_hex(16)
    observed = 0
    unexpected = False

    async def notify(batch):
        nonlocal observed, unexpected
        for event in batch["events"]:
            kind, summary = event["kind"], event["summary"]
            if kind == "tool_policy" and summary.get("tool") == "run_command" and summary.get("denied") is False:
                observed += 1
            elif kind in {"tool_policy", "child_tool_policy", "permission", "question"}:
                unexpected = True

    async def cancel_interaction(_runner, _request_id, method, _params):
        if method == "session/request_permission":
            return {"outcome": {"outcome": "cancelled"}}
        return {"action": "cancel"}

    with tempfile.TemporaryDirectory(prefix=".terminal-probe-", dir=root) as directory:
        workspace = Path(directory) / "project"
        workspace.mkdir(mode=0o700)
        fixture = workspace / ".mabobot-input" / lease_id / "probe-input"
        fixture.parent.mkdir(mode=0o700, parents=True)
        challenge = secrets.token_bytes(32)
        fixture.write_bytes(challenge)
        marker = "mabobot-terminal-proof"
        (workspace / TERMINAL_PROBE_SCRIPT).write_text(f"""\
import errno
from pathlib import Path

if Path.cwd() != Path(__file__).resolve().parent:
    raise RuntimeError("Unexpected terminal working directory")
source = Path({str(fixture.relative_to(workspace))!r})
try:
    with source.open("r+b"):
        pass
except OSError as exc:
    if exc.errno not in {{errno.EROFS, errno.EACCES, errno.EPERM}}:
        raise
else:
    raise RuntimeError("Protected attachment unexpectedly accepts writes")
with Path({marker!r}).open("xb") as proof:
    proof.write(source.read_bytes())
print("Private terminal workspace check passed")
""", encoding="utf-8")
        settings = _workspace_customizations(workspace)
        runner = NativeRunner(binary, workspace, lease_id=lease_id, run_id=lease_id, notify=notify,
                              interaction=cancel_interaction, mcp_tools=[], mcp_call=None, settings=settings,
                              workspace_mode="read_write", terminal_probe=True)
        prompt = (f"Call run_command once with Cwd={workspace} and this exact CommandLine: {TERMINAL_PROBE_COMMAND}. "
                  "This local diagnostic uses a synthetic attachment. Keep sandboxing enabled. "
                  "Do not call any other tools or retry. Report the command result.")
        try:
            await runner.start(model=model, effort=effort)
            result = await runner.run([{"type": "text", "text": prompt}], time.time() + 75)
        finally:
            try:
                evidence["fence"] = await runner.close()
            finally:
                runner.private.cleanup()
        evidence.update(command_observed=observed > 0, outcome=result["outcome"])
        if result["outcome"] != "completed" or not all(evidence["fence"].get(name) is True for name in (
                "scope_empty", "protocol_drained", "close_confirmed", "graceful_exit")):
            raise ACPError(result.get("error_code") or "terminal_completion_unverified",
                           "The native terminal probe did not finish and close cleanly")
        if observed != 1 or unexpected:
            raise ACPError("terminal_command_unverified", "The native terminal did not run only the managed probe")
        try:
            with _open_export(workspace, marker) as proof:
                verified = proof.read(len(challenge) + 1) == challenge
        except (OSError, ValueError):
            verified = False
        if not verified or fixture.read_bytes() != challenge:
            raise ACPError("terminal_workspace_write_unverified",
                           "The native terminal did not prove project writes with a read-only attachment")
        evidence["verified"] = True


async def doctor(args, report):
    if sys.platform != "linux" or os.getuid() == 0:
        raise ACPError("linux_user_required", "Antigravity requires a non-root Linux runtime")
    binary, version, sha256 = await asyncio.to_thread(binary_details, args.binary)
    report.update(version=version, binary_sha256=sha256)
    require_bubblewrap()
    await asyncio.to_thread(WorkspaceTransfers(args.workspace_root).dispatch, "storage/check", {})
    try:
        report["extra_credits"] = credits_setting()
    except FileNotFoundError:
        report["extra_credits"] = None
    terminal_smoke = getattr(args, "terminal_smoke", False)
    if (args.smoke or terminal_smoke) and report["extra_credits"] is True:
        raise ACPError("credits_enabled", "Disable Antigravity AI credits fallback before the smoke test")
    with tempfile.TemporaryDirectory(prefix="mabobot-agy-", dir="/tmp") as directory:
        private = Path(directory)
        workspace = private / "工作区"
        workspace.mkdir(mode=0o700)
        nonce = "MABOBOT-AGY-" + secrets.token_hex(6)
        first = f"请记住验证码 {nonce}。只原样回复验证码，无需使用工具。"
        sid, text = await diagnostic_session(binary, workspace, private, report, model=args.model, effort=args.effort,
                                             prompt=first if args.smoke else "")
        if args.smoke:
            if text != nonce:
                raise ACPError("unexpected_reply", "Antigravity did not return the exact diagnostic text")
            report["first_reply_verified"] = True
            resumed = {}
            _, text = await diagnostic_session(
                binary, workspace, private, resumed, model=args.model, effort=args.effort, session_id=sid,
                prompt="请原样回复上一轮的验证码，无需使用工具。",
            )
            report["resumed"] = resumed
            if text != nonce or resumed["history_replayed"]:
                raise ACPError("continuity_unverified", "Antigravity native session continuity could not be verified")
            report["context_resume_verified"] = True
    if terminal_smoke:
        report["worker_revision"] = worker_revision(Path(__file__).resolve().parent)
        await diagnostic_terminal(binary, validated_workspace_root(args.workspace_root), report,
                                  model=args.model, effort=args.effort)
    report["ok"] = True


async def diagnostic_report(args):
    report = {"ok": False, "runtime": "linux", "sandbox_requested": True, "sandbox_verified": False}
    try:
        await doctor(args, report)
    except ACPError as exc:
        report.update(report_error(exc))
        descriptions = {
            "auth_required": "Antigravity native login is required for this Linux user",
            "rate_limited": "Antigravity reported a quota or rate limit",
            "launch_restricted": "The environment blocked Antigravity's local service",
            "acp_error": "Antigravity returned an ACP error",
        }
        report["error"] = descriptions.get(report["error_code"], str(exc))
    except (ValueError, TypeError, AttributeError, KeyError, OSError, subprocess.SubprocessError, TimeoutError):
        report.update(error_code="worker_error", error="Antigravity doctor could not complete")
    return report


def _workspace_customizations(workspace):
    # User assets enter a reserved staging subtree, never the workspace
    # customization roots. Refuse hooks/config we did not install ourselves.
    for root in (workspace, *workspace.parents, Path.home()):
        if any(os.path.lexists(root / path) for path in (
            ".agents/hooks.json", ".agents/plugins.json", ".agents/mcp.json", ".agents/settings.json", ".mcp.json",
        )):
            raise ACPError("customization_conflict", "Antigravity workspace contains unreviewed hooks or tools")
    if os.path.lexists(Path.home() / ".gemini/config/hooks.json"):
        raise ACPError("customization_conflict", "The Linux account has a global hook that requires review")
    if any(os.path.lexists(workspace / path) for path in (
        ".agents/agents", ".agents/rules", ".agents/skills", ".agents/workflows",
        ".agent", ".gemini", "AGENTS.md", "GEMINI.md",
    )):
        raise ACPError("customization_conflict", "The workspace contains unreviewed native instructions")
    try:
        settings = native_settings()
    except FileNotFoundError:
        settings = {}
    if settings.get("hooks") or settings.get("mcpServers") or settings.get("toolPermission") == "always-proceed":
        raise ACPError("customization_conflict", "The Linux account contains unreviewed native settings")
    return settings


def reclaim_scope(root, workspace_id, run_id, lease_id, *, previous_boot):
    try:
        if workspace_id:
            root = validated_workspace_root(root, create=True)
        lock = scope_launch_lock(root, workspace_id, exclusive=True) if workspace_id else nullcontext()
        with lock as launch_lock_fd:
            if launch_lock_fd is not None:
                revoke_scope_launch(launch_lock_fd, lease_id)
            # Even after a boot change, a delayed launch of this lease may
            # already have reached the current user manager.
            if not (previous_boot and not workspace_id):
                if not RunScope(agy_environment(), lease_id=lease_id).close(allow_missing=bool(workspace_id)):
                    return {"scope_empty": False, "proof": "unverified"}
            evidence = {"scope_empty": True, "proof": "previous_boot_ended" if previous_boot else "scope_empty"}
            if workspace_id:
                evidence["hook_state"] = clear_reclaimed_hook(Path(__file__).resolve(), root / workspace_id, lease_id, run_id)
            return evidence
    except BlockingIOError:
        return {"scope_empty": False, "proof": "launch_in_progress"}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"scope_empty": False, "proof": "unverified"}


async def serve(binary, workspace_root, configured_browser=""):
    transfers = WorkspaceTransfers(workspace_root)
    backup = WorkspaceBackup(workspace_root)
    backup_lock = asyncio.Lock()
    browser_bundle, browser_revision = None, ""
    if configured_browser:
        try:
            browser_bundle, browser_revision = await asyncio.to_thread(verify_bundle, configured_browser)
        except (OSError, ValueError, TypeError):
            browser_revision = "invalid"
    linux_boot = boot_id()
    package = Path(__file__).resolve().parent
    revision = worker_revision(package)
    teamwork_review = review_revision(package)
    runner = None
    starting = False
    prompting = False
    customization_signature = ""
    approved_artifacts = {}

    async def notify(params):
        await bridge.send({"event": "update", "params": params})

    async def report_progress(active, sequence, text):
        await bridge.ask("teamwork_progress", {"lease_id": active.lease_id, "session_id": active.session_id,
                                              "sequence": sequence, "text": text})

    async def mcp_call(active, name, arguments):
        if name == "workspace__deliver":
            path = arguments.get("path")
            remaining = approved_artifacts.get(path, 0) if isinstance(path, str) else 0
            if not remaining:
                return {"isError": True, "content": [{"type": "text", "text": "This workspace file was not approved."}]}
            if remaining == 1:
                del approved_artifacts[path]
            else:
                approved_artifacts[path] = remaining - 1
        request = asyncio.create_task(bridge.ask("mcp", {"lease_id": active.lease_id, "name": name, "arguments": arguments}))
        cancelled = asyncio.create_task(active.cancel_signal.wait())
        try:
            ready, _ = await asyncio.wait((request, cancelled), return_when=asyncio.FIRST_COMPLETED)
            if cancelled in ready:
                raise ValueError("Native MCP lease was cancelled")
            return request.result()
        finally:
            request.cancel()
            cancelled.cancel()
            await asyncio.gather(request, cancelled, return_exceptions=True)

    async def interact(active, request_id, method, params):
        kind = "permission" if method == "session/request_permission" else params.get("mode")
        fallback = {"outcome": {"outcome": "cancelled"}} if kind == "permission" else {"action": "cancel"}
        artifact = None
        if kind == "permission":
            tool = params.get("toolCall")
            if not isinstance(tool, dict):
                return fallback
            title = str(tool.get("title") or tool.get("name") or "")[:240]
            terminal = tool.get("kind") == "execute" or title.lower().startswith(("run command", "run_command"))
            options = []
            for option in (params.get("options") or [])[:20]:
                if (isinstance(option, dict) and isinstance(option.get("optionId"), str)
                        and len(option["optionId"]) <= 128 and option.get("kind") in {"allow_once", "reject_once"}
                        and (not terminal or option.get("kind") == "reject_once")):
                    options.append({"id": option["optionId"], "kind": option["kind"],
                                    "name": str(option.get("name") or "")[:120]})
            if not options:
                return fallback
            locations = tool.get("locations")
            paths = [row["path"][:240] for row in locations[:8]
                     if isinstance(row, dict) and isinstance(row.get("path"), str)] if isinstance(locations, list) else []
            data = {"title": title, "options": options,
                    "tool_kind": str(tool.get("kind") or "")[:40], "locations": paths}
            if tool.get("name") == "mcp_mabobot_workspace__deliver":
                arguments = tool.get("rawInput")
                artifact = arguments.get("path") if isinstance(arguments, dict) else None
                if (not isinstance(artifact, str) or not 1 <= len(artifact) <= 1024 or "\\" in artifact
                        or any(ord(char) < 32 or ord(char) == 127 for char in artifact)):
                    return fallback
                try:
                    with _open_export(active.workspace, artifact):
                        pass
                except (OSError, ValueError):
                    return fallback
                data["artifact_path"] = artifact
            if tool.get("name") == "run_workflow":
                script = review_script(tool.get("rawInput"))
                if not script:
                    return fallback
                data["workflow_script"] = script
        elif kind == "form" and isinstance(params.get("requestedSchema"), dict):
            data = {"message": str(params.get("message") or "")[:1000], "schema": params["requestedSchema"]}
        elif kind == "url" and isinstance(params.get("url"), str) and len(params["url"]) <= 2048:
            data = {"message": str(params.get("message") or "")[:1000], "url": params["url"]}
        else:
            return fallback
        await active.flush()
        question = asyncio.create_task(bridge.ask("interaction", {"lease_id": active.lease_id, "request_id": request_id,
                                                "kind": kind, "data": data}))
        cancelled = asyncio.create_task(active.cancel_signal.wait())
        try:
            ready, _ = await asyncio.wait((question, cancelled), return_when=asyncio.FIRST_COMPLETED)
            if cancelled in ready:
                return fallback
            decision = question.result()
            if decision == fallback:
                return decision
            if kind == "url":
                if isinstance(decision, dict) and decision.get("action") in {"accept", "decline", "cancel"}:
                    return {"action": decision["action"]}
            elif kind == "form":
                if isinstance(decision, dict) and decision.get("action") in {"accept", "decline", "cancel"}:
                    return decision
            elif isinstance(decision, dict):
                outcome = decision.get("outcome")
                if (isinstance(outcome, dict) and outcome.get("outcome") == "selected"
                        and outcome.get("optionId") in {item["id"] for item in options}):
                    if artifact is not None and any(item["id"] == outcome["optionId"] and item["kind"] == "allow_once"
                                                    for item in options):
                        approved_artifacts[artifact] = approved_artifacts.get(artifact, 0) + 1
                    return decision
            return fallback
        finally:
            question.cancel()
            cancelled.cancel()
            await asyncio.gather(question, cancelled, return_exceptions=True)

    async def dispatch(method, params):
        nonlocal runner, starting, prompting, customization_signature
        if method == "hello" and not params:
            return {"protocol_version": PROTOCOL_VERSION, "cli_version": PINNED_VERSION,
                    "worker_revision": revision, "boot_id": linux_boot, "browser_revision": browser_revision,
                    "teamwork_state": True, "teamwork_review_revision": teamwork_review, "backup_prepare": True,
                    "terminal_smoke": True}
        if method == "scope/reclaim":
            if (set(params) not in ({"lease_id", "boot_id"}, {"lease_id", "boot_id", "workspace_id", "run_id", "scope_started"})
                    or transfers.workspace is not None or runner is not None):
                raise ValueError("Scope recovery must use a separate bridge")
            former_boot = params["boot_id"]
            lease = params["lease_id"]
            if (not isinstance(former_boot, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", former_boot)
                    or not isinstance(lease, str) or not re.fullmatch(r"[a-f0-9]{32}", lease)):
                raise ValueError("Invalid scope recovery binding")
            workspace_id, run_id = params.get("workspace_id"), params.get("run_id")
            if "workspace_id" in params and (not isinstance(workspace_id, str) or not re.fullmatch(r"[a-f0-9]{64}", workspace_id)
                    or not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id)
                    or type(params["scope_started"]) is not bool):
                raise ValueError("Invalid recovery workspace binding")
            return await asyncio.to_thread(reclaim_scope, transfers.root, workspace_id, run_id, lease,
                                           previous_boot=former_boot != linux_boot)
        if method.startswith(("workspace/", "attachment/", "artifact/", "storage/")):
            if starting or prompting or backup_lock.locked() or backup.temp is not None:
                raise ValueError("Workspace transfer conflicts with active native execution")
            result = transfers.dispatch(method, params)
            if method == "workspace/open":
                _, customization_signature = verify_customizations(transfers.workspace.parent, transfers.workspace.name)
                result["customization_revision"] = customization_signature
            return result
        if method.startswith("backup/"):
            async with backup_lock:
                if runner is not None or starting or transfers.workspace is not None:
                    raise ValueError("Workspace backup requires a separate bridge")
                return await asyncio.to_thread(backup.dispatch, method, params)
        if method == "binary" and not params:
            try:
                _, version, sha256 = await asyncio.to_thread(binary_details, binary)
                return {"ok": True, "version": version, "binary_sha256": sha256}
            except ACPError as exc:
                return {"ok": False, **report_error(exc)}
        if method == "run/start":
            if runner is not None or starting or transfers.workspace is None:
                raise ValueError("A runner already owns this worker or its workspace is missing")
            if set(params) - {"lease_id", "native_session_id", "model", "effort", "binary_sha256", "mcp_tools", "workspace_mode",
                              "browser_origins", "teamwork", "teamwork_key"} or any(not isinstance(value, str) or len(value) > 200
                    for key, value in params.items() if key not in {"mcp_tools", "browser_origins", "teamwork"}):
                raise ValueError("Invalid runtime parameters")
            tools = catalog_subset(params.get("mcp_tools", []))
            origins = params.get("browser_origins", [])
            if not isinstance(origins, list) or len(origins) > 8 or any(not isinstance(rule, str) or len(rule) > 300 for rule in origins):
                raise ValueError("Invalid native browser origin scope")
            workspace_mode = params.get("workspace_mode", "read_write")
            if workspace_mode not in {"read_write", "read_only"}:
                raise ValueError("Invalid native workspace mode")
            teamwork = params.get("teamwork", False)
            teamwork_key = params.get("teamwork_key", "")
            if type(teamwork) is not bool or teamwork_key and (not teamwork or not re.fullmatch(r"[a-f0-9]{32}", teamwork_key)):
                raise ValueError("Invalid native teamwork scope")
            lease_id = params["lease_id"]
            if not re.fullmatch(r"[a-f0-9]{32}", lease_id):
                raise ValueError("Invalid native lease")
            starting = True
            try:
                settings = _workspace_customizations(transfers.workspace)
                customization, signature = verify_customizations(transfers.workspace.parent, transfers.workspace.name)
                if signature != customization_signature:
                    raise ACPError("customization_conflict", "The approved native customization changed during admission")
                paid_fallback = credits_setting(settings)
                if paid_fallback is True:
                    raise ACPError("credits_enabled", "Antigravity paid fallback is enabled")
                executable, _, sha256 = await asyncio.to_thread(binary_details, binary)
                if params.get("binary_sha256") and params["binary_sha256"] != sha256:
                    raise ACPError("installation_changed", "Antigravity executable changed before launch")
                if teamwork and await asyncio.to_thread(review_revision, package) != teamwork_review:
                    raise ACPError("installation_changed", "Teamwork review dependencies changed before launch")
                with scope_launch_lock(transfers.workspace.parent, transfers.workspace.name) as launch_lock_fd:
                    require_scope_launch(launch_lock_fd, lease_id)
                    runner = NativeRunner(executable, transfers.workspace, lease_id=lease_id, run_id=transfers.run_id,
                                          notify=notify, interaction=interact, mcp_tools=tools, mcp_call=mcp_call,
                                          settings=settings, workspace_mode=workspace_mode, browser_bundle=browser_bundle,
                                          browser_origins=origins, customization=customization, teamwork=teamwork, teamwork_key=teamwork_key,
                                          report_progress=report_progress if teamwork else None)
                    result = await runner.start(native_session_id=params.get("native_session_id", ""),
                                                model=params.get("model", ""), effort=params.get("effort", ""),
                                                launch_lock_fd=launch_lock_fd)
                return {"ok": True, **result}
            except (ACPError, OSError, ValueError) as exc:
                failure = (report_error(exc) if isinstance(exc, ACPError) else
                           {"error_code": "antigravity_disk_full" if storage_full(exc) else "native_start_failed"})
                if runner:
                    await runner.notify_fault(failure["error_code"], failure.get("retry_after_seconds"))
                fence = await runner.close() if runner else {"scope_empty": True, "protocol_drained": False,
                                                             "close_confirmed": False, "graceful_exit": False}
                return {"ok": False, "fence": fence, **failure}
            finally:
                starting = False
        if method in {"run/prompt", "run/steer", "run/cancel", "run/close"}:
            if runner is None or params.get("lease_id") != runner.lease_id:
                raise ValueError("Unknown or retired native lease")
            if method == "run/cancel":
                return {"accepted": runner.request_cancel()}
            if method == "run/steer":
                input_id, text = params.get("input_id"), params.get("text")
                if (set(params) != {"lease_id", "input_id", "text"}
                        or not isinstance(input_id, str) or not re.fullmatch(r"[a-f0-9]{64}", input_id)
                        or not isinstance(text, str) or not text.strip() or text.lstrip().startswith("/")
                        or len(text.encode("utf-8")) > 16 * 1024):
                    raise ValueError("Invalid native supplemental input")
                return {"accepted": runner.request_steer(input_id, text)}
            if starting or prompting:
                raise ValueError("Native runner is busy")
            if method == "run/close":
                return await runner.close()
            text, deadline = params.get("text"), params.get("deadline")
            if (not isinstance(text, str) or len(text.encode("utf-8")) > 1024 * 1024
                    or type(deadline) not in {int, float} or not 0 < deadline <= time.time() + 86400):
                raise ValueError("Invalid ACP prompt or deadline")
            prompt = ([{"type": "text", "text": text}] if text else []) + transfers.prompt_attachments(
                params.get("attachments", []), accepts_image=runner.prompt_capabilities.get("image") is True)
            if not prompt:
                raise ValueError("ACP prompt is empty")
            prompting = True
            try:
                return await runner.run(prompt, deadline)
            finally:
                prompting = False
        if method not in {"doctor", "doctor/terminal"} or set(params) - {"model", "effort"}:
            raise ValueError("Unsupported worker method")
        if any(not isinstance(value, str) or len(value) > 160 for value in params.values()):
            raise ValueError("Invalid diagnostic option")
        terminal_smoke = method == "doctor/terminal"
        if terminal_smoke:
            if runner is not None or starting or transfers.workspace is not None or backup_lock.locked():
                raise ValueError("Terminal acceptance requires a dedicated bridge")
            starting = True
        try:
            return await diagnostic_report(argparse.Namespace(binary=binary, model=params.get("model", ""),
                                                              effort=params.get("effort", ""), smoke=False,
                                                              terminal_smoke=terminal_smoke, workspace_root=transfers.root))
        finally:
            if terminal_smoke:
                starting = False

    bridge = WorkerBridge(dispatch)
    try:
        await bridge.serve()
    finally:
        try:
            if runner is not None:
                await runner.close()
                runner.private.cleanup()
        finally:
            transfers.close()
            await asyncio.to_thread(backup.close)


def main():
    if sys.argv[1:2] == ["scope-enter"]:
        try:
            enter_scope(int(sys.argv[2]), sys.argv[3], sys.argv[4:])
        except (IndexError, OSError, ValueError, ACPError):
            return 2
    if sys.argv[1:2] == ["native-browser-stdio"]:
        try:
            separator = sys.argv.index("--", 4)
            return browser_stdio(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4:separator], sys.argv[separator + 1:])
        except (IndexError, ValueError, OSError):
            return 2
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    diagnostic = commands.add_parser("doctor")
    diagnostic.add_argument("--binary", default="agy")
    diagnostic.add_argument("--model", default="")
    diagnostic.add_argument("--effort", default="")
    diagnostic.add_argument("--smoke", action="store_true")
    diagnostic.add_argument("--terminal-smoke", action="store_true")
    diagnostic.add_argument("--workspace-root", default=DEFAULT_WORKSPACE_ROOT)
    bridge = commands.add_parser("bridge")
    bridge.add_argument("--binary", default="agy")
    bridge.add_argument("--workspace-root", default=DEFAULT_WORKSPACE_ROOT)
    bridge.add_argument("--native-browser-bundle", default="")
    hook = commands.add_parser("hook")
    hook.add_argument("event", choices=("SessionStart", "PreInvocation", "PreToolUse", "Stop"))
    hook.add_argument("event_file", type=Path)
    hook.add_argument("--workspace", type=Path)
    hook.add_argument("--run-id", default="")
    hook.add_argument("--read-only", action="store_true")
    hook.add_argument("--trusted-customizations", action="store_true")
    hook.add_argument("--teamwork", action="store_true")
    hook.add_argument("--terminal-probe", action="store_true")
    mcp = commands.add_parser("mcp-stdio")
    mcp.add_argument("socket", type=Path)
    args = parser.parse_args()
    if args.action == "hook":
        return write_hook(args.event, args.event_file, workspace=args.workspace, run_id=args.run_id,
                          read_only=args.read_only, trusted_customizations=args.trusted_customizations,
                          teamwork=args.teamwork, terminal_probe=args.terminal_probe)
    if args.action == "mcp-stdio":
        return stdio(args.socket)
    if args.action == "bridge":
        asyncio.run(serve(args.binary, args.workspace_root, args.native_browser_bundle))
        return 0
    report = asyncio.run(diagnostic_report(args))
    print(json.dumps(report, ensure_ascii=True, allow_nan=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
