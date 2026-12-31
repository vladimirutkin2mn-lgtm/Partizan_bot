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

from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.database_advisory_lock import runtime_advisory_lock
from app.runtime_store import get_runtime_store
from app.telegram_manual_sources import check_limit, check_source, source_context
from app.telegram_search_requests import (
    REQUEST_INTERVAL,
    REQUEST_LIFETIME,
    SEARCH_LOCK,
    TelegramSearchRequests,
)
from app.telegram_search_sources import SOURCES, Selection, SourceReport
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


async def execute_check(store, source: Selection, request_id: str, *, public=True):
    """Explicit dispatch only. Share source limits, never use the workspace request queue."""
    if source not in (*SOURCES, "ALL") or not RUN_ID.fullmatch(request_id):
        raise ValueError("Invalid source check")
    key = pilot._PRODUCT_ID
    with runtime_advisory_lock(store, SEARCH_LOCK, key) as acquired:
        if not acquired:
            return _result(source, "BLOCKED", "SEARCH_IN_PROGRESS")
        ctx = _context(store)
        if not ctx:
            return _result(source, "BLOCKED", "SETUP_REQUIRED")
        at = datetime.now(UTC)
        if reason := _block(store, ctx, at):
            return _result(source, "BLOCKED", reason)
        # Claim the Actions run ID before any I/O. Reruns, including a retry of
        # an interrupted SSH command, cannot spend another slot.
        if not store.put_if_absent(RECEIPTS, request_id, {"at": at.isoformat()}):
            return _result(source, "REPLAYED", "ALREADY_CLAIMED")
        previous = store.get(JOURNAL, key) or {}
        runs = _history(previous, ctx, at)[:HISTORY_SIZE - 1]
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
            if not block:
                limits[item] = (now + REQUEST_INTERVAL).isoformat()
                save()
            report = await check_source(store, ctx, item, now, block, run_id=request_id)
            if _context(store) != ctx:
                return stop("STALE_SCOPE")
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
