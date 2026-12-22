"""Stage public peers mentioned by already-qualified Telegram communities."""

import re
from urllib.parse import urlsplit

from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_public_post_links import is_community_candidate
from app.telegram_publisher_access import TelegramPublisherAccessGate

_PUBLIC_LINK = re.compile(r"(?i)(?<![\w./@:%?=&-])(?:https?://)?(?:t\.me|telegram\.me)/[^\s<>\"'()\[\]{}]+")
_PUBLIC_PATH = re.compile(r"/(?:s/)?([a-z][a-z0-9_]{4,31})(?:/[1-9][0-9]{0,14})?/?", re.I)


def _public_handles(text):
    for match in _PUBLIC_LINK.finditer(str(text or "")):
        raw = match.group().rstrip(".,!;:…»")
        url = urlsplit(raw if "://" in raw else "https://" + raw)
        path = _PUBLIC_PATH.fullmatch(url.path)
        if url.scheme != "https" or not path:
            continue
        handle = path[1].casefold()
        if is_community_candidate(handle):
            yield handle


def stage_linked_community_leads(store, product_id, *, limit=3) -> int:
    return len(stage_linked_handles(store, product_id, limit=limit))


def stage_linked_handles(store, product_id, *, limit=3) -> tuple[str, ...]:
    """Return just the public handles reserved by this call, in discovery order."""
    registry = TelegramCommunityRegistry(store)
    if limit <= 0:
        return ()
    rows = registry.list_for_product(product_id)
    if not rows:
        return ()
    blocked = TelegramPublisherAccessGate(store).restricted_handles(product_id)
    for row in rows:
        metadata = row.get("native_snapshot") or row.get("metadata") or {}
        blocked.add(str(metadata.get("handle") or "").casefold())
        blocked.update(alias[7:] for alias in row.get("aliases", []) if alias.startswith("handle:"))
    staged = []
    for row in rows:
        meta = registry.hydrate_metadata(row)
        if meta.get("audience_decision") != "CONFIRMED" or meta.get("native_research_status") != "VERIFIED":
            continue
        own = str(meta.get("handle") or "").casefold()
        recent = [item for item in meta.get("recent_context") or [] if isinstance(item, dict)]
        messages = [
            item
            for item in recent
            if str(item.get("message_id") or "").isascii() and str(item.get("message_id") or "").isdigit()
        ]
        latest = max(messages, key=lambda item: int(item["message_id"]), default={})
        # The top-level list is present on older snapshots; current records keep
        # hyperlink entities and button URLs with the message they came from.
        links = latest.get("linked_post_urls", meta.get("linked_public_post_leads")) or []
        sources = [
            ("POST", latest.get("text")),
            *(("POST", link) for link in links),
            *(("POST", link) for link in latest.get("linked_community_urls") or ()),
            ("ABOUT", meta.get("about")),
        ]
        for origin, text in sources:
            for handle in _public_handles(text):
                if handle == own or handle in blocked:
                    continue
                blocked.add(handle)
                if registry.stage_public_handle_if_new(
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
                    if len(staged) == limit:
                        return tuple(staged)
    return tuple(staged)
