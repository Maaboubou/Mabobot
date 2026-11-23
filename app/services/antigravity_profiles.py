"""Manage Antigravity profiles and discover options through the native login."""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import sys
import uuid

from app.services.antigravity_capabilities import present_manifest, probe_manifest, profile_revision
from app.services import antigravity_auth, antigravity_storage
from app.services.antigravity_release import DRAINING_MESSAGE, QUARANTINE_MESSAGE, current_state, release_directory
from app.services.execution_contracts import ExecutionError, digest


ENGINE = "antigravity"
PROFILE_PENDING = "Antigravity 尚未完成当前安装的微信路由验收"
ACCEPTANCE_ENV = "MABOBOT_ANTIGRAVITY_ACCEPTANCE_FILE"
RELEASE_CHECKS = frozenset({"native_completion", "native_permissions", "writer_lease", "pro_owner_input"})
PROJECT_WORKER = Path(__file__).resolve().parents[2] / "scripts" / "launcher" / "antigravity_worker.py"
BRIDGE_VERSION = 1
_UNSET = object()


def verified_terminal_workspace(evidence, installation):
    if (not isinstance(evidence, dict) or evidence.get("installation_ref") != installation
            or evidence.get("verified") is not True or evidence.get("command_observed") is not True
            or evidence.get("outcome") != "completed"):
        return False
    fence = evidence.get("fence")
    return isinstance(fence, dict) and all(fence.get(name) is True for name in (
        "scope_empty", "protocol_drained", "close_confirmed", "graceful_exit"))


def read_acceptance(configured, *, require_terminal=False):
    if not configured:
        return None
    path = Path(configured)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return None
    try:
        with path.open("rb") as file:
            raw = file.read(8193)
        receipt = json.loads(raw) if len(raw) <= 8192 else None
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(receipt, dict) or type(receipt.get("format_version")) is not int:
        return None
    version = receipt["format_version"]
    if version not in {1, 2} or (require_terminal and version != 2):
        return None
    installation = receipt.get("installation_ref")
    if not isinstance(installation, str) or not re.fullmatch(r"[a-f0-9]{64}", installation):
        return None
    if version == 2 and not verified_terminal_workspace(receipt.get("terminal_workspace"), installation):
        return None
    checks = receipt.get("checks")
    if isinstance(checks, dict) and set(checks) == RELEASE_CHECKS and all(value is True for value in checks.values()):
        return installation
    return None


def released(installation, *, state=None, require_terminal=False):
    if not isinstance(installation, str) or not re.fullmatch(r"[a-f0-9]{64}", installation):
        return False
    state = current_state() if state is None else state
    if installation in state.quarantined:
        return False
    if state.active:
        return installation == state.active["installation_ref"]
    return installation == read_acceptance(os.getenv(ACCEPTANCE_ENV, "").strip(), require_terminal=require_terminal)


def _runtime_installation(release):
    if release is not None:
        directory = PurePosixPath(release_directory(release))
        binary, worker = str(directory / "agy"), str(directory / "antigravity_worker.py")
    else:
        binary = os.getenv("MABOBOT_ANTIGRAVITY_BIN", "").strip()
        worker = os.getenv("MABOBOT_ANTIGRAVITY_WSL_WORKER", "").strip()
        if worker and (not PurePosixPath(worker).is_absolute() or ".." in PurePosixPath(worker).parts):
            raise ExecutionError("target_invalid", "Antigravity worker 需要 Linux 绝对路径")
    if os.name != "nt":
        return [sys.executable, "-B"], ["linux", str(Path.home())], worker or str(PROJECT_WORKER), binary or "agy"

    distribution = os.getenv("MABOBOT_ANTIGRAVITY_WSL_DISTRO", "").strip()
    user = os.getenv("MABOBOT_ANTIGRAVITY_WSL_USER", "").strip()
    if user == "root":
        raise ExecutionError("target_invalid", "Antigravity 需要以 WSL2 中的非 root 用户运行")
    wsl = str(PureWindowsPath(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wsl.exe")
    if not (distribution and user and worker):
        from app.services.antigravity_wsl import discover
        from app.services.file_tools_runtime import _as_wsl_path

        installer = _as_wsl_path(PROJECT_WORKER.with_name("install_antigravity.py"))
        distribution, user, worker, binary = discover(wsl, installer, distribution, user, worker, binary)
    prefix = [wsl, "--distribution", distribution, "--user", user, "--exec", "/usr/bin/python3", "-B"]
    return prefix, ["wsl", distribution, user], worker, binary or "agy"


def linux_launcher(*, release=None):
    prefix, target, _, _ = _runtime_installation(release)
    return prefix, target


def worker_command(*, release=None, managed_browser=False):
    if release is None:
        active = current_state().active
        release = active["directory"] if active else None
        managed_browser = managed_browser or bool(active and active.get("managed_browser"))
    prefix, target, worker, binary = _runtime_installation(release)
    workspace_root = os.getenv("MABOBOT_ANTIGRAVITY_WORKSPACE_ROOT", "").strip()
    if workspace_root and not PurePosixPath(workspace_root).is_absolute():
        raise ExecutionError("target_invalid", "Antigravity 工作区根目录需要 Linux 绝对路径")
    workspace_args = ["--workspace-root", workspace_root] if workspace_root else []
    browser = os.getenv("MABOBOT_ANTIGRAVITY_NATIVE_BROWSER_BUNDLE", "").strip()
    if managed_browser and not browser:
        from app.services.antigravity_browser_installation import installed_bundle
        browser = installed_bundle(target)
    if browser and not PurePosixPath(browser).is_absolute():
        raise ExecutionError("target_invalid", "Antigravity 浏览器运行包需要 Linux 绝对路径")
    browser_args = ["--native-browser-bundle", browser] if browser else []
    return [*prefix, worker, "bridge", *workspace_args, *browser_args, "--binary", binary], target


def installation_ref(target, hello, binary):
    if (not isinstance(hello, dict) or type(hello.get("protocol_version")) is not int
            or hello["protocol_version"] != BRIDGE_VERSION
            or not isinstance(hello.get("worker_revision"), str) or len(hello["worker_revision"]) != 64):
        raise ExecutionError("worker_protocol", "Antigravity Linux Worker 协议不兼容")
    values = [target, binary["version"], binary["binary_sha256"], hello["worker_revision"],
              os.getenv("MABOBOT_ANTIGRAVITY_WORKSPACE_ROOT", "").strip()]
    if hello.get("browser_revision"):
        values.append(hello["browser_revision"])
    return digest(values)


def _probe(command, target, *, model="", effort="", terminal_smoke=False):
    from app.services.engine_process_bridge import ProcessBridge
    try:
        bridge = ProcessBridge(command, name="Antigravity", protocol_version=BRIDGE_VERSION)
    except OSError as exc:
        raise ExecutionError("worker_unavailable", "无法启动 Antigravity ACP 诊断程序") from exc
    try:
        hello = bridge.request("hello", timeout=10)
        if not isinstance(hello, dict):
            raise ExecutionError("worker_protocol", "Antigravity Linux Worker 协议不兼容")
        if terminal_smoke and hello.get("terminal_smoke") is not True:
            raise ExecutionError("terminal_probe_unavailable", "当前 Antigravity Worker 未提供原生终端验收")
        report = bridge.request("doctor/terminal" if terminal_smoke else "doctor", {"model": model, "effort": effort},
                                timeout=150 if terminal_smoke else 100)
        if not isinstance(report, dict):
            raise ExecutionError("worker_protocol", "Antigravity Linux Worker 未返回诊断结果")
    finally:
        bridge.close()
    report["runtime"] = target[0]
    report["terminal_smoke_required"] = hello.get("terminal_smoke") is True
    report["native_browser_installed"] = bool(re.fullmatch(r"[a-f0-9]{64}", hello.get("browser_revision", "")))
    review = hello.get("teamwork_review_revision")
    if isinstance(review, str):
        report["teamwork_review_dependencies_installed"] = bool(re.fullmatch(r"[a-f0-9]{64}", review))
    if report.get("binary_sha256"):
        report["installation_ref"] = installation_ref(target, hello, report)
        report.pop("binary_sha256")
    if terminal_smoke and "terminal_workspace" in report:
        evidence = report["terminal_workspace"]
        if (not isinstance(evidence, dict) or not report.get("installation_ref")
                or report.get("worker_revision") != hello.get("worker_revision")):
            raise ExecutionError("worker_protocol", "Antigravity 终端验收证据与 Worker 指纹不一致")
        evidence["installation_ref"] = report["installation_ref"]
    report["capability_manifest"] = probe_manifest(report)
    report.pop("acp_declarations", None)
    report.pop("auth_method_ids", None)
    return report


def doctor(*, model="", effort="", reverify_store=None, managed_browser=True):
    from app.services.engine_deployment import require_engine
    require_engine(ENGINE)
    command, target = worker_command(managed_browser=managed_browser)
    account_key = "antigravity:" + digest(target)
    if reverify_store is not None:
        revision, _ = antigravity_auth.state(reverify_store, account_key)
    report = _probe(command, target, model=model, effort=effort)
    state = current_state(reverify_store.path if reverify_store is not None else None)
    if reverify_store is not None:
        if report.get("error_code") == "auth_required":
            antigravity_auth.observe_failure(reverify_store, account_key, revision)
        elif antigravity_auth.verified_login(report) and report.get("installation_ref"):
            antigravity_auth.clear_verified(reverify_store, account_key, revision, report["installation_ref"])
        _, blocked = antigravity_auth.state(reverify_store, account_key)
        report["login_dispatch_blocked"] = blocked
    ready = released(report.get("installation_ref"), state=state,
                     require_terminal=report.get("terminal_smoke_required") is True)
    quarantined = state.quarantined.get(report.get("installation_ref"))
    report["installation_dispatch_blocked"] = bool(quarantined)
    report["release_status"] = "verified" if ready else "pending"
    report["release_message"] = (QUARANTINE_MESSAGE if quarantined else DRAINING_MESSAGE if state.draining
                                 else "" if ready else PROFILE_PENDING)
    report["deployment_draining"] = state.draining
    return report


def inspection(*, check_version=False):
    status = {"installed": False, "status": "target_required", "update_policy": "pinned_manual",
              "version": None, "runtime": "wsl" if os.name == "nt" else "linux"}
    if check_version:
        try:
            report = doctor()
        except ExecutionError as exc:
            return {**status, "status": exc.code, "message": str(exc)}
        return {**status, "installed": bool(report.get("version")), "version": report.get("version"),
                "deployment_draining": report.get("deployment_draining", False),
                "status": ("connected" if report["release_status"] == "verified" else "connected_pending")
                          if report["ok"] else report.get("error_code", "probe_failed"),
                "message": report.get("release_message") if report["ok"] else report.get("error")}
    if os.name != "nt":
        try:
            command, _ = worker_command()
        except ExecutionError as exc:
            return {**status, "status": exc.code, "message": str(exc)}
        binary = command[-1]
        if shutil.which(binary) or (binary == "agy" and os.access(Path.home() / ".local/bin/agy", os.X_OK)):
            return {**status, "installed": True, "status": "installed"}
        return {**status, "status": "missing"}
    return {**status, "status": "not_checked"}


def present(name, profile, *, store=None):
    options = profile["runtime_options"]
    restored = options.get("installation_ref") == "reprobe_required"
    state = current_state(store.path if store is not None else None)
    blocked = store is not None and antigravity_auth.state(store, profile["account_key"])[1]
    storage_blocked = store is not None and bool(antigravity_storage.status(store))
    quarantined = options.get("installation_ref") in state.quarantined
    ready = released(
        options.get("installation_ref"), state=state, require_terminal=options.get("terminal_smoke_required", False))
    available = ready and not state.draining and not blocked and not quarantined and not storage_blocked
    return {"name": name, "engine": ENGINE, "model": profile["model"],
            "reasoning_effort": profile.get("reasoning_effort") or "",
            "auth_type": "google_native", "auth_source": "native_cli", "available": available,
            "provider_name": (options.get("tier") or {}).get("name") or "Google 原生登录",
            "authentication": {"status": "relogin_required" if restored or blocked else "last_check_connected",
                               "source": "acp_session_new"},
            "capability_manifest": present_manifest(name, profile, store),
            "setup_status": "ready" if available else "pending_route", "runtime": options["runtime"],
            "version": options["version"], "deployment_draining": state.draining,
            "installation_dispatch_blocked": quarantined,
            "release_message": (QUARANTINE_MESSAGE if quarantined else DRAINING_MESSAGE if state.draining
                                else antigravity_storage.PAUSED_MESSAGE if storage_blocked
                                else antigravity_auth.LOGIN_REQUIRED if blocked
                                else "" if ready else PROFILE_PENDING),
            "quota_source": "google_ai_pro", "quota_remaining": None, "extra_credits": False,
            "owner_chat_id": options.get("owner_chat_id"), "owner_identity_ref": options.get("owner_identity_ref", ""),
            "history_tools": options.get("history_tools", False), "browser_tools": options.get("browser_tools", False),
            "native_browser_tools": options.get("native_browser_tools", False),
            "workspace_mode": options.get("workspace_mode", "read_write")}


def permissions_narrowed(previous, current):
    return (previous.get("workspace_mode", "read_write") == "read_write"
            and current.get("workspace_mode", "read_write") == "read_only") or any(
        previous.get(tool) is True and current.get(tool) is not True
        for tool in ("history_tools", "browser_tools", "native_browser_tools")
    )


def save(service, *, name, model=None, reasoning_effort=None, editing=False,
         owner_chat_id=_UNSET, owner_identity_ref=_UNSET, history_tools=_UNSET, browser_tools=_UNSET,
         native_browser_tools=_UNSET, workspace_mode=_UNSET):
    revision, config = service.config.read()
    old = config["profiles"].get(name)
    if editing:
        if not old or old["engine"] != ENGINE or old.get("retiring") or old.get("revoked"):
            raise ExecutionError("profile_missing", "Antigravity Profile 不存在")
    elif old:
        raise ExecutionError("profile_conflict", "Profile 名称已存在")
    previous = old or {}
    old_options = previous.get("runtime_options", {})
    restored = old_options.get("installation_ref") == "reprobe_required"
    if owner_chat_id is _UNSET:
        owner_chat_id = old_options.get("owner_chat_id")
    if owner_identity_ref is _UNSET:
        owner_identity_ref = old_options.get("owner_identity_ref", "")
    if history_tools is _UNSET:
        history_tools = old_options.get("history_tools", False)
    if browser_tools is _UNSET:
        browser_tools = old_options.get("browser_tools", False)
    if native_browser_tools is _UNSET:
        native_browser_tools = old_options.get("native_browser_tools", False)
    if workspace_mode is _UNSET:
        workspace_mode = old_options.get("workspace_mode", "read_write")
    if bool(owner_chat_id) != bool(owner_identity_ref):
        raise ExecutionError("owner_required", "请同时填写本人私聊和发送者身份")
    grants = history_tools, browser_tools, native_browser_tools
    if any(type(value) is not bool for value in grants):
        raise ValueError("Antigravity 工具权限必须是布尔值")
    owner_changed = (old_options.get("owner_chat_id"), old_options.get("owner_identity_ref", "")) != (
        owner_chat_id, owner_identity_ref)
    if owner_chat_id and (owner_changed or restored):
        from app.models.user_permission import WeChatUser
        from app.services.execution_authority import _session_factory
        with _session_factory()() as db:
            chat = db.get(WeChatUser, owner_chat_id)
            if chat is None or chat.is_group:
                raise ExecutionError("owner_chat_invalid", "Antigravity 本人身份必须绑定一个已登记的微信私聊")
    model = previous.get("model", "") if model is None else model
    reasoning_effort = previous.get("reasoning_effort", "") if reasoning_effort is None else reasoning_effort
    _, target = worker_command()
    report = doctor(model=model, effort=reasoning_effort, managed_browser=native_browser_tools)
    if not report["ok"]:
        raise ExecutionError(report.get("error_code", "doctor_failed"), report.get("error", "Antigravity ACP 诊断失败"))
    if restored and not antigravity_auth.verified_login(report):
        raise ExecutionError("auth_required", antigravity_auth.LOGIN_REQUIRED)
    if native_browser_tools and not old_options.get("native_browser_tools") and not report.get("native_browser_installed"):
        raise ExecutionError("native_browser_unavailable", "请先在 WSL 安装并验证固定的 Antigravity 浏览器运行包")
    if (report.get("tier") or {}).get("id") != "g1-pro-tier":
        raise ExecutionError("plan_unverified", "当前 Antigravity ACP 会话未报告 Google AI Pro")
    options = report["config_options"]
    selected = options.get("model", {}).get("current")
    if not selected:
        raise ExecutionError("model_unavailable", "Antigravity ACP 未返回可用模型")
    if report.get("extra_credits") is True:
        raise ExecutionError("credits_enabled", "请先在 Antigravity CLI 中关闭额外 AI Credits")
    installation = report["installation_ref"]
    account = "antigravity:" + digest(target)
    if old and not restored and account != old["account_key"]:
        raise ExecutionError("account_changed", "Antigravity 的 WSL 运行环境已变更，请新建 Profile")
    binding = old["auth_binding_generation"] if old and not owner_changed and not restored else uuid.uuid4().hex
    profile = {"engine": ENGINE, "model": selected, "generation": uuid.uuid4().hex,
               "reasoning_effort": reasoning_effort,
               "auth_binding_generation": binding, "auth_ref": f"antigravity:{name}:{binding}",
               "account_key": account, "channel": "google-subscription",
               "runtime_options": {"installation_ref": installation, "usage_mode": "owner_interactive",
                                   "runtime": report["runtime"], "version": report["version"],
                                   "tier": report["tier"], "extra_credits": False,
                                   "extra_credits_setting": report.get("extra_credits"),
                                   "history_tools": history_tools, "browser_tools": browser_tools,
                                   "native_browser_tools": native_browser_tools, "workspace_mode": workspace_mode}}
    runtime_options = profile["runtime_options"]
    if owner_chat_id:
        runtime_options.update(owner_chat_id=owner_chat_id, owner_identity_ref=owner_identity_ref)
    if report.get("terminal_smoke_required") is True:
        runtime_options["terminal_smoke_required"] = True
    if not old or owner_changed or restored:
        runtime_options["workspace_generation"] = binding
    elif "workspace_generation" in old_options:
        runtime_options["workspace_generation"] = old_options["workspace_generation"]
    if old and permissions_narrowed(old_options, runtime_options):
        runtime_options["permission_revision"] = uuid.uuid4().hex
    elif "permission_revision" in old_options:
        runtime_options["permission_revision"] = old_options["permission_revision"]
    evidence = report.get("capability_manifest") or probe_manifest(report)
    runtime_options["capability_manifest"] = {**evidence, "revision": profile_revision(profile)}
    config["profiles"][name] = profile
    service.config.save(config, expected_revision=revision)
    return {"profile": present(name, profile, store=service.config.store), "config_options": options}


def remove(service, name):
    revision, config = service.config.read()
    profile = config["profiles"].get(name)
    if not profile or profile["engine"] != ENGINE:
        raise ExecutionError("profile_missing", "Antigravity Profile 不存在")
    if any(key.get("profiles", {}).get(ENGINE) == name for key in config["chats"].values()):
        raise ExecutionError("profile_in_use", "请先解除聊天的 Antigravity Profile 绑定")
    config["profiles"].pop(name)
    service.config.save(config, expected_revision=revision)
    return {"deleted": True}
