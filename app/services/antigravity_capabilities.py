"""Capability evidence scoped to one Antigravity installation and profile revision."""
from __future__ import annotations

from app.services.execution_contracts import digest


def _entry(supported, source):
    return {"status": "unverified" if supported is None else "supported" if supported else "unsupported",
            "source": source if supported is not None else None}


def probe_manifest(report):
    declarations = report.get("acp_declarations") or {}
    session = declarations.get("sessionCapabilities") or {}
    prompts = declarations.get("promptCapabilities") or {}
    options = report.get("config_options") or {}
    commands = report.get("commands") or []
    entries = {
        "session_new": _entry(True if report.get("authentication") == "native_session_ready" else None, "probe"),
        "session_close": _entry(True if report.get("close_confirmed") is True else None, "probe"),
        "session_load": _entry(declarations.get("loadSession"), "advertised"),
        "session_resume": _entry("resume" in session if declarations else None, "advertised"),
        "image_input": _entry(prompts.get("image"), "advertised"),
        "embedded_context": _entry(prompts.get("embeddedContext"), "advertised"),
        "model": _entry(True if options.get("model", {}).get("current") else None, "probe"),
        "effort": _entry(True if options.get("thought_level", {}).get("current") else None, "probe"),
        "mode": _entry(True if options.get("mode", {}).get("current") == "default" else None, "probe"),
        "native_commands": _entry(True if commands else None, "probe"),
        "teamwork_review_dependencies": _entry(report.get("teamwork_review_dependencies_installed"), "probe"),
        "host_file_callbacks": _entry(False, "advertised"),
        "host_terminal_callbacks": _entry(False, "advertised"),
    }
    for capability in ("text", "resource_link", "mcp", "permission", "form", "url", "url_completion", "steering",
                       "hook", "root_binding", "root_idle", "scope_reclaim", "file_boundary", "sandbox",
                       "native_background", "subagents", "native_browser", "native_image"):
        entries[capability] = _entry(None, None)
    if report.get("context_resume_verified"):
        entries["session_resume"] = _entry(True, "probe")
    if report.get("sandbox_verified"):
        entries["sandbox"] = _entry(True, "probe")
    if report.get("stop_reason") == "end_turn" and (report.get("root_stop") or {}).get("fullyIdle") is True:
        for capability in ("text", "hook", "root_binding", "root_idle"):
            entries[capability] = _entry(True, "probe")
    if report.get("scope_empty") is True:
        entries["scope_reclaim"] = _entry(True, "probe")
    tier = report.get("tier") or {}
    method = "oauth-personal" if report.get("ok") and report.get("auth_method") == "oauth-personal" else None
    return {"version": 1, "protocol": report.get("acp_version"), "client": "mabobot-stdlib-acp-v1",
            "agent_declarations": declarations, "authentication": {
                "method": method, "method_status": "supported" if method else "unverified",
                "method_source": "probe" if method else None, "advertised_method_ids": report.get("auth_method_ids", []),
                "session": entries["session_new"],
            }, "subscription": {"id": tier.get("id"),
                **_entry(True if tier.get("id") == "g1-pro-tier" and tier.get("source") == "acp_session_new" else None,
                         "probe"), "evidence": tier.get("source")},
            "commands": commands, "entries": entries}


def profile_revision(profile):
    options = profile["runtime_options"]
    return digest([options["installation_ref"], options["runtime"], "mabobot-stdlib-acp-v1",
                   profile["auth_ref"], profile["generation"]])


def _trace_evidence(store, name, profile):
    options = profile["runtime_options"]
    with store.connect() as db:
        leases = db.execute("""SELECT lease_id,phase FROM engine_run_leases WHERE engine='antigravity'
            AND profile_id=? AND generation=? AND auth_ref=? AND capability_revision=?
            AND phase IN ('completed','cancelled') ORDER BY updated_at DESC LIMIT 32""",
            (name, profile["generation"], profile["auth_ref"], options["installation_ref"])).fetchall()
        if not leases:
            return set()
        placeholders = ",".join("?" for _ in leases)
        lease_ids = [row["lease_id"] for row in leases]
        interactions = db.execute(f"""SELECT DISTINCT kind FROM engine_interactions
            WHERE lease_id IN ({placeholders}) AND state='consumed'""", lease_ids).fetchall()
        events = db.execute(f"""SELECT DISTINCT channel,kind,
            CASE WHEN channel='hook' AND kind='stop' THEN json_extract(summary_json,'$.fully_idle') END AS idle
            FROM engine_native_events WHERE lease_id IN ({placeholders}) AND kind IN
            ('text_output','artifact','call_finished','elicitation_completed','steer_returned','child_stop','stop')""",
            lease_ids).fetchall()
    verified = {"scope_reclaim"}
    if any(row["phase"] == "completed" for row in leases):
        verified.update(("hook", "root_binding", "root_idle"))
    verified.update(row["kind"] for row in interactions if row["kind"] in ("permission", "form", "url"))
    names = {("acp", "text_output"): "text", ("acp", "artifact"): "resource_link", ("mcp", "call_finished"): "mcp",
             ("acp", "elicitation_completed"): "url_completion", ("acp", "steer_returned"): "steering",
             ("hook", "child_stop"): "subagents"}
    for event in events:
        kind = (event["channel"], event["kind"])
        if kind in names:
            verified.add(names[kind])
        if kind == ("hook", "stop") and event["idle"] == 0:
            verified.add("native_background")
    return verified


def present_manifest(name, profile, store):
    saved = profile["runtime_options"].get("capability_manifest")
    if not saved or saved.get("revision") != profile_revision(profile):
        return None
    if store is None:
        return saved
    traced = {key: _entry(True, "trace") for key in _trace_evidence(store, name, profile)}
    return {**saved, "entries": {**saved["entries"], **traced}}
