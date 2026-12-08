"""启动阶段的网络环境修正。"""

from __future__ import annotations

import importlib
import os
import sys
import threading
from types import ModuleType
from typing import Iterable


LOCAL_BYPASS_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")

# LiteLLM 默认从该域名获取 model_prices_and_context_window.json。
# 只让这个静态成本表地址直连，其他外部请求仍沿用系统代理。
LITELLM_DIRECT_HOSTS = ("raw.githubusercontent.com",)
_litellm_lock = threading.Lock()
_litellm: ModuleType | None = None


def ensure_proxy_bypass(hosts: Iterable[str]) -> None:
    """把指定主机幂等加入大小写两套 NO_PROXY 环境变量。"""
    requested_hosts = [host.strip() for host in hosts if host and host.strip()]

    for key in ("NO_PROXY", "no_proxy"):
        existing = os.environ.get(key, "")
        parts = [part.strip() for part in existing.split(",") if part.strip()]
        known = {part.casefold() for part in parts}

        for host in requested_hosts:
            normalized = host.casefold()
            if normalized not in known:
                parts.append(host)
                known.add(normalized)

        os.environ[key] = ",".join(parts)


def configure_startup_network_environment() -> None:
    """配置 Web 启动所需的本机访问和 LiteLLM 成本表直连。"""
    ensure_proxy_bypass((*LOCAL_BYPASS_HOSTS, *LITELLM_DIRECT_HOSTS))


def get_litellm() -> ModuleType:
    """Publish LiteLLM only after its import and transport setup finish."""
    global _litellm
    module = _litellm
    if module is not None and module is sys.modules.get("litellm"):
        return module
    with _litellm_lock:
        if _litellm is None or _litellm is not sys.modules.get("litellm"):
            # The SDK selects its bundled or remote catalog from the environment.
            module = importlib.import_module("litellm")
            # Synchronous calls run in worker threads with short-lived event loops.
            module.disable_aiohttp_transport = True
            _litellm = module
        return _litellm


def start_litellm_warmup() -> threading.Thread:
    def warmup() -> None:
        try:
            get_litellm()
        except Exception:
            # A real request can retry the import and report its error normally.
            pass

    thread = threading.Thread(target=warmup, name="litellm-warmup", daemon=True)
    thread.start()
    return thread
