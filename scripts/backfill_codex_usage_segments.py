"""Safe, dry-run-first backfill for historical Codex context_tier_unavailable rows.

Inspects ``data/llm_usage_v2.sqlite3`` for rows marked ``context_tier_unavailable``
and joins ``logical_id`` against ``data/codex_runtime.db`` (``codex_jobs.execution_run_id``
and ``codex_job_events`` ``token_usage`` events).

Because historical ``codex_job_events`` record per-step ``prompt_tokens`` without
per-segment ``cached_tokens``:
- Turns where ``max(segment.prompt_tokens) <= 272_000`` and segment prompt sums match
  the recorded turn prompt total stayed entirely within the standard pricing tier, so
  their exact ``api_equivalent`` cost can be recovered from the existing turn buckets.
- Turns where any segment exceeded 272,000 prompt tokens remain ``unknown``
  (``context_tier_unavailable``) to avoid guessing per-segment cache splits.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import llm_pricing  # noqa: E402

STANDARD_CONTEXT_LIMIT = 272_000


def _compute_standard_codex_pricing(model: str, raw_usage: dict, max_segment_prompt: int, segment_count: int) -> dict | None:
    normalized = llm_pricing.normalize_usage(raw_usage, "openai")
    if not normalized.get("valid_for_pricing"):
        return None
    # Pass max_segment_prompt (<= 272_000) to select standard tier rates, then
    # multiply by the turn's exact summed token buckets.
    snapshot = llm_pricing.pricing_snapshot(
        {},
        model,
        {**normalized, "prompt_tokens": max_segment_prompt},
        codex=True,
    )
    if not snapshot.get("currency") or not snapshot.get("rates"):
        return None
    amount = Decimal(0)
    for bucket in llm_pricing.BUCKETS:
        tokens = normalized.get(bucket, 0)
        rate = llm_pricing.decimal(snapshot["rates"].get(bucket))
        if tokens and rate is None:
            return None
        if tokens and rate is not None:
            amount += Decimal(tokens) * rate
    return {
        "amount": format(amount, "f"),
        "currency": snapshot["currency"],
        "status": "api_equivalent",
        "snapshot": {
            **snapshot,
            "tier": "standard",
            "backfilled_from": "codex_job_events",
            "segment_count": segment_count,
            "max_segment_prompt_tokens": max_segment_prompt,
        },
    }


def _recalculate_cost_fields(usage_db: sqlite3.Connection, affected_subjects_tasks: set[tuple[str, str]]) -> int:
    if not affected_subjects_tasks:
        return 0
    buckets: dict[tuple[str, str, str], dict] = {}
    for subject, task in affected_subjects_tasks:
        rows = usage_db.execute(
            "SELECT recorded_at, run_id, payload FROM usage_request WHERE subject=? AND task=?",
            (subject, task),
        ).fetchall()
        for row in rows:
            try:
                req = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            pricing = req.get("pricing") or {}
            status = pricing.get("status", "unknown")
            amount = llm_pricing.decimal(pricing.get("amount"))
            currency = pricing.get("currency")
            for bucket in ("total", f"day:{str(row['recorded_at'])[:10]}", f"run:{row['run_id']}"):
                entry = buckets.setdefault(
                    (bucket, subject, task),
                    {
                        "costs": {},
                        "cost_calls": 0,
                        "api_costs": {},
                        "api_cost_calls": 0,
                        "subscription_costs": {},
                        "subscription_cost_calls": 0,
                        "free_calls": 0,
                        "unknown_cost_calls": 0,
                    },
                )
                if amount is not None and currency:
                    prev_total = Decimal(str(entry["costs"].get(currency, 0)))
                    entry["costs"][currency] = str(prev_total + amount)
                    entry["cost_calls"] += 1
                    if status in {"estimated", "reported"}:
                        prev_api = Decimal(str(entry["api_costs"].get(currency, 0)))
                        entry["api_costs"][currency] = str(prev_api + amount)
                        entry["api_cost_calls"] += 1
                    elif status == "api_equivalent":
                        prev_sub = Decimal(str(entry["subscription_costs"].get(currency, 0)))
                        entry["subscription_costs"][currency] = str(prev_sub + amount)
                        entry["subscription_cost_calls"] += 1
                    elif status in {"free", "included"}:
                        entry["free_calls"] += 1
                elif status in {"free", "included"}:
                    entry["free_calls"] += 1
                else:
                    entry["unknown_cost_calls"] += 1

    updated = 0
    agg_rows = usage_db.execute("SELECT bucket, subject, task, payload FROM usage_aggregate").fetchall()
    for row in agg_rows:
        key = (row["bucket"], row["subject"], row["task"])
        if (row["subject"], row["task"]) not in affected_subjects_tasks:
            continue
        payload = json.loads(row["payload"])
        if key in buckets:
            payload.update(buckets[key])
            usage_db.execute(
                "UPDATE usage_aggregate SET payload=? WHERE bucket=? AND subject=? AND task=?",
                (json.dumps(payload, ensure_ascii=False), row["bucket"], row["subject"], row["task"]),
            )
            updated += 1
    return updated


def run_backfill(usage_db_path: Path, runtime_db_path: Path, *, apply: bool = False) -> dict:
    if not usage_db_path.exists():
        raise FileNotFoundError(f"Usage DB not found: {usage_db_path}")
    if not runtime_db_path.exists():
        raise FileNotFoundError(f"Runtime DB not found: {runtime_db_path}")

    runtime_conn = sqlite3.connect(f"file:{runtime_db_path}?mode=ro", uri=True)
    runtime_conn.row_factory = sqlite3.Row
    usage_conn = sqlite3.connect(
        str(usage_db_path) if apply else f"file:{usage_db_path}?mode=ro",
        uri=not apply,
    )
    usage_conn.row_factory = sqlite3.Row

    try:
        unavail_rows = usage_conn.execute(
            """SELECT id, logical_id, recorded_at, run_id, subject, task, payload
               FROM usage_request
               WHERE json_extract(payload, '$.pricing.reason') = 'context_tier_unavailable'
               ORDER BY recorded_at DESC, id DESC"""
        ).fetchall()

        jobs_by_run: dict[str, list[str]] = {}
        for job_row in runtime_conn.execute(
            "SELECT request_id, json_extract(job_json, '$.execution_run_id') AS run_id FROM codex_jobs WHERE json_extract(job_json, '$.execution_run_id') IS NOT NULL"
        ):
            jobs_by_run.setdefault(str(job_row["run_id"]), []).append(str(job_row["request_id"]))

        recoverable_updates: list[tuple[str, str, str, str]] = []
        recovered_amount_usd = Decimal(0)
        unrecoverable_long_context = 0
        unmatched_or_mismatch = 0

        for row in unavail_rows:
            payload = json.loads(row["payload"])
            logical_id = row["logical_id"] or ""
            req_ids = jobs_by_run.get(logical_id, [])
            if not req_ids:
                unmatched_or_mismatch += 1
                continue
            placeholders = ",".join("?" * len(req_ids))
            events = runtime_conn.execute(
                f"SELECT event_json FROM codex_job_events WHERE event_type = 'token_usage' AND request_id IN ({placeholders}) ORDER BY id",
                req_ids,
            ).fetchall()
            if not events:
                unmatched_or_mismatch += 1
                continue

            parsed_events = []
            for evt in events:
                try:
                    parsed_events.append(json.loads(evt["event_json"]))
                except (TypeError, json.JSONDecodeError):
                    pass
            raw_usage = payload.get("usage") or {}
            normalized = llm_pricing.normalize_usage(raw_usage, "openai")
            segment_prompts = [int(e.get("prompt_tokens") or 0) for e in parsed_events]
            if not segment_prompts or sum(segment_prompts) != int(normalized.get("prompt_tokens") or -1):
                unmatched_or_mismatch += 1
                continue

            max_seg_prompt = max(segment_prompts)
            if max_seg_prompt > STANDARD_CONTEXT_LIMIT:
                unrecoverable_long_context += 1
                continue

            model = str(payload.get("model") or "")
            new_pricing = _compute_standard_codex_pricing(model, raw_usage, max_seg_prompt, len(parsed_events))
            if new_pricing is None:
                unmatched_or_mismatch += 1
                continue

            if new_pricing["currency"] == "USD":
                recovered_amount_usd += Decimal(new_pricing["amount"])
            payload["pricing"] = new_pricing
            recoverable_updates.append((json.dumps(payload, ensure_ascii=False), row["id"], row["subject"], row["task"]))

        backup_path = None
        aggregates_updated = 0
        if apply and recoverable_updates:
            stamp = datetime.now().strftime("%Y%m%d%H%M%S")
            backup_path = usage_db_path.with_name(f"{usage_db_path.name}.bak-{stamp}")
            shutil.copy2(usage_db_path, backup_path)
            affected_pairs = {(subj, task) for _, _, subj, task in recoverable_updates}
            with usage_conn:
                for new_payload, req_id, _, _ in recoverable_updates:
                    usage_conn.execute("UPDATE usage_request SET payload=? WHERE id=?", (new_payload, req_id))
                aggregates_updated = _recalculate_cost_fields(usage_conn, affected_pairs)

        return {
            "mode": "apply" if apply else "dry_run",
            "usage_db": str(usage_db_path),
            "runtime_db": str(runtime_db_path),
            "total_context_tier_unavailable": len(unavail_rows),
            "matched_codex_jobs": len(unavail_rows) - unmatched_or_mismatch,
            "recoverable_standard_tier": len(recoverable_updates),
            "recovered_subscription_usd": str(round(recovered_amount_usd, 6)),
            "unrecoverable_long_context_without_segment_cache": unrecoverable_long_context,
            "unmatched_or_mismatch": unmatched_or_mismatch,
            "applied_requests": len(recoverable_updates) if apply else 0,
            "aggregates_updated": aggregates_updated,
            "backup_path": str(backup_path) if backup_path else None,
        }
    finally:
        runtime_conn.close()
        usage_conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill historical Codex context_tier_unavailable usage rows.")
    parser.add_argument("--usage-db", type=Path, default=ROOT / "data" / "llm_usage_v2.sqlite3")
    parser.add_argument("--runtime-db", type=Path, default=ROOT / "data" / "codex_runtime.db")
    parser.add_argument("--dry-run", action="store_false", dest="apply", help="Inspect only without modifying databases (default).")
    parser.add_argument("--apply", action="store_true", dest="apply", help="Backup usage DB and apply recoverable updates.")
    parser.set_defaults(apply=False)
    args = parser.parse_args()
    summary = run_backfill(args.usage_db.resolve(), args.runtime_db.resolve(), apply=args.apply)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
