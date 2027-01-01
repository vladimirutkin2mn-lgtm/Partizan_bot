"""A private backlog of public addresses. No Telegram client or LLM is used."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.customer_telegram_activity import timestamp
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_public_post_links import is_community_candidate

SEARXNG_RUN = "telegram_searxng_discovery"
CAPACITY = 50
# Several adaptive passes and worker restarts cannot multiply the review batch.
REVIEW_INTERVAL = timedelta(hours=6)


def add_stats(state, kind, **increments):
    stats = dict(state.get("stats", {}))
    counts = {"attempts": 0, "completed": 0, "errors": 0, "reserved": 0, "released": 0}
    counts.update(stats.get(kind, {}))
    for name, amount in increments.items():
        counts[name] += amount
    stats[kind] = counts
    return {**state, "stats": stats}


def reserve(store, candidate, state, handles, plan, engine, now, *, provenance=None):
    registry = TelegramCommunityRegistry(store)
    restrictions = TelegramCommunityRestrictionMemory(store)
    entries = list(state.get("reserve", []))
    known = {row["handle"] for row in entries}
    decisions = {}
    for handle in handles:
        # Preserve SearXNG's existing collection disposition at capacity. The
        # reviewed import first reconciles the entire batch, even when full.
        if provenance is None and len(entries) >= CAPACITY:
            decisions[handle] = "RESERVE_FULL"
            continue
        if handle in known:
            decisions[handle] = "IN_RESERVE"
            continue
        if not is_community_candidate(handle):
            decisions[handle] = "INVALID"
            continue
        if registry.knows_public_handle(candidate.key, handle):
            decisions[handle] = "KNOWN"
            continue
        if restrictions.get(candidate.project, handle):
            decisions[handle] = "RESTRICTED"
            continue
        if len(entries) >= CAPACITY:
            decisions[handle] = "RESERVE_FULL"
            continue
        decisions[handle] = "RESERVED"
        entries.append({
            "handle": handle, "observed_at": now.isoformat(), "query_kind": plan.kind,
            "surface": plan.surface, "language": plan.language, "engine": engine,
            **(provenance or {}),
        })
        known.add(handle)
    return {**state, "reserve": entries, "reserve_size": len(entries)}, decisions


def _tavily_stats(state, **increments):
    counts = {"reserved": 0, "released": 0, **state.get("tavily_stats", {})}
    for key, amount in increments.items():
        counts[key] += amount
    return {**state, "tavily_stats": counts}


def reserve_tavily(store, candidate, state, handles, batch, now):
    """Plan an owner-reviewed batch, not a search attempt or verification grant.

    The caller owns authorization, scope, confirmation and atomic persistence.
    An entry has no reliable query format or language; native checks decide.
    """
    plan = SimpleNamespace(kind="UNKNOWN", surface="UNKNOWN", language=None)
    updated, decisions = reserve(
        store, candidate, state, handles, plan, "tavily", now,
        provenance={"discovery_source": "TAVILY", "discovery_batch": batch},
    )
    added = len(updated["reserve"]) - len(state.get("reserve", []))
    if added:
        updated = _tavily_stats(updated, reserved=added)
    return updated, decisions


def can_release(state, now):
    due = timestamp(state.get("release_due"))
    return bool(state.get("reserve")) and (not due or now >= due)


def verification_plan(store, candidate, prior, now):
    """The worker and Activity use the same read-only eligibility and pending-work check."""
    if not candidate.demand.needed:
        return "ENOUGH_TARGETS", 0
    if prior.get("scope") != candidate.scope or not prior.get("reserve"):
        return "RESERVE_EMPTY", 0
    if not can_release(prior, now):
        return "WAITING", 0
    if prior.get("released_for") == candidate.measured_at:
        return "AWAITING_SCAN", 0
    pending = pending_checks(store, candidate, now, limit=candidate.demand.needed)
    if pending >= candidate.demand.needed:
        return "PENDING_CHECKS", 0
    return "QUEUED", candidate.demand.needed - pending


def pending_checks(store, candidate, now, *, limit):
    registry = TelegramCommunityRegistry(store)
    restrictions = TelegramCommunityRestrictionMemory(store)
    # Bound pending work without permanently blocking the queue on a dead
    # public address. An unresolved handle may never get a native snapshot.
    pending = 0
    for entry in registry.list_for_product(candidate.key):
        meta = entry.get("metadata") or {}
        released = timestamp(meta.get("searxng_released_at") or meta.get("searxng_observed_at"))
        if (released and released > now - timedelta(days=1)
                and meta.get("native_research_status") == "NOT_CHECKED"
                and meta.get("handle") and not restrictions.get(candidate.project, meta["handle"])):
            pending += 1
            if pending >= limit:
                break
    return pending


def release(store, candidate, prior, now, *, guard=None):
    """Transfer only a measured shortage. The backlog and the registry commit together."""
    _, limit = verification_plan(store, candidate, prior, now)
    if not limit:
        return
    registry = TelegramCommunityRegistry(store)
    restrictions = TelegramCommunityRestrictionMemory(store)
    # The query's intended format is a priority only. Telegram determines the true type later.
    choices = sorted(prior["reserve"], key=lambda row: row["surface"] not in candidate.demand.gaps)
    left, changes, seen = [], [], set()
    state = prior
    for row in choices:
        handle = row["handle"]
        if not is_community_candidate(handle) or handle in seen:
            continue
        if len(seen) >= limit:
            left.append(row)
            continue
        if restrictions.get(candidate.project, handle):
            continue
        tavily = row.get("discovery_source") == "TAVILY"
        # These timestamp keys are the existing shared queue and A/B origin
        # evidence, not proof of a SearXNG request. Preserve compatibility.
        metadata = {"searxng_observed_at": row["observed_at"], "searxng_released_at": now.isoformat()}
        if tavily:
            metadata.update({
                "source_type": "TAVILY", "discovery_source": "TAVILY",
                "discovery_batch": row["discovery_batch"],
            })
        else:
            metadata.update({
                "source_type": "SEARXNG",
                "searxng_engine": row["engine"], "searxng_query_kind": row["query_kind"],
                "searxng_language": row["language"],
            })
        records = registry.research_rows_if_new(
            product_id=candidate.key, handle=handle, title=handle, kind="UNKNOWN", metadata=metadata,
        )
        if records:
            changes.extend((ns, key, None, value) for ns, key, value in records)
            state = (_tavily_stats(state, released=1) if tavily
                     else add_stats(state, row["query_kind"], released=1))
            seen.add(handle)
    updated = {**state, "reserve": left, "reserve_size": len(left)}
    if seen:
        updated["release_due"] = (now + REVIEW_INTERVAL).isoformat()
        updated.update(released_for=candidate.measured_at, last_release={
            "status": "RELEASED", "attempted": False, "staged_count": len(seen),
            "reserve_size": len(left), "recorded_at": now.isoformat(),
        })
    # An alias claimed by native discovery in the meantime aborts the whole batch.
    if guard is not None and not guard():
        return
    store.replace_snapshots([(SEARXNG_RUN, candidate.key, prior, updated), *changes])
