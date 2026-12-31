"""Private, read-only review of the pilot's actual SearXNG results, outside Activity."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.runtime_store import RuntimeStateStore
from app.telegram_searxng_client import clean_google_trace, clean_trace, public_handle
from app.telegram_searxng_history import (
    ATTEMPTS,
    history_binding,
    scoped_attempts,
    validated_attempt,
)
from app.telegram_searxng_preview import rejected_preview, saved_preview

PAGES = "telegram_searxng_operator_pages"
RECEIPTS = "telegram_operator_source_receipts"
RUN_ID = re.compile("[1-9][0-9]{0,19}")
GOOGLE_URL_ISSUES = {
    "WRAPPER_URL": "Путь /url без домена с параметром url",
    "WRAPPER_Q": "Путь /url без домена с параметром q",
    "WRAPPER": "Путь /url без домена и однозначного параметра перехода",
    "HTTP_TELEGRAM": "Адрес Telegram использует HTTP вместо HTTPS",
    "HTTP": "Ссылка использует HTTP вместо HTTPS",
    "NO_SCHEME": "У адреса отсутствует схема",
    "SCHEME": "Схема адреса не поддерживается",
    "NO_HOST": "В адресе отсутствует домен",
    "AUTHORITY": "Недопустимый домен или формат сетевого адреса",
    "HANDLE": "Имя сообщества отсутствует или не соответствует формату Telegram",
    "PATH": "Неподдерживаемый путь Telegram или номер сообщения",
    "TOO_LONG": "Адрес длиннее 2048 символов",
    "CONTROL": "В адресе есть непечатаемые символы",
    "SEPARATOR": "В адресе есть пробел или обратная косая черта",
}


def _authorized(store, owner):
    """HTTP reads require the configured operator. Server checks use the reviewed pilot binding."""
    settings = get_settings()
    current = pilot.resolve_pilot_owner(store)
    if not current:
        return False
    operator = settings.workspace_llm_cost_operator_account_id
    project = settings.workspace_llm_cost_project_id
    if owner is not None and (current != owner or operator != owner or str(project) != pilot._PROJECT_ID):
        return False
    if operator not in (None, current) or project not in (None, UUID(pilot._PROJECT_ID)):
        return False
    projects = store.list_namespace(
        "customer_acquisition_projects", match={"product_id": pilot._PRODUCT_ID},
    )
    return (
        len(projects) == 1 and projects[0].get("id") == pilot._PROJECT_ID
        and not projects[0].get("archived_at") and projects[0].get("status") not in ("ARCHIVED", "DELETED")
    )


def capture_allowed(store, ctx):
    if ctx.key != pilot._PRODUCT_ID or ctx.project != pilot._PROJECT_ID:
        return False
    try:
        return _authorized(store, None)
    except Exception:
        # Optional evidence must not change the worker's scheduling or eligibility.
        return False


def operator_change(store, ctx, entry, previews, *, started, completed, scheduled, run_id,
                    bing_trace=None):
    """Include a scoped copy in the same transaction as the final link decisions."""
    if not entry or (not scheduled and not RUN_ID.fullmatch(run_id or "")):
        return None
    previous = store.get(PAGES, ctx.key)
    current = {**entry, "mode": "scheduled" if scheduled else "manual"}
    if entry["engine"] == "bing" and (trace := clean_trace(bing_trace)):
        current["bing_trace"] = trace
    if not scheduled:
        current["run_id"] = run_id
    if "rows" in entry and len(previews) == min(100, entry["result_count"]):
        current["previews"] = previews
    history = [
        old for old in private_attempts(previous, ctx, completed)
        if datetime.fromisoformat(old["started_at"]) < started
    ]
    # Discovery can remain enabled after private access was revoked while waiting for HTTP.
    if not capture_allowed(store, ctx):
        return None
    snapshot = {**history_binding(ctx), "attempts": [current, *history[:ATTEMPTS - 1]]}
    return PAGES, ctx.key, previous, snapshot


def _previews(raw, evidence):
    previews = raw.get("previews")
    if not isinstance(previews, list) or len(previews) != min(100, evidence["result_count"]):
        return None
    items = []
    for rank, row in enumerate(previews, 1):
        if not isinstance(row, dict) or type(row.get("rank")) is not int or row["rank"] != rank:
            return None
        items.append(saved_preview(row, rank))
    return items


def baseline_id(row, ctx):
    """An opaque selection, never a user-supplied query or moving history offset."""
    trace = row.get("bing_trace", {})
    if (row["engine"] != "bing" or row.get("http_status") != 200
            or trace.get("http_status", 200) != 200
            or "DIFFERENT" in (trace.get("input_q"), trace.get("request_q"))
            or not row.get("query", "").startswith("site:t.me") or "rows" not in row
            or row["truncated"] or any(r["reason"] == "LIMIT" for r in row["rows"])):
        return None
    fields = [ctx.scope, row["started_at"], row["query"], row["language"], row["rows"]]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:24]


def comparison_key(baseline):
    # Unlike a field in the rolling report, this claim survives a downgrade of the worker.
    return "google:" + baseline


def _google_positions(raw, links):
    """One decision per rank. Never associate a rejected URL with another hit's text."""
    positions = raw.get("positions")
    if not isinstance(positions, list) or len(positions) != len(links):
        return None
    clean = []
    seen = set()
    for rank, (item, url) in enumerate(zip(positions, links, strict=True), 1):
        if not isinstance(item, dict) or type(item.get("rank")) is not int or item["rank"] != rank:
            return None
        reason = item.get("reason")
        if reason == "LIMIT" and raw["status"] == "TRUNCATED":
            clean.append({"rank": rank, "reason": reason})
            continue
        if url:
            handle = public_handle(url)
            if reason != ("DUPLICATE" if handle in seen else "CANDIDATE"):
                return None
            seen.add(handle)
        elif reason not in ("PRIVATE", "BOT", "SERVICE", "INVALID", "NOT_TELEGRAM"):
            return None
        hit = {"rank": rank, "reason": reason}
        if reason == "INVALID":
            issue = item.get("url_issue")
            if isinstance(issue, str) and issue in GOOGLE_URL_ISSUES and "url" not in item:
                hit["url_issue"] = issue
                fields = {k: item.get(k) for k in ("title", "snippet", "shortened")}
                hit.update(rejected_preview(fields, rank))
            clean.append(hit)
            continue
        preview = saved_preview(item, rank)
        if (url and preview.get("url") == url) or (
            reason == "NOT_TELEGRAM" and not public_handle(preview.get("url"))
        ):
            hit.update(preview)
        clean.append(hit)
    return clean


def validated_comparison(raw, started, now):
    """Corrupt or partial receipts stay spent and can never disclose arbitrary text."""
    if not isinstance(raw, dict):
        return {"status": "UNKNOWN"}
    try:
        at = datetime.fromisoformat(raw.get("at"))
        if not datetime.fromisoformat(started) <= at <= now:
            return {"status": "UNKNOWN"}
    except (TypeError, ValueError, OverflowError):
        return {"status": "UNKNOWN"}
    run_id = raw.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        return {"status": "UNKNOWN"}
    result = {"status": "UNKNOWN", "at": at.isoformat(), "run_id": run_id}
    if raw.get("status") in (
        "CAPTCHA", "ENGINE_BLOCKED", "ENGINE_RATE_LIMITED", "ENGINE_UNAVAILABLE", "BLOCKED",
        "RATE_LIMITED", "INVALID_RESPONSE", "RESPONSE_TOO_LARGE", "TRUNCATED", "NO_PARSED_RESULTS",
    ):
        result["status"] = raw["status"]
    control = raw.get("control") == "NO_LR"
    if control:
        trace = clean_google_trace(raw.get("trace"))
        if not isinstance(raw.get("links"), list) or len(trace.get("origins", [])) != len(raw["links"]):
            trace.pop("origins", None)
        result.update(control="NO_LR", trace=trace)
        if type(raw.get("http_status")) is int and 100 <= raw["http_status"] <= 599:
            result["http_status"] = raw["http_status"]
    links = raw.get("links")
    if not (isinstance(links, list) and 0 < len(links) <= 100
            and all(url is None or public_handle(url) for url in links)):
        return result
    if control and raw.get("status") in ("COMPLETED", "UNVERIFIED", "TRUNCATED"):
        result.update(status=raw["status"], links=links)
        if (result["status"] == "COMPLETED" and not (
            result.get("http_status") == trace.get("http_status") == 200
            and trace.get("input_q") == trace.get("request_q") == "SAME"
            and trace.get("lr_present") is False
        )):
            result["status"] = "UNVERIFIED"
        if positions := _google_positions(raw, links):
            result["positions"] = positions
    elif raw.get("status") == "COMPLETED" and "control" not in raw:
        result.update(status="COMPLETED", links=links)  # Legacy pairs only kept public URLs by rank.
    return result


def private_attempts(snapshot, ctx, now):
    """Never forward unvalidated fields, even when retaining an older entry."""
    phrases = {}
    for raw in scoped_attempts(snapshot, ctx):
        entry = validated_attempt(raw, ctx, now, phrases)
        if not entry or raw.get("mode") not in ("manual", "scheduled"):
            continue
        entry["mode"] = raw["mode"]
        if entry["engine"] == "bing" and (trace := clean_trace(raw.get("bing_trace"))):
            entry["bing_trace"] = trace
        if entry["engine"] == "bing" and "google" in raw:
            entry["google"] = validated_comparison(raw["google"], entry["started_at"], now)
        if raw["mode"] == "manual":
            run_id = raw.get("run_id")
            if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
                continue
            entry["run_id"] = run_id
        if "rows" in entry and (previews := _previews(raw, entry)) is not None:
            entry["previews"] = previews
        yield entry


def read_attempts(store: RuntimeStateStore, *, owner: UUID | None = None) -> list[dict]:
    """No requests or writes. Rebuild each report from validated fields in the current scope."""
    from app.telegram_searxng import saved_context

    if not _authorized(store, owner):
        return []
    ctx = saved_context(store, pilot._PRODUCT_ID, pilot._PROJECT_ID)
    if not ctx:
        return []
    reports = []
    for entry in private_attempts(store.get(PAGES, ctx.key), ctx, datetime.now(UTC)):
        if key := baseline_id(entry, ctx):
            entry["baseline"] = key
        # A WEB result can cite several addresses, each with its own final decision.
        if "previews" in entry:
            decisions = defaultdict(list)
            for row in entry["rows"]:
                decisions[row["rank"]].append({k: v for k, v in row.items() if k != "rank"})
            entry["results"] = [
                {**item, "decisions": decisions[item["rank"]]} for item in entry.pop("previews")
            ]
        reports.append(entry)
    missing = {comparison_key(entry["baseline"]): entry for entry in reports
               if "baseline" in entry and "google" not in entry}
    if missing:
        for key in store.get_many(RECEIPTS, list(missing)):
            missing[key]["google"] = {"status": "UNKNOWN"}
    return reports
