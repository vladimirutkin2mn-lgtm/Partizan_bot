"""Stage public peers mentioned by already-qualified Telegram communities."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_public_post_links import canonical_public_post, excluded_link_reason, is_community_candidate
from app.telegram_publisher_access import TelegramPublisherAccessGate

_PUBLIC_LINK = re.compile(r"(?i)(?<![\w./@:%?=&-])(?:https?://)?(?:t\.me|telegram\.me)/[^\s<>\"'()\[\]{}]+")
_PUBLIC_PATH = re.compile(r"/(?:s/)?([a-z][a-z0-9_]{4,31})(?:/[1-9][0-9]{0,14})?/?", re.I)
_ATTACHED_EXCLUSIONS = ("private", "bot", "unsupported", "self_link", "duplicate", "deferred")
_LINK_OUTCOMES = (*_ATTACHED_EXCLUSIONS, "known", "restricted", "added")
_ADDITIONAL_POST_AGE = timedelta(days=14)


@dataclass(frozen=True)
class LinkedCommunityScan:
    handles: tuple[str, ...]
    diagnostics: dict[str, int]


def public_link_diagnostics(stage: str, added: object, values: object) -> dict[str, int] | None:
    """Publish only complete, consistent aggregate evidence for an actual registry scan."""
    if stage != "registry" or type(added) is not int or not isinstance(values, dict):
        return None
    if set(values) != {"sources", "found", *_LINK_OUTCOMES}:
        return None
    if not all(type(n) is int and 0 <= n < 2**53 for n in values.values()):
        return None
    if added != values["added"] or (not values["sources"] and values["found"]):
        return None
    if sum(values[key] for key in _LINK_OUTCOMES) != values["found"]:
        return None
    return dict(values)


def _recent_channel_post(item: dict, now: datetime) -> bool:
    try:
        published = datetime.fromisoformat(item.get("published_at"))
        return published.tzinfo is not None and now - _ADDITIONAL_POST_AGE <= published <= now
    except (TypeError, ValueError, OverflowError):
        return False


def _source_batches(sources, counts: Counter):
    """Keep every peer's latest evidence ahead of additional saved channel posts."""
    now = datetime.now(UTC)
    additional = []
    for kind, meta in sources:
        own = str(meta.get("handle") or "").casefold()
        messages = {}
        for item in meta.get("recent_context") or ():
            if not isinstance(item, dict):
                continue
            key = str(item.get("message_id") or "")
            if key.isascii() and key.isdigit() and len(key) <= 15 and int(key) > 0:
                messages.setdefault(int(key), item)
        latest = messages.pop(max(messages), {}) if messages else {}
        yield own, _message_links(latest, counts, meta.get("linked_public_post_leads"))
        yield own, _links("ABOUT", meta.get("about"))
        linked = meta.get("linked_discussion_id")
        if meta.get("surface_kind") == "GROUP" and type(linked) is int and linked > 0:
            handle = meta.get("linked_broadcast_handle")
            if isinstance(handle, str) and is_community_candidate(handle):
                yield own, (("LINKED_CHANNEL", f"https://t.me/{handle}"),)
        if kind == "CHANNEL" and meta.get("surface_kind", kind) == "CHANNEL":
            for key in sorted(messages, reverse=True):
                if _recent_channel_post(messages[key], now):
                    additional.append((own, messages[key]))
    for own, item in additional:
        yield own, _message_links(item, counts)


def _message_links(item: dict, counts: Counter, fallback_posts=None):
    # Omitted URLs from hidden buttons/entities were discarded before storage.
    omitted = item.get("linked_url_exclusions")
    if isinstance(omitted, dict):
        for key in _ATTACHED_EXCLUSIONS:
            value = omitted.get(key)
            if type(value) is int and 0 < value <= 4096:
                counts[key] += value

    # A native post URL can be retained both in the body and as a canonical
    # reference. This is one occurrence, not an extra duplicate from Telegram.
    links = item.get("linked_post_urls", fallback_posts) or []
    visible_posts = set()
    for _, raw in _links("POST", item.get("text")):
        post = canonical_public_post(raw)
        if post and post in links:
            visible_posts.add(post)
            raw = post
        yield "POST", raw
    for link in links:
        if str(link) not in visible_posts:
            yield from _links("POST", link)
    for link in item.get("linked_community_urls") or ():
        yield from _links("POST", link)


def _links(origin, text):
    for match in _PUBLIC_LINK.finditer(str(text or "")):
        yield origin, match.group().rstrip(".,!;:…»")


def stage_linked_community_leads(store, product_id, *, limit=3) -> int:
    return len(stage_linked_handles(store, product_id, limit=limit))


def stage_linked_handles(store, product_id, *, limit=3) -> tuple[str, ...]:
    """Return just the public handles reserved by this call, in discovery order."""
    return scan_linked_communities(store, product_id, limit=limit).handles if limit > 0 else ()


def scan_linked_communities(store, product_id, *, limit=3) -> LinkedCommunityScan:
    """Scan the full snapshot after reaching the write cap, without extra lookups per deferred link."""
    registry = TelegramCommunityRegistry(store)
    rows = registry.list_for_product(product_id)
    restricted = TelegramPublisherAccessGate(store).restricted_handles(product_id) if rows else set()
    known = set()
    for row in rows:
        metadata = row.get("native_snapshot") or row.get("metadata") or {}
        known.add(str(metadata.get("handle") or "").casefold())
        known.update(alias[7:] for alias in row.get("aliases", []) if alias.startswith("handle:"))
    staged = []
    seen = set()
    counts = Counter({key: 0 for key in _LINK_OUTCOMES})
    sources = []
    for row in rows:
        meta = registry.hydrate_metadata(row)
        if meta.get("audience_decision") != "CONFIRMED" or meta.get("native_research_status") != "VERIFIED":
            continue
        sources.append((row.get("kind"), meta))
    for own, links in _source_batches(sources, counts):
        for origin, raw in links:
            url = urlsplit(raw if "://" in raw else "https://" + raw)
            path = _PUBLIC_PATH.fullmatch(url.path)
            handle = path[1].casefold() if path else ""
            if url.scheme != "https" or not is_community_candidate(handle):
                counts[excluded_link_reason(url.path, handle)] += 1
            elif handle == own:
                counts["self_link"] += 1
            elif handle in seen:
                counts["duplicate"] += 1
            elif handle in restricted:
                counts["restricted"] += 1
            elif handle in known:
                counts["known"] += 1
            elif len(staged) >= limit:
                counts["deferred"] += 1
            elif registry.stage_public_handle_if_new(
                product_id=product_id,
                handle=handle,
                title=handle,
                kind="UNKNOWN",
                metadata={
                    "source_type": "TELEGRAM_LINK",
                    "linked_from_handle": own,
                    "linked_from_source": origin,
                },
            ):
                staged.append(handle)
                counts["added"] += 1
            else:
                # A competing scan may have reserved this address first.
                counts["known"] += 1
            if handle and handle != own and url.scheme == "https":
                seen.add(handle)
    return LinkedCommunityScan(tuple(staged), {"sources": len(sources), "found": counts.total(), **counts})
