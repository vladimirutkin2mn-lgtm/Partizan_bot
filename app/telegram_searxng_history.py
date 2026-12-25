"""Owner-only evidence for actual SearXNG attempts, separate from scheduling and budgets."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.telegram_discovery_stage_queue import searxng_diagnostics
from app.telegram_searxng_client import public_handle
from app.telegram_searxng_queries import permitted_phrases

HISTORY = "telegram_searxng_history"
ATTEMPTS = 32
WINDOW = timedelta(days=30)
_DECISIONS = ("RESERVED", "KNOWN", "RESTRICTED", "IN_RESERVE", "RESERVE_FULL")
_WITHOUT_URL = ("PRIVATE", "BOT", "SERVICE", "INVALID", "NOT_TELEGRAM", "NO_PUBLIC_LINK")
_DETAILS = {
    "ENGINE_BLOCKED": ("CAPTCHA", "DENIED"),
    "ENGINE_RATE_LIMITED": ("RATE_LIMIT",),
    "ENGINE_UNAVAILABLE": ("TIMEOUT", "OTHER"),
}


def _stamp(raw):
    try:
        stamp = datetime.fromisoformat(raw)
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def _page(raw, evidence, decisions):
    """Recheck canonical links and counts on read as well as when accepting a page."""
    count, rows, truncated = raw.get("result_count"), raw.get("rows"), raw.get("truncated")
    if (type(count) is not int or not 0 <= count <= 256 * 1024 or type(truncated) is not bool
            or not isinstance(rows, list) or len(rows) > 100 or (truncated and len(rows) != 100)):
        return {}
    clean, ranks, unique = [], set(), set()
    for row in rows:
        if not isinstance(row, dict):
            return {}
        rank, reason = row.get("rank"), row.get("reason")
        if type(rank) is not int or not 1 <= rank <= min(100, count):
            return {}
        ranks.add(rank)
        item = {"rank": rank}
        if reason not in _WITHOUT_URL:
            handle = public_handle(row.get("url"))
            if reason == "CANDIDATE" and decisions is not None:
                reason = decisions.get(handle)
            if reason not in (*_DECISIONS, "DUPLICATE", "LIMIT"):
                return {}
            if reason in _DECISIONS:
                if not handle or handle in unique:
                    return {}
                unique.add(handle)
            if handle:
                item["url"] = row["url"]
        item["reason"] = reason
        clean.append(item)
    if (len(unique) != evidence["found_count"] or (not truncated and len(ranks) != count)
            or sum(row["reason"] == "RESERVED" for row in clean) != evidence["reserved_count"]):
        return {}
    return {"result_count": count, "truncated": truncated, "rows": clean}


def _attempt(raw, context, now, phrases, *, decisions=None):
    evidence = searxng_diagnostics(raw)
    if (not evidence or not evidence["attempted"] or "query_kind" not in evidence
            or evidence["language"] not in context.languages or evidence["surface"] not in context.allowed):
        return None
    started, recorded = _stamp(raw.get("started_at")), _stamp(evidence["recorded_at"])
    if not started or not recorded or not now - WINDOW <= started <= recorded <= now:
        return None
    evidence["started_at"] = started.isoformat()
    key = evidence["language"], evidence["query_kind"], evidence["surface"]
    if key not in phrases:
        phrases[key] = permitted_phrases(context.product, context.segments, *key)
    # Never fill in a missing historical phrase from the rotation or echo arbitrary stored text.
    query = raw.get("query")
    if isinstance(query, str) and query in phrases[key]:
        evidence["query"] = query
    status = evidence["status"]
    code = raw.get("http_status")
    if type(code) is int and 100 <= code <= 599 and ("found_count" not in evidence or code == 200):
        evidence["http_status"] = code
    if raw.get("detail") in _DETAILS.get(status, ()):
        evidence["detail"] = raw["detail"]
    retry = _stamp(raw.get("service_retry_at"))
    if retry and retry > started and "found_count" not in evidence and not status.startswith("ENGINE_"):
        evidence["service_retry_at"] = retry.isoformat()
    if "found_count" in evidence:
        evidence.update(_page(raw, evidence, decisions))
    return evidence


def _binding(context):
    return {"project_id": context.project, "product_id": context.key, "scope": context.scope}


def _items(snapshot, context):
    if not isinstance(snapshot, dict) or any(snapshot.get(k) != v for k, v in _binding(context).items()):
        return []
    items = snapshot.get("attempts")
    return items[:ATTEMPTS] if isinstance(items, list) else []


def attempt_evidence(candidate, result, started, completed, plan, extra, decisions):
    """Validate a single response before routing it to its own journal."""
    raw = {**result, **extra, "started_at": started.isoformat(), "query": plan.query}
    return _attempt(raw, candidate, completed, {}, decisions=decisions)


def history_change(store, candidate, result, started, completed, plan, extra, decisions):
    """Return a single bounded snapshot change for the worker's existing result transaction."""
    entry = attempt_evidence(candidate, result, started, completed, plan, extra, decisions)
    if not entry:
        return None
    previous = store.get(HISTORY, candidate.key)
    records = [entry]
    for old in public_history(previous, candidate, completed) or []:
        if _stamp(old["started_at"]) < started:
            records.append(old)
    payload = {**_binding(candidate), "attempts": records[:ATTEMPTS]}
    return HISTORY, candidate.key, previous, payload


def public_history(snapshot, context, now):
    """Rebuild the owner view from allowlisted fields. Old aggregate counters stay aggregate."""
    phrases = {}
    return [
        entry for item in _items(snapshot, context)
        if (entry := _attempt(item, context, now, phrases))
    ] or None
