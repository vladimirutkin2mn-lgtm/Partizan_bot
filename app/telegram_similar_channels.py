"""Select a verified public seed and stage distinct Telegram recommendations for later checks."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from app.telegram_discovery_stage_queue import public_candidate_ref
from app.telegram_public_post_links import is_community_candidate
from app.telegram_search_rotation import saved_message_language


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


def select_seed(registry, product_id, *, now, languages, restricted, recent, previous):
    """Use a current audience decision. A closed discussion does not invalidate the audience."""
    seeds = []
    for row in registry.list_for_product(product_id):
        if row.get("kind") != "CHANNEL":
            continue
        meta = registry.hydrate_metadata(row)
        peer = meta.get("telegram_entity_id")
        handle = str(meta.get("handle") or "").casefold()
        if (
            meta.get("surface_kind") != "CHANNEL" or meta.get("native_research_status") != "VERIFIED"
            or meta.get("audience_decision") != "CONFIRMED" or not is_community_candidate(handle)
            or not public_candidate_ref(product_id, peer, handle, row.get("url"))
            or restricted.intersection(_aliases(row, meta))
        ):
            continue
        digest = _peer_key(peer)
        if digest in recent:
            continue
        if languages and saved_message_language(meta, now=now) not in languages:
            continue
        seeds.append(SimilarChannelSeed(peer, handle, digest))
    # Resume after the previous seed even when the first entries leave the seven-day cache.
    return min(seeds, key=lambda seed: (seed.digest <= (previous or ""), seed.digest), default=None)


def stage_recommendations(registry, product_id, seed, peers, *, restricted, trace=None):
    """Recommendations supply no rights, verified identities, language or audience decisions."""
    known = {seed.handle, *restricted}
    identities = {seed.digest}
    current_seed = False
    for row in registry.list_for_product(product_id):
        meta = registry.hydrate_metadata(row)
        aliases = _aliases(row, meta)
        known.update(aliases)
        peer = meta.get("telegram_entity_id")
        if peer:
            identities.add(_peer_key(peer))
        # A subsequently verified owner supersedes the provisional recommendation ID.
        elif meta.get("similar_peer_ref"):
            identities.add(meta["similar_peer_ref"])
        if (
            peer == seed.entity_id and str(meta.get("handle") or "").casefold() == seed.handle
            and row.get("kind") == meta.get("surface_kind") == "CHANNEL"
            and meta.get("audience_decision") == "CONFIRMED"
            and meta.get("native_research_status") == "VERIFIED"
            and public_candidate_ref(product_id, peer, seed.handle, row.get("url"))
            and not restricted.intersection(aliases)
        ):
            current_seed = True
    if not current_seed:
        if trace is not None and peers:
            trace.rejected["SEED_CHANGED"] += len(peers)
        return 0
    added = 0
    # Attribute only the returned peers. Transport-side exclusions are unknown.
    seen_ids, seen_handles = set(), set()
    for index, (peer, names) in enumerate(peers):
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
        if registry.stage_public_handle_if_new(
            product_id=product_id, handle=handle, title=handle, kind="CHANNEL",
            metadata={"source_type": "TELEGRAM_SIMILAR", "similar_peer_ref": identity},
        ):
            added += 1
            if trace is not None:
                trace.keep(handle)
            if added == 3:
                if trace is not None and len(peers) > index + 1:
                    trace.rejected["DEFERRED"] += len(peers) - index - 1
                break
        elif trace is not None and registry.knows_public_handle(product_id, handle):
            trace.rejected["KNOWN"] += 1
    return added
