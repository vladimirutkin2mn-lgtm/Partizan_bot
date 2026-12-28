"""Private, read-only evidence for communities first registered during the search pilot."""

from datetime import datetime
from hashlib import sha256

from app.runtime_store import RuntimeStateStore
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE


def _peer(value) -> bool:
    # Exclude booleans, signed chat IDs and values silently coerced by int().
    return type(value) is int and 0 < value < 2**63


def _registrations(store, product, wanted, completed):
    """Use all rows, including old names hidden by the current handle owner."""
    first = {}
    uncertain = set()
    rows = store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, match={"product_id": product})
    for row in rows:
        if row.get("product_id") != product:
            continue
        metadata = row.get("metadata") or {}
        native = row.get("native_snapshot") or metadata
        aliases = row.get("aliases") or ()
        peer = native.get("telegram_entity_id") if isinstance(native, dict) else None
        # A conflicting identity cannot establish the date of either peer.
        # Historical handles are deliberately never used to infer an ID.
        identities = {str(peer)}
        if isinstance(metadata, dict) and metadata.get("telegram_entity_id") is not None:
            identities.add(str(metadata["telegram_entity_id"]))
        if isinstance(aliases, (tuple, list)):
            identities.update(
                alias.removeprefix("entity:") for alias in aliases
                if isinstance(alias, str) and alias.startswith("entity:")
            )
        canonical = str(row.get("canonical_key") or "").split(":")
        if (len(canonical) == 3 and canonical[0] == "telegram"
                and canonical[2] == "community" and canonical[1].isdigit()):
            identities.add(canonical[1])
        if (not _peer(peer) or len(identities) > 1 or not isinstance(metadata, dict)
                or not isinstance(aliases, (tuple, list))):
            uncertain.update(identities)
            continue
        if peer not in wanted:
            continue
        try:
            seen = datetime.fromisoformat(row["first_seen_at"])
        except (KeyError, TypeError, ValueError):
            seen = None
        if (native.get("native_research_status") != "VERIFIED"
                or not seen or not seen.tzinfo or seen > completed):
            uncertain.add(str(peer))
            continue
        first[peer] = min(first.get(peer, seen), seen)
    return {peer: seen for peer, seen in first.items() if str(peer) not in uncertain}


def community_evidence(
    store: RuntimeStateStore, *, product: str, project: str,
    eligible_channel_peers: set[int | None] | None, eligible_group_peers: set[int | None] | None,
    start: datetime, completed: datetime,
) -> dict[str, list[str] | None]:
    """The final plan supplies verified READY + ELIGIBLE peers before UI truncation.

    Missing identities or registration dates leave a partial lower bound when
    some new peers were verified, otherwise None. Empty lists are measured zeroes.
    A stable digest allows a private union across
    refreshes, post changes and both formats without saving names or raw peer IDs.
    """
    categories = {"channels": eligible_channel_peers, "groups": eligible_group_peers}
    result: dict[str, list[str] | None] = dict.fromkeys(categories)
    if not start.tzinfo or not completed.tzinfo or completed < start:
        return result
    wanted = set()
    for peers in categories.values():
        if isinstance(peers, set):
            wanted.update(peer for peer in peers if _peer(peer))
    first = {}
    if wanted:
        try:
            first = _registrations(store, product, wanted, completed)
        except Exception:
            # A failed optional read cannot erase an independently measured empty set.
            pass
    partial = []
    for name, peers in categories.items():
        if not isinstance(peers, set):
            continue
        known = [peer for peer in peers if _peer(peer) and peer in first]
        new = sorted(
            sha256(f"{product}:{project}:{peer}".encode()).hexdigest()
            for peer in known if first[peer] >= start
        )
        if len(known) < len(peers):
            if not new:
                continue
            partial.append(name)
        result[name] = new
    if partial:
        result["partial"] = partial
    return result
