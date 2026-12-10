#!/usr/bin/env python3
"""Create and inspect isolated Codex homes without exposing their secrets."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

if __name__ == "__main__":
    import codex_gemini_gateway, gemini_reply_options
    from gemini_error_details import MAX_ERROR_BODY_BYTES, gemini_error_details
else:
    from scripts.file_tools import codex_gemini_gateway, gemini_reply_options
    from scripts.file_tools.gemini_error_details import MAX_ERROR_BODY_BYTES, gemini_error_details


PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
GEMINI_MODEL_ID_RE = re.compile(r"gemini-[A-Za-z0-9][A-Za-z0-9._-]*")
REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
VERBOSITY_VALUES = {"inherit", "low", "medium", "high"}
AUTH_TYPES = {"api_key", "chatgpt"}
CHATGPT_AUTH_SOURCES = {"device_code", "local_cache"}
SETUP_STATUSES = {"pending", "ready"}
SECRET_ENV_NAME = "MABOBOT_CODEX_PROFILE_API_KEY"
DEFAULT_BASE_INSTRUCTIONS = "You are Codex, a coding agent. Inspect relevant files, preserve unrelated changes, and verify completed work."
MAX_AUTH_CACHE_BYTES = 1024 * 1024
PROFILE_DIRECTORY_NAME = "mabobot-profiles"
LEGACY_PROFILE_DIRECTORY_NAMES = ("wxautox-profiles",)
LEGACY_PROFILE_ARTIFACTS = {
    ".wxautox-local-auth.sha256": ".mabobot-local-auth.sha256",
    ".wxautox-skill-manager.json": ".mabobot-skill-manager.json",
    ".wxautox-skill-manager.lock": ".mabobot-skill-manager.lock",
    ".wxautox-skill-audit.jsonl": ".mabobot-skill-audit.jsonl",
    ".wxautox-skill-trash": ".mabobot-skill-trash",
    ".wxautox-skill-history": ".mabobot-skill-history",
    ".wxautox-skill-staging": ".mabobot-skill-staging",
}


class ProfileError(ValueError):
    pass


def _atomic_write(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, mode)
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def _atomic_write_bytes(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, mode)
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def _safe_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            os.chmod(path, 0o700)
    except OSError as exc:
        raise ProfileError(f"无法保护目录 {path}: {exc}") from exc


def _required(payload: dict[str, Any], key: str, label: str, limit: int) -> str:
    value = str(payload.get(key) or "").strip()
    if not value:
        raise ProfileError(f"{label}不能为空")
    if len(value) > limit or "\x00" in value:
        raise ProfileError(f"{label}格式不正确")
    return value


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _validate_base_url(value: Any) -> str:
    base_url = str(value or "").strip()
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or any(character.isspace() for character in base_url)
    ):
        raise ProfileError("API Base URL 必须是有效的 http(s) 地址，且不能包含账号密码")
    return base_url.rstrip("/")


def _validate_api_key(value: Any) -> str:
    api_key = str(value or "")
    if not api_key or len(api_key) > 4096 or any(char in api_key for char in "\r\n\x00"):
        raise ProfileError("API Key 不能为空，且不能包含换行符")
    return api_key


def _validate(payload: dict[str, Any]) -> dict[str, Any]:
    name = _required(payload, "name", "Profile 名称", 48)
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ProfileError("Profile 名称只能包含字母、数字、连字符和下划线，且必须以字母或数字开头")
    auth_type = str(payload.get("auth_type") or "api_key").strip().lower()
    if auth_type not in AUTH_TYPES:
        raise ProfileError("登录方式必须是 api_key 或 chatgpt")
    setup_pending = _as_bool(payload.get("setup_pending"))
    if setup_pending and auth_type != "chatgpt":
        raise ProfileError("只有 ChatGPT 官方 Profile 支持分步创建")
    model = str(payload.get("model") or "").strip()
    if setup_pending and not model:
        # The isolated Codex home needs a syntactically valid bootstrap config
        # before login. The account-backed choice replaces this value when the
        # wizard is finalized.
        model = "gpt-5.6-sol"
    if not model:
        raise ProfileError("模型 ID 不能为空")
    if len(model) > 128 or not MODEL_ID_RE.fullmatch(model):
        raise ProfileError("模型 ID 格式不正确")
    auth_source = str(payload.get("auth_source") or "device_code").strip().lower()
    if auth_type == "chatgpt" and auth_source not in CHATGPT_AUTH_SOURCES:
        raise ProfileError("ChatGPT 登录来源必须是 device_code 或 local_cache")
    if auth_type != "chatgpt":
        auth_source = "api_key"

    api_provider = str(payload.get("api_provider") or "responses")
    if api_provider not in {"responses", "gemini"} or (api_provider == "gemini" and auth_type != "api_key"):
        raise ProfileError("Google Gemini 接入需要 Gemini API Key")
    if api_provider == "gemini" and not GEMINI_MODEL_ID_RE.fullmatch(model):
        raise ProfileError("请输入 Google AI Studio 的模型 ID，例如 gemini-4-hydrogen")
    base_url = ""
    api_key = ""
    if auth_type == "api_key":
        if api_provider != "gemini":
            base_url = _validate_base_url(payload.get("base_url"))
        api_key = _validate_api_key(payload.get("api_key"))

    default_provider = "ChatGPT 官方登录" if auth_type == "chatgpt" else "OpenAI Responses compatible"
    provider_name = str(payload.get("provider_name") or default_provider).strip()
    if api_provider == "gemini":
        provider_name = "Google Gemini"
    if not provider_name or len(provider_name) > 100 or "\x00" in provider_name:
        raise ProfileError("供应商名称格式不正确")
    effort = str(payload.get("reasoning_effort") or "high").strip().lower()
    if effort not in REASONING_EFFORTS:
        raise ProfileError("推理强度格式不正确")
    verbosity = str(payload.get("model_verbosity") or "inherit").strip().lower()
    if verbosity not in VERBOSITY_VALUES:
        raise ProfileError("输出详细度格式不正确")
    try:
        default_window = 1048576 if api_provider == "gemini" and model == "gemini-4-hydrogen" else 128000
        context_window = int(payload.get("context_window") or default_window)
    except (TypeError, ValueError) as exc:
        raise ProfileError("上下文窗口必须是整数") from exc
    if not 4096 <= context_window <= 10_000_000:
        raise ProfileError("上下文窗口必须在 4096 到 10000000 之间")
    supports_vision = _as_bool(payload.get("supports_vision"))
    supports_web_search = _as_bool(payload.get("supports_web_search"))
    codex_path = Path(_required(payload, "codex_bin", "Codex 路径", 1000)).expanduser()
    if not codex_path.is_absolute() or not codex_path.is_file() or not os.access(codex_path, os.X_OK):
        raise ProfileError("Codex 路径必须是当前 Linux/WSL 用户可执行的绝对路径")
    return {
        "name": name,
        "auth_type": auth_type,
        "api_provider": api_provider,
        "auth_source": auth_source,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "provider_name": provider_name,
        "reasoning_effort": effort,
        "model_verbosity": verbosity,
        "fast_mode": api_provider != "gemini" and _as_bool(payload.get("fast_mode")),
        "context_window": context_window,
        "supports_vision": supports_vision,
        "supports_web_search": (
            codex_gemini_gateway.supports_grounding(model) if api_provider == "gemini" else supports_web_search
        ),
        "codex_bin": str(codex_path),
        "setup_status": "pending" if setup_pending else "ready",
    }


def _paths(
    home: Path,
    name: str,
    *,
    directory_name: str = PROFILE_DIRECTORY_NAME,
) -> dict[str, Path]:
    metadata = home / ".codex" / directory_name
    codex_home = metadata / name
    return {
        "metadata": metadata,
        "codex_home": codex_home,
        "config": codex_home / "config.toml",
        "catalog": codex_home / "model-catalog.json",
        "secret": codex_home / "api_key",
        "auth": codex_home / "auth.json",
        "auth_fingerprint": codex_home / ".mabobot-local-auth.sha256",
        "manifest": metadata / f"{name}.json",
        "wrapper": home / ".local" / "bin" / f"codex-profile-{name}",
    }


def _legacy_profile(profile: Any, *, name: str, paths: dict[str, Path]) -> dict[str, Any]:
    """Validate old public metadata and derive every path from the new home."""
    if not isinstance(profile, dict) or str(profile.get("name") or "") != name:
        raise ProfileError(f"旧版 Codex Profile 清单与名称不匹配：{name}")

    auth_type = str(profile.get("auth_type") or "api_key").strip().lower()
    if auth_type not in AUTH_TYPES:
        raise ProfileError(f"旧版 Codex Profile 登录方式无效：{name}")
    auth_source = str(profile.get("auth_source") or "device_code").strip().lower()
    if auth_type == "chatgpt":
        if auth_source not in CHATGPT_AUTH_SOURCES:
            auth_source = "device_code"
    else:
        auth_source = "api_key"

    model = str(profile.get("model") or "").strip()
    if not MODEL_ID_RE.fullmatch(model):
        raise ProfileError(f"旧版 Codex Profile 模型 ID 无效：{name}")
    provider_default = "ChatGPT 官方登录" if auth_type == "chatgpt" else "OpenAI Responses compatible"
    provider_name = str(profile.get("provider_name") or provider_default).strip()
    if not provider_name or len(provider_name) > 100 or "\x00" in provider_name:
        raise ProfileError(f"旧版 Codex Profile 供应商名称无效：{name}")
    base_url = "" if auth_type == "chatgpt" else _validate_base_url(profile.get("base_url"))

    reasoning_effort = str(profile.get("reasoning_effort") or "high").strip().lower()
    if reasoning_effort not in REASONING_EFFORTS:
        reasoning_effort = "high"
    model_verbosity = str(profile.get("model_verbosity") or "inherit").strip().lower()
    if model_verbosity not in VERBOSITY_VALUES:
        model_verbosity = "inherit"
    try:
        context_window = int(profile.get("context_window") or 128000)
    except (TypeError, ValueError) as exc:
        raise ProfileError(f"旧版 Codex Profile 上下文窗口无效：{name}") from exc
    if not 4096 <= context_window <= 10_000_000:
        raise ProfileError(f"旧版 Codex Profile 上下文窗口无效：{name}")

    codex_bin = str(profile.get("codex_bin") or "").strip()
    if not codex_bin or "\x00" in codex_bin or not Path(codex_bin).expanduser().is_absolute():
        raise ProfileError(f"旧版 Codex Profile 的 Codex 路径无效：{name}")
    setup_status = str(profile.get("setup_status") or "ready").strip().lower()
    if setup_status not in SETUP_STATUSES:
        setup_status = "ready"

    migrated = {
        "name": name,
        "auth_type": auth_type,
        "auth_source": auth_source,
        "model": model,
        "provider_name": provider_name,
        "base_url": base_url,
        "reasoning_effort": reasoning_effort,
        "model_verbosity": model_verbosity,
        "fast_mode": _as_bool(profile.get("fast_mode")),
        "context_window": context_window,
        "supports_vision": _as_bool(profile.get("supports_vision")),
        "supports_web_search": _as_bool(profile.get("supports_web_search")),
        "wire_api": "chatgpt" if auth_type == "chatgpt" else "responses",
        "codex_bin": codex_bin,
        "wrapper_path": str(paths["wrapper"]),
        "config_path": str(paths["config"]),
        "codex_home": str(paths["codex_home"]),
        "created_at": str(profile.get("created_at") or datetime.now(timezone.utc).isoformat()),
        "setup_status": setup_status,
    }
    for key in ("account_email", "plan_type"):
        value = str(profile.get(key) or "").strip()
        if value and len(value) <= 320 and "\x00" not in value:
            migrated[key] = value
    return migrated


def _rename_legacy_profile_artifacts(codex_home: Path) -> None:
    for old_name, new_name in LEGACY_PROFILE_ARTIFACTS.items():
        source = codex_home / old_name
        target = codex_home / new_name
        if not source.exists() and not source.is_symlink():
            continue
        if source.is_symlink():
            raise ProfileError(f"旧版 Codex Profile 状态文件不安全：{source}")
        if target.exists() or target.is_symlink():
            continue
        os.replace(source, target)


def _migrate_legacy_profiles(home: Path) -> dict[str, list[str]]:
    """Move pre-Mabobot managed homes without copying or exposing credentials.

    The legacy manifest is removed last.  If the process is interrupted after
    moving a profile directory, the next run can safely resume from the new
    directory while the old manifest still records the pending migration.
    """
    resolved_home = home.resolve()
    current_metadata = resolved_home / ".codex" / PROFILE_DIRECTORY_NAME
    result: dict[str, list[str]] = {"migrated": [], "conflicts": []}

    for legacy_directory_name in LEGACY_PROFILE_DIRECTORY_NAMES:
        legacy_metadata = resolved_home / ".codex" / legacy_directory_name
        if not legacy_metadata.exists():
            continue
        if legacy_metadata.is_symlink() or not legacy_metadata.is_dir():
            raise ProfileError(f"旧版 Codex Profile 目录不安全：{legacy_metadata}")
        try:
            manifests = sorted(legacy_metadata.glob("*.json"))
        except OSError as exc:
            raise ProfileError(f"无法检查旧版 Codex Profile：{exc}") from exc
        if not manifests:
            continue
        _safe_directory(current_metadata)

        for legacy_manifest in manifests:
            if legacy_manifest.is_symlink() or not legacy_manifest.is_file():
                continue
            name = legacy_manifest.stem
            if not PROFILE_NAME_RE.fullmatch(name):
                continue
            legacy_paths = _paths(
                resolved_home,
                name,
                directory_name=legacy_directory_name,
            )
            current_paths = _paths(resolved_home, name)

            if current_paths["manifest"].exists() or current_paths["manifest"].is_symlink():
                # A completed interrupted migration has no legacy profile home;
                # only then is its now-redundant old manifest safe to retire.
                if (
                    not legacy_paths["codex_home"].exists()
                    and current_paths["codex_home"].is_dir()
                    and not current_paths["codex_home"].is_symlink()
                ):
                    try:
                        current_data = json.loads(
                            current_paths["manifest"].read_text(encoding="utf-8")
                        )
                    except (OSError, ValueError, TypeError):
                        current_data = None
                    if isinstance(current_data, dict) and current_data.get("name") == name:
                        legacy_manifest.unlink()
                        continue
                result["conflicts"].append(name)
                continue

            legacy_home = legacy_paths["codex_home"]
            current_home = current_paths["codex_home"]
            if legacy_home.exists() or legacy_home.is_symlink():
                if legacy_home.is_symlink() or not legacy_home.is_dir():
                    raise ProfileError(f"旧版 Codex Profile 目录不安全：{name}")
                if current_home.exists() or current_home.is_symlink():
                    result["conflicts"].append(name)
                    continue
                os.replace(legacy_home, current_home)
            elif current_home.is_symlink() or not current_home.is_dir():
                raise ProfileError(f"旧版 Codex Profile 数据不完整：{name}")

            try:
                legacy_data = json.loads(legacy_manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError) as exc:
                raise ProfileError(f"旧版 Codex Profile 清单已损坏：{name}") from exc
            _rename_legacy_profile_artifacts(current_home)
            profile = _legacy_profile(legacy_data, name=name, paths=current_paths)
            rendered_config = _render_config(profile, current_paths)
            rendered_catalog = (
                json.dumps(_model_catalog(profile), ensure_ascii=False, indent=2) + "\n"
                if profile["auth_type"] == "api_key"
                else None
            )
            rendered_wrapper = _render_wrapper(profile, current_paths)
            rendered_manifest = json.dumps(profile, ensure_ascii=False, indent=2) + "\n"

            _safe_directory(current_paths["wrapper"].parent)
            _atomic_write(current_paths["config"], rendered_config, 0o600)
            if rendered_catalog is not None:
                _atomic_write(current_paths["catalog"], rendered_catalog, 0o600)
            _atomic_write(current_paths["wrapper"], rendered_wrapper, 0o700)
            _atomic_write(current_paths["manifest"], rendered_manifest, 0o600)
            legacy_manifest.unlink()
            result["migrated"].append(name)

    result["migrated"].sort()
    result["conflicts"] = sorted(set(result["conflicts"]))
    return result


def _local_auth_status(home: Path) -> dict[str, Any]:
    source = home.resolve() / ".codex" / "auth.json"
    try:
        info = source.lstat()
    except FileNotFoundError:
        return {
            "available": False,
            "storage": "unavailable",
            "reason": "未发现可复制的本机 auth.json；当前登录可能使用系统钥匙串",
        }
    except OSError as exc:
        return {
            "available": False,
            "storage": "unavailable",
            "reason": f"无法检查本机登录缓存：{exc}",
        }
    if not stat.S_ISREG(info.st_mode) or source.is_symlink():
        return {
            "available": False,
            "storage": "unavailable",
            "reason": "本机登录缓存不是安全的普通文件",
        }
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return {
            "available": False,
            "storage": "unavailable",
            "reason": "本机登录缓存不属于当前运行用户",
        }
    if stat.S_IMODE(info.st_mode) & 0o077:
        return {
            "available": False,
            "storage": "unavailable",
            "reason": "本机登录缓存权限过宽；请先将 auth.json 权限设为 0600",
        }
    if info.st_size <= 0 or info.st_size > MAX_AUTH_CACHE_BYTES:
        return {
            "available": False,
            "storage": "unavailable",
            "reason": "本机登录缓存为空或大小异常",
        }
    return {"available": True, "storage": "file", "reason": "可导入本机 Codex 登录"}


def _read_local_auth(home: Path) -> bytes:
    status = _local_auth_status(home)
    if not status["available"]:
        raise ProfileError(str(status["reason"]))
    source = home.resolve() / ".codex" / "auth.json"
    descriptor = -1
    try:
        descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ProfileError("本机登录缓存不是普通文件")
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise ProfileError("本机登录缓存不属于当前运行用户")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ProfileError("本机登录缓存权限过宽；请先将 auth.json 权限设为 0600")
        if info.st_size <= 0 or info.st_size > MAX_AUTH_CACHE_BYTES:
            raise ProfileError("本机登录缓存为空或大小异常")
        chunks: list[bytes] = []
        remaining = MAX_AUTH_CACHE_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        after_read = os.fstat(descriptor)
        if (
            len(content) != info.st_size
            or after_read.st_size != info.st_size
            or after_read.st_mtime_ns != info.st_mtime_ns
            or after_read.st_ino != info.st_ino
        ):
            raise ProfileError("读取本机登录缓存时文件发生变化，请重试")
        parsed = json.loads(content)
    except ProfileError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise ProfileError("本机登录缓存无法读取或不是有效 JSON") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if not isinstance(parsed, dict) or not parsed:
        raise ProfileError("本机登录缓存内容不完整")
    return content


def _read_profile_auth(path: Path) -> bytes:
    """Read an isolated Profile credential without following replacement links."""
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ProfileError("Profile 登录缓存不是普通文件")
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise ProfileError("Profile 登录缓存不属于当前运行用户")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ProfileError("Profile 登录缓存权限过宽")
        if info.st_size <= 0 or info.st_size > MAX_AUTH_CACHE_BYTES:
            raise ProfileError("Profile 登录缓存为空或大小异常")
        chunks: list[bytes] = []
        remaining = MAX_AUTH_CACHE_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        after_read = os.fstat(descriptor)
        if (
            len(content) != info.st_size
            or after_read.st_size != info.st_size
            or after_read.st_mtime_ns != info.st_mtime_ns
            or after_read.st_ino != info.st_ino
        ):
            raise ProfileError("读取 Profile 登录缓存时文件发生变化，请重试")
        return content
    except ProfileError:
        raise
    except OSError as exc:
        raise ProfileError(f"Profile 登录缓存无法读取：{exc}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _local_auth_sync_status(
    home: Path,
    profile_auth: Path,
    source_fingerprint: Path,
    *,
    local_status: dict[str, Any],
) -> dict[str, Any]:
    if not local_status.get("available"):
        return {
            "auth_sync_status": "unavailable",
            "auth_sync_reason": str(local_status.get("reason") or "本机登录不可用"),
        }
    try:
        local_content = _read_local_auth(home)
    except ProfileError as exc:
        return {"auth_sync_status": "unavailable", "auth_sync_reason": str(exc)}
    if not profile_auth.exists() or profile_auth.is_symlink():
        return {
            "auth_sync_status": "missing",
            "auth_sync_reason": "尚未同步本机 Codex 登录",
        }
    try:
        _read_profile_auth(profile_auth)
    except ProfileError as exc:
        return {"auth_sync_status": "invalid", "auth_sync_reason": str(exc)}
    if source_fingerprint.is_symlink():
        return {
            "auth_sync_status": "invalid",
            "auth_sync_reason": "本机登录同步标记不安全",
        }
    try:
        recorded_digest = source_fingerprint.read_text(encoding="ascii").strip().lower()
    except FileNotFoundError:
        return {
            "auth_sync_status": "outdated",
            "auth_sync_reason": "需要建立本机登录同步基线",
        }
    except OSError as exc:
        return {
            "auth_sync_status": "invalid",
            "auth_sync_reason": f"无法读取本机登录同步标记：{exc}",
        }
    if not re.fullmatch(r"[0-9a-f]{64}", recorded_digest):
        return {
            "auth_sync_status": "invalid",
            "auth_sync_reason": "本机登录同步标记已损坏",
        }
    local_digest = hashlib.sha256(local_content).hexdigest()
    if local_digest == recorded_digest:
        return {"auth_sync_status": "synced", "auth_sync_reason": "已与本机登录同步"}
    return {
        "auth_sync_status": "outdated",
        "auth_sync_reason": "检测到本机 Codex 登录已更新",
    }


def _chatgpt_profile_paths(payload: dict[str, Any], *, home: Path) -> tuple[str, dict[str, Path]]:
    name = _required(payload, "name", "Profile 名称", 48)
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ProfileError("Profile 名称格式不正确")
    paths = _paths(home.resolve(), name)
    if paths["manifest"].is_symlink():
        raise ProfileError("Codex Profile 清单不安全")
    try:
        profile = json.loads(paths["manifest"].read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ProfileError("Codex Profile 不存在或清单已损坏") from exc
    if not isinstance(profile, dict) or profile.get("name") != name:
        raise ProfileError("Codex Profile 清单与名称不匹配")
    if profile.get("auth_type") != "chatgpt":
        raise ProfileError("只有 ChatGPT 官方 Profile 可以导入登录缓存")
    if paths["codex_home"].is_symlink() or not paths["codex_home"].is_dir():
        raise ProfileError("Codex Profile 目录不安全")
    return name, paths


def import_local_auth(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    name, paths = _chatgpt_profile_paths(payload, home=home)
    content = _read_local_auth(home)
    try:
        changed = _read_profile_auth(paths["auth"]) != content
    except ProfileError:
        changed = True
    _atomic_write_bytes(paths["auth"], content, 0o600)
    _atomic_write(
        paths["auth_fingerprint"],
        hashlib.sha256(content).hexdigest() + "\n",
        0o600,
    )
    return {
        "name": name,
        "imported": True,
        "changed": changed,
        "auth_configured": True,
        "auth_sync_status": "synced",
    }


def clear_profile_auth(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    name, paths = _chatgpt_profile_paths(payload, home=home)
    auth = paths["auth"]
    fingerprint = paths["auth_fingerprint"]
    if auth.is_symlink():
        raise ProfileError("Codex Profile 登录缓存不安全，已拒绝清除")
    if fingerprint.is_symlink():
        raise ProfileError("Codex Profile 登录同步标记不安全，已拒绝清除")
    try:
        if auth.exists():
            auth.unlink()
        if fingerprint.exists():
            fingerprint.unlink()
    except OSError as exc:
        raise ProfileError(f"清除 Codex Profile 登录缓存失败：{exc}") from exc
    return {"name": name, "cleared": True, "auth_configured": False}


def _model_catalog(
    profile: dict[str, Any], *, base_instructions: str = DEFAULT_BASE_INSTRUCTIONS
) -> dict[str, Any]:
    model = profile["model"]
    window = int(profile["context_window"])
    verbosity = profile["model_verbosity"]
    supports_vision = bool(profile.get("supports_vision", False))
    supports_web_search = bool(profile.get("supports_web_search", False))
    return {
        "models": [
            {
                "slug": model,
                "display_name": model,
                "description": f"{model} through {profile['provider_name']}",
                "base_instructions": base_instructions,
                "default_reasoning_level": profile["reasoning_effort"],
                "supported_reasoning_levels": [
                    {"effort": item, "description": f"{item} reasoning"}
                    for item in ("minimal", "low", "medium", "high", "xhigh", "max")
                ],
                "shell_type": "shell_command",
                "visibility": "list",
                "supported_in_api": True,
                "priority": 1,
                "additional_speed_tiers": [],
                "service_tiers": [],
                "availability_nux": None,
                "upgrade": None,
                "include_skills_usage_instructions": False,
                "include_plugin_usage_instructions": True,
                "include_apps_usage_instructions": True,
                "default_reasoning_summary": "none",
                "support_verbosity": verbosity != "inherit",
                "default_verbosity": None if verbosity == "inherit" else verbosity,
                "web_search_tool_type": "text",
                "truncation_policy": {"mode": "tokens", "limit": 10000},
                "supports_image_detail_original": supports_vision,
                "context_window": window,
                "max_context_window": window,
                "effective_context_window_percent": 95,
                "experimental_supported_tools": [],
                "input_modalities": ["text", "image"] if supports_vision else ["text"],
                "supports_search_tool": supports_web_search,
                "use_responses_lite": False,
                "node_repl_auto_review_required": False,
                "node_repl_disabled": False,
            }
        ]
    }


def _catalog_model(data: dict[str, Any], model: str) -> dict[str, Any] | None:
    return next((entry for entry in data.get("models", []) if entry.get("slug") == model), None)


def _render_managed_skill_config(paths: dict[str, Path]) -> list[str]:
    """Preserve Skill enablement written by the Profile Skill manager."""
    state_path = paths["codex_home"] / ".mabobot-skill-manager.json"
    disabled: list[str] = []
    if state_path.is_symlink():
        raise ProfileError("Skill 管理状态文件不安全，已拒绝重建 Profile 配置")
    if state_path.exists():
        try:
            if not state_path.is_file() or state_path.stat().st_size > 64 * 1024:
                raise ProfileError("Skill 管理状态文件格式或大小不正确")
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except ProfileError:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise ProfileError("Skill 管理状态已损坏，已拒绝重建 Profile 配置") from exc
        raw_disabled = state.get("disabled") if isinstance(state, dict) else None
        if raw_disabled is None:
            raw_disabled = []
        if not isinstance(raw_disabled, list) or any(
            not isinstance(item, str)
                            or not re.fullmatch(
                                r"(?=.{1,64}$)[a-z0-9]+(?:-[a-z0-9]+)*",
                                item,
                            )
            for item in raw_disabled
        ):
            raise ProfileError("Skill 管理状态中的 disabled 列表无效")
        disabled = sorted(set(raw_disabled))
    lines = ["# BEGIN mabowx managed Skill state"]
    for name in disabled:
        lines.extend(
            [
                "[[skills.config]]",
                f"path = {json.dumps(str(paths['codex_home'] / 'skills' / name / 'SKILL.md'), ensure_ascii=False)}",
                "enabled = false",
                "",
            ]
        )
    if not disabled:
        lines.append("# No disabled Profile Skills.")
    lines.append("# END mabowx managed Skill state")
    return lines


def _render_config(profile: dict[str, Any], paths: dict[str, Path]) -> str:
    toml = lambda value: json.dumps(str(value), ensure_ascii=False)
    lines = [
        "# Managed by mabowx in an isolated CODEX_HOME.",
        f"model = {toml(profile['model'])}",
        f"model_context_window = {profile['context_window']}",
        f"model_auto_compact_token_limit = {int(profile['context_window']) * 9 // 10}",
        f"model_reasoning_effort = {toml(profile['reasoning_effort'])}",
        'model_reasoning_summary = "none"',
        f"service_tier = {toml('fast' if profile.get('fast_mode') else 'default')}",
        f"features.fast_mode = {'true' if profile.get('fast_mode') else 'false'}",
    ]
    if profile["model_verbosity"] != "inherit":
        lines.append(f"model_verbosity = {toml(profile['model_verbosity'])}")
    if profile["auth_type"] == "chatgpt":
        lines.extend(
            [
                'forced_login_method = "chatgpt"',
                'cli_auth_credentials_store = "file"',
                "",
                "[shell_environment_policy]",
                'inherit = "core"',
                "ignore_default_excludes = false",
                "",
            ]
        )
        lines.extend(_render_managed_skill_config(paths))
        lines.append("")
        return "\n".join(lines)
    provider_id = "mabobot_" + profile["name"]
    gemini = profile.get("api_provider") == "gemini"
    lines[0] += " The API key is stored in a separate 0600 file."
    lines[2:2] = [
        f"model_provider = {toml(provider_id)}",
        f"model_catalog_json = {toml(str(paths['catalog']))}",
        *(['web_search = "disabled"'] if gemini else []),
    ]
    lines.extend(
        [
            "",
            f"[model_providers.{provider_id}]",
            f"name = {toml(profile['provider_name'])}",
            f"base_url = {toml('http://127.0.0.1:1/v1' if gemini else profile['base_url'])}",
            f"env_key = {toml(SECRET_ENV_NAME)}",
            'wire_api = "responses"',
            "requires_openai_auth = false",
            "",
            "[shell_environment_policy]",
            'inherit = "core"',
            "ignore_default_excludes = false",
            *(['exclude = ["MABOBOT_CODEX_PROFILE_API_KEY"]'] if gemini else []),
            "",
        ]
    )
    lines.extend(_render_managed_skill_config(paths))
    lines.append("")
    return "\n".join(lines)


def _render_wrapper(profile: dict[str, Any], paths: dict[str, Path], *, gateway_path: str | None = None) -> str:
    common = f'''#!/usr/bin/env bash
set -euo pipefail
readonly MABOBOT_PROFILE_CODEX_HOME={shlex.quote(str(paths["codex_home"]))}
readonly MABOBOT_PROFILE_CODEX_BIN={shlex.quote(profile["codex_bin"])}
export CODEX_HOME="${{MABOBOT_PROFILE_CODEX_HOME}}"
export CODEX_SQLITE_HOME="${{MABOBOT_PROFILE_CODEX_HOME}}"
'''
    if profile["auth_type"] == "chatgpt":
        return common + '''unset CODEX_ACCESS_TOKEN CODEX_API_KEY OPENAI_API_KEY MABOBOT_CODEX_PROFILE_API_KEY
exec "${MABOBOT_PROFILE_CODEX_BIN}" "$@"
'''
    if profile.get("api_provider") == "gemini":
        gateway = gateway_path or str(Path(__file__).resolve().with_name("codex_gemini_gateway.py"))
        secret = shlex.quote(str(paths["secret"]))
        manifest = shlex.quote(str(paths["manifest"]))
        return common + f'''unset CODEX_ACCESS_TOKEN CODEX_API_KEY OPENAI_API_KEY {SECRET_ENV_NAME}
if [[ "$#" -eq 1 && ("$1" == "--version" || "$1" == "-V") ]]; then
    exec "${{MABOBOT_PROFILE_CODEX_BIN}}" "$@"
fi
exec python3 {shlex.quote(gateway)} {secret} {manifest} "${{MABOBOT_PROFILE_CODEX_BIN}}" "$@"
'''
    return common + f'''readonly MABOBOT_PROFILE_KEY_FILE={shlex.quote(str(paths["secret"]))}
profile_api_key=""
if [[ -s "${{MABOBOT_PROFILE_KEY_FILE}}" ]]; then
    IFS= read -r profile_api_key < "${{MABOBOT_PROFILE_KEY_FILE}}" || true
    profile_api_key="${{profile_api_key%$'\\r'}}"
fi
if [[ -z "${{profile_api_key}}" ]]; then
    printf 'Codex Profile API Key 不存在或为空：%s\\n' "${{MABOBOT_PROFILE_KEY_FILE}}" >&2
    exit 1
fi
export {SECRET_ENV_NAME}="${{profile_api_key}}"
unset profile_api_key CODEX_ACCESS_TOKEN CODEX_API_KEY OPENAI_API_KEY
exec "${{MABOBOT_PROFILE_CODEX_BIN}}" "$@"
'''


def create_profile(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    profile = _validate(payload)
    paths = _paths(home.resolve(), profile["name"])
    if paths["codex_home"].exists() or paths["manifest"].exists() or paths["wrapper"].exists():
        raise ProfileError(f"Profile 已存在或文件名冲突：{profile['name']}")
    if profile["api_provider"] == "gemini":
        try:
            codex_gemini_gateway.prepare_runtime(home.resolve())
        except RuntimeError as exc:
            raise ProfileError(str(exc)) from exc
    _safe_directory(paths["metadata"])
    _safe_directory(paths["wrapper"].parent)
    public = {
        "name": profile["name"],
        "auth_type": profile["auth_type"],
        "api_provider": profile["api_provider"],
        "auth_source": profile["auth_source"],
        "model": profile["model"],
        "provider_name": profile["provider_name"],
        "base_url": profile["base_url"],
        "reasoning_effort": profile["reasoning_effort"],
        "model_verbosity": profile["model_verbosity"],
        "fast_mode": bool(profile.get("fast_mode", False)),
        "context_window": profile["context_window"],
        "supports_vision": profile["supports_vision"],
        "supports_web_search": profile["supports_web_search"],
        "wire_api": "chatgpt" if profile["auth_type"] == "chatgpt" else "responses",
        "codex_bin": profile["codex_bin"],
        "wrapper_path": str(paths["wrapper"]),
        "config_path": str(paths["config"]),
        "codex_home": str(paths["codex_home"]),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "setup_status": profile["setup_status"],
    }
    written: list[Path] = []
    try:
        paths["codex_home"].mkdir(mode=0o700)
    except FileExistsError as exc:
        raise ProfileError(f"Profile 已存在或文件名冲突：{profile['name']}") from exc
    try:
        if profile["auth_type"] == "api_key":
            _atomic_write(paths["secret"], profile["api_key"] + "\n", 0o600)
            written.append(paths["secret"])
            _atomic_write(paths["catalog"], json.dumps(_model_catalog(profile), ensure_ascii=False, indent=2) + "\n", 0o600)
            written.append(paths["catalog"])
        _atomic_write(paths["config"], _render_config(profile, paths), 0o600)
        written.append(paths["config"])
        _atomic_write(paths["wrapper"], _render_wrapper(profile, paths), 0o700)
        written.append(paths["wrapper"])
        _atomic_write(paths["manifest"], json.dumps(public, ensure_ascii=False, indent=2) + "\n", 0o600)
        written.append(paths["manifest"])
    except Exception:
        for path in reversed(written):
            try:
                path.unlink()
            except OSError:
                pass
        try:
            paths["codex_home"].rmdir()
        except OSError:
            pass
        raise
    return {
        **public,
        "key_configured": profile["auth_type"] == "api_key",
        "auth_configured": False,
        "available": profile["auth_type"] == "api_key" and profile["setup_status"] == "ready",
    }


def update_profile(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    name = _required(payload, "name", "Profile 名称", 48)
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ProfileError("Profile 名称格式不正确")
    paths = _paths(home.resolve(), name)
    try:
        profile = json.loads(paths["manifest"].read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ProfileError("Codex Profile 不存在或清单已损坏") from exc
    auth_type = str(profile.get("auth_type") or "api_key")
    gemini = profile.get("api_provider") == "gemini"
    api_profile_fields = {"provider_name", "base_url", "api_key"}
    if auth_type != "api_key" and api_profile_fields.intersection(payload):
        raise ProfileError("ChatGPT Profile 不支持 API Key 或接口地址配置")
    if gemini and {"provider_name", "base_url"}.intersection(payload):
        raise ProfileError("Google Gemini Profile 由 Mabobot 管理接口地址")
    base_instructions = DEFAULT_BASE_INSTRUCTIONS
    if gemini:
        try:
            saved_catalog = json.loads(paths["catalog"].read_text(encoding="utf-8"))
            saved_model = _catalog_model(saved_catalog, profile["model"]) or {}
        except (FileNotFoundError, ValueError, AttributeError, TypeError):
            saved_model = {}
        saved_base = saved_model.get("base_instructions")
        if isinstance(saved_base, str) and saved_base.strip():
            base_instructions = saved_base
    if "model" in payload:
        model = _required(payload, "model", "模型 ID", 128)
        if not MODEL_ID_RE.fullmatch(model):
            raise ProfileError("模型 ID 格式不正确")
        if gemini and not GEMINI_MODEL_ID_RE.fullmatch(model):
            raise ProfileError("请输入 Google AI Studio 的模型 ID，例如 gemini-4-hydrogen")
        profile["model"] = model
    if "reasoning_effort" in payload:
        effort = str(payload.get("reasoning_effort") or "").strip().lower()
        if effort not in REASONING_EFFORTS:
            raise ProfileError("推理强度格式不正确")
        profile["reasoning_effort"] = effort
    if "model_verbosity" in payload:
        verbosity = str(payload.get("model_verbosity") or "").strip().lower()
        if verbosity not in VERBOSITY_VALUES:
            raise ProfileError("输出详细度格式不正确")
        profile["model_verbosity"] = verbosity
    if "provider_name" in payload:
        provider_name = str(payload.get("provider_name") or "").strip()
        if not provider_name or len(provider_name) > 100 or "\x00" in provider_name:
            raise ProfileError("供应商名称格式不正确")
        profile["provider_name"] = provider_name
    if "base_url" in payload:
        profile["base_url"] = _validate_base_url(payload.get("base_url"))
    next_api_key: str | None = None
    if "api_key" in payload:
        next_api_key = _validate_api_key(payload.get("api_key"))
    if "context_window" in payload:
        try:
            value = int(payload["context_window"])
        except (TypeError, ValueError) as exc:
            raise ProfileError("上下文窗口必须是整数") from exc
        if not 4096 <= value <= 10_000_000:
            raise ProfileError("上下文窗口必须在 4096 到 10000000 之间")
        profile["context_window"] = value
    if "fast_mode" in payload:
        profile["fast_mode"] = not gemini and _as_bool(payload.get("fast_mode"))
    if "supports_vision" in payload:
        profile["supports_vision"] = _as_bool(payload.get("supports_vision"))
    if gemini:
        profile["supports_web_search"] = codex_gemini_gateway.supports_grounding(profile["model"])
    elif "supports_web_search" in payload:
        profile["supports_web_search"] = _as_bool(payload.get("supports_web_search"))
    if "setup_status" in payload:
        setup_status = str(payload.get("setup_status") or "").strip().lower()
        if setup_status not in SETUP_STATUSES:
            raise ProfileError("Profile 创建状态格式不正确")
        if auth_type != "chatgpt" and setup_status != "ready":
            raise ProfileError("API Key Profile 不支持待完成状态")
        profile["setup_status"] = setup_status
    for key in ("account_email", "plan_type"):
        if key in payload:
            value = str(payload.get(key) or "").strip()
            if len(value) > 320 or "\x00" in value:
                raise ProfileError("ChatGPT 账号信息格式不正确")
            if value:
                profile[key] = value
            else:
                profile.pop(key, None)
    # Render every derived file before mutating any on-disk Profile state.  In
    # particular, _render_config validates the Skill manager state and may fail
    # closed.  Keeping that validation ahead of the secret write prevents a
    # rejected Profile update from leaving a partially changed API key behind.
    rendered_config = _render_config(profile, paths)
    rendered_catalog = (
        json.dumps(_model_catalog(profile, base_instructions=base_instructions), ensure_ascii=False, indent=2) + "\n"
        if profile.get("auth_type") == "api_key"
        else None
    )
    rendered_manifest = json.dumps(profile, ensure_ascii=False, indent=2) + "\n"

    if next_api_key is not None:
        _atomic_write(paths["secret"], next_api_key + "\n", 0o600)
    _atomic_write(paths["config"], rendered_config, 0o600)
    if rendered_catalog is not None:
        _atomic_write(paths["catalog"], rendered_catalog, 0o600)
    _atomic_write(paths["manifest"], rendered_manifest, 0o600)
    return profile


def delete_profile(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    """Delete one managed profile and only its validated, profile-scoped files."""
    name = _required(payload, "name", "Profile 名称", 48)
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ProfileError("Profile 名称格式不正确")

    paths = _paths(home.resolve(), name)
    manifest = paths["manifest"]
    if manifest.is_symlink() or not manifest.is_file():
        raise ProfileError("Codex Profile 不存在或清单不安全")
    try:
        profile = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ProfileError("Codex Profile 不存在或清单已损坏") from exc
    if not isinstance(profile, dict) or str(profile.get("name") or "") != name:
        raise ProfileError("Codex Profile 清单与名称不匹配")

    codex_home = paths["codex_home"]
    if codex_home.is_symlink():
        raise ProfileError("Codex Profile 目录不安全，已拒绝删除")
    if codex_home.exists() and not codex_home.is_dir():
        raise ProfileError("Codex Profile 目录格式不正确")

    try:
        if codex_home.exists():
            shutil.rmtree(codex_home)
        wrapper = paths["wrapper"]
        if wrapper.exists() or wrapper.is_symlink():
            wrapper.unlink()
        # Remove the manifest last so an interrupted deletion remains visible
        # and can be retried instead of leaving an undiscoverable launcher.
        manifest.unlink()
    except OSError as exc:
        raise ProfileError(f"删除 Codex Profile 失败：{exc}") from exc

    return {"name": name, "deleted": True}


def list_profiles(*, home: Path) -> dict[str, Any]:
    migration = _migrate_legacy_profiles(home)
    metadata = home.resolve() / ".codex" / PROFILE_DIRECTORY_NAME
    local_auth = _local_auth_status(home)
    profiles: list[dict[str, Any]] = []
    try:
        manifests = sorted(metadata.glob("*.json"))
    except OSError:
        manifests = []
    for manifest in manifests:
        if manifest.is_symlink():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        name = str(data.get("name") or "") if isinstance(data, dict) else ""
        if not PROFILE_NAME_RE.fullmatch(name):
            continue
        expected = _paths(home.resolve(), name)
        if manifest != expected["manifest"]:
            continue
        auth_type = str(data.get("auth_type") or "api_key")
        setup_status = str(data.get("setup_status") or "ready")
        if setup_status not in SETUP_STATUSES:
            setup_status = "ready"
        key_ready = expected["secret"].is_file() and expected["secret"].stat().st_size > 0
        auth_ready = (
            not expected["auth"].is_symlink()
            and expected["auth"].is_file()
            and expected["auth"].stat().st_size > 0
        )
        credentials_ready = auth_ready if auth_type == "chatgpt" else key_ready
        profile = {
                **{key: value for key, value in data.items() if key != "api_key"},
                # Never trust persisted path fields as permission inputs.  They
                # are derived from the validated manifest filename and target
                # home on every listing, so a hand-edited manifest cannot point
                # a managed runtime at an unrelated Skill tree.
                "wrapper_path": str(expected["wrapper"]),
                "config_path": str(expected["config"]),
                "codex_home": str(expected["codex_home"]),
                "auth_type": auth_type,
                "setup_status": setup_status,
                "key_configured": key_ready,
                "auth_configured": auth_ready,
                "available": expected["wrapper"].is_file()
                and os.access(expected["wrapper"], os.X_OK)
                and expected["config"].is_file()
                and credentials_ready
                and setup_status == "ready",
            }
        if profile.get("api_provider") == "gemini":
            profile["supports_web_search"] = codex_gemini_gateway.supports_grounding(str(profile.get("model") or ""))
        if auth_type == "chatgpt" and profile.get("auth_source") == "local_cache":
            profile.update(
                _local_auth_sync_status(
                    home,
                    expected["auth"],
                    expected["auth_fingerprint"],
                    local_status=local_auth,
                )
            )
        profiles.append(profile)
    return {
        "codex_home": str(metadata),
        "local_auth": local_auth,
        "profiles": profiles,
        "migration": migration,
    }


def image_api_connection(payload: dict[str, Any], *, home: Path) -> dict[str, str]:
    """Private host bridge. Never expose this result through a public profile API."""
    name = str(payload.get("name") or "")
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ProfileError("Profile 名称无效")
    paths = _paths(home.resolve(), name)
    if any(paths[key].is_symlink() for key in ("metadata", "codex_home", "manifest", "secret")):
        raise ProfileError("Profile 凭据路径无效")
    profile = json.loads(paths["manifest"].read_text(encoding="utf-8"))
    if profile.get("auth_type") != "api_key" or profile.get("name") != name:
        raise ProfileError("生图 API 只能引用 API 类型 Profile")
    if profile.get("api_provider") == "gemini":
        raise ProfileError("Gemini Codex Profile 不提供生图 API 地址")
    if paths["secret"].stat().st_size > 4097:
        raise ProfileError("Profile 凭据格式无效")
    return {"base_url": _validate_base_url(profile.get("base_url")),
            "api_key": _validate_api_key(paths["secret"].read_text(encoding="utf-8").strip())}


def _gemini_key(payload, home):
    key = str(payload.get("api_key") or "").strip()
    if not key:
        name = str(payload.get("name") or "")
        if not PROFILE_NAME_RE.fullmatch(name):
            raise ProfileError("请先填写 Gemini API Key")
        paths = _paths(home.resolve(), name)
        for field in ("metadata", "codex_home", "manifest", "secret"):
            if paths[field].is_symlink():
                raise ProfileError("Gemini Profile 凭据路径无效")
        profile = json.loads(paths["manifest"].read_text(encoding="utf-8"))
        if profile.get("name") != name or profile.get("api_provider") != "gemini":
            raise ProfileError("该 Profile 未配置 Gemini API Key")
        if paths["secret"].stat().st_size > 4097:
            raise ProfileError("Gemini Profile 凭据格式无效")
        key = paths["secret"].read_text(encoding="utf-8").strip()
    return _validate_api_key(key)


def _google_opener():

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    return build_opener(NoRedirect())


def gemini_models(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    key = _gemini_key(payload, home)
    opener = _google_opener()
    models = {}
    query = {"pageSize": 100}
    for _ in range(10):
        request = Request(f"https://generativelanguage.googleapis.com/v1beta/models?{urlencode(query)}",
                          headers={"x-goog-api-key": key})
        try:
            with opener.open(request, timeout=8) as response:
                page = json.loads(response.read(2 * 1024 * 1024))
            if not isinstance(page, dict) or not isinstance(page.get("models", []), list):
                raise ValueError("invalid models response")
        except (OSError, ValueError) as exc:
            status = getattr(exc, "code", None)
            message = ("请检查 Gemini API Key 及项目权限" if status in {400, 401, 403}
                       else "请检查 Codex 环境是否能连接 Google")
            raise ProfileError(f"Gemini 模型列表加载失败。{message}") from exc
        for item in page.get("models", []):
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            model = item["name"].removeprefix("models/")
            methods = item.get("supportedGenerationMethods") or []
            if (not GEMINI_MODEL_ID_RE.fullmatch(model) or not isinstance(methods, list) or "generateContent" not in methods
                    or any(part in model.split("-") for part in ("image", "tts", "audio", "live", "embedding"))):
                continue
            limit = item.get("inputTokenLimit")
            models[model] = {"id": model, "display_name": item.get("displayName") or model,
                             "max_input_tokens": limit if type(limit) is int and 4096 <= limit <= 10_000_000 else None,
                             "supports_reasoning": bool(item.get("thinking"))}
        token = page.get("nextPageToken")
        if not token:
            return {"models": list(models.values())}
        if not isinstance(token, str):
            raise ProfileError("Gemini 模型列表返回了无效的分页数据")
        query["pageToken"] = token
    raise ProfileError("Gemini 模型列表分页超出限制")


_GEMINI_REPLY_TEXT_LIMIT = 1024 * 1024
_GEMINI_REPLY_MAX_IMAGES = 6
_GEMINI_REPLY_MAX_IMAGE_B64 = 2_200_000
_GEMINI_REPLY_MAX_TOTAL_IMAGE_B64 = 10 * 1024 * 1024
_GEMINI_REPLY_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp"})
_GEMINI_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")


def _gemini_image_parts(raw_images):
    if raw_images is None:
        return []
    if not isinstance(raw_images, list) or len(raw_images) > _GEMINI_REPLY_MAX_IMAGES:
        raise ProfileError("Gemini 回复图片参数无效")
    parts = []
    total_b64 = 0
    for item in raw_images:
        if not isinstance(item, dict):
            raise ProfileError("Gemini 回复图片参数无效")
        mime = str(item.get("mime_type") or "").strip().lower()
        data = str(item.get("data") or "").strip()
        label = str(item.get("label") or "").strip()
        if (mime not in _GEMINI_REPLY_IMAGE_MIMES
                or not data or len(data) > _GEMINI_REPLY_MAX_IMAGE_B64
                or not _GEMINI_BASE64_RE.fullmatch(data)):
            raise ProfileError("Gemini 回复图片参数无效")
        total_b64 += len(data)
        if total_b64 > _GEMINI_REPLY_MAX_TOTAL_IMAGE_B64:
            raise ProfileError("Gemini 回复图片总大小超限")
        if label:
            parts.append({"text": "[附图说明] " + label[:500]})
        parts.append({"inlineData": {"mimeType": mime, "data": data}})
    return parts


def gemini_reply(payload, *, home):
    name = str(payload.get("name") or "")
    if "api_key" in payload:
        key = _validate_api_key(payload["api_key"])
        model = str(payload.get("model") or "")
    else:
        key = _gemini_key({"name": name}, home)
        profile = json.loads(_paths(home.resolve(), name)["manifest"].read_text(encoding="utf-8"))
        model = profile.get("model", "")
    prompt = payload.get("prompt")
    if not GEMINI_MODEL_ID_RE.fullmatch(model) or not isinstance(prompt, str) or not 0 < len(prompt.encode()) <= _GEMINI_REPLY_TEXT_LIMIT:
        raise ProfileError("Gemini 回复请求无效")
    options = payload.get("options") or {}
    parts = [{"text": prompt}, *_gemini_image_parts(options.get("images"))]
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json"}}
    system_instruction = options.get("system_instruction")
    if system_instruction is not None:
        if (not isinstance(system_instruction, str)
                or len(system_instruction.encode()) + len(prompt.encode()) > _GEMINI_REPLY_TEXT_LIMIT):
            raise ProfileError("Gemini 回复请求无效")
        if system_instruction.strip():
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    generation = body["generationConfig"]
    level = options.get("thinking_level")
    if level in gemini_reply_options.THINKING_LEVELS.get(model, ()):
        generation["thinkingConfig"] = {"thinkingLevel": level.upper()}
    schema = options.get("response_schema")
    if options.get("grounding") and codex_gemini_gateway.supports_grounding(model):
        body["tools"] = [{"googleSearch": {}}]
        if schema:
            generation.pop("responseMimeType")
            generation["responseFormat"] = {"text": {"mimeType": "APPLICATION_JSON", "schema": schema}}
    elif schema:
        generation["responseJsonSchema"] = schema
    request = Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                      data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key})
    response_status = response_headers = None

    def failed(code, result=None):
        details = gemini_error_details(result, http_status=response_status,
            headers=response_headers, private=(key, prompt, system_instruction))
        return {"error_code": code, **({"diagnostics": details} if details else {})}

    try:
        with _google_opener().open(request, timeout=max(1, min(180, int(payload.get("timeout", 180)) - 3))) as response:
            response_status, response_headers = response.status, response.headers
            result = json.loads(response.read(1024 * 1024))
    except HTTPError as exc:
        response_status, response_headers = exc.code, exc.headers
        codes = {400: "invalid_request", 401: "unauthorized", 403: "permission_denied",
                 404: "model_not_found", 408: "timeout", 429: "rate_limited"}
        code = codes.get(exc.code, "upstream_error")
        error = None
        try:
            with exc:
                error = json.loads(exc.read(MAX_ERROR_BODY_BYTES))
            if exc.code == 400 and any(item.get("reason") in {"API_KEY_INVALID", "API_KEY_EXPIRED"}
                                      for item in error.get("error", {}).get("details", [])):
                code = "unauthorized"
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return failed(code, error)
    except TimeoutError:
        return {"error_code": "timeout"}
    except OSError:
        return {"error_code": "connection_error"}
    except ValueError:
        return failed("invalid_response")

    if not isinstance(result, dict):
        return failed("invalid_response")
    usage = result.get("usageMetadata")
    reply = {"usage": {name: value for name, value in usage.items() if type(value) is int and value >= 0}
             if isinstance(usage, dict) else {}, "grounding_enabled": "tools" in body}
    version, response_id = result.get("modelVersion"), result.get("responseId")
    if isinstance(version, str) and GEMINI_MODEL_ID_RE.fullmatch(version):
        reply["model"] = version
    if isinstance(response_id, str):
        reply["response_id"] = response_id[:200]
    try:
        candidate = result["candidates"][0]
        metadata = candidate.get("groundingMetadata") or {}
        queries = metadata.get("webSearchQueries")
        if isinstance(queries, list):
            reply["usage"]["google_search_queries"] = sum(isinstance(query, str) and bool(query) for query in queries)
        elif "tools" in body:
            reply["usage"]["google_search_queries"] = 0
        if candidate.get("finishReason") != "STOP":
            return {**reply, **failed("incomplete_response", result)}
        reply["text"] = "".join(part.get("text", "") for part in candidate["content"]["parts"] if not part.get("thought"))
    except (KeyError, IndexError, TypeError, AttributeError):
        reply.update(failed("invalid_response", result))
    return reply


def read_base_instructions(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    """Read only the selected managed profile's instruction sources; never auth files."""
    import tomllib
    name = str(payload.get("name") or "")
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ProfileError("Profile 名称无效")
    paths = _paths(home.resolve(), name)
    config_path = paths["config"]
    if not config_path.is_file():
        raise ProfileError("Profile 配置文件不存在")
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    selected = config.get("profile")
    if selected:
        config = {**config, **config.get("profiles", {}).get(selected, {})}
    model = str(payload.get("model") or config.get("model") or "")
    def read(path):
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ProfileError("指令来源文件过大")
        return path.read_text(encoding="utf-8")
    def resolve(value):
        path = Path(value).expanduser()
        return path if path.is_absolute() else config_path.parent / path
    source = config.get("model_instructions_file")
    extra = None
    if source:
        path = resolve(source)
        content = read(path)
        kind = "model_instructions_file"
    else:
        catalog = config.get("model_catalog_json")
        path = resolve(catalog) if catalog else paths["codex_home"] / "models_cache.json"
        if not path.is_file():
            raise ProfileError("此 Profile 尚无模型指令缓存，请先在 AI 中心刷新该 Profile 的模型列表")
        data = json.loads(read(path))
        model_data = _catalog_model(data, model)
        if not model_data:
            raise ProfileError("模型目录中没有当前模型的指令：" + model)
        messages = model_data.get("model_messages") or {}
        content = messages.get("instructions_template") or model_data.get("base_instructions")
        extra = messages.get("persistent_instructions")
        kind = "model_catalog" if catalog else "model_cache"
    if not isinstance(content, str) or not content.strip():
        raise ProfileError("当前模型未提供可读取的基础指令原文")
    editable = False
    if (
        kind == "model_catalog" and path == paths["catalog"] and not messages.get("instructions_template")
        and not any(candidate.is_symlink() for candidate in (path, paths["codex_home"], paths["manifest"]))
    ):
        try:
            manifest = json.loads(read(paths["manifest"]))
            editable = (
                manifest.get("name") == name
                and manifest.get("api_provider") == "gemini"
                and manifest.get("model") == model
            )
        except (OSError, ValueError, AttributeError):
            pass
    return {"available": True, "content": content, "profile_id": name, "model": model,
            "source": str(path), "source_kind": kind,
            "fingerprint": hashlib.sha256(content.encode()).hexdigest(),
            "modified_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
            "editable": editable,
            "persistent_instructions": extra if isinstance(extra, str) else None,
            "notice": "读取配置来源原文；模型缓存可能随 Codex 更新。真实线程可能保留创建时的版本。"}


def write_base_instructions(payload: dict[str, Any], *, home: Path) -> dict[str, Any]:
    name = _required(payload, "name", "Profile 名称", 48)
    content = _required(payload, "content", "Profile 默认指令", 100000)
    source = read_base_instructions({"name": name}, home=home)
    if not source["editable"]:
        raise ProfileError("此 Profile 的默认指令由其配置来源管理")
    if source["model"] != payload.get("model") or source["fingerprint"] != payload.get("fingerprint"):
        raise ProfileError("Profile 默认指令或模型已更新，请刷新后重试")
    catalog = Path(source["source"])
    data = json.loads(catalog.read_text(encoding="utf-8"))
    model = _catalog_model(data, source["model"])
    if not model or model.get("base_instructions") != source["content"]:
        raise ProfileError("Profile 默认指令或模型已更新，请刷新后重试")
    model["base_instructions"] = content
    _atomic_write(catalog, json.dumps(data, ensure_ascii=False, indent=2) + "\n", 0o600)
    return read_base_instructions({"name": name}, home=home)


def _request() -> dict[str, Any]:
    try:
        value = json.load(sys.stdin)
    except (ValueError, TypeError) as exc:
        raise ProfileError("请求体必须是 JSON 对象") from exc
    if not isinstance(value, dict):
        raise ProfileError("请求体必须是 JSON 对象")
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--action",
        choices=("list", "create", "update", "delete", "import-local-auth", "clear-auth",
                 "image-api-connection", "read-base-instructions", "write-base-instructions", "gemini-models", "gemini-reply"),
        required=True,
    )
    parser.add_argument("--home", help=argparse.SUPPRESS)
    options = parser.parse_args()
    home = Path(options.home).expanduser() if options.home else Path.home()
    try:
        if options.action == "list":
            result = list_profiles(home=home)
        elif options.action == "read-base-instructions":
            result = read_base_instructions(_request(), home=home)
        elif options.action == "image-api-connection":
            result = image_api_connection(_request(), home=home)
        elif options.action == "gemini-reply":
            result = gemini_reply(_request(), home=home)
        elif options.action == "gemini-models":
            result = gemini_models(_request(), home=home)
        else:
            # Every mutating action first reconciles legacy profile data.
            # This prevents a duplicate create from hiding an existing legacy
            # profile and makes migration independent of which screen opens first.
            _migrate_legacy_profiles(home)
            if options.action == "create":
                result = create_profile(_request(), home=home)
            elif options.action == "update":
                result = update_profile(_request(), home=home)
            elif options.action == "write-base-instructions":
                result = write_base_instructions(_request(), home=home)
            elif options.action == "import-local-auth":
                result = import_local_auth(_request(), home=home)
            elif options.action == "clear-auth":
                result = clear_profile_auth(_request(), home=home)
            else:
                result = delete_profile(_request(), home=home)
        print(json.dumps({"status": "success", "data": result}, ensure_ascii=False, separators=(",", ":")))
        return 0
    except (ProfileError, OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, separators=(",", ":")))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
