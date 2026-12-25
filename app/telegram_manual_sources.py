"""Isolated discovery checks, run only by the recurring worker under the product lock."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.schemas import ICPView, ProductProfileView
from app.telegram_manual_native import native_options, run_native, safe_native_query
from app.telegram_manual_saved import run_links, run_posts
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_search_requests import REQUEST_INTERVAL, REQUEST_NAMESPACE
from app.telegram_search_sources import SOURCES, SourceOption, SourceReport
from app.telegram_searxng import (
    SEARXNG_RUN,
    SEARXNG_SERVICE,
    SearxngExpansion,
    collection_limit,
    saved_context,
)
from app.telegram_searxng_history import HISTORY, public_history
from app.telegram_tgstat_catalog import (
    TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE,
    TGSTAT_CATALOG_RUN_NAMESPACE,
    TGStatCatalogExpansion,
    _category_for,
)

_LOG = logging.getLogger(__name__)


def source_context(store, key, project):
    """Reuse the same audience, language, mandate and account binding as the web journal."""
    try:
        return saved_context(store, key, project)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None


def _inputs(ctx):
    return ProductProfileView.model_validate(ctx.product), [ICPView.model_validate(s) for s in ctx.segments]


def _limit(store, ctx, source, now):
    if source == "POSTS":
        if "CHANNEL" not in ctx.allowed:
            return {"reason": "NO_CHANNELS"}
        if wait := research_flood_wait_until(store, now=now, clear_expired=False):
            return {"reason": "FLOOD_WAIT", "retry_at": wait}
    if source in ("NATIVE", "SIMILAR"):
        return native_options(store, ctx.key, now)[source]
    if source == "TGSTAT":
        if not get_settings().telegram_catalog_discovery_enabled:
            return {"reason": "DISABLED"}
        if not _category_for(*_inputs(ctx)):
            return {"reason": "NO_CATEGORY"}
        state = store.get(TGSTAT_CATALOG_RUN_NAMESPACE, ctx.key) or {}
        due = timestamp(state.get("next_attempt_at"))
        if due and due > now:
            return {"reason": "COOLDOWN", "retry_at": due}
        claim = store.get(TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE, f"{ctx.key}:{now.date().isoformat()}")
        if claim:
            tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            return {"reason": "COOLDOWN", "retry_at": tomorrow}
    if source == "SEARXNG":
        if not get_settings().telegram_searxng_enabled:
            return {"reason": "DISABLED"}
        return collection_limit(
            ctx, store.get(SEARXNG_RUN, ctx.key), store.get(SEARXNG_SERVICE, "instance"), now
        )
    return {}


def _option(store, ctx, source, limits, now):
    try:
        block = _limit(store, ctx, source, now)
        due = timestamp(limits.get(source))
        if (
            due
            and due > now
            and (not block or (block.get("retry_at") and due > timestamp(block["retry_at"])))
        ):
            block = {"reason": "COOLDOWN", "retry_at": due}
        return SourceOption(source=source, can_request=not block, **block)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return SourceOption(source=source, can_request=False, reason="SETUP_REQUIRED")


def _reports(store, ctx, saved, now):
    for source in SOURCES:
        try:
            raw = saved.get(source)
            if not raw or raw.get("source") != source:
                continue
            report = SourceReport.model_validate(raw)
            if not now - timedelta(days=30) <= report.recorded_at <= now:
                continue
            report.query = safe_native_query(report.query) if source == "NATIVE" else None
            if source == "SEARXNG" and report.attempted:
                # Only the exact validated journal entry can establish the phrase and raw result count.
                history = public_history(store.get(HISTORY, ctx.key), ctx, now) or []
                for item in history:
                    if (
                        timestamp(item["recorded_at"]) == report.recorded_at
                        and item["status"] == report.reason
                    ):
                        report.query, report.checked = item.get("query"), item.get("result_count")
                        break
            yield report
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue


def describe_sources(store, scope, row, view, now):
    ctx = source_context(store, scope.product, scope.binding["project_id"])
    busy = view.reason == "SEARCH_IN_PROGRESS"
    if not ctx or busy:
        reason = "SEARCH_IN_PROGRESS" if busy else "SETUP_REQUIRED"
        view.options = [SourceOption(source=s, can_request=False, reason=reason) for s in (*SOURCES, "ALL")]
    else:
        limits = row.get("source_limits", {})
        options = [_option(store, ctx, s, limits, now) for s in SOURCES]
        if any(o.can_request for o in options):
            combined = SourceOption(source="ALL", can_request=True)
        else:
            first = min((o for o in options if o.retry_at), key=lambda o: o.retry_at, default=options[0])
            combined = first.model_copy(update={"source": "ALL"})
        view.options = [*options, combined]
    if ctx and scope.matches(row) and row.get("source_scope") == ctx.scope:
        reports = _reports(store, ctx, row.get("source_reports", {}), now)
        view.reports = sorted(reports, key=lambda r: r.recorded_at, reverse=True)


async def _catalog(store, ctx):
    # No audience_scope proof for paid discovery. Still use the normal daily claim and provider wait.
    result = await TGStatCatalogExpansion(
        store,
        enabled=get_settings().telegram_catalog_discovery_enabled,
    ).replenish(*_inputs(ctx), confirmed_count=None, surface_gaps=ctx.allowed)
    reason = result["status"]
    state = store.get(TGSTAT_CATALOG_RUN_NAMESPACE, ctx.key) or {}
    if reason in ("NO_CATEGORY", "DISABLED", "NOT_DUE", "ALREADY_CLAIMED"):
        return {
            "status": "SKIPPED",
            "reason": reason,
            "attempted": False,
            "retry_at": state.get("next_attempt_at"),
        }
    success = reason in ("STAGED_UNVERIFIED", "NO_NEW_COMMUNITIES")
    return {
        "status": "COMPLETED" if success else "FAILED",
        "reason": reason,
        "attempted": True,
        "retry_at": state.get("next_attempt_at"),
        "category": state.get("category"),
        "surface": {"channels": "CHANNEL", "chats": "GROUP"}.get(state.get("surface")),
        "found": state.get("found_count") if success else None,
        "added": result["staged_count"] if success else None,
    }


async def _web(store, ctx):
    result = await SearxngExpansion(store, enabled=get_settings().telegram_searxng_enabled).collect_manual(
        ctx
    )
    attempted = result["attempted"]
    return {
        "status": "COMPLETED" if "found_count" in result else "FAILED" if attempted else "SKIPPED",
        "reason": result["status"],
        "attempted": attempted,
        "retry_at": result.get("next_attempt_at"),
        "recorded_at": result.get("recorded_at") or datetime.now(UTC),
        "found": result.get("found_count"),
        "added": result.get("reserved_count"),
        **{k: result[k] for k in ("engine", "language", "surface") if attempted and k in result},
    }


async def _execute(store, ctx, source, now):
    if source == "LINKS":
        return run_links(store, UUID(ctx.key))
    if source == "TGSTAT":
        return await _catalog(store, ctx)
    if source == "SEARXNG":
        return await _web(store, ctx)
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=store)
    product, icps = _inputs(ctx)
    if source == "POSTS":
        return await run_posts(adapter, product, icps, now=now)
    if source in ("NATIVE", "SIMILAR"):
        return await run_native(
            adapter, product, icps, similar=source == "SIMILAR", allowed=ctx.allowed, now=now
        )
    raise ValueError("Unknown source")


async def run_manual_sources(requests, key, request):
    """One isolated pass. Never enter ordinary refresh, qualification, account joins or writing."""
    store = requests.store
    selection = request["source"]
    # Give recommendations the first turn if eligible. A text query is required before the next one.
    sources = (
        ("POSTS", "LINKS", "SIMILAR", "NATIVE", "TGSTAT", "SEARXNG") if selection == "ALL" else (selection,)
    )
    reports = dict(request.get("source_reports", {}))
    limits = dict(request.get("source_limits", {}))
    outcomes = []
    state = "COMPLETED"
    for source in sources:
        now = datetime.now(UTC)
        ctx = requests.current_source(key, request, now)
        if not ctx:
            state = "CANCELLED"
            break
        option = _option(store, ctx, source, limits, now)
        try:
            if option.can_request:
                value = await _execute(store, ctx, source, now)
            else:
                value = {
                    "status": "SKIPPED",
                    "reason": option.reason,
                    "attempted": False,
                    "retry_at": option.retry_at,
                }
            report = SourceReport.model_validate(
                {"source": source, "recorded_at": datetime.now(UTC), **value}
            )
        except Exception as exc:
            _LOG.warning("Manual discovery %s failed (%s)", source, type(exc).__name__)
            report = SourceReport(
                source=source,
                recorded_at=datetime.now(UTC),
                status="FAILED",
                reason="RETRYABLE_FAILED",
                attempted=None,
            )
        if option.can_request:
            limits[source] = (report.recorded_at + REQUEST_INTERVAL).isoformat()
        reports[source] = report.model_dump(mode="json")
        outcomes.append(report.status)
    completed = datetime.now(UTC)
    if state != "CANCELLED" and "FAILED" in outcomes and "COMPLETED" not in outcomes:
        state = "FAILED"
    final = {
        **request,
        "state": state,
        "completed_at": completed.isoformat(),
        "last_check_at": completed.isoformat(),
        "source_limits": limits,
        "source_reports": reports,
    }
    if not store.compare_and_swap(REQUEST_NAMESPACE, key, request, final):
        _LOG.warning("Manual check state changed before recording the result")
        state = "FAILED"
    return {"product_id": key, "status": "MANUAL_SOURCES", "source": selection, "state": state}
