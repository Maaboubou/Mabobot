"""mabowx - 纯 Python 开源的 Windows 微信 4.x UI 自动化库。"""

from importlib import import_module
from typing import Any

__version__ = "0.1.0"

_LAZY_ATTRIBUTES = {
    "WeChat": (".api.wechat", "WeChat"),
    "Chat": (".api.chat", "Chat"),
    "CardMessage": (".msgs.mtype", "CardMessage"),
    "LoginWnd": (".api.wechat", "LoginWnd"),
    "WxParam": (".param", "WxParam"),
    "WxResponse": (".param", "WxResponse"),
    "ClipboardBusyError": (".core.clipboard", "ClipboardBusyError"),
    "ClipboardSnapshotError": (".core.clipboard", "ClipboardSnapshotError"),
    "resolve_preserve_mode": (".core.clipboard", "resolve_preserve_mode"),
    "MediaIdentityError": (".msgs.identity", "MediaIdentityError"),
    "MediaFileMismatchError": (".msgs.identity", "MediaFileMismatchError"),
    "media_download_trace": (".msgs.media_diagnostics", "media_download_trace"),
    "cache_sent_gif": (".msgs.emoticon_files", "cache_sent_gif"),
    "EmergencyStopError": (".core.locks", "EmergencyStopError"),
    "trigger_emergency_stop": (".core.locks", "trigger_emergency_stop"),
    "clear_emergency_stop": (".core.locks", "clear_emergency_stop"),
    "is_emergency_stopped": (".core.locks", "is_emergency_stopped"),
    "emergency_stop_reason": (".core.locks", "emergency_stop_reason"),
    "check_emergency_stop": (".core.locks", "check_emergency_stop"),
    "interruptible_sleep": (".core.locks", "interruptible_sleep"),
    "background_ui_polling": (".core.locks", "background_ui_polling"),
    "reset_lock_wait_ms": (".core.locks", "reset_lock_wait_ms"),
    "last_lock_wait_ms": (".core.locks", "last_lock_wait_ms"),
    "set_avatar_capture_hooks": (".ui.chatbox", "set_avatar_capture_hooks"),
    "com_apartment": (".core.com", "com_apartment"),
    "CallbackRetry": (".listener", "CallbackRetry"),
}

# Keep the public export list in sync with the lazy import targets.
__all__ = [*_LAZY_ATTRIBUTES, "__version__"]

_LAZY_SUBMODULES = {
    "api",
    "core",
    "logger",
    "msgs",
    "param",
    "ui",
}


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRIBUTES.get(name)
    if target is not None:
        module_name, attribute_name = target
        value = getattr(import_module(module_name, __name__), attribute_name)
        globals()[name] = value
        return value

    if name in _LAZY_SUBMODULES:
        value = import_module(f".{name}", __name__)
        globals()[name] = value
        return value

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_ATTRIBUTES) | _LAZY_SUBMODULES)
