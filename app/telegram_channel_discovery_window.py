"""Count newly registered channels that qualified for a new comment in the final plan."""

from datetime import datetime, timedelta
from hashlib import sha256
from string import hexdigits

from app.customer_telegram_communities import timestamp
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
from app.telegram_processed_targets import telegram_target_peer

WINDOW = timedelta(hours=72)


def _read_window(value, end):
    if not isinstance(value, dict) or not isinstance(value.get("channels"), dict):
        return None
    since = timestamp(value.get("since"))
    if not since or not end - WINDOW <= since <= end:
        return None
    for key, raw in value["channels"].items():
        seen = timestamp(raw)
        if (not isinstance(key, str) or len(key) != 64 or not set(key).issubset(hexdigits)
                or not seen or not since <= seen <= end):
            return None
    return since, value["channels"]


def public_channel_window(saved):
    """Only aggregates leave the owner-scoped refresh record."""
    end = timestamp(saved.get("last_success_at"))
    window = end and _read_window(saved.get("telegram_channel_window"), end)
    if window:
        since, channels = window
        return {"since": since, "count": len(channels)}
    return None


def channel_window(store, product_id, project_id, previous, peers: set[int], start: datetime, end: datetime):
    """Keep the first registration date, never renew it on a second post or a rename."""
    since, channels = max(start, end - WINDOW), {}
    if (previous and previous.get("product_id") == str(product_id)
            and previous.get("telegram_preflight_project_id") == str(project_id)):
        last = timestamp(previous.get("last_success_at"))
        window = last and last <= start and _read_window(previous.get("telegram_channel_window"), last)
        if window:
            since = max(window[0], end - WINDOW)
            channels = {key: raw for key, raw in window[1].items() if timestamp(raw) >= since}
    if peers:
        first_seen = {}
        for row in store.list_namespace(
            TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, match={"product_id": str(product_id)},
        ):
            peer = telegram_target_peer(row.get("native_snapshot") or row.get("metadata") or {})
            seen = timestamp(row.get("first_seen_at"))
            if peer in peers and seen and seen <= end:
                first_seen[peer] = min(first_seen.get(peer, seen), seen)
        for peer, seen in first_seen.items():
            key = sha256(f"{product_id}:{project_id}:{peer}".encode()).hexdigest()
            if seen >= since:
                channels.setdefault(key, seen.isoformat())
    return {"since": since.isoformat(), "channels": channels}
