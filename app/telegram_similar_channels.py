"""Select a verified public seed and stage distinct Telegram recommendations for later checks."""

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

# A week of one three-name batch per day. Never duplicate the full Telegram response.
RESERVE_LIMIT = 21
_BATCH = 3
_PENDING_LIMIT = 2 * _BATCH
_RETENTION = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class SimilarChannelSeed:
    entity_id: int
    handle: str
    digest: str


def _peer_key(entity_id: int) -> str:
    # Separate the seed history from the hashes of ordinary text searches.
    return sha256(f"similar-channel:{entity_id}".encode()).hexdigest()


def _aliases(row, meta):
    return {
        str(meta.get("handle") or "").casefold(),
        *(key[7:].casefold() for key in row.get("aliases", ()) if key.startswith("handle:")),
    }


def _seed_ref(product_id, row, meta, restricted):
    peer = meta.get("telegram_entity_id")
    handle = str(meta.get("handle") or "").casefold()
    if (
        row.get("kind") == meta.get("surface_kind") == "CHANNEL"
        and meta.get("native_research_status") == "VERIFIED" and meta.get("audience_decision") == "CONFIRMED"
        and is_community_candidate(handle) and not restricted.intersection(_aliases(row, meta))
    ):
        return public_candidate_ref(product_id, peer, handle, row.get("url"))
    return None


def select_seed(registry, product_id, *, now, languages, restricted, recent, previous):
    """Use a current audience decision. A closed discussion does not invalidate the audience."""
    seeds = []
    for row in registry.list_for_product(product_id):
        if row.get("kind") != "CHANNEL":
            continue
        meta = registry.hydrate_metadata(row)
        if not _seed_ref(product_id, row, meta, restricted):
            continue
        peer = meta["telegram_entity_id"]
        digest = _peer_key(peer)
        if digest in recent:
            continue
        if languages and saved_message_language(meta, now=now) not in languages:
            continue
        seeds.append(SimilarChannelSeed(peer, meta["handle"].casefold(), digest))
    # Resume after the previous seed even when the first entries leave the seven-day cache.
    return min(seeds, key=lambda seed: (seed.digest <= (previous or ""), seed.digest), default=None)


def _inventory(registry, product_id, restricted, *, now, languages):
    known = set(restricted)
    identities, seeds = set(), {}
    pending = 0
    for row in registry.list_for_product(product_id):
        meta = registry.hydrate_metadata(row)
        known.update(_aliases(row, meta))
        peer = meta.get("telegram_entity_id")
        if peer:
            identities.add(_peer_key(peer))
        # A subsequently verified owner supersedes the provisional recommendation ID.
        elif meta.get("similar_peer_ref"):
            identities.add(meta["similar_peer_ref"])
            # A missing or reassigned address can stay NOT_CHECKED indefinitely.
            staged = timestamp(meta.get("similar_staged_at") or row.get("first_seen_at"))
            if (staged and now - timedelta(days=1) < staged <= now
                    and meta.get("native_research_status") == "NOT_CHECKED"
                    and meta.get("audience_decision") == "UNKNOWN"):
                pending += 1
        ref = _seed_ref(product_id, row, meta, restricted)
        if ref and (not languages or saved_message_language(meta, now=now) in languages):
            seeds[ref] = (row, meta["handle"].casefold())
    return known, identities, seeds, pending


def _reserve(state, now):
    items = state.get("similar_reserve")
    for item in items[:RESERVE_LIMIT] if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        try:
            age = now - datetime.fromisoformat(item.get("saved_at"))
        except (TypeError, ValueError, OverflowError):
            continue
        names = item.get("names")
        if (timedelta(0) <= age < _RETENTION
                and all(isinstance(item.get(k), str) and re.fullmatch("[a-f0-9]{64}", item[k])
                        for k in ("origin", "peer"))
                and isinstance(names, list) and 1 <= len(names) <= 16
                and all(isinstance(name, str) and is_community_candidate(name) for name in names)):
            yield item


def stage_recommendations(registry, product_id, seed, peers, *, restricted, state, now, languages,
                          save_overflow, trace=None):
    """Recommendations supply no rights, verified identities, language or audience decisions."""
    known, identities, seeds, _ = _inventory(
        registry, product_id, restricted, now=now, languages=languages,
    )
    origin = public_candidate_ref(product_id, seed.entity_id, seed.handle, f"https://t.me/{seed.handle}")
    reserve = list(_reserve(state, now)) if save_overflow else []
    if save_overflow:
        state["similar_reserve"] = reserve
    if origin not in seeds:
        if trace is not None and peers:
            trace.rejected["SEED_CHANGED"] += len(peers)
        return 0, 0
    previous_size = len(reserve)
    added = 0
    # Attribute only the returned peers. Transport-side exclusions are unknown.
    seen_ids, seen_handles = set(), set()
    for peer, names in peers:
        if type(peer) is not int or peer <= 0 or not names:
            if trace is not None:
                trace.rejected["INVALID"] += 1
            continue
        identity = _peer_key(peer)
        handles = tuple(name.casefold() for name in names if isinstance(name, str) and name.isascii())
        if identity in identities or known.intersection(handles):
            if trace is not None:
                if peer == seed.entity_id or seed.handle in handles:
                    trace.rejected["SELF_LINK"] += 1
                elif restricted.intersection(handles):
                    trace.rejected["RESTRICTED"] += 1
                elif identity in seen_ids or seen_handles.intersection(handles):
                    trace.rejected["DUPLICATE"] += 1
                else:
                    trace.rejected["KNOWN"] += 1
            continue
        handle = next((name for name in handles if is_community_candidate(name)), None)
        if handle is None:
            if trace is not None:
                trace.rejected["INVALID"] += 1
            continue
        if trace is not None:
            seen_ids.add(identity)
            seen_handles.update(handles)
        identities.add(identity)
        known.update(handles)
        if added == _BATCH:
            if trace is not None:
                trace.rejected["DEFERRED"] += 1
            if (save_overflow and len(reserve) < RESERVE_LIMIT and len(handles) <= 16
                    and all(is_community_candidate(name) for name in handles)
                    and not any(item["peer"] == identity or set(handles).intersection(item["names"])
                                for item in reserve)):
                reserve.append({"origin": origin, "peer": identity, "names": list(handles),
                                "saved_at": now.isoformat()})
            continue
        if registry.stage_public_handle_if_new(
            product_id=product_id, handle=handle, title=handle, kind="CHANNEL",
            metadata={"source_type": "TELEGRAM_SIMILAR", "similar_peer_ref": identity,
                      "similar_staged_at": now.isoformat()},
        ):
            added += 1
            if trace is not None:
                trace.keep(handle)
        elif trace is not None and registry.knows_public_handle(product_id, handle):
            trace.rejected["KNOWN"] += 1
    return added, len(reserve) - previous_size


def release_recommendations(store, namespace, registry, product_id, state, *, now, languages, restricted):
    """Transfer a bounded batch and remove it from the same product snapshot atomically."""
    known, identities, seeds, pending = _inventory(
        registry, product_id, restricted, now=now, languages=languages,
    )
    room = min(_BATCH, _PENDING_LIMIT - pending)
    remaining, changes, sources = [], [], {}
    released = 0
    for item in _reserve(state, now):
        names, peer = item["names"], item["peer"]
        if item["origin"] not in seeds or peer in identities or known.intersection(names):
            continue
        identities.add(peer)
        known.update(names)
        if released >= room:
            remaining.append(item)
            continue
        rows = registry.research_rows_if_new(
            product_id=product_id, handle=names[0], title=names[0], kind="CHANNEL",
            metadata={"source_type": "TELEGRAM_SIMILAR", "similar_peer_ref": peer,
                      "similar_from_reserve": True, "similar_staged_at": now.isoformat()},
        )
        if rows:
            source, handle = seeds[item["origin"]]
            sources[source["id"]] = (source, handle)
            changes.extend((ns, key, None, row) for ns, key, row in rows)
            released += 1
    if remaining == state["similar_reserve"]:
        return state, 0
    updated = {**state, "similar_reserve": remaining}
    if released:
        updated["last_similar_release_at"] = now.isoformat()
    # An operator can revoke a seed between the eligibility check and this write.
    # Compare its exact snapshot in the same transaction as the transfer, once per seed.
    # A public handle can change owner without modifying the old numeric peer row.
    for key, (old, handle) in sources.items():
        alias = f"handle:{handle}"
        index = {"product_id": str(product_id), "alias": alias, "registry_id": key}
        changes.append((TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, old, old))
        changes.append((TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, registry._alias_index_key(product_id, alias),
                        index, index))
    changes.append((namespace, str(product_id), state, updated))
    if not store.replace_snapshots(changes):
        return state, 0
    return updated, released
