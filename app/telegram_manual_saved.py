"""Independent saved-channel and saved-link checks for operators."""

from __future__ import annotations

from datetime import datetime

from app.distribution_types import DistributionPlatform, OpportunityKind
from app.platform_discovery import PlatformDiscoveryRequest
from app.search import DiscoveryQuery, SourceClass
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
from app.telegram_discovery_stage_queue import public_candidate_ref
from app.telegram_linked_community_leads import scan_linked_communities
from app.telegram_manual_native import operator_handle
from app.telegram_native_flood_wait import record_research_flood_wait, research_flood_wait_until
from app.telegram_public_post_links import canonical_public_post, is_community_candidate
from app.telegram_research import (
    ACTION_TARGET_FRESHNESS_SECONDS,
    TelegramFloodWaitError,
    TelegramSurfaceKind,
    UnavailableTelegramResearchTransport,
)

_CURSOR = "telegram_manual_post_cursor"


def run_links(store, product_id):
    scan = scan_linked_communities(store, product_id)
    omitted = ("private", "bot", "unsupported", "self_link", "duplicate", "deferred", "known", "restricted")
    rejected = {key.upper(): scan.diagnostics[key] for key in omitted if scan.diagnostics[key]}
    return {
        "status": "COMPLETED", "reason": "LINKS_SCANNED", "attempted": False,
        "checked": scan.diagnostics["sources"], "found": scan.diagnostics["found"],
        "added": len(scan.handles), "handles": [h for h in scan.handles if operator_handle(h)],
        **({"rejected": rejected} if rejected else {}),
    }


def _channels(adapter, product_id):
    """Only existing, verified public identities. Never open a publisher session here."""
    gate = adapter._publisher_access
    project = gate.project_id(product_id)
    restricted = gate.restricted_handles(product_id)
    channels = {}
    for row in adapter._registry.list_for_product(product_id):
        if row.get("kind") != "CHANNEL":
            continue
        meta = adapter._registry.hydrate_metadata(row)
        handle = str(meta.get("handle") or "").lower()
        peer = meta.get("telegram_entity_id")
        if (
            meta.get("surface_kind") != "CHANNEL" or meta.get("native_research_status") != "VERIFIED"
            or meta.get("audience_decision") != "CONFIRMED" or not is_community_candidate(handle)
            or not public_candidate_ref(product_id, peer, handle, row.get("url"))
            or any(source.get("access_state") not in (None, "PUBLIC")
                   for source in (meta, row.get("metadata") or {}))
            or handle in restricted
            or any(key[7:].lower() in restricted
                   for key in row.get("aliases", ()) if key.startswith("handle:"))
        ):
            continue
        access = gate.restrictions.latest_access(project, handle) if project else None
        if project is not None and (access or {}).get("status") != "READY":
            continue
        channels[handle] = row, meta, project, (access or {}).get("publisher_account_key")
    return channels


def _previous_posts(meta, handle):
    """A deleted post or edited text must not make an older ID count as new."""
    posts = {}
    for item in meta.get("recent_context") or ():
        number = str(item.get("message_id")) if isinstance(item, dict) else ""
        if number.isascii() and number.isdigit() and len(number) <= 15 and int(number) > 0:
            posts[int(number)] = item
    target = canonical_public_post(meta.get("action_target_url"))
    if target and target.startswith(f"https://t.me/{handle}/"):
        posts.setdefault(int(target.rsplit("/", 1)[1]), {})
    return posts


def _recent(published, as_of):
    try:
        if isinstance(published, str):
            published = datetime.fromisoformat(published)
        return (
            isinstance(published, datetime) and published.utcoffset() is not None
            and 0 <= (as_of - published).total_seconds() <= ACTION_TARGET_FRESHNESS_SECONDS
        )
    except (TypeError, ValueError, OverflowError):
        return False


def _save_post(adapter, row, meta, snapshot, previous):
    # Use the ordinary serialization and target guards. Don't update campaign
    # opportunities, trigger a qualification, or overwrite a concurrent refresh.
    request = PlatformDiscoveryRequest(
        DistributionPlatform.TELEGRAM, OpportunityKind.CHANNEL,
        DiscoveryQuery(SourceClass.COMMUNITY, meta.get("discovery_query") or ""),
    )
    observed = adapter._native_metadata(request, snapshot)
    observed["publisher_permission_verified"] = False
    # A subsequent link scan can still use the rest of the short sample.
    # Only the first entry was inspected now. No extra history request.
    for number in sorted(previous, reverse=True):
        item = previous[number]
        if _recent(item.get("published_at"), snapshot.source_checked_at):
            observed["recent_context"].append(item)
            if len(observed["recent_context"]) == 4:
                break
    updated = adapter._registry._merge_rows(row["product_id"], [row], {
        "product_id": row["product_id"], "canonical_key": row["canonical_key"], "kind": "CHANNEL",
        "url": row["url"], "title": snapshot.title, "metadata": observed,
    })
    saved = updated["native_snapshot"].get("recent_context")
    if updated["id"] != row["id"] or saved != observed["recent_context"]:
        return False
    return adapter._store.compare_and_swap(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row, updated)


async def run_posts(adapter, product, icps, *, now):
    """Read just the latest post per selected peer, with independent manual rotation."""
    store = adapter._store
    blocked = research_flood_wait_until(store, now=now)
    if blocked:
        return {"status": "SKIPPED", "reason": "TELEGRAM_FLOOD_WAIT", "attempted": False,
                "retry_at": blocked.isoformat()}
    connector = adapter._research_connector
    inspect = getattr(connector, "inspect_latest_known", None)
    limit = min(3, getattr(connector, "known_handle_limit", 3))
    if (
        limit <= 0 or not callable(inspect)
        or isinstance(getattr(connector, "_transport", None), UnavailableTelegramResearchTransport)
    ):
        return {"status": "SKIPPED", "reason": "INSPECTION_UNAVAILABLE", "attempted": False}
    channels = _channels(adapter, product.id)
    if not channels or not icps:
        return {"status": "SKIPPED", "reason": "NO_ELIGIBLE_CHANNELS", "attempted": False}
    adapter._prepare_context(product, icps[0])
    cursor = (store.get(_CURSOR, str(product.id)) or {}).get("last", "")
    batch = sorted(channels, key=lambda handle: (handle <= cursor, handle))[:limit]
    failure = {"status": "FAILED", "reason": "INSPECTION_FAILED", "attempted": True}
    try:
        results = await inspect(batch)
    except TelegramFloodWaitError as exc:
        until = record_research_flood_wait(store, exc.seconds, now=now)
        return {**failure, "reason": "TELEGRAM_FLOOD_WAIT", "retry_at": until.isoformat()}
    except Exception:
        results = []

    store.put(_CURSOR, str(product.id), {"last": batch[-1]})
    if not results:
        return failure
    # Recheck scope and rights after I/O. A reassigned username must never
    # inherit the former channel's decision or overwrite its saved evidence.
    current = _channels(adapter, product.id)
    checked = found = 0
    added = []
    for handle in batch:
        matches = [result for result in results if result.handle.lower() == handle]
        if len(matches) != 1 or matches[0].status != "VERIFIED" or current.get(handle) != channels[handle]:
            continue
        row, meta, _, _ = channels[handle]
        snapshot = matches[0].snapshot
        if (
            snapshot is None or snapshot.kind != TelegramSurfaceKind.CHANNEL
            or snapshot.entity_id != meta["telegram_entity_id"] or str(snapshot.username).lower() != handle
            or not public_candidate_ref(product.id, snapshot.entity_id, handle, snapshot.url)
            or len(snapshot.recent_context) > 1 or snapshot.source_checked_at.utcoffset() is None
        ):
            continue
        if not snapshot.recent_context:
            checked += 1
            continue
        post = snapshot.recent_context[0]
        if (
            type(post.message_id) is not int or post.message_id <= 0
            or canonical_public_post(post.url) != f"https://t.me/{handle}/{post.message_id}"
        ):
            continue
        if _recent(post.published_at, max(now, snapshot.source_checked_at)):
            previous = _previous_posts(meta, handle)
            if post.message_id > max(previous, default=0):
                if not _save_post(adapter, row, meta, snapshot, previous):
                    continue
                added.append(handle)
            found += 1
        checked += 1
    if not checked:
        return failure
    complete = checked == len(batch)
    return {
        "status": "COMPLETED" if complete else "FAILED", "attempted": True,
        "reason": "POSTS_CHECKED" if complete else "PARTIAL_INSPECTION",
        "checked": checked, "found": found, "added": len(added),
        "handles": [h for h in added if operator_handle(h)],
    }
