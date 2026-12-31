"""One manual Google page, independent of the discovery schedule and any Bing response."""

from datetime import UTC, datetime

from app import telegram_searxng_comparison as probe
from app import telegram_searxng_priority as priority
from app.config import get_settings
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE
from app.telegram_searxng_history import ATTEMPTS, WINDOW, scoped_attempts
from app.telegram_searxng_operator import RECEIPTS, RUN_ID, capture_allowed, validated_comparison
from app.telegram_searxng_queries import permitted_phrases
from app.telegram_source_check import _context

GOOGLE_PAGES = "telegram_searxng_google_pages"


def _catalog(store, ctx):
    phrases = sorted({
        (language, query)
        for language in ctx.languages for surface in ctx.allowed
        for kind in ("POSTS", "CHANNEL", "GROUP", "RELATED")
        for query in permitted_phrases(ctx.product, ctx.segments, language, kind, surface)
    })
    # A change of scope invalidates selectors, but cannot clear an outstanding attempt.
    keys = {probe._phrase_key(ctx, lang, q): (lang, q) for lang, q in phrases}
    release = get_settings().partizan_release_sha
    latest = store.get_many(RECEIPTS, list(keys))
    catalog = {}
    for key, (language, query) in keys.items():
        previous = latest.get(key)
        code = None
        if previous is None or probe._confirmed(previous):
            code = probe._digest(ctx.scope, release, key, (previous or {}).get("run_id"))
        catalog[key] = {"language": language, "query": query, "code": code, "previous": previous}
    return catalog


def _entries(store, snapshot, ctx, now, catalog):
    # Rebuild the exact phrase from the separate, immutable claim. A different allowed
    # phrase in a damaged page must never inherit another observation's matching trace.
    items = [
        item for item in scoped_attempts(snapshot, ctx)
        if isinstance(item, dict) and isinstance(item.get("code"), str)
        and probe.BASELINE.fullmatch(item["code"])
    ]
    claims = store.get_many(RECEIPTS, ["g-code:" + item["code"] for item in items])
    for item in items:
        claim = claims.get("g-code:" + item["code"], {})
        key = claim.get("phrase_key")
        if claim.get("scope") != ctx.scope or not isinstance(key, str) or key not in catalog:
            continue
        row = catalog[key]
        if (item.get("language"), item.get("query")) != (row["language"], row["query"]):
            continue
        result = validated_comparison(item.get("google"), (now - WINDOW).isoformat(), now)
        if (result.get("control") == "NO_LR" and claim.get("run_id") == result["run_id"]
                and claim.get("at") == result["at"]):
            yield {"query": row["query"], "language": row["language"], "code": item["code"], "google": result}


def _bound(store):
    ctx = _context(store)
    settings = get_settings()
    if (ctx and settings.workspace_llm_cost_operator_account_id is not None
            and str(settings.workspace_llm_cost_project_id) == ctx.project and capture_allowed(store, ctx)):
        return ctx
    return None


def private_report(store):
    """Only called after the operator's session and project ownership have been checked."""
    ctx = _bound(store)
    if not ctx:
        return None
    catalog = _catalog(store, ctx)
    entries = list(_entries(store, store.get(GOOGLE_PAGES, ctx.key), ctx, datetime.now(UTC), catalog))
    return ctx, catalog, entries


async def search(store, code, *, execute=False, run_id=None):
    if not probe.BASELINE.fullmatch(code) or (execute and not RUN_ID.fullmatch(run_id or "")):
        raise ValueError("Invalid Google selection")
    ctx = _bound(store)
    if not ctx:
        return probe._public("BLOCKED", "SETUP_REQUIRED")
    if not execute:
        return await _check(store, ctx, code, None)
    with probe._locks(store, ctx) as acquired:
        if acquired is None:
            return probe._public("BLOCKED", "SEARCH_IN_PROGRESS")
        return await _check(store, ctx, code, run_id, busy=not acquired)


async def _check(store, ctx, code, run_id, *, job=None, at=None, busy=False):
    now = at or datetime.now(UTC)
    receipt = "g-code:" + code
    if run_id and store.get_many(RECEIPTS, [receipt] if job else [run_id, receipt]):
        return probe._public("REPLAYED", "ALREADY_CLAIMED")
    catalog = _catalog(store, ctx)
    snapshot = store.get(GOOGLE_PAGES, ctx.key)
    entries = list(_entries(store, snapshot, ctx, now, catalog))
    if not run_id:
        for entry in entries:
            if entry["code"] == code:
                return probe._numbers(entry)
    selected = [row for row in catalog.values() if row["code"] == code]
    if len(selected) != 1:
        return probe._public("BLOCKED", "NO_QUERY")
    row = selected[0]
    if reason := probe._live(store, ctx, now):
        return probe._public("BLOCKED", reason)
    prior = store.get(SEARXNG_RUN, ctx.key)
    service = store.get(SEARXNG_SERVICE, "instance")
    if not run_id:
        return (priority.waiting(store, ctx, "GOOGLE_SEARCH", code)
                or probe._limit(store, ctx, prior, service, now) or probe._public("READY"))
    if result := probe.admit(store, ctx, now, prior, service, run_id, "GOOGLE_SEARCH", code,
                             row, row["previous"], job, busy):
        return result

    item = {"code": code, "language": row["language"], "query": row["query"]}
    return await probe._observe(store, ctx, now, prior, service, run_id, receipt, row["previous"],
                                GOOGLE_PAGES, snapshot, [item, *entries[:ATTEMPTS - 1]], item, job=job)
