"""A read-only survey of one chat. Counts cover the matches, excerpts are leads."""

from collections import defaultdict
from datetime import datetime
import json
import time

from app.history.store import LOCAL_TZ, normalized_time, search_terms


def _spread(values, n):
    if n >= len(values):
        return values
    if n == 1:
        return values[len(values) // 2 : len(values) // 2 + 1]
    return [values[round(i * (len(values) - 1) / (n - 1))] for i in range(n)]


def _sample_days(days, limit):
    """Give quiet months a voice too. Allocate remaining slots to busy months."""
    months = defaultdict(list)
    for day in sorted(days):
        months[day[:7]].append(day)
    selected = _spread(list(months), limit)
    slots = dict.fromkeys(selected, 1)
    for _ in range(min(limit, len(days)) - len(selected)):
        month = max(selected, key=lambda m: len(months[m]) / slots[m])
        slots[month] += 1
    return [day for month in selected for day in _spread(months[month], slots[month])]


def _local(utc):
    return datetime.fromisoformat(utc).astimezone(LOCAL_TZ).isoformat(timespec="seconds")


def survey(
    store,
    chat,
    *,
    limit,
    sender="",
    display_name="",
    member_id=None,
    sender_id=None,
    start="",
    end="",
    query="",
    match="any",
):
    """Resolve identities, count and fetch evidence in the same SQLite snapshot."""
    if (
        not all(isinstance(v, str) for v in (sender, display_name, start, end))
        or max(len(sender), len(display_name)) > 160
    ):
        raise ValueError("invalid history filters")
    if match not in ("all", "any"):
        raise ValueError("invalid keyword match")
    terms = search_terms(query)
    clauses = ["chat=?", "deleted=0"]
    params = [chat]
    if start:
        clauses.append("occurred>=?")
        params.append(normalized_time(start))
    if end:
        clauses.append("occurred<?")
        params.append(normalized_time(end))
    if start and end and params[-2] >= params[-1]:
        raise ValueError("start must precede end")
    if terms:
        joiner = " AND " if match == "all" else " OR "
        clauses.append("(" + joiner.join("instr(lower(search_text),lower(?))>0" for _ in terms) + ")")
        params.extend(terms)

    with store.connection() as db:
        db.execute("BEGIN")
        attribution = {}
        if sender_id:
            clauses.append("sender_id=?")
            params.append(sender_id)
        elif display_name:
            clauses.append("sender=?")
            params.append(display_name.strip())
            attribution["identity_scope"] = (
                "Exact historical display name only; do not infer a unique identity."
            )
        elif member_id or sender:
            if member_id:
                member = store._member(db, chat, member_id)
                if member is None:
                    raise ValueError("member changed; repeat history.people")
            else:
                matches = store._resolve_members(db, chat, sender.strip())
                if len(matches) > 1:
                    return {
                        "status": "ambiguous_sender",
                        "coverage": "unknown",
                        "message": "Use history.people to distinguish members. To inspect only messages "
                        "signed with this exact name, use display_name instead of sender.",
                    }, []
                member = matches[0] if matches else None
            names = [member["current_name"], *member["aliases"]] if member else [sender.strip()]
            # A shared nickname is not sufficient evidence of authorship.
            shared = [name for name in names if len(store._resolve_members(db, chat, name)) > 1]
            if shared:
                names = [name for name in names if name not in shared]
                attribution["excluded_ambiguous_names"] = shared
                attribution["identity_scope"] = "Shared names excluded. Check separately using display_name."
                if not names:
                    return {"status": "ambiguous_sender", "coverage": "unknown", **attribution}, []
            clauses.append("sender IN (" + ",".join("?" for _ in names) + ")")
            params.extend(names)

        # Retain only one candidate per active day, never an entire chat in memory.
        sql = """SELECT seq, occurred, date(substr(occurred,1,19),'+8 hours') AS day,
                        kind, substr(content,1,120) AS excerpt FROM messages WHERE """
        deadline = time.monotonic() + 6
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        days, monthly = {}, defaultdict(int)
        first = last = None
        try:
            for seq, stamp, day, kind, excerpt in db.execute(sql + " AND ".join(clauses), params):
                first = min(first or stamp, stamp)
                last = max(last or stamp, stamp)
                monthly[day[:7]] += 1
                # Prefer conversational material over bare media placeholders and link dumps.
                prose = kind in ("text", "quote") and not excerpt.startswith(("[链接]", "http"))
                candidate = (prose, min(len(excerpt.strip()), 48), stamp, seq)
                if day not in days or candidate > days[day]:
                    days[day] = candidate
            totals = {
                **attribution,
                "matches": sum(monthly.values()),
                "active_days": len(days),
                "first_match": _local(first) if first else None,
                "last_match": _local(last) if last else None,
            }
            if not days:
                return {"status": "no_match", "coverage": "matching_records_only", **totals}, []
            months = sorted(monthly)
            if len(months) <= 24:
                totals["by_month"] = {m: monthly[m] for m in months}
            else:
                years = defaultdict(int)
                for month in months:
                    years[month[:4]] += monthly[month]
                totals["by_year"] = dict(years)
            ids = [days[day][-1] for day in _sample_days(days, limit)]
            selected = db.execute(
                "SELECT payload FROM messages WHERE chat=? AND deleted=0 AND seq IN ("
                + ",".join("?" for _ in ids)
                + ") ORDER BY occurred,seq",
                [chat, *ids],
            )
            return {
                "coverage": "matching_records_only",
                **totals,
                "sample": "At most one excerpt per selected active day, spread over months, favoring conversational text. "
                "Not a representative poll. Verify context with read and look for counterexamples.",
            }, [json.loads(row[0]) for row in selected]
        finally:
            db.set_progress_handler(None, 0)
