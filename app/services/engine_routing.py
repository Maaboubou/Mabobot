"""Offline, versioned engine configuration and immutable candidate resolution."""
from __future__ import annotations

import copy
from contextlib import nullcontext
from dataclasses import asdict
import json
import re
import time

from app.services.execution_contracts import ExecutionError, RouteCandidate, RouteSnapshot, canonical, digest

DEFAULT_CONFIG = {"default_engine": "codex", "defaults": {"codex": "", "opencode": ""},
                  "chats": {}, "profiles": {}, "routes": {}, "enabled": False}
MODEL_PARAMETERS = ("reasoning_effort", "temperature", "max_tokens", "response_format")
BACKGROUND_ENGINES = {"inherit", "codex", "opencode"}


def background_chat_engine(chat):
    engine = chat.get("engine", "inherit")
    return chat.get("background_engine", "inherit") if engine == "antigravity" else engine


class EngineConfigService:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS engine_config_versions (
                    revision INTEGER PRIMARY KEY AUTOINCREMENT,
                    config_json TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS engine_capabilities (
                    binding_key TEXT NOT NULL, capability TEXT NOT NULL,
                    status TEXT NOT NULL, evidence_json TEXT NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY(binding_key, capability)
                );
            """)

    def read(self, revision=None, *, db=None):
        with (self.store.connect() if db is None else nullcontext(db)) as connection:
            row = connection.execute("SELECT * FROM engine_config_versions " +
                ("WHERE revision=?" if revision else "ORDER BY revision DESC LIMIT 1"),
                (revision,) if revision else ()).fetchone()
            if row:
                config = json.loads(row["config_json"])
                self._restore_background_routes(connection, row["revision"], config)
                return row["revision"], config
        if revision:
            raise KeyError(revision)
        return 0, copy.deepcopy(DEFAULT_CONFIG)

    def save(self, config, *, expected_revision):
        self.validate(config)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            revision, previous = self.read(db=db)
            if revision != expected_revision:
                raise ExecutionError("configuration_conflict", "Configuration changed; refresh before saving")
            config = copy.deepcopy(config)
            for chat_id, chat in config["chats"].items():
                if chat.get("engine") == "antigravity":
                    if "background_engine" not in chat:
                        self._preserve_background_route(config, chat, previous["chats"].get(chat_id, {}))
                else:
                    chat.pop("background_engine", None)
            self._check_antigravity_profile_changes(db, previous, config)
            result = db.execute("INSERT INTO engine_config_versions(config_json,created) VALUES(?,?)", (canonical(config), time.time()))
            return result.lastrowid

    @staticmethod
    def _preserve_background_route(config, chat, previous):
        chat["background_engine"] = background_chat_engine(previous)
        for engine, profile_id in previous.get("profiles", {}).items():
            if engine in BACKGROUND_ENGINES and config["profiles"].get(profile_id, {}).get("engine") == engine:
                chat.setdefault("profiles", {}).setdefault(engine, profile_id)

    def _restore_background_routes(self, db, revision, config):
        # Earlier versions overwrote the chat's Profile map on owner selection.
        # Recover the binding from the closest prior non-owner selection.
        pending = {chat_id for chat_id, chat in config["chats"].items()
                   if chat.get("engine") == "antigravity" and "background_engine" not in chat}
        if not pending:
            return
        rows = db.execute("SELECT config_json FROM engine_config_versions WHERE revision<? ORDER BY revision DESC", (revision,))
        for row in rows:
            previous_chats = json.loads(row["config_json"])["chats"]
            for chat_id in tuple(pending):
                previous = previous_chats.get(chat_id, {})
                if previous.get("engine") == "antigravity" and "background_engine" not in previous:
                    continue
                self._preserve_background_route(config, config["chats"][chat_id], previous)
                pending.remove(chat_id)
            if not pending:
                break
        for chat_id in pending:
            self._preserve_background_route(config, config["chats"][chat_id], {})

    @staticmethod
    def _check_antigravity_profile_changes(db, previous, current):
        from app.services.antigravity_profiles import permissions_narrowed

        for name, old in previous["profiles"].items():
            if old["engine"] != "antigravity":
                continue
            new = current["profiles"].get(name, {})
            old_options = old.get("runtime_options", {})
            new_options = new.get("runtime_options", {})
            if new.get("engine") == "antigravity":
                owner_changed = (old_options.get("owner_chat_id"), old_options.get("owner_identity_ref", "")) != (
                    new_options.get("owner_chat_id"), new_options.get("owner_identity_ref", ""))
                old_workspace = old_options.get("workspace_generation")
                new_workspace = new_options.get("workspace_generation")
                if owner_changed and (not new_workspace or new_workspace == old_workspace
                                      or new["auth_ref"] == old["auth_ref"]):
                    raise ValueError("请通过 Antigravity Profile 编辑入口重新绑定工作区和本人身份")
                if not owner_changed and new["auth_ref"] == old["auth_ref"] and old_workspace != new_workspace:
                    raise ValueError("Antigravity 工作区绑定需与原账号授权一致")
            narrowed = permissions_narrowed(old_options, new_options)
            if new and narrowed and new_options.get("permission_revision") == old_options.get("permission_revision"):
                raise ValueError("请通过 Antigravity Profile 编辑入口收紧权限")
            if narrowed or old["auth_ref"] != new.get("auth_ref"):
                busy = db.execute("""SELECT 1 FROM engine_config_pins
                    WHERE engine='antigravity' AND profile_id=? AND released=0
                    UNION ALL SELECT 1 FROM engine_run_leases
                    WHERE engine='antigravity' AND profile_id=? AND released_at IS NULL LIMIT 1""",
                    (name, name)).fetchone()
                if busy:
                    raise ExecutionError("profile_in_use", "请先取消或完成该 Profile 的已有任务，并确认原生资源已释放")

    @staticmethod
    def validate(config):
        if not isinstance(config, dict) or set(config) != set(DEFAULT_CONFIG):
            raise ValueError("Invalid engine configuration fields")
        if config["default_engine"] not in {"codex", "opencode"} or not isinstance(config["enabled"], bool):
            raise ValueError("Invalid default engine")
        for profile_id, profile in config["profiles"].items():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", profile_id):
                raise ValueError("Invalid Profile ID")
            if profile.get("engine") not in {"codex", "opencode", "antigravity"}:
                raise ValueError("Invalid Profile engine")
            if profile.get("engine") == "codex" and profile.get("native_profile_id", profile_id) != profile_id:
                raise ValueError("Codex Profile IDs must preserve the existing native ID")
            allowed = {"engine", "generation", "account_key", "auth_ref", "model", "reasoning_effort",
                       "auth_binding_generation", "retiring", "revoked", "native_profile_id", "channel", "runtime_options", "connection"}
            if set(profile) - allowed or not all(profile.get(k) for k in ("generation", "account_key", "auth_ref", "model", "auth_binding_generation")):
                raise ValueError("Incomplete Profile or unsupported configuration field")
            if profile["engine"] == "antigravity":
                options = profile.get("runtime_options") or {}
                required = {"installation_ref", "usage_mode", "runtime", "version", "tier", "extra_credits", "extra_credits_setting"}
                optional = {"owner_chat_id", "owner_identity_ref", "history_tools", "browser_tools",
                            "native_browser_tools", "workspace_mode", "capability_manifest", "permission_revision",
                            "workspace_generation", "terminal_smoke_required"}
                if (not required <= set(options) <= required | optional
                        or options.get("usage_mode") != "owner_interactive" or options.get("extra_credits") is not False):
                    raise ValueError("Antigravity Profile requires a managed owner-interactive installation")
                owner_chat = options.get("owner_chat_id")
                owner_ref = options.get("owner_identity_ref", "")
                if (bool(owner_chat) != bool(owner_ref) or owner_chat is not None and (
                        type(owner_chat) is not int or owner_chat <= 0
                        or not isinstance(owner_ref, str) or not re.fullmatch(r"(?:wxid|contact):[^\s].*", owner_ref))):
                    raise ValueError("Antigravity Profile owner identity is invalid")
                host_grants = tuple(options.get(key, False) for key in ("history_tools", "browser_tools", "native_browser_tools"))
                if type(options.get("terminal_smoke_required", False)) is not bool:
                    raise ValueError("Invalid Antigravity terminal acceptance requirement")
                if any(type(value) is not bool for value in host_grants):
                    raise ValueError("Invalid Antigravity host tool settings")
                if options.get("workspace_mode", "read_write") not in ("read_only", "read_write"):
                    raise ValueError("Invalid Antigravity workspace mode")
                permission_revision = options.get("permission_revision")
                if "permission_revision" in options and (not isinstance(permission_revision, str)
                        or not re.fullmatch(r"[a-f0-9]{32}", permission_revision)):
                    raise ValueError("Invalid Antigravity permission revision")
                if "workspace_generation" in options and (not isinstance(options["workspace_generation"], str)
                        or not re.fullmatch(r"[a-f0-9]{32}", options["workspace_generation"])
                        or options["workspace_generation"] != profile["auth_binding_generation"]):
                    raise ValueError("Invalid Antigravity workspace binding")
                manifest = options.get("capability_manifest")
                if manifest is not None and (not isinstance(manifest, dict) or manifest.get("version") != 1
                                             or not isinstance(manifest.get("entries"), dict)
                                             or len(canonical(manifest).encode("utf-8")) > 16 * 1024):
                    raise ValueError("Invalid Antigravity capability manifest")
            if profile.get("connection"):
                from app.services.opencode_profile_config import validate_connection
                if profile["engine"] != "opencode":
                    raise ValueError("Custom connection belongs to OpenCode")
                validate_connection(profile["connection"])
        for engine, profile_id in config["defaults"].items():
            if engine not in {"codex", "opencode"}:
                raise ValueError("Invalid engine default")
            if profile_id and config["profiles"].get(profile_id, {}).get("engine") != engine:
                raise ValueError("Default Profile does not belong to the selected engine")
        for chat_id, chat in config["chats"].items():
            if chat.get("engine", "inherit") not in {"inherit", "codex", "opencode", "antigravity"}:
                raise ValueError("Invalid chat engine")
            if chat.get("background_engine", "inherit") not in BACKGROUND_ENGINES:
                raise ValueError("Invalid background chat engine")
            for engine, profile_id in chat.get("profiles", {}).items():
                profile = config["profiles"].get(profile_id, {})
                if profile_id and profile.get("engine") != engine:
                    raise ValueError("Chat Profile does not belong to selected engine")
                if engine == "antigravity":
                    owner_chat = profile.get("runtime_options", {}).get("owner_chat_id")
                    if (chat.get("engine") != engine or not re.fullmatch(r"wechat:[1-9][0-9]*", chat_id)
                            or owner_chat is not None and chat_id != f"wechat:{owner_chat}"):
                        raise ValueError("Antigravity Profile requires an eligible private owner chat")
            if chat.get("engine") == "antigravity" and not chat.get("profiles", {}).get("antigravity"):
                raise ValueError("Antigravity chat requires an explicit Profile")
        for route in config["routes"].values():
            if route.get("mode") not in {"legacy", "direct", "tools"}:
                raise ValueError("Invalid task processing mode")
            if "antigravity" in route.get("profiles", {}):
                from app.services.antigravity_profiles import PROFILE_PENDING
                raise ValueError(PROFILE_PENDING)
            if route.get("engine", "follow") not in {"follow", "codex", "opencode"}:
                raise ValueError("Invalid route engine policy")

    def record_capability(self, candidate, capability, status, evidence):
        # Called by a host verification probe, never from a browser-supplied bool.
        if status not in {"listed", "verified", "not_verified", "unsupported"}:
            raise ValueError("Unknown capability status")
        if status == "verified" and not evidence.get("adapter_version"):
            raise ValueError("Verified capability requires adapter evidence")
        key = self.capability_key(candidate)
        with self.store.connect() as db:
            db.execute("INSERT INTO engine_capabilities VALUES(?,?,?,?,?) ON CONFLICT(binding_key,capability) DO UPDATE SET status=excluded.status,evidence_json=excluded.evidence_json,updated=excluded.updated",
                (key, capability, status, canonical(evidence), time.time()))

    @staticmethod
    def capability_key(candidate):
        parameters = json.loads(candidate.parameters_json)
        for name in ("temperature", "max_tokens"):
            parameters.pop(name, None)
        return digest([candidate.engine, candidate.profile_id, candidate.generation, candidate.auth_ref,
                       candidate.model, canonical(parameters), candidate.channel])

    def capability(self, candidate, name):
        with self.store.connect() as db:
            row = db.execute("SELECT status,evidence_json FROM engine_capabilities WHERE binding_key=? AND capability=?", (self.capability_key(candidate), name)).fetchone()
        return {"status": row[0], "evidence": json.loads(row[1])} if row else {"status": "not_verified", "evidence": {}}

    def resolve(self, *, chat_id, component, task_type, models, mapping,
                tools=(), output_contract=None, image_policy=None, role_signature="", revision=None,
                engine_override="follow", profile_override=""):
        revision, config = self.read(revision)
        route = config["routes"].get(component + "." + task_type, {})
        mode = mapping.get("mode", "tools") if engine_override == "antigravity" else route.get("mode", mapping.get("mode", "legacy"))
        chat = config["chats"].get(str(chat_id), {})
        candidates = []
        fallback = mapping.get("fallbacks") or mapping.get("fallback") or []
        if isinstance(fallback, str):
            fallback = [fallback]
        card_ids = [mapping.get("primary"), *fallback]
        for card_id in dict.fromkeys(card_ids):
            card = models.get(card_id)
            if not card:
                raise ExecutionError("model_missing", f"Model card is missing: {card_id}")
            provider = card.get("provider") or card.get("custom_llm_provider") or ""
            if card.get("kind") == "subscription":
                engine = next((value for value in (engine_override, route.get("engine"), card.get("engine_policy"),
                              background_chat_engine(chat), config["default_engine"])
                              if value and value not in {"follow", "inherit"}), "codex")
            elif provider in {"local_codex", "local_codex_cli"} or "/api/codex/" in str(card.get("api_base", "")):
                engine = "codex"
            else:
                engine = "api"
            params = {k: copy.deepcopy(card[k]) for k in MODEL_PARAMETERS if k in card}
            if engine == "antigravity" and (component != "assistant" or task_type != "chat"
                    or engine_override != "antigravity" or not profile_override or len(card_ids) != 1
                    or mode != "tools"):
                from app.services.antigravity_profiles import PROFILE_PENDING
                raise ExecutionError("antigravity_pending", PROFILE_PENDING)
            if engine == "api":
                # Keep endpoint/key in the versioned model config, never the route snapshot.
                candidate = RouteCandidate(str(card_id), engine, "", digest(card), str(card["model"]),
                    str(card.get("account_key") or "api:" + str(card_id)), "model:" + str(card_id),
                    canonical(params), str(provider))
            else:
                profile_id = (profile_override or route.get("profiles", {}).get(engine) or
                    (card.get("codex_profile_id") if card.get("kind") != "subscription" else "") or
                    chat.get("profiles", {}).get(engine) or config["defaults"].get(engine))
                profile = config["profiles"].get(profile_id)
                if not profile or profile.get("engine") != engine or profile.get("retiring") or profile.get("revoked"):
                    raise ExecutionError("profile_unavailable", f"No available {engine} Profile for this route")
                runtime_options = profile.get("runtime_options", {})
                if engine == "opencode":
                    from app.services.opencode_profile_config import snapshot_options
                    runtime_options = snapshot_options(profile)
                if card.get('kind') == 'subscription' and (
                        card.get('execution_policy') == 'profile_generation'
                        or card.get('custom_llm_provider') == 'chatgpt_subscription'):
                    if profile.get('connection', {}).get('auth_type') == 'api_key':
                        raise ExecutionError('profile_unavailable', 'ChatGPT 订阅模型需要登录型 Profile，当前选中了 API Key Profile')
                    if card.get('execution_policy') == 'profile_generation':
                        runtime_options = {**runtime_options, 'subscription_model': True}
                candidate = RouteCandidate(str(card_id), engine, profile_id, str(profile["generation"]),
                    str(card["model"]), profile["account_key"], profile["auth_ref"], canonical(params),
                    str(profile.get("channel", "")),
                    capability_revision=runtime_options.get("installation_ref", "") if engine == "antigravity" else "",
                    profile_config_json=canonical(runtime_options))
            candidates.append(candidate)
        return RouteSnapshot(revision=str(revision), config_version=str(revision), mode=mode,
            candidates=tuple(candidates), max_attempts=min(int(route.get("max_attempts", len(candidates))), len(candidates)),
            tools=tuple(tools) if mode == "tools" else (), output_contract_json=canonical(output_contract or {}),
            image_policy_json=canonical(image_policy or {}), role_signature=role_signature)

    def check_candidate(self, candidate, mode):
        from app.services.engine_deployment import require_engine
        require_engine(candidate.engine)
        _, config = self.read()
        if candidate.engine != "api":
            profile = config["profiles"].get(candidate.profile_id)
            if not profile or profile.get("revoked"):
                raise ExecutionError("authorization_revoked", "Profile authorization was revoked")
            # Normal edits/retirement do not replace the snapshot's account.
            if profile["auth_ref"] != candidate.auth_ref:
                raise ExecutionError("account_changed", "Original account binding is no longer available")
        if candidate.engine == "antigravity":
            from app.services.antigravity_profiles import PROFILE_PENDING, released
            from app.services.antigravity_release import QUARANTINE_MESSAGE, current_state
            options = profile.get("runtime_options", {})
            frozen = json.loads(candidate.profile_config_json)
            state = current_state(self.store.path)
            if options.get("permission_revision") != frozen.get("permission_revision"):
                raise ExecutionError("authorization_revoked", "Antigravity Profile 权限已收紧，请重新提交任务")
            if candidate.capability_revision in state.quarantined:
                raise ExecutionError("antigravity_installation_blocked", QUARANTINE_MESSAGE)
            if (mode != "tools"
                    or options.get("workspace_generation") != frozen.get("workspace_generation")
                    or candidate.capability_revision != options.get("installation_ref")
                    or not released(candidate.capability_revision, state=state,
                                    require_terminal=options.get("terminal_smoke_required", False))):
                raise ExecutionError("antigravity_pending", PROFILE_PENDING)
            return
        capability = "strict_generation" if mode == "direct" else "tool_calling"
        if mode == 'direct' and json.loads(candidate.profile_config_json).get('subscription_model'):
            # Pinned adapters validate the selected model and outbound contract
            # on the actual request. A probe for another model/effort is not its authority.
            return
        if mode != "legacy" and self.capability(candidate, capability)["status"] != "verified":
            raise ExecutionError("capability_unavailable", f"{candidate.engine} {capability} is not verified for this Profile/model", retryable=True)

    def conversion_preview(self, model_id, models, mappings):
        card = models[model_id]
        references = []
        for component, routes in mappings.items():
            for name, mapping in routes.items():
                fallback = mapping.get("fallbacks") or mapping.get("fallback") or []
                if isinstance(fallback, str):
                    fallback = [fallback]
                if model_id in [mapping.get("primary"), *fallback]:
                    references.append({"component": component, "task": name, "route": copy.deepcopy(mapping)})
        return {"model_id": model_id, "model": card.get("model"), "parameters": {k: card[k] for k in MODEL_PARAMETERS if k in card},
                "references": references, "preserve_id": True, "old_provider": card.get("provider"),
                "changes": ["显式转换后可跟随任务引擎", "直接生成要求对应账号能力验证", "图片未知结果先核对，发送失败不重画"]}
