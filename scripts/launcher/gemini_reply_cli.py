"""Generate a single text reply with the installed Linux agy and personal login."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

from antigravity_native import RunScope, agy_environment
from antigravity_sandbox import namespace_command
from install_antigravity import locate, verify


def generate(worker, binary, model, effort, prompt, timeout=65):
    timeout = max(1, min(65, int(timeout)))
    if not re.fullmatch(r"gemini-[A-Za-z0-9._-]+", model) or effort not in {"", "low", "medium", "high", "xhigh", "max"}:
        raise ValueError("Invalid Gemini selection")
    if os.getuid() == 0 or not isinstance(prompt, str) or not 0 < len(prompt.encode()) <= 256 * 1024:
        raise ValueError("Invalid text request")
    location = locate(worker, binary)
    package = Path(location["worker"]).parent
    installed = verify(package)
    if Path(location["binary"]).resolve() != Path(installed["binary"]):
        raise ValueError("Gemini replies require the verified installation binary")

    with tempfile.TemporaryDirectory(prefix="mabobot-gemini-reply-") as temp:
        root = Path(temp)
        workspace, runtime = root / "text", root / "runtime"
        workspace.mkdir(mode=0o700)
        runtime.mkdir(mode=0o700)
        agents = workspace / ".agents"
        agents.mkdir(mode=0o700)
        deny = {"type": "command", "command": """printf '%s\\n' '{"decision":"deny","reason":"Text replies have no tools"}'"""}
        (agents / "hooks.json").write_text(json.dumps({"mabobot": {"PreToolUse": [
            {"matcher": "*", "hooks": [deny]}]}}), encoding="utf-8")
        lease = secrets.token_hex(16)
        scope = RunScope(agy_environment(), lease_id=lease)
        argv = [installed["binary"], "--input-format", "stream-json", "--sandbox", "--disable-slash-commands",
                "--output-format", "stream-json", "--print-timeout", f"{timeout}s", "--model", model]
        if effort:
            argv.extend(["--effort", effort])
        command = namespace_command(argv, workspace=workspace, runtime=runtime, package=package,
                                    native_runtime=Path(f"/run/mabobot-gemini-{lease}"), settings={}, read_only=True)
        scoped = scope.command(command)
        scoped.insert(scoped.index("--"), f"--property=RuntimeMaxSec={timeout + 10}s")
        try:
            frame = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
            proc = subprocess.run(scoped, input=frame, text=True, encoding="utf-8",
                                  capture_output=True, timeout=timeout + 5, env=scope.environment, cwd=workspace)
        finally:
            if not scope.close():
                raise RuntimeError("Text session cleanup unconfirmed")
        frames = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        models = [frame["init"].get("model") for frame in frames if frame.get("event") == "init"]
        if models not in ([model], [f"{model}-{effort}"]):
            raise RuntimeError("Antigravity did not confirm the selected Gemini model")
        if any(frame.get("step_update", {}).get("step_type") == "tool" for frame in frames):
            raise RuntimeError("Unexpected tool in text-only generation")
        results = [frame["result"] for frame in frames if frame.get("event") == "result"]
        if len(results) != 1:
            raise RuntimeError("Antigravity did not return a terminal result")
        result = results[0]
        usage = result.get("usage")
        reply = {"model": model, "usage": {name: value for name, value in usage.items() if type(value) is int and value >= 0}
                 if isinstance(usage, dict) else {}}
        if proc.returncode or result.get("status") != "SUCCESS":
            return {**reply, "error_code": "upstream_error"}
        return {**reply, "text": result["response"]}


if __name__ == "__main__":
    try:
        payload = json.load(sys.stdin)
        reply = generate(sys.argv[1], sys.argv[2], payload["model"], payload["effort"], payload["prompt"], payload.get("timeout", 65))
        print(json.dumps(reply))
    except subprocess.TimeoutExpired:
        print(json.dumps({"error_code": "timeout"}))
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        sys.exit(1)
