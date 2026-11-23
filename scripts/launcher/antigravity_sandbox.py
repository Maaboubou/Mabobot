"""Mount boundaries for the native runner. The WSL controller stays outside."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from antigravity_acp import ACPError
from antigravity_review import review_mount


PERSONAL_AUTH = "oauth-personal"
NAMESPACE_PYTHON = "/usr/bin/python3"
SYSTEM_CONFIGURATION = (
    "/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/hosts", "/etc/passwd", "/etc/group",
    "/etc/ssl", "/etc/ld.so.cache", "/etc/os-release", "/etc/localtime",
)


def _private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ACPError("sandbox_unavailable", "Antigravity native state must use an owned private directory")
    return path


def teamwork_scratch():
    return Path.home().resolve() / ".gemini/antigravity-cli/scratch/teamwork"


def require_bubblewrap():
    bwrap = Path("/usr/bin/bwrap")
    if not bwrap.is_file() or not os.access(bwrap, os.X_OK):
        raise ACPError("sandbox_unavailable", "Antigravity requires bubblewrap on its Linux target")
    return bwrap


def namespace_base():
    command = [str(require_bubblewrap()), "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
               "--die-with-parent", "--ro-bind", "/usr", "/usr", "--dev", "/dev", "--proc", "/proc",
               "--tmpfs", "/tmp", "--dir", "/etc", "--dir", "/run"]
    for name in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
        path = Path(name)
        if path.is_symlink():
            command.extend(("--symlink", os.readlink(path), name))
        elif path.is_dir():
            command.extend(("--ro-bind", name, name))
    for name in SYSTEM_CONFIGURATION:
        path = Path(name)
        if path.exists():
            command.extend(("--ro-bind", str(path.resolve()), name))
    return command


def _installation_key(binary, package, modules):
    if binary == package / "agy" and re.fullmatch(r"[a-f0-9]{64}", package.name):
        return package.name
    # Development and legacy configurations can supply a binary separately.
    fingerprint = hashlib.sha256()
    for path in (binary, *modules):
        with path.open("rb") as file:
            fingerprint.update(hashlib.file_digest(file, "sha256").digest())
    return fingerprint.hexdigest()


def namespace_command(argv, *, workspace, runtime, native_runtime, package, settings, read_only,
                      browser=None, agents_view=None, teamwork=False, teamwork_key=""):
    """Expose one workspace, its native sessions, and the existing native login."""
    command = namespace_base()
    home = Path.home().resolve()
    if any(path.is_relative_to("/mnt") for path in (home, package, Path(argv[0]), workspace, runtime)):
        raise ACPError("linux_filesystem_required", "Stage the Antigravity worker and binary on the Linux filesystem")
    account = home / ".gemini/antigravity-cli"
    if account.is_symlink() or account.parent.is_symlink() or not account.is_dir():
        raise ACPError("auth_required", "Antigravity requires a local native account directory")
    login = account / "antigravity-oauth-token"
    try:
        info = login.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("Native login file is not private")
    except (OSError, ValueError) as exc:
        raise ACPError("auth_required", "Run agy acp --login with the configured Linux user") from exc
    modules = sorted(path for path in package.glob("antigravity_*.py") if path.is_file() and not path.is_symlink())
    if package / "antigravity_worker.py" not in modules:
        raise ACPError("sandbox_unavailable", "Antigravity's fixed worker modules are unavailable")
    installation = _installation_key(Path(argv[0]), package, modules)
    native_state = _private_directory(workspace.parent / ".antigravity-native-state")
    installed_state = _private_directory(native_state / f"installation-{installation}")
    isolated_state = _private_directory(installed_state / workspace.name)
    # No flags bypass the native sandbox. The private settings file replaces
    # only what this ACP process sees. The real user's settings stay in place.
    managed = runtime / "settings.json"
    policy = {"auth": {"type": PERSONAL_AUTH}, "enableTerminalSandbox": True,
              "toolPermission": "proceed-in-sandbox", "useG1Credits": False}
    permissions = settings.get("permissions", {})
    denied = permissions.get("deny") if isinstance(permissions, dict) else None
    if isinstance(denied, list) and all(isinstance(rule, str) for rule in denied):
        policy["permissions"] = {"deny": denied}
    with managed.open("x", encoding="utf-8") as file:
        json.dump(policy, file)
    managed.chmod(0o400)

    # Mount individual runtime files even when development fixtures or other
    # directories happen to sit next to the worker package.
    for path in (Path(argv[0]), *modules):
        command.extend(("--ro-bind", str(path), str(path)))
    # The CLI terminal sandbox permits /tmp. Mount the callback files outside
    # that tree and expose only the sandbox-side name to the native runner.
    command.extend(("--bind", str(runtime), str(native_runtime)))
    command.extend(("--bind", str(isolated_state), str(account)))
    if teamwork:
        if teamwork_key:
            if not re.fullmatch(r"[a-f0-9]{32}", teamwork_key):
                raise ACPError("sandbox_unavailable", "Invalid Teamwork state binding")
            source = _private_directory(workspace.parent / ".antigravity-teamwork-state")
            documents = _private_directory(_private_directory(source / workspace.name) / teamwork_key)
        else:
            documents = _private_directory(runtime / "teamwork")
        command.extend(("--ro-bind" if read_only else "--bind", str(documents), str(teamwork_scratch())))
        command.extend(review_mount(package))
    command.extend(("--ro-bind", str(login), str(login)))
    command.extend(("--ro-bind", str(managed), str(account / "settings.json")))
    command.extend(("--ro-bind", str(managed), str(native_runtime / managed.name)))
    command.extend(("--ro-bind" if read_only else "--bind", str(workspace), str(workspace)))
    for name in (".agents", ".mabobot-input"):
        path = workspace / name
        if path.is_dir():
            source = agents_view if name == ".agents" and agents_view is not None else path
            command.extend(("--ro-bind", str(source), str(path)))
    if agents_view is not None:
        command.extend(("--ro-bind", str(agents_view), str(native_runtime / agents_view.name)))
    path = "/usr/bin:/bin"
    if browser:
        bundle, state, shims = browser
        shell_shims = native_runtime / shims.name
        command.extend(("--ro-bind", str(bundle), str(bundle), "--bind", str(state), str(state),
                        "--ro-bind", str(shims), str(shell_shims)))
        path = f"{shell_shims}:{path}"
    return [*command, "--unsetenv", "DBUS_SESSION_BUS_ADDRESS", "--unsetenv", "XDG_RUNTIME_DIR",
            "--setenv", "PATH", path, "--chdir", str(workspace), "--", *argv]
