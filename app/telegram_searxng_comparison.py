"""A single owner-dispatched Google observation paired to an existing private Bing page."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from app import telegram_search_ab as ab
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.database_advisory_lock import runtime_advisory_lock
from app.telegram_search_requests import SEARCH_LOCK
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, collection_limit
from app.telegram_searxng_client import SearxngClient, SearxngError, public_handle
from app.telegram_searxng_limits import PROJECT_GAP, apply_refusal, reserve_slot
from app.telegram_searxng_operator import (
    PAGES,
    RECEIPTS,
    RUN_ID,
    baseline_id,
    capture_allowed,
    comparison_key,
    private_attempts,
    validated_comparison,
)
from app.telegram_source_check import JOURNAL, _block, _context

BASELINE = re.compile("[0-9a-f]{24}")


def _public(state, reason=None, **counts):
    return {"state": state, "reason": reason, **counts}


def _numbers(entry):
    result = entry["google"]
    if result["status"] != "COMPLETED":
        return _public("FAILED", result["status"])
    bing = {public_handle(row.get("url")) for row in entry["rows"]} - {None}
    google = {public_handle(url) for url in result["links"]} - {None}
    return _public("COMPLETED", checked=len(result["links"]), found=len(google), extra=len(google - bing))


def _select(snapshot, ctx, now, baseline):
    entries = list(private_attempts(snapshot, ctx, now))
    matched = [row for row in entries if baseline_id(row, ctx) == baseline]
    return entries, matched[0] if len(matched) == 1 else None


def _live(store, ctx, now):
    if not get_settings().telegram_searxng_enabled:
        return "DISABLED"
    if _context(store) != ctx or not capture_allowed(store, ctx):
        return "STALE_SCOPE"
    if not ab.separate_probe_allowed(store, ctx.project, now):
        return "EXPERIMENT_ACTIVE"
    return _block(store, ctx, now)


async def compare(store, baseline, *, execute=False, run_id=None):
    if not BASELINE.fullmatch(baseline) or (execute and not RUN_ID.fullmatch(run_id or "")):
        raise ValueError("Invalid comparison selection")
    ctx = _context(store)
    if not ctx or not capture_allowed(store, ctx):
        return _public("BLOCKED", "SETUP_REQUIRED")
    if not execute:
        _, row = _select(store.get(PAGES, ctx.key), ctx, datetime.now(UTC), baseline)
        if row and "google" in row:
            return _numbers(row)
        if row and store.get(RECEIPTS, comparison_key(baseline)) is not None:
            return _public("FAILED", "UNKNOWN")
        return _public("NO_DATA")

    with runtime_advisory_lock(store, SEARCH_LOCK, ctx.key) as held:
        if not held:
            return _public("BLOCKED", "SEARCH_IN_PROGRESS")
        with runtime_advisory_lock(store, "searxng_worker_lock", "instance") as shared:
            if not shared:
                return _public("BLOCKED", "SEARCH_IN_PROGRESS")
            return await _locked(store, ctx, baseline, run_id)


async def _locked(store, ctx, baseline, run_id):
    now = datetime.now(UTC)
    if reason := _live(store, ctx, now):
        return _public("BLOCKED", reason)
    snapshot = store.get(PAGES, ctx.key)
    entries, row = _select(snapshot, ctx, now, baseline)
    if not row:
        return _public("BLOCKED", "NO_BASELINE")
    key = comparison_key(baseline)
    if "google" in row or store.get_many(RECEIPTS, [run_id, key]):
        return _public("REPLAYED", "ALREADY_CLAIMED")
    prior = store.get(SEARXNG_RUN, ctx.key)
    service = store.get(SEARXNG_SERVICE, "instance")
    if not prior or prior.get("scope") != ctx.scope:
        return _public("BLOCKED", "STALE_SCOPE")
    # A manual check can take its 15-minute hold and stop before it books the service.
    manual = (store.get(JOURNAL, ctx.key) or {}).get("limits", {}).get("SEARXNG")
    until = timestamp(manual)
    if manual is not None and not until:
        return _public("BLOCKED", "SETUP_REQUIRED")
    if limit := collection_limit(ctx, prior, service, now, engines=("google",)):
        return _public("SKIPPED", limit["reason"], retry_at=limit.get("retry_at"))

    if until and now < until:
        return _public("SKIPPED", "COOLDOWN", retry_at=until.isoformat())

    # Claim once, including on transport loss or process death. Keep the normal plan,
    # rotation, results, reservation and verification budgets intact.
    _, claimed = reserve_slot(service or {}, prior, now, engines=("google",))
    cooldown = {**prior, "next_attempt_at": (now + PROJECT_GAP).isoformat()}
    started = {"status": "UNKNOWN", "at": now.isoformat(), "run_id": run_id, "control": "NO_LR"}
    row["google"] = started
    pending = {**snapshot, "attempts": entries}
    if not store.replace_snapshots([
        (PAGES, ctx.key, snapshot, pending), (RECEIPTS, run_id, None, {"at": now.isoformat()}),
        (RECEIPTS, key, None, {"at": now.isoformat(), "run_id": run_id,
                               "release": get_settings().partizan_release_sha}),
        (SEARXNG_RUN, ctx.key, prior, cooldown), (SEARXNG_SERVICE, "instance", service, claimed),
    ]):
        return _public("BLOCKED", "ALREADY_CLAIMED")

    if _live(store, ctx, datetime.now(UTC)):
        return _public("FAILED", "UNKNOWN")
    result = dict(started)
    try:
        page = await SearxngClient().google_comparison(row["query"], row["language"])
        result.update(http_status=200, trace=page.google_trace)
        if page.rows:
            # Site queries have one decision per position. Previews are optional and private.
            previews = {item["rank"]: item for item in page.previews}
            result.update(
                links=[item.get("url") for item in page.rows],
                positions=[{**previews.get(item["rank"], {}), **item} for item in page.rows],
            )
        if page.truncated or any(item["reason"] == "LIMIT" for item in page.rows):
            result.update(status="TRUNCATED")
        elif not page.rows:
            # A consent wall or unknown markup can also yield HTTP 200 and zero results.
            result.update(status="NO_PARSED_RESULTS")
        else:
            result.update(status="COMPLETED")
    except SearxngError as exc:
        result.update(http_status=exc.http_status, trace=exc.google_trace)
        result["status"] = "UNKNOWN" if exc.status in ("TIMEOUT", "UNAVAILABLE") else exc.status
        if exc.detail == "CAPTCHA":
            result["status"] = "CAPTCHA"
        updated, _ = apply_refusal(claimed, "google", exc, datetime.now(UTC))
        if updated != claimed and not store.compare_and_swap(SEARXNG_SERVICE, "instance", claimed, updated):
            return _public("FAILED", "UNKNOWN")
    except Exception:
        return _public("FAILED", "UNKNOWN")

    if _live(store, ctx, datetime.now(UTC)):
        return _public("FAILED", "UNKNOWN")
    finished = {**row, "google": validated_comparison(result, row["started_at"], datetime.now(UTC))}
    saved = {**pending, "attempts": [finished if item is row else item for item in entries]}
    if not store.compare_and_swap(PAGES, ctx.key, pending, saved):
        return _public("FAILED", "UNKNOWN")
    return _numbers(finished)
