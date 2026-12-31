"""Six isolated source checks for the service command. No ordinary refresh or paid fallback."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.schemas import ICPView, ProductProfileView
from app.telegram_manual_native import native_options, operator_handle, run_native
from app.telegram_manual_saved import run_links, run_posts
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_search_sources import SourceReport
from app.telegram_searxng import (
    SEARXNG_RUN,
    SEARXNG_SERVICE,
    SearxngExpansion,
    collection_limit,
    saved_context,
)
from app.telegram_searxng_client import public_handle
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


def check_limit(store, ctx, source, limits, now):
    try:
        block = _limit(store, ctx, source, now)
        due = timestamp(limits.get(source))
        if (
            due
            and due > now
            and (not block or (block.get("retry_at") and due > timestamp(block["retry_at"])))
        ):
            block = {"reason": "COOLDOWN", "retry_at": due}
        return block
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {"reason": "SETUP_REQUIRED"}


async def _catalog(store, ctx):
    # No audience_scope proof for paid discovery. Still use the normal daily claim and provider wait.
    trace = {}
    result = await TGStatCatalogExpansion(
        store,
        enabled=get_settings().telegram_catalog_discovery_enabled,
    ).replenish(*_inputs(ctx), confirmed_count=None, surface_gaps=ctx.allowed, trace=trace)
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
    decisions = trace.get("decisions", {})
    retained = [h for h, status in decisions.items() if status == "RESERVED" and operator_handle(h)]
    rejected = Counter(status for status in decisions.values() if status != "RESERVED")
    return {
        "status": "COMPLETED" if success else "FAILED",
        "reason": reason,
        "attempted": True,
        "retry_at": state.get("next_attempt_at"),
        "category": state.get("category"),
        "surface": {"channels": "CHANNEL", "chats": "GROUP"}.get(state.get("surface")),
        "http_status": int(reason[-3:]) if reason in (
            "TGSTAT_HTTP_403", "TGSTAT_HTTP_429", "TGSTAT_HTTP_503",
        ) else None,
        "found": trace.get("found") if success else None,
        "handles": retained if success else None,
        "rejected": rejected or None,
        "added": result["staged_count"] if success else None,
    }


async def _web(store, ctx, run_id):
    result = await SearxngExpansion(store, enabled=get_settings().telegram_searxng_enabled).collect_manual(
        ctx, run_id=run_id,
    )
    return web_fields(result)


def web_fields(result):
    attempted = result["attempted"]
    evidence = result.get("evidence") or {}
    rows = evidence.get("rows", [])
    rejected = Counter(row["reason"] for row in rows if row["reason"] != "RESERVED")
    kept = [public_handle(row["url"]) for row in rows if row["reason"] == "RESERVED"]
    return {
        "status": "COMPLETED" if "found_count" in result else "FAILED" if attempted else "SKIPPED",
        "reason": result["status"],
        "attempted": attempted,
        "retry_at": result.get("next_attempt_at"),
        "recorded_at": result.get("recorded_at") or datetime.now(UTC),
        "checked": evidence.get("result_count"),
        "found": result.get("found_count"),
        "handles": kept if "rows" in evidence else None,
        "rejected": rejected or None,
        **{k: evidence[k] for k in (
            "rows", "truncated", "query", "query_kind", "http_status", "detail", "engine_retry_at",
        ) if k in evidence},
        "added": result.get("reserved_count"),
        **{k: result[k] for k in ("engine", "language", "surface") if attempted and k in result},
    }


async def _execute(store, ctx, source, now, run_id):
    if source == "LINKS":
        return run_links(store, UUID(ctx.key))
    if source == "TGSTAT":
        return await _catalog(store, ctx)
    if source == "SEARXNG":
        return await _web(store, ctx, run_id)
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=store)
    product, icps = _inputs(ctx)
    if source == "POSTS":
        return await run_posts(adapter, product, icps, now=now)
    if source in ("NATIVE", "SIMILAR"):
        return await run_native(
            adapter, product, icps, similar=source == "SIMILAR", allowed=ctx.allowed, now=now
        )
    raise ValueError("Unknown source")


async def check_source(store, ctx, source, now, block, *, run_id=None):
    """A source failure must not hide the other five outcomes."""
    try:
        if block:
            value = {"status": "SKIPPED", "attempted": False, **block}
        else:
            value = await _execute(store, ctx, source, now, run_id)
        return SourceReport.model_validate({"source": source, "recorded_at": datetime.now(UTC), **value})
    except Exception as exc:
        _LOG.warning("Operator check %s failed (%s)", source, type(exc).__name__)
        return SourceReport(
            source=source, recorded_at=datetime.now(UTC), status="FAILED",
            reason="RETRYABLE_FAILED", attempted=None,
        )
