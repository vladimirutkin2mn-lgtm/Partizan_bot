"""Operator-only Telegram diagnostics. Reading the last saved run is the default."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app import telegram_searxng_priority as priority
from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.runtime_store import get_runtime_store
from app.telegram_manual_sources import check_limit, check_source, source_context, web_fields
from app.telegram_search_requests import (
    REQUEST_INTERVAL,
    REQUEST_LIFETIME,
    TelegramSearchRequests,
)
from app.telegram_search_sources import SOURCES, Selection, SourceReport
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, _for_scope, _query
from app.telegram_searxng_operator import RECEIPTS, RUN_ID, read_attempts

JOURNAL = "telegram_operator_source_checks"
WINDOW = timedelta(days=30)
HISTORY_SIZE = 32
# Favour recommendations when eligible. Both Telegram searches spend the same slot.
ORDER = ("POSTS", "LINKS", "SIMILAR", "NATIVE", "TGSTAT", "SEARXNG")


def _result(source, state, reason=None):
    data = {"state": state, "source": source, "reports": []}
    if reason:
        data["reason"] = reason
    return data


def _context(store):
    settings = get_settings()
    owner = pilot.resolve_pilot_owner(store)
    if (
        owner is None
        or settings.workspace_llm_cost_operator_account_id not in (None, owner)
        or settings.workspace_llm_cost_project_id not in (None, UUID(pilot._PROJECT_ID))
    ):
        return None
    return source_context(store, pilot._PRODUCT_ID, pilot._PROJECT_ID)


def _block(store, ctx, now):
    requests = TelegramSearchRequests(store)
    project = UUID(ctx.project)
    view = requests.view(project, now=now)
    if view.reason in {"PAUSED", "INACTIVE", "SETUP_REQUIRED"}:
        return view.reason
    if not requests.discovery_allowed(project, UUID(ctx.key), now=now):
        return "INACTIVE"
    # Let an ordinary outstanding customer request take its turn first.
    if view.state in ("QUEUED", "RUNNING"):
        return "SEARCH_IN_PROGRESS"
    return None


def _history(snapshot, ctx, now):
    if snapshot.get("scope") != ctx.scope:
        return []
    return [
        run for run in snapshot.get("runs", [])[:HISTORY_SIZE]
        if (stamp := timestamp(run.get("started_at"))) and now - WINDOW <= stamp <= now
    ]


def _outcome(reports):
    states = {row["status"] for row in reports}
    if not states:
        return "NO_DATA"
    return next(iter(states)) if len(states) == 1 else "PARTIAL"


def _export(store, run, source, ctx, *, public):
    rows = [
        SourceReport.model_validate(row).export(ctx, public=public)
        for row in run["reports"] if source == "ALL" or row.get("source") == source
    ]
    state = _outcome(rows)
    if run.get("unfinished"):
        stale = timestamp(run["started_at"]) + REQUEST_LIFETIME <= datetime.now(UTC)
        state = ("PARTIAL" if rows else "FAILED") if stale else "IN_PROGRESS"
    stopped = run.get("stopped")
    if stopped not in {"PAUSED", "INACTIVE", "SETUP_REQUIRED", "SEARCH_IN_PROGRESS", "STALE_SCOPE"}:
        stopped = None
    if stopped and source == run["source"]:
        state = "BLOCKED"
    result = _result(source, state, stopped if state == "BLOCKED" else None)
    result["reports"] = rows
    if not public:
        result.update(request_id=run["request_id"], release=run["release"], started_at=run["started_at"])
        for row in rows:
            if row["source"] == "SEARXNG" and row["attempted"]:
                for attempt in read_attempts(store):
                    if attempt.get("run_id") == run["request_id"] and "results" in attempt:
                        row["results"] = attempt["results"]
                        break
    return result


def read_check(store, source: Selection, *, public=True, report_id=None):
    """No locks, writes, provider calls or implicit search on missing evidence."""
    if source not in (*SOURCES, "ALL"):
        raise ValueError("Unknown source")
    ctx = _context(store)
    if ctx is None:
        return _result(source, "BLOCKED", "SETUP_REQUIRED")
    saved = store.get(JOURNAL, ctx.key) or {}
    for run in _history(saved, ctx, datetime.now(UTC)):
        if report_id and run["request_id"] != report_id:
            continue
        # ALL describes one batch. Never stitch together six unrelated checks.
        if source == "ALL" and run["source"] != "ALL":
            continue
        if source != run["source"] and not any(row["source"] == source for row in run["reports"]):
            continue
        return _export(store, run, source, ctx, public=public)
    return _result(source, "NO_DATA")


def queued_report_change(store, job, now, *, reason=None, report=None):
    """Change only the web row in the original run. Never rerun the other five sources."""
    key = pilot._PRODUCT_ID
    saved = store.get(JOURNAL, key)
    if not saved or saved.get("scope") != job["scope"]:
        return None
    runs = list(saved["runs"])
    for i, run in enumerate(runs):
        if run["request_id"] != job["id"]:
            continue
        rows = list(run["reports"])
        if not rows or rows[-1]["source"] != "SEARXNG":
            return None
        if report is not None:
            if rows[-1]["reason"] != "UNKNOWN":
                return None
            rows[-1] = report
        else:
            if rows[-1]["status"] != "QUEUED":
                return None
            rows[-1] = {"source": "SEARXNG", "status": "FAILED", "recorded_at": now.isoformat(),
                        "attempted": False if reason else None, "reason": reason or "UNKNOWN"}
        runs[i] = {**run, "reports": rows}
        updated = {**saved, "runs": runs}
        if not reason and report is None:
            updated["limits"] = {**saved["limits"], "SEARXNG": (now + REQUEST_INTERVAL).isoformat()}
        return JOURNAL, key, saved, updated
    return None


async def resume_web(worker, ctx, job, now, *, fixed):
    store = worker._store
    limits = (store.get(JOURNAL, ctx.key) or {}).get("limits", {})
    if block := check_limit(store, ctx, "SEARXNG", limits, now):
        return {"state": "SKIPPED", **block}
    prior = store.get(SEARXNG_RUN, ctx.key)
    service = store.get(SEARXNG_SERVICE, "instance")
    state = _for_scope(ctx, prior, now)
    plan = _query(ctx, state)
    change = queued_report_change(store, job, now)
    if not change or not plan:
        return {"state": "BLOCKED", "reason": "NO_QUERY" if not plan else "STALE_SCOPE"}

    def guard(at):
        from app.telegram_searxng_comparison import _live

        return priority.authorized(store, ctx, job, at) and not _live(store, ctx, at)

    result = await worker._request(ctx, plan, prior, state, service, now if fixed else None, guard=guard,
                                   run_id=job["id"], changes=[change, *priority.consume(job, now)])
    if not result["attempted"]:
        return {"state": "BLOCKED", "reason": result["status"]}
    fields = web_fields(result)
    report = SourceReport.model_validate({"source": "SEARXNG", **fields}).export(ctx, public=False)
    change = queued_report_change(store, job, now, report=report)
    if not change or not store.replace_snapshots([change]):
        return {"state": "FAILED", "reason": "UNKNOWN"}
    return {"state": report["status"], "reason": report["reason"]}


def _web_block(store, ctx, now, block):
    from app.telegram_search_ab import separate_probe_allowed

    if not separate_probe_allowed(store, ctx.project, now):
        return {"reason": "EXPERIMENT_ACTIVE"}
    if store.get(priority.QUEUE, priority.WEB):
        return {"reason": "ALREADY_CLAIMED"}
    if block:
        return block
    shared = store.get(SEARXNG_SERVICE, "instance") or {}
    windows = priority.protected(store, now, shared)
    if priority.would_delay(store, windows, now, shared, ctx.key,
                            store.get(SEARXNG_RUN, ctx.key) or {}):
        return {"reason": "COOLDOWN", "retry_at": min(at for at, _ in windows)}
    return {}


async def execute_check(store, source: Selection, request_id: str, *, public=True):
    """Explicit dispatch only. Share source limits, never use the workspace request queue."""
    if source not in (*SOURCES, "ALL") or not RUN_ID.fullmatch(request_id):
        raise ValueError("Invalid source check")
    key = pilot._PRODUCT_ID
    with priority.operator_lock(store, key) as acquired:
        if acquired is None or (not acquired and source != "SEARXNG"):
            return _result(source, "BLOCKED", "SEARCH_IN_PROGRESS")
        ctx = _context(store)
        if not ctx:
            return _result(source, "BLOCKED", "SETUP_REQUIRED")
        at = datetime.now(UTC)
        if reason := _block(store, ctx, at):
            return _result(source, "BLOCKED", reason)
        # Claim the Actions run ID before any I/O. Reruns, including a retry of
        # an interrupted SSH command, cannot spend another slot.
        receipt = {"at": at.isoformat()}
        if not store.put_if_absent(RECEIPTS, request_id, receipt):
            return _result(source, "REPLAYED", "ALREADY_CLAIMED")
        previous = store.get(JOURNAL, key) or {}
        runs = _history(previous, ctx, at)
        # Only one ordinary web step can be waiting. Keep its original batch until dispatch.
        if len(runs) == HISTORY_SIZE:
            pending = store.get(priority.QUEUE, priority.WEB) or {}
            runs.pop(-2 if runs[-1]["request_id"] == pending.get("id") else -1)
        limits = dict(previous.get("limits", {}))
        run = {
            "source": source, "request_id": request_id, "release": get_settings().partizan_release_sha,
            "started_at": at.isoformat(), "reports": [], "unfinished": True,
        }

        def save():
            store.put(JOURNAL, key, {"scope": ctx.scope, "limits": dict(limits), "runs": [run.copy(), *runs]})

        def stop(reason):
            run.pop("unfinished", None)
            run["stopped"] = reason
            save()
            if reason == "STALE_SCOPE":
                return _result(source, "BLOCKED", reason)
            return _export(store, run, source, ctx, public=public)

        for item in (ORDER if source == "ALL" else (source,)):
            now = datetime.now(UTC)
            if _context(store) != ctx:
                return stop("STALE_SCOPE")
            if reason := _block(store, ctx, now):
                return stop(reason)
            block = check_limit(store, ctx, item, limits, now)
            if item == "SEARXNG":
                block = _web_block(store, ctx, now, block)
                if not acquired and not block:
                    block = {"reason": "COOLDOWN", "retry_at": now}
            if not block:
                limits[item] = (now + REQUEST_INTERVAL).isoformat()
                save()
            report = await check_source(store, ctx, item, now, block, run_id=request_id)
            if _context(store) != ctx:
                return stop("STALE_SCOPE")
            if item == "SEARXNG" and report.attempted is False and (
                report.reason == "COOLDOWN" or (not block and report.reason == "ALREADY_CLAIMED")
            ):
                # The web step is last. Save the complete batch with the intent. If the worker
                # already held the lock, undo only this run's unused 15-minute manual hold.
                limits.pop(item, None)
                if old := previous.get("limits", {}).get(item):
                    limits[item] = old
                due = (report.retry_at or now).isoformat()
                row = {"source": item, "status": "QUEUED", "reason": "COOLDOWN", "retry_at": due,
                       "attempted": False, "recorded_at": now.isoformat()}
                queued = {**run, "reports": [*run["reports"], row]}
                del queued["unfinished"]
                journal = {"scope": ctx.scope, "limits": limits, "runs": [queued, *runs]}
                change = (JOURNAL, key, store.get(JOURNAL, key), journal)
                if priority.enqueue(store, ctx, now, request_id, item, due,
                                    receipt=receipt, changes=[change]):
                    return _export(store, queued, source, ctx, public=public)
                return stop("SEARCH_IN_PROGRESS")
            run["reports"] = [*run["reports"], report.export(ctx, public=False)]
            save()
        del run["unfinished"]
        save()
        return _export(store, run, source, ctx, public=public)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--target", choices=["femdom"], required=True)
    parser.add_argument("--source", required=True,
                        choices=(*SOURCES, "ALL", "GOOGLE_COMPARE", "GOOGLE_SEARCH"))
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--google-query", help="One-use code from the private Google query list")
    parser.add_argument("--bing-attempt", help="Opaque key of one private Bing site search")
    parser.add_argument("--request-id", help="Unique Actions run ID for execution")
    parser.add_argument("--report-id", help="Read a specific previous run")
    parser.add_argument("--execute", action="store_true", help="Check sources and save discoveries")
    parser.add_argument("--public", action="store_true", help="Allowlisted anonymous counters only")
    args = parser.parse_args(argv)
    if (args.source == "GOOGLE_COMPARE") != (args.bing_attempt is not None) or (
        args.bing_attempt is not None
        and (args.report_id or not re.fullmatch("[a-f0-9]{24}", args.bing_attempt))
    ):
        parser.error("Choose a saved Bing attempt only for GOOGLE_COMPARE")
    if (args.source == "GOOGLE_SEARCH") != (args.google_query is not None) or (
        args.google_query is not None
        and (args.report_id is not None or not re.fullmatch("[a-f0-9]{24}", args.google_query))
    ):
        parser.error("Choose a private query code only for GOOGLE_SEARCH")
    if args.execute and (args.report_id or not RUN_ID.fullmatch(args.request_id or "")):
        parser.error("Execution requires a valid request ID and no report ID")
    try:
        # SSH only receives the structured response. Never relay arbitrary provider output to Actions.
        with redirect_stdout(sys.stderr):
            settings = get_settings()
            if (
                settings.app_env.strip().lower() not in {"prod", "production"}
                or settings.runtime_storage != "database"
                or not re.fullmatch("[0-9a-f]{40}", args.expected_release)
                or settings.partizan_release_sha != args.expected_release
            ):
                raise ValueError("Wrong deployment")
            store = get_runtime_store()
            if args.source == "GOOGLE_COMPARE":
                from app.telegram_searxng_comparison import compare

                response = asyncio.run(compare(store, args.bing_attempt, execute=args.execute,
                                               run_id=args.request_id))
            elif args.source == "GOOGLE_SEARCH":
                from app.telegram_searxng_google import search

                response = asyncio.run(search(store, args.google_query, execute=args.execute,
                                              run_id=args.request_id))
            elif args.execute:
                response = asyncio.run(execute_check(store, args.source, args.request_id, public=args.public))
            else:
                response = read_check(store, args.source, public=args.public, report_id=args.report_id)
        print(json.dumps(response, separators=(",", ":"), allow_nan=False))
    except Exception:
        print("Unable to verify the release or produce a safe report", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
