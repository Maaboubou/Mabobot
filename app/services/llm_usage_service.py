"""Durable LLM aggregates, independent of bounded request/response history.

Each request and its price snapshot is written atomically with aggregates.
Version 2 starts a new accounting period; old aggregates are discarded.
"""
from contextlib import contextmanager
from calendar import monthrange
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import sqlite3
import uuid
from decimal import Decimal
from app.services.llm_pricing import decimal

SUM_FIELDS = (
    "calls", "successes", "failures", "tokens", "token_calls", "estimated_calls",
    "input_tokens", "output_tokens", "input_calls", "output_calls", "cost_calls",
    "api_cost_calls", "subscription_cost_calls", "free_calls", "unknown_cost_calls",
    "duration_total", "duration_calls", "cached_tokens", "cache_input_tokens",
    "cache_calls", "cache_write_tokens", "reasoning_tokens",
    "google_search_queries", "google_search_observed_calls",
)

COST_FIELDS = ("costs", "api_costs", "subscription_costs")

_MODEL_PREFIXES = (
    "gemini/", "openai/", "deepseek/", "anthropic/", "vertex_ai/", "xai/",
    "local_codex/", "chatgpt_subscription/",
)


def normalize_model_name(model):
    """Strip single known provider routing prefixes so success/failure records merge."""
    text = str(model or "unknown").strip() or "unknown"
    lowered = text.lower()
    for prefix in _MODEL_PREFIXES:
        if lowered.startswith(prefix) and len(text) > len(prefix):
            return text[len(prefix):]
    return text


def number(value):
    try:
        result = float(value)
        return max(0, result) if math.isfinite(result) else 0
    except (TypeError, ValueError):
        return 0


def empty_metrics():
    return {**dict.fromkeys(SUM_FIELDS, 0), "costs": {}, "api_costs": {}, "subscription_costs": {},
            "models": {}, "cost_statuses": {}, "cost_sources": {}, "last_call": None}


def output_tokens_per_second(usage, duration):
    """Average output throughput over the full request, including waiting time."""
    usage = usage or {}
    output = usage.get("completion_tokens", usage.get("output_tokens"))
    try:
        output, seconds = float(output), float(duration)
        if math.isfinite(output) and output >= 0 and math.isfinite(seconds) and seconds > 0:
            speed = output / seconds
            return round(speed, 2) if math.isfinite(speed) else None
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def merge_metrics(target, source):
    for field in SUM_FIELDS:
        target[field] += number(source.get(field))
    for field in (*COST_FIELDS, "models", "cost_statuses", "cost_sources"):
        for key, value in source.get(field, {}).items():
            if field in COST_FIELDS:
                target[field][key] = str(Decimal(str(target[field].get(key, 0))) + Decimal(str(value)))
            elif field == "models":
                norm_key = normalize_model_name(key)
                target[field][norm_key] = target[field].get(norm_key, 0) + number(value)
            else:
                target[field][key] = target[field].get(key, 0) + number(value)
    latest = source.get("last_call")
    if latest and (not target["last_call"] or latest > target["last_call"]):
        target["last_call"] = latest
    return target


def compute_billing_cycle_window(billing_cycle_day: int, now: datetime | None = None):
    """Return local midnight boundaries and their timestamps, end exclusive."""
    if type(billing_cycle_day) is not int or not 1 <= billing_cycle_day <= 31:
        raise ValueError("billing_cycle_day must be an integer from 1 to 31")
    now = datetime.now() if now is None else now

    def boundary(month_offset):
        year, month = divmod(now.year * 12 + now.month - 1 + month_offset, 12)
        month += 1
        return datetime(year, month, min(billing_cycle_day, monthrange(year, month)[1]), tzinfo=now.tzinfo)

    current = boundary(0)
    start, end = (boundary(-1), current) if now < current else (current, boundary(1))
    return start, end, start.timestamp(), end.timestamp()


class LLMUsageService:
    def __init__(self, path, *, clock=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock or datetime.now
        self.run_id = uuid.uuid4().hex
        self.run_started_at = self.clock().isoformat()
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS usage_aggregate (
                bucket TEXT NOT NULL, subject TEXT NOT NULL, task TEXT NOT NULL,
                payload TEXT NOT NULL, PRIMARY KEY (bucket, subject, task))""")
            db.execute("""CREATE TABLE IF NOT EXISTS usage_subject (
                key TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS usage_run (
                id TEXT PRIMARY KEY, started_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS usage_request (
                id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, recorded_at TEXT NOT NULL,
                run_id TEXT NOT NULL, subject TEXT NOT NULL, task TEXT NOT NULL, payload TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS usage_request_scope ON usage_request(subject, task, recorded_at)")
            db.execute("CREATE INDEX IF NOT EXISTS usage_request_time ON usage_request(recorded_at)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_usage_request_task_recorded_at ON usage_request(task, recorded_at)")
            db.execute("CREATE INDEX IF NOT EXISTS usage_request_logical ON usage_request(subject, task, logical_id)")
            db.execute("BEGIN IMMEDIATE")
            if self._meta(db, "schema_version") != "2":
                # Explicit product reset: no old usage or unlabelled amounts survive.
                for table in ("usage_aggregate", "usage_subject", "usage_run", "usage_request", "usage_meta"):
                    db.execute(f"DELETE FROM {table}")
                self._set_meta(db, "schema_version", "2")
                self._set_meta(db, "initialized_at", self.run_started_at)
            self._migrate_reply_counts(db)
            self._migrate_cost_buckets(db)

    def _migrate_cost_buckets(self, db):
        """Backfill dual cost buckets and normalized model keys without changing total costs."""
        if self._meta(db, "cost_split_version") == "1":
            return
        rows = db.execute("SELECT bucket, subject, task, payload FROM usage_aggregate").fetchall()
        if rows:
            splits = {}
            for req_row in db.execute("SELECT recorded_at, run_id, subject, task, payload FROM usage_request"):
                try:
                    req = json.loads(req_row["payload"])
                except (TypeError, json.JSONDecodeError):
                    continue
                pricing = req.get("pricing") or {}
                status = pricing.get("status", "unknown")
                amount = decimal(pricing.get("amount"))
                currency = pricing.get("currency")
                model_key = normalize_model_name(req.get("model"))
                for bucket in ("total", f"day:{req_row['recorded_at'][:10]}", f"run:{req_row['run_id']}"):
                    entry = splits.setdefault((bucket, req_row["subject"], req_row["task"]), {
                        "api_costs": {}, "subscription_costs": {},
                        "api_cost_calls": 0, "subscription_cost_calls": 0,
                        "free_calls": 0, "unknown_cost_calls": 0,
                        "models": {},
                    })
                    entry["models"][model_key] = entry["models"].get(model_key, 0) + 1
                    if amount is not None and currency:
                        if status in {"estimated", "reported"}:
                            prev = Decimal(str(entry["api_costs"].get(currency, 0)))
                            entry["api_costs"][currency] = str(prev + amount)
                            entry["api_cost_calls"] += 1
                        elif status == "api_equivalent":
                            prev = Decimal(str(entry["subscription_costs"].get(currency, 0)))
                            entry["subscription_costs"][currency] = str(prev + amount)
                            entry["subscription_cost_calls"] += 1
                        elif status in {"free", "included"}:
                            entry["free_calls"] += 1
                    elif status in {"free", "included"}:
                        entry["free_calls"] += 1
                    else:
                        entry["unknown_cost_calls"] += 1
            for row in rows:
                payload = json.loads(row["payload"])
                split = splits.get((row["bucket"], row["subject"], row["task"]))
                if split:
                    payload.update(split)
                else:
                    payload.setdefault("api_costs", {})
                    payload.setdefault("subscription_costs", {})
                db.execute("UPDATE usage_aggregate SET payload=? WHERE bucket=? AND subject=? AND task=?",
                           (json.dumps(payload, ensure_ascii=False), row["bucket"], row["subject"], row["task"]))
        self._set_meta(db, "cost_split_version", "1")

    def _migrate_reply_counts(self, db):
        """Recount existing chat successes without changing usage or price history."""
        if self._meta(db, "reply_count_version") == "1":
            return
        counts = {}
        seen = set()
        for row in db.execute("SELECT * FROM usage_request WHERE task='assistant.chat' ORDER BY recorded_at, id"):
            payload = json.loads(row["payload"])
            key = (row["subject"], row["logical_id"])
            if not payload.get("success") or key in seen:
                continue
            seen.add(key)
            for bucket in ("total", f"day:{row['recorded_at'][:10]}", f"run:{row['run_id']}"):
                bucket_key = (bucket, row["subject"])
                counts[bucket_key] = counts.get(bucket_key, 0) + 1
        rows = db.execute("SELECT * FROM usage_aggregate WHERE task='assistant.chat'").fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            payload["successes"] = counts.get((row["bucket"], row["subject"]), 0)
            db.execute("UPDATE usage_aggregate SET payload=? WHERE bucket=? AND subject=? AND task=?",
                       (json.dumps(payload, ensure_ascii=False), row["bucket"], row["subject"], row["task"]))
        self._set_meta(db, "reply_count_version", "1")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=15000")
            db.execute("PRAGMA synchronous=NORMAL")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _meta(db, key):
        row = db.execute("SELECT value FROM usage_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _set_meta(db, key, value):
        db.execute("INSERT OR REPLACE INTO usage_meta VALUES (?, ?)", (key, value))

    @staticmethod
    def _put(db, bucket, subject, task, metrics):
        row = db.execute("SELECT payload FROM usage_aggregate WHERE bucket=? AND subject=? AND task=?", (bucket, subject, task)).fetchone()
        if row:
            combined = merge_metrics(empty_metrics(), json.loads(row[0]))
            metrics = merge_metrics(combined, metrics)
        db.execute("INSERT OR REPLACE INTO usage_aggregate VALUES (?, ?, ?, ?)", (bucket, subject, task, json.dumps(metrics, ensure_ascii=False)))

    def record(self, *, task, subject, model, success, usage=None, duration=None, cost=None, currency=None,
               pricing=None, raw=None, connection=None, request_id=None, logical_id=None, provider_request_id=None,
               recorded_at=None, scope="request", generation_timing=None, reply_turn_id=None):
        now = recorded_at or self.clock()
        request_id = request_id or uuid.uuid4().hex
        model = normalize_model_name(model)
        pricing = pricing or {"amount": str(cost) if cost is not None else None, "currency": currency,
                              "status": "estimated" if cost is not None else "unknown", "snapshot": {"source": "caller"}}
        metrics = empty_metrics()
        metrics.update(calls=1, successes=int(success), failures=int(not success), last_call=now.isoformat(), models={model: 1})
        usage = usage or {}
        if usage:
            input_value = usage.get("prompt_tokens", usage.get("input_tokens"))
            output_value = usage.get("completion_tokens", usage.get("output_tokens"))
            total = usage.get("total_tokens")
            if total is None and input_value is not None and output_value is not None:
                total = number(input_value) + number(output_value)
            if total is not None:
                metrics.update(tokens=number(total), token_calls=1, estimated_calls=int(bool(usage.get("estimated"))))
            if input_value is not None:
                metrics.update(input_tokens=number(input_value), input_calls=1)
            if output_value is not None:
                metrics.update(output_tokens=number(output_value), output_calls=1)
            cached = usage.get("cached_tokens")
            if cached is not None and usage.get("cache_data_available") is not False:
                cache_input = input_value
                if cache_input is None and usage.get("cache_miss_tokens") is not None:
                    cache_input = number(cached) + number(usage["cache_miss_tokens"])
                if cache_input is not None and number(cached) <= number(cache_input):
                    metrics.update(cached_tokens=number(cached), cache_input_tokens=number(cache_input), cache_calls=1)
        amount = decimal(pricing.get("amount"))
        currency = pricing.get("currency")
        price_status = pricing.get("status", "unknown")
        if amount is not None and currency:
            metrics.update(costs={currency: str(amount)}, cost_calls=1)
            if price_status in {"estimated", "reported"}:
                metrics.update(api_costs={currency: str(amount)}, api_cost_calls=1)
            elif price_status == "api_equivalent":
                metrics.update(subscription_costs={currency: str(amount)}, subscription_cost_calls=1)
            elif price_status in {"free", "included"}:
                metrics["free_calls"] = 1
        elif price_status in {"free", "included"}:
            metrics["free_calls"] = 1
        else:
            metrics["unknown_cost_calls"] = 1
        metrics["cost_statuses"] = {price_status: 1}
        metrics["cost_sources"] = {pricing.get("snapshot", {}).get("source", "none"): 1}
        metrics["cache_write_tokens"] = number(usage.get("cache_write_tokens"))
        metrics["reasoning_tokens"] = number(usage.get("reasoning_tokens"))
        if usage.get("google_search_queries") is not None:
            metrics.update(google_search_queries=number(usage["google_search_queries"]), google_search_observed_calls=1)
        payload = {"id": request_id, "logical_id": logical_id or request_id, "recorded_at": now.isoformat(),
                   "model": model, "connection": connection or {}, "success": bool(success), "usage": usage,
                   "raw_usage": raw or {}, "pricing": pricing, "duration": duration,
                   "provider_request_id": provider_request_id, "scope": scope,
                   "generation_timing": generation_timing}
        if reply_turn_id:
            payload["reply_turn_id"] = reply_turn_id
        if duration is not None:
            metrics.update(duration_total=number(duration), duration_calls=1)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if task == "assistant.chat" and success:
                previous = db.execute(
                    "SELECT payload FROM usage_request WHERE subject=? AND task=? AND logical_id=?",
                    (subject["key"], task, logical_id or request_id),
                )
                if any(json.loads(row[0]).get("success") for row in previous):
                    metrics["successes"] = 0
            inserted = db.execute("INSERT OR IGNORE INTO usage_request VALUES (?, ?, ?, ?, ?, ?, ?)",
                                  (request_id, logical_id or request_id, now.isoformat(), self.run_id,
                                   subject["key"], task, json.dumps(payload, ensure_ascii=False, allow_nan=False)))
            if not inserted.rowcount:
                return
            db.execute("INSERT OR REPLACE INTO usage_subject VALUES (?, ?, ?)", (subject["key"], subject["name"], subject["kind"]))
            self._set_meta(db, "active_run", self.run_id)
            self._set_meta(db, "run_started_at", self.run_started_at)
            for bucket in ("total", f"day:{now.date().isoformat()}", f"run:{self.run_id}"):
                self._put(db, bucket, subject["key"], task, metrics)
            db.execute("INSERT OR REPLACE INTO usage_run VALUES (?, ?, ?)",
                       (self.run_id, self.run_started_at, now.isoformat()))
            # Prune once a day, preserving other live writers' runtime buckets.
            today = now.date().isoformat()
            if self._meta(db, "pruned_day") != today:
                cutoff = (now.date() - timedelta(days=30)).isoformat()
                db.execute("DELETE FROM usage_aggregate WHERE bucket >= 'day:' AND bucket < ?", (f"day:{cutoff}",))
                db.execute("""DELETE FROM usage_aggregate WHERE bucket IN (
                    SELECT 'run:' || id FROM usage_run WHERE updated_at < ?)""", (cutoff,))
                db.execute("DELETE FROM usage_run WHERE updated_at < ?", (cutoff,))
                self._set_meta(db, "pruned_day", today)

    def summarize_task_window(self, task: str, start_ts: float, end_ts: float):
        """Sum durable requests and their stored prices within exact epoch bounds."""
        costs, usage, modalities = {}, {}, {"input_tokens_by_modality": {}, "output_tokens_by_modality": {}}
        calls = 0
        # Historical timestamps can be naive local times or carry UTC offsets.
        # Use the index for a coarse range, then compare exact timestamps.
        first = (datetime.fromtimestamp(start_ts) - timedelta(days=2)).date().isoformat()
        last = (datetime.fromtimestamp(end_ts) + timedelta(days=2)).date().isoformat()
        with self._connect() as db:
            rows = db.execute(
                "SELECT recorded_at, payload FROM usage_request WHERE task=? AND recorded_at>=? AND recorded_at<?",
                (task, first, last),
            )
            for recorded_at, serialized in rows:
                if not start_ts <= datetime.fromisoformat(recorded_at).timestamp() < end_ts:
                    continue
                calls += 1
                payload = json.loads(serialized)
                pricing = payload.get("pricing") or {}
                currency, amount = pricing.get("currency"), decimal(pricing.get("amount"))
                if currency and amount is not None:
                    costs[currency] = costs.get(currency, Decimal(0)) + amount
                tokens = payload.get("usage") or {}
                for name in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens", "video_output_tokens", "text_output_tokens"):
                    if name in tokens:
                        usage[name] = usage.get(name, 0) + int(number(tokens[name]))
                for name, totals in modalities.items():
                    for modality, count in (tokens.get(name) or {}).items():
                        totals[modality] = totals.get(modality, 0) + int(number(count))
        return {"calls": calls, "costs": costs, "spent_usd": costs.get("USD", Decimal(0)),
                "usage": {**usage, **modalities}}

    def query(self, *, period="today", view="task", subject=None, include_test=False):
        if period not in {"today", "7d", "30d", "session", "total"} or view not in {"task", "chat"}:
            raise ValueError("Unsupported usage view")
        now = self.clock()
        with self._connect() as db:
            # Keep metadata and aggregates in the same read snapshot.
            db.execute("BEGIN")
            meta = dict(db.execute("SELECT key, value FROM usage_meta"))
            params = []
            if period in {"today", "7d", "30d"}:
                days = {"today": 1, "7d": 7, "30d": 30}[period]
                start = (now.date() - timedelta(days=days - 1)).isoformat()
                where = "a.bucket BETWEEN ? AND ?"
                params = [f"day:{start}", f"day:{now.date().isoformat()}"]
            else:
                start = None
                where = "a.bucket = ?"
                params = ["total" if period == "total" else f"run:{meta.get('active_run', self.run_id)}"]
            if subject:
                where += " AND a.subject = ?"
                params.append(subject)
            elif not include_test:
                where += " AND s.kind != 'test'"
            records = db.execute(f"""SELECT a.subject, a.task, a.payload, s.name, s.kind
                FROM usage_aggregate a JOIN usage_subject s ON a.subject=s.key WHERE {where}""", params).fetchall()
            subject_row = db.execute("SELECT * FROM usage_subject WHERE key=?", (subject,)).fetchone() if subject else None
            earliest = db.execute("SELECT MIN(bucket) FROM usage_aggregate WHERE bucket LIKE 'day:%'").fetchone()[0]
            # Derive business outcomes from durable history, including old data.
            # Keep legacy aggregates unchanged: they also power billing charts.
            request_where, request_params = [], []
            if start:
                request_where.extend(["recorded_at >= ?", "recorded_at < ?"])
                request_params.extend([start, (now.date() + timedelta(days=1)).isoformat()])
            elif period == "session":
                request_where.append("run_id = ?")
                request_params.append(meta.get("active_run", self.run_id))
            if subject:
                request_where.append("subject = ?")
                request_params.append(subject)
            elif not include_test:
                request_where.append("subject NOT IN (SELECT key FROM usage_subject WHERE kind = 'test')")
            outcomes = db.execute(f"""SELECT subject, task,
                MAX(CASE WHEN json_extract(payload, '$.success') THEN 1 ELSE 0 END) AS succeeded,
                MAX(CASE WHEN json_extract(payload, '$.success') THEN 0 ELSE 1 END) AS had_failure
                FROM usage_request WHERE {' AND '.join(request_where) or '1=1'}
                GROUP BY subject, task, logical_id""", request_params).fetchall()
            request_rows = db.execute(
                f"SELECT subject, task, payload FROM usage_request WHERE {' AND '.join(request_where) or '1=1'}",
                request_params,
            ).fetchall()
        model_stats = {}
        reply_turns = {}
        for row in request_rows:
            try:
                req = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            model_name = normalize_model_name(req.get("model"))
            entry = model_stats.setdefault(model_name, {
                "model": model_name,
                "calls": 0,
                "failures": 0,
                "tokens": 0,
                "duration_total": 0.0,
                "duration_calls": 0,
                "costs": {},
                "api_costs": {},
                "subscription_costs": {},
            })
            entry["calls"] += 1
            if not req.get("success", True):
                entry["failures"] += 1
            usage = req.get("usage") or {}
            total_tokens = usage.get("total_tokens")
            if total_tokens is None:
                inp = usage.get("prompt_tokens", usage.get("input_tokens"))
                out = usage.get("completion_tokens", usage.get("output_tokens"))
                if inp is not None and out is not None:
                    total_tokens = number(inp) + number(out)
            if total_tokens is not None:
                entry["tokens"] += number(total_tokens)
            duration = req.get("duration")
            if duration is not None:
                entry["duration_total"] += float(number(duration))
                entry["duration_calls"] += 1
            pricing = req.get("pricing") or {}
            amount = decimal(pricing.get("amount"))
            currency = pricing.get("currency")
            price_status = pricing.get("status", "unknown")
            if amount is not None and currency:
                prev_cost = decimal(entry["costs"].get(currency))
                entry["costs"][currency] = float((prev_cost if prev_cost is not None else 0) + amount)
                if price_status in {"estimated", "reported"}:
                    prev_api = decimal(entry["api_costs"].get(currency))
                    entry["api_costs"][currency] = float((prev_api if prev_api is not None else 0) + amount)
                elif price_status == "api_equivalent":
                    prev_sub = decimal(entry["subscription_costs"].get(currency))
                    entry["subscription_costs"][currency] = float((prev_sub if prev_sub is not None else 0) + amount)
            if row["task"] in {"assistant.chat", "assistant.gemini_final_reply"}:
                turn_key = (row["subject"], req.get("reply_turn_id") or req.get("logical_id") or req.get("id"))
                turn = reply_turns.setdefault(turn_key, {"tasks": set(), "tokens": 0, "api_costs": {}, "subscription_costs": {}})
                turn["tasks"].add(row["task"])
                if total_tokens is not None:
                    turn["tokens"] += number(total_tokens)
                if amount is not None and currency:
                    if price_status in {"estimated", "reported"}:
                        prev_api = decimal(turn["api_costs"].get(currency))
                        turn["api_costs"][currency] = float((prev_api if prev_api is not None else 0) + amount)
                    elif price_status == "api_equivalent":
                        prev_sub = decimal(turn["subscription_costs"].get(currency))
                        turn["subscription_costs"][currency] = float((prev_sub if prev_sub is not None else 0) + amount)
        reply_summary = {
            "turns": len(reply_turns),
            "paired_turns": sum(
                1 for item in reply_turns.values()
                if "assistant.chat" in item["tasks"] and "assistant.gemini_final_reply" in item["tasks"]
            ),
            "tokens": sum(item["tokens"] for item in reply_turns.values()),
            "api_costs": {},
            "subscription_costs": {},
        }
        for item in reply_turns.values():
            for bucket in ("api_costs", "subscription_costs"):
                for curr, val in item[bucket].items():
                    reply_summary[bucket][curr] = round(reply_summary[bucket].get(curr, 0.0) + val, 10)
        model_breakdown = sorted(
            [
                {
                    "model": item["model"],
                    "calls": item["calls"],
                    "failures": item["failures"],
                    "tokens": item["tokens"],
                    "duration_avg": round(item["duration_total"] / item["duration_calls"], 2)
                    if item["duration_calls"] else None,
                    "costs": item["costs"],
                    "api_costs": item["api_costs"],
                    "subscription_costs": item["subscription_costs"],
                }
                for item in model_stats.values()
            ],
            key=lambda item: (-item["calls"], -item["tokens"], item["model"]),
        )
        totals = empty_metrics()
        groups = {}
        for record in records:
            metrics = json.loads(record["payload"])
            merge_metrics(totals, metrics)
            key = record["subject"] if view == "chat" else record["task"]
            if key not in groups:
                groups[key] = {"key": key, "name": record["name"] if view == "chat" else key,
                               "kind": record["kind"] if view == "chat" else "task", "metrics": empty_metrics()}
            merge_metrics(groups[key]["metrics"], metrics)
        for metrics in [totals, *(group["metrics"] for group in groups.values())]:
            metrics.update(tasks=0, task_successes=0, task_unresolved=0, task_recovered=0)
            for cost_field in COST_FIELDS:
                metrics[cost_field] = {key: float(value) for key, value in metrics[cost_field].items()}
        for outcome in outcomes:
            key = outcome["subject"] if view == "chat" else outcome["task"]
            for metrics in (totals, groups[key]["metrics"]):
                metrics["tasks"] += 1
                metrics["task_successes"] += outcome["succeeded"]
                metrics["task_unresolved"] += 1 - outcome["succeeded"]
                metrics["task_recovered"] += int(bool(outcome["succeeded"] and outcome["had_failure"]))
        return {
            "period": period, "view": view, "subject": dict(subject_row) if subject_row else None,
            "totals": totals, "rows": list(groups.values()),
            "model_breakdown": model_breakdown,
            "reply_summary": reply_summary,
            "metadata": {"chat_tracking_started_at": meta["initialized_at"],
                         "run_started_at": meta.get("run_started_at"),
                         "daily_available_from": max(
                             (now.date() - timedelta(days=30)).isoformat(),
                             min(meta["initialized_at"][:10], earliest[4:] if earliest else meta["initialized_at"][:10]),
                         ),
                         "range_start": start, "range_end": now.date().isoformat(),
                         "timezone": datetime.now().astimezone().tzname(), "updated_at": now.isoformat()},
        }

    def series(self, *, days=7, include_test=False):
        """Daily totals for the trailing window, oldest day first.

        Used by the dashboard sparklines; missing days are returned as zeroed
        metrics so the chart never has to guess bucket positions.
        """
        days = max(1, min(int(days), 30))
        now = self.clock()
        keys = [(now.date() - timedelta(days=offset)).isoformat() for offset in range(days - 1, -1, -1)]
        totals = {key: empty_metrics() for key in keys}
        with self._connect() as db:
            db.execute("BEGIN")
            if include_test:
                rows = db.execute(
                    "SELECT bucket, payload FROM usage_aggregate WHERE bucket LIKE 'day:%'"
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT a.bucket, a.payload FROM usage_aggregate a
                       JOIN usage_subject s ON a.subject = s.key
                       WHERE a.bucket LIKE 'day:%' AND s.kind != 'test'"""
                ).fetchall()
        wanted = set(keys)
        for row in rows:
            key = str(row["bucket"])[len("day:"):]
            if key not in wanted:
                continue
            try:
                merge_metrics(totals[key], json.loads(row["payload"]))
            except (TypeError, json.JSONDecodeError):
                continue
        return [{"date": key, **totals[key]} for key in keys]

    def requests(self, *, period="today", subject=None, task=None, limit=20, offset=0, include_test=False):
        if period not in {"today", "7d", "30d", "session", "total"}:
            raise ValueError("Unsupported usage period")
        where, params = [], []
        now = self.clock()
        with self._connect() as db:
            db.execute("BEGIN")
            if period in {"today", "7d", "30d"}:
                days = {"today": 1, "7d": 7, "30d": 30}[period]
                where += ["recorded_at >= ?", "recorded_at < ?"]
                params += [(now.date() - timedelta(days=days - 1)).isoformat(), (now.date() + timedelta(days=1)).isoformat()]
            elif period == "session":
                where.append("run_id = ?")
                params.append(self._meta(db, "active_run") or self.run_id)
            for name, value in (("subject", subject), ("task", task)):
                if value:
                    where.append(f"{name} = ?")
                    params.append(value)
            if not subject and not include_test:
                where.append("subject NOT IN (SELECT key FROM usage_subject WHERE kind = 'test')")
            sql = " AND ".join(where) or "1=1"
            total = db.execute(f"SELECT COUNT(*) FROM usage_request WHERE {sql}", params).fetchone()[0]
            scopes = db.execute(
                f"SELECT json_extract(payload, '$.scope') AS scope, COUNT(*) AS count FROM usage_request WHERE {sql} GROUP BY scope",
                params,
            ).fetchall()
            request_count = sum(row["count"] for row in scopes if row["scope"] == "request")
            unknown_count = sum(row["count"] for row in scopes if row["scope"] != "request")
            rows = db.execute(f"SELECT payload FROM usage_request WHERE {sql} ORDER BY recorded_at DESC, id DESC LIMIT ? OFFSET ?",
                              [*params, max(1, min(100, limit)), max(0, offset)]).fetchall()
        entries = [json.loads(row[0]) for row in rows]
        for entry in entries:
            connection = entry.get("connection") or {}
            if connection.get("provider") == "gemini" and connection.get("engine") == "codex":
                timing = entry.get("generation_timing") or {}
                entry["output_tokens_per_second"] = timing.get("generation_tokens_per_second")
            else:
                entry["output_tokens_per_second"] = output_tokens_per_second(entry.get("usage"), entry.get("duration"))
        return {"rows": entries, "total": total,
                "request_count": request_count, "summary_count": unknown_count,
                "request_count_exact": unknown_count == 0}
