#!/usr/bin/env python3
"""Run one private, authenticated Gemini Responses endpoint alongside Codex."""

import hmac
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

LITELLM_VERSION = "1.106.2"
RUNTIME_REQUIREMENTS = (f"litellm=={LITELLM_VERSION}", "uvicorn>=0.30,<1", "fastapi>=0.140,<1")
TOKEN_ENV = "MABOBOT_CODEX_PROFILE_API_KEY"
GOOGLE_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta"
MAX_REQUEST_BYTES = 64 * 1024 * 1024
RESPONSE_FIELDS = {
    "input", "instructions", "max_output_tokens", "parallel_tool_calls",
    "reasoning", "stream", "text", "tool_choice", "tools", "truncation",
}


def supports_grounding(model: str) -> bool:
    # These families can combine Google Search with Codex's local functions.
    return re.match(r"^gemini-[34](?:[.-]|$)", model) is not None


def prepare_runtime(home: Path) -> Path:
    """Install on first use under the same Linux user that launches Codex."""
    import fcntl

    root = home / ".codex" / "mabobot-gemini-runtime"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime = root / LITELLM_VERSION
    python = runtime / "bin" / "python"
    marker = runtime / ".ready"
    if marker.is_file() and python.is_file():
        return python

    with (root / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if marker.is_file() and python.is_file():
            return python
        try:
            for argv, timeout in (
                ([sys.executable, "-m", "venv", str(runtime)], 45),
                ([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                  "--retries", "1", "--timeout", "15", *RUNTIME_REQUIREMENTS], 180),
                ([str(python), "-c", "import fastapi, uvicorn, litellm"], 25),
            ):
                subprocess.run(argv, check=True, timeout=timeout, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("无法准备 Gemini 运行依赖。请检查 Linux/WSL 的 python3-venv 和 PyPI 连通性后重试。") from exc
        marker.touch(mode=0o600)
    return python


def create_app(model: str, google_key: str, token: str):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, StreamingResponse
    import litellm
    from litellm.responses.litellm_completion_transformation.handler import (
        LiteLLMCompletionTransformationHandler,
    )

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    litellm.suppress_debug_info = True
    translator = LiteLLMCompletionTransformationHandler()

    def error_response(status: int, code: str, message: str):
        return JSONResponse({"error": {"code": code, "message": message, "type": code}}, status_code=status)

    def error_details(exc: Exception):
        status = getattr(exc, "status_code", 502)
        errors = {
            400: ("invalid_request", "Gemini rejected the request parameters."),
            401: ("invalid_api_key", "Gemini rejected the API key."),
            403: ("permission_denied", "The Google project cannot access the Gemini model."),
            404: ("model_not_found", "The Gemini model is unavailable for this Google project."),
            408: ("upstream_timeout", "The Gemini request timed out."),
            429: ("rate_limit_exceeded", "The Google project exceeded its Gemini quota or rate limit."),
        }
        if status in errors:
            return status, *errors[status]
        return 502, "upstream_error", "The Gemini request failed."

    @app.post("/v1/responses")
    async def responses(request: Request):
        authorization = request.headers.get("authorization", "").encode("utf-8")
        if not hmac.compare_digest(authorization, f"Bearer {token}".encode()):
            return error_response(401, "unauthorized", "Invalid gateway credential.")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                return error_response(413, "request_too_large", "The Gemini request is too large.")
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            return error_response(400, "invalid_request", "Expected a JSON body.")
        if not isinstance(payload, dict) or "input" not in payload or payload.get("model") != model:
            return error_response(400, "invalid_request", "Expected input and the configured Gemini model.")
        if payload.get("previous_response_id") or payload.get("background"):
            return error_response(400, "invalid_request", "Send conversation history with each request.")

        params = {key: value for key, value in payload.items() if key in RESPONSE_FIELDS}
        if isinstance(params.get("reasoning"), dict):
            effort = params["reasoning"].get("effort")
            if effort in {"minimal", "xhigh", "max"}:
                params["reasoning"] = {**params["reasoning"], "effort": "low" if effort == "minimal" else "high"}

        grounding = False
        if isinstance(params.get("tools"), list):
            # The turn's Codex tool list is the authority for online search.
            # Google Grounding always goes online, so a cached request cannot use it.
            params["tools"] = [
                tool for tool in params["tools"]
                if isinstance(tool, dict) and tool.get("type") in {"function", "custom", "namespace"}
            ]
            search = next((
                tool for tool in payload["tools"]
                if isinstance(tool, dict) and tool.get("type") == "web_search"
                and tool.get("external_web_access", True) is True
                and not tool.get("filters")
            ), None)
            if search is not None and supports_grounding(model):
                params["tools"].append(search)
                grounding = True
        try:
            result = await translator.response_api_handler(
                model=model, input=params.pop("input"), responses_api_request=params,
                custom_llm_provider="gemini", _is_async=True, stream=params.get("stream"),
                api_key=google_key, api_base=GOOGLE_ENDPOINT, _skip_mcp_handler=True,
                num_retries=0, drop_params=True, timeout=300,
                include_server_side_tool_invocations=grounding,
            )
        except Exception as exc:
            return error_response(*error_details(exc))

        if not params.get("stream"):
            return JSONResponse(result.model_dump(mode="json", exclude_none=True))

        async def stream():
            sequence = 0
            try:
                async for event in result:
                    sequence = getattr(event, "sequence_number", sequence) or sequence
                    yield f"event: {event.type}\ndata: {event.model_dump_json(exclude_none=True)}\n\n"
            except Exception as exc:
                _, code, message = error_details(exc)
                event = json.dumps({"type": "error", "code": code, "message": message,
                                    "param": None, "sequence_number": sequence + 1})
                yield f"event: error\ndata: {event}\n\n"
            finally:
                close = getattr(result, "aclose", None)
                if close is not None:
                    await close()

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


def run_codex(secret: Path, manifest: Path, binary: str, args: list[str]) -> int:
    import uvicorn

    logging.disable(logging.CRITICAL)
    if secret.is_symlink() or manifest.is_symlink() or secret.stat().st_size > 4097:
        raise RuntimeError("Gemini Profile 密钥或配置路径无效。")
    google_key = secret.read_text(encoding="utf-8").strip()
    profile = json.loads(manifest.read_text(encoding="utf-8"))
    if not google_key or profile.get("api_provider") != "gemini":
        raise RuntimeError("Gemini Profile 密钥或配置无效。")

    token = secrets.token_urlsafe(32)
    app = create_app(profile["model"], google_key, token)
    with tempfile.TemporaryDirectory(prefix="mabobot-gemini-") as runtime_dir, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
        server = uvicorn.Server(uvicorn.Config(
            app, log_config=None, access_log=False, lifespan="off",
            timeout_graceful_shutdown=0,
        ))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        provider = "model_providers.mabobot_" + profile["name"]
        overrides = [
            "-c", f"{provider}.base_url={json.dumps(base_url)}",
            "-c", f"{provider}.request_max_retries=0",
            "-c", f"{provider}.stream_max_retries=0",
        ]
        if supports_grounding(profile["model"]):
            # Old profiles have a catalog generated before Grounding was supported.
            # Preserve their base instructions and all other model settings.
            codex_home = Path(os.environ.get("CODEX_HOME") or secret.parent)
            catalog = json.loads((codex_home / "model-catalog.json").read_text(encoding="utf-8"))
            for item in catalog["models"]:
                if item.get("slug") == profile["model"]:
                    item["supports_search_tool"] = True
            catalog_path = Path(runtime_dir) / "model-catalog.json"
            catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
            overrides.extend(["-c", f"model_catalog_json={json.dumps(str(catalog_path))}"])
        worker.start()
        try:
            with subprocess.Popen([binary, *overrides, *args], env={**os.environ, TOKEN_ENV: token}) as child:
                def terminate(*_):
                    child.terminate()

                # Foreground terminal signals reach Codex and this supervisor.
                signal.signal(signal.SIGINT, lambda *_: None)
                signal.signal(signal.SIGTERM, terminate)
                result = child.wait()
            return result if result >= 0 else 128 - result
        finally:
            server.should_exit = True
            worker.join(timeout=2)


def main() -> int:
    secret, manifest, binary, *args = sys.argv[1:]
    try:
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        python = prepare_runtime(Path.home())
        if Path(sys.executable) != python:
            os.execv(str(python), [str(python), __file__, *sys.argv[1:]])
        return run_codex(Path(secret), Path(manifest), binary, args)
    except (OSError, RuntimeError, ValueError, KeyError, ImportError) as exc:
        message = str(exc) if type(exc) is RuntimeError else "无法启动 Mabobot 的 Gemini 接入。请检查 Profile 与运行依赖。"
        print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
