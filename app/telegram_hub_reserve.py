"""Bounded public hub-post leads; no Telegram, model or publishing calls."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256

from app.customer_telegram_activity import timestamp
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
)
from app.telegram_discovery_stage_queue import public_candidate_ref
from app.telegram_public_post_links import is_community_candidate
from app.telegram_search_rotation import saved_message_language

HUB_RESERVE_LIMIT = 120
HUB_PENDING_LIMIT = 6
_HUB_BATCH = 3
_HUB_RETENTION = timedelta(days=30)
_PENDING_WINDOW = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class HubSeed:
    entity_id: int
    handle: str
    digest: str


def _handle(value):
    if isinstance(value, str) and value.isascii() and is_community_candidate(value.casefold()):
        return value.casefold()
    return None


def _seed_digest(peer: int) -> str:
    return sha256(f"hub-post-channel:{peer}".encode()).hexdigest()


def _aliases(row, meta):
    values = [meta.get("handle")]
    values.extend(
        key[7:] for key in row.get("aliases", ()) if isinstance(key, str) and key.startswith("handle:")
    )
    return {handle for value in values if (handle := _handle(value))}


def _seed_ref(product_id, row, meta, restricted, *, now, languages):
    handle = _handle(meta.get("handle"))
    if (
        handle and row.get("kind") == meta.get("surface_kind") == "CHANNEL"
        and meta.get("native_research_status") == "VERIFIED"
        and meta.get("audience_decision") == "CONFIRMED"
        and not restricted.intersection(_aliases(row, meta))
        and (not languages or saved_message_language(meta, now=now) in languages)
    ):
        return public_candidate_ref(product_id, meta.get("telegram_entity_id"), handle, row.get("url"))
    return None


def _alias_owners(registry, product_id):
    owners = {}
    # Include historical aliases even when list_for_product hides a previous
    # numeric owner of a public name. Use one scoped local lookup, not N queries.
    for index in registry._store.list_namespace(
        TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, match={"product_id": str(product_id)},
    ):
        alias = index.get("alias")
        if isinstance(alias, str) and alias.startswith("handle:") and (handle := _handle(alias[7:])):
            owners[handle] = index.get("registry_id")
    return owners


def select_hub_seed(registry, product_id, *, now, languages, restricted, recent, previous):
    """Rotate through confirmed public channel identities, independent of similar seeds."""
    seeds = []
    restricted = {handle for value in restricted if (handle := _handle(value))}
    owners = _alias_owners(registry, product_id)
    for row in registry.list_for_product(product_id):
        meta = registry.hydrate_metadata(row)
        if not _seed_ref(product_id, row, meta, restricted, now=now, languages=languages):
            continue
        peer, handle = meta["telegram_entity_id"], _handle(meta["handle"])
        if owners.get(handle) != row["id"]:
            continue
        digest = _seed_digest(peer)
        if digest not in recent:
            seeds.append(HubSeed(peer, handle, digest))
    return min(seeds, key=lambda seed: (seed.digest <= (previous or ""), seed.digest), default=None)


def _pending(row, meta, restricted, now):
    # Count the whole fresh verification queue, not only rows from hub posts.
    # Older permanently unavailable handles must not block discovery forever.
    handle = _handle(meta.get("handle"))
    if (
        not handle or _aliases(row, meta).intersection(restricted)
        or meta.get("audience_decision") != "UNKNOWN"
        or meta.get("native_research_status") != "NOT_CHECKED"
    ):
        return False
    staged = timestamp(
        meta.get("hub_staged_at") or meta.get("similar_staged_at")
        or meta.get("searxng_released_at") or row.get("first_seen_at")
    )
    return bool(staged and now - _PENDING_WINDOW < staged <= now)


def count_pending(registry, product_id, *, now, restricted=()) -> int:
    restricted = {handle for value in restricted if (handle := _handle(value))}
    return sum(
        _pending(row, registry.hydrate_metadata(row), restricted, now)
        for row in registry.list_for_product(product_id)
    )


def _inventory(registry, product_id, restricted, *, now, languages):
    restricted = {handle for value in restricted if (handle := _handle(value))}
    known = set(restricted)
    seeds = {}
    pending = 0
    owners = _alias_owners(registry, product_id)
    known.update(owners)
    for row in registry.list_for_product(product_id):
        meta = registry.hydrate_metadata(row)
        known.update(_aliases(row, meta))
        ref = _seed_ref(product_id, row, meta, restricted, now=now, languages=languages)
        if ref and owners.get(_handle(meta["handle"])) == row["id"]:
            seeds[ref] = (row, _handle(meta["handle"]))
        if _pending(row, meta, restricted, now):
            pending += 1
    return known, seeds, pending


def _post_id(value):
    return type(value) is int and 0 < value < 2**31


def _reserve_items(state, now):
    items = state.get("hub_reserve")
    for item in items[:HUB_RESERVE_LIMIT] if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        try:
            age = now - datetime.fromisoformat(item.get("saved_at"))
        except (TypeError, ValueError, OverflowError):
            continue
        origin = item.get("origin")
        handle = _handle(item.get("handle"))
        post = item.get("post_id")
        if (
            timedelta(0) <= age < _HUB_RETENTION
            and isinstance(origin, str) and re.fullmatch("[a-f0-9]{64}", origin)
            and handle and _post_id(post)
        ):
            # Discard arbitrary extra fields rather than re-persist old raw data.
            yield {"origin": origin, "handle": handle, "post_id": post, "saved_at": item["saved_at"]}


def _eligible_reserve(state, now, known, seeds):
    """Keep only fresh, unique address strings with a still-qualified origin."""
    seen = set(known)
    remaining = []
    for item in _reserve_items(state, now):
        handle = item["handle"]
        if item["origin"] in seeds and handle not in seen:
            remaining.append(item)
            seen.add(handle)
    return remaining


def usable_hub_reserve_count(registry, product_id, state, *, now, languages, restricted) -> int:
    known, seeds, _ = _inventory(registry, product_id, restricted, now=now, languages=languages)
    return len(_eligible_reserve(state, now, known, seeds))


def reserve_hubs(registry, product_id, seed, posts, *, state, now, languages, restricted) -> int:
    """Add all eligible distinct handles in bounded hub posts to a private backlog.

    Only mutate the caller's prospective native state. Its CAS owns persistence,
    scope and search budget. No candidate is staged or declared suitable here.
    """
    known, seeds, _ = _inventory(registry, product_id, restricted, now=now, languages=languages)
    reserve = _eligible_reserve(state, now, known, seeds)
    state["hub_reserve"] = reserve
    origin = public_candidate_ref(
        product_id, seed.entity_id, seed.handle, f"https://t.me/{seed.handle}",
    )
    if origin not in seeds or seed.digest != _seed_digest(seed.entity_id):
        return 0

    previous_size = len(reserve)
    seen = known | {item["handle"] for item in reserve}
    for post in posts:
        post_id = getattr(post, "post_id", None)
        handles = getattr(post, "handles", None)
        if not _post_id(post_id) or not isinstance(handles, (tuple, list)):
            continue
        candidates = tuple(dict.fromkeys(
            handle for value in handles if (handle := _handle(value)) and handle != seed.handle
        ))
        # The transport qualifies each raw post before global response dedup.
        # A qualifying later post can therefore contribute just one new handle.
        for handle in candidates:
            if len(reserve) >= HUB_RESERVE_LIMIT:
                return len(reserve) - previous_size
            if handle in seen:
                continue
            reserve.append({
                "origin": origin, "handle": handle, "post_id": post_id, "saved_at": now.isoformat(),
            })
            seen.add(handle)
    return len(reserve) - previous_size


def release_hubs(store, namespace, registry, product_id, state, *, now, languages, restricted, room=3):
    """Atomically transfer at most three leads from a still-qualified public origin."""
    known, seeds, pending = _inventory(registry, product_id, restricted, now=now, languages=languages)
    room = max(0, min(room, _HUB_BATCH, HUB_PENDING_LIMIT - pending))
    remaining, changes, sources = [], [], {}
    released = 0
    for item in _eligible_reserve(state, now, known, seeds):
        if released >= room:
            remaining.append(item)
            continue
        handle = item["handle"]
        rows = registry.research_rows_if_new(
            product_id=product_id, handle=handle, title=handle, kind="UNKNOWN",
            metadata={
                "source_type": "TELEGRAM_HUB_POST", "hub_origin_ref": item["origin"],
                "hub_post_id": item["post_id"], "hub_staged_at": now.isoformat(),
            },
        )
        if rows:
            source, source_handle = seeds[item["origin"]]
            sources[source["id"]] = (source, source_handle)
            changes.extend((ns, key, None, row) for ns, key, row in rows)
            released += 1
        # No rows means the registry already knows the public lead.
    if remaining == state.get("hub_reserve", []):
        return state, 0
    updated = {**state, "hub_reserve": remaining}
    if released:
        updated["last_hub_release_at"] = now.isoformat()
    # Retain exact origin and public alias ownership across this single
    # transaction, so dismissing/reassigning the seed invalidates a transfer.
    for key, (old, handle) in sources.items():
        alias = f"handle:{handle}"
        index = {"product_id": str(product_id), "alias": alias, "registry_id": key}
        changes.extend([
            (TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, old, old),
            (TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, registry._alias_index_key(product_id, alias), index, index),
        ])
    changes.append((namespace, str(product_id), state, updated))
    if not store.replace_snapshots(changes):
        return state, 0
    return updated, released
