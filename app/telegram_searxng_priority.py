"""Durable operator intents. The recurring SearXNG worker owns dispatch, never a timer in Actions."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager

from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.database_advisory_lock import runtime_advisory_lock
from app.telegram_search_requests import SEARCH_LOCK, TelegramSearchRequests
from app.telegram_searxng_client import _MAX_HANDLES
from app.telegram_searxng_history import ATTEMPTS
from app.telegram_searxng_limits import ENGINES, PROJECT_GAP, SLOT, project_due, reserve_slot, service_due
from app.telegram_searxng_operator import PAGES, RECEIPTS, RUN_ID
from app.telegram_searxng_reserve import CAPACITY

QUEUE = "telegram_searxng_manual_queue"
GENERATION = "telegram_searxng_manual_generation"
WEB = "SEARXNG"


@contextmanager
def operator_lock(store, key):
    """Serialize journal writers. A scheduled Telegram refresh permits queueing only."""
    with runtime_advisory_lock(store, "searxng_operator_lock", key) as operator:
        if not operator:
            yield None
            return
        with runtime_advisory_lock(store, SEARCH_LOCK, key) as product:
            yield product


def scheduled_guard(store):
    # A manual submission may arrive while the scheduler already owns the global lock.
    # If it lands between reading the queue and claiming HTTP, invalidate that plan.
    current = store.get(GENERATION, "instance")
    return GENERATION, "instance", current, current or {}


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _binding(store, ctx, now):
    # Include grant renewal and access recovery even if the search audience did not change.
    settings = get_settings()
    access = TelegramSearchRequests(store)._scope(ctx.project, now)
    return _digest([ctx.scope, access.binding, settings.partizan_release_sha,
                    settings.workspace_llm_cost_operator_account_id, settings.workspace_llm_cost_project_id])


def authorized(store, ctx, job, now):
    return ctx is not None and ctx.scope == job["scope"] and _binding(store, ctx, now) == job["binding"]


def _stamp(job):
    return {"at": job["created"], "queued": _digest(job)}


def enqueue(store, ctx, now, run_id, source, due, *, key=WEB, code=None, receipt=None, changes=()):
    # One pending collection, or one Google intent per phrase/language across both modes.
    # Do not persist search text or take a quota slot before actual execution.
    job = {"id": run_id, "source": source, "key": key, "code": code, "scope": ctx.scope,
           "binding": _binding(store, ctx, now), "created": now.isoformat(), "retry_at": due}
    store.put_if_absent(GENERATION, "instance", {})
    generation = store.get(GENERATION, "instance")
    return store.replace_snapshots([
        (GENERATION, "instance", generation, {"last": run_id}),
        (QUEUE, key, None, job), (RECEIPTS, run_id, receipt, _stamp(job)), *changes,
    ])


def consume(job, now, *, cancelled=None):
    # Used in the SAME transaction as the provider claim and durable unknown outcome.
    receipt = {"at": now.isoformat()}
    if cancelled:
        receipt.update(cancelled=job["source"], scope=job["scope"], reason=cancelled,
                       selection=_digest(job["code"]))
    return [(QUEUE, job["key"], job, None), (RECEIPTS, job["id"], _stamp(job), receipt)]


def waiting(store, ctx, source, code):
    for job in pending_jobs(store):
        if (job["source"], job["code"], job["scope"]) == (source, code, ctx.scope):
            return {"state": "QUEUED", "reason": "COOLDOWN", "retry_at": job["retry_at"]}
    match = {"cancelled": source, "scope": ctx.scope, "selection": _digest(code)}
    if store.list_namespace(RECEIPTS, match=match):
        return {"state": "CANCELLED", "reason": None}
    return None


def _due(store, job, now, shared):
    from app.telegram_searxng import SEARXNG_RUN
    from app.telegram_source_check import JOURNAL

    engines = ENGINES if job["source"] == WEB else ("google",)
    state = store.get(SEARXNG_RUN, pilot._PRODUCT_ID) or {}
    journal = store.get(JOURNAL, pilot._PRODUCT_ID) or {}
    manual = timestamp(journal.get("limits", {}).get(WEB))
    return max(now, manual or now, project_due(state), service_due(shared, now, engines=engines))


def protected(store, now, shared, *, jobs=None):
    """Deadlines computed from current limits, not the estimate at submission."""
    pending = pending_jobs(store) if jobs is None else jobs
    return [(_due(store, job, now, shared), job["source"]) for job in pending]


def would_delay(store, windows, now, shared, key, state, *, engines=ENGINES):
    """Allow intervening work only if it leaves every earlier manual window intact."""
    if not windows:
        return False
    gap = PROJECT_GAP if key == pilot._PRODUCT_ID else SLOT
    if any(now + gap > due for due, _ in windows):
        return True
    if key == pilot._PRODUCT_ID and engines == ENGINES:
        # An ordinary search can fill the reserve or evict the selected Bing page
        # even when the time budget alone would allow it to run first.
        if state.get("reserve_size", 0) + _MAX_HANDLES >= CAPACITY:
            return True
        if any(source == "GOOGLE_COMPARE" for _, source in windows):
            pages = store.get(PAGES, key) or {}
            if len(pages.get("attempts", [])) >= ATTEMPTS:
                return True
    # A sixteenth request may make the only available engine ineligible for the next day.
    _, after = reserve_slot(shared, state, now, engines=engines)
    return any(service_due(after, now, engines=ENGINES if source == WEB else ("google",)) > due
               for due, source in windows)


def _cancel(store, job, now, reason):
    from app.telegram_source_check import queued_report_change

    changes = consume(job, now, cancelled=reason)
    if job["source"] == WEB:
        change = queued_report_change(store, job, now, reason=reason)
        if change:
            changes.append(change)
    store.replace_snapshots(changes)


def pending_jobs(store):
    for job in store.list_namespace(QUEUE):
        if (isinstance(job.get("id"), str) and RUN_ID.fullmatch(job["id"])
                and job.get("source") in (WEB, "GOOGLE_SEARCH", "GOOGLE_COMPARE")
                and isinstance(job.get("key"), str) and timestamp(job.get("created"))
                and store.get(RECEIPTS, job["id"]) == _stamp(job)
                and store.get(QUEUE, job["key"]) == job):
            yield job


async def dispatch(worker, now, *, fixed):
    """Under the global worker lock. Never re-enter the CLI or replay an ALL batch."""
    from app import telegram_searxng_comparison as probe
    from app import telegram_searxng_google as google
    from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE
    from app.telegram_source_check import _context, resume_web

    store = worker._store
    jobs = sorted(pending_jobs(store), key=lambda j: (j["created"], int(j["id"])))
    if not jobs:
        return None, []
    shared = store.get(SEARXNG_SERVICE, "instance") or {}
    with operator_lock(store, pilot._PRODUCT_ID) as held:
        if not held:
            return None, protected(store, now, shared, jobs=jobs)
        windows = []
        for job in jobs:
            if not worker.enabled:
                _cancel(store, job, now, "DISABLED")
                continue
            source = job["source"]
            ctx = google._bound(store) if source == "GOOGLE_SEARCH" else _context(store)
            if not authorized(store, ctx, job, now):
                _cancel(store, job, now, "STALE_SCOPE")
                continue
            reason = probe._live(store, ctx, now)
            if reason and reason != "SEARCH_IN_PROGRESS":
                _cancel(store, job, now, reason)
                continue
            due = _due(store, job, now, shared)
            if reason or due > now or would_delay(
                store, windows, now, shared, ctx.key, store.get(SEARXNG_RUN, ctx.key) or {},
                engines=ENGINES if source == WEB else ("google",),
            ):
                windows.append((due, source))
                continue
            if source == WEB:
                result = await resume_web(worker, ctx, job, now, fixed=fixed)
            elif source == "GOOGLE_SEARCH":
                result = await google._check(store, ctx, job["code"], job["id"], job=job, at=now)
            else:
                result = await probe._locked(store, ctx, job["code"], job["id"], job=job, at=now)
            if store.get(QUEUE, job["key"]) is None:
                # Even UNKNOWN consumed the request. Never try another provider in this turn.
                return {"status": result["state"], "attempted": True}, []
            if result.get("reason") == "RESERVE_FULL":
                # A call already in flight at acceptance may have filled it. Verification
                # remains independent and can free space. Do not block other projects.
                continue
            if result["state"] != "REPLAYED" and result.get("reason") in {
                "COOLDOWN", "SEARCH_IN_PROGRESS", "ALREADY_CLAIMED",
            }:
                windows.append((due, source))
            else:
                _cancel(store, job, now, result.get("reason") or "STALE_SCOPE")
        return None, windows
