"""Check the current group evidence for a saved target without granting access."""

import re

from app.runtime_store import RuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_suitability import group_suitability
from app.telegram_search_languages import search_languages


def verified_group_metadata(
    store: RuntimeStateStore, product_id, handle: str, peer: int | None,
) -> dict | None:
    """A saved action or opportunity alone cannot prove that a group is still suitable."""
    if type(peer) is not int or peer <= 0 or not isinstance(handle, str):
        return None
    name = handle.casefold()
    if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", name):
        return None
    registry = TelegramCommunityRegistry(store)
    rows = [
        row for row in registry.list_for_product(product_id)
        if str(row.get("url") or "").rstrip("/").casefold() == f"https://t.me/{name}"
    ]
    if len(rows) != 1 or rows[0].get("kind") != "GROUP":
        return None
    saved = registry.hydrate_metadata(rows[0])
    if (
        type(saved.get("telegram_entity_id")) is int and saved["telegram_entity_id"] == peer
        and str(saved.get("handle") or "").casefold() == name
        and saved.get("audience_decision") == "CONFIRMED"
    ):
        return saved
    return None


def group_target_allowed(store: RuntimeStateStore, product_id, handle: str, peer: int | None) -> bool:
    saved = verified_group_metadata(store, product_id, handle, peer)
    if not saved:
        return False
    intake = store.get("product_intake", str(product_id)) or {}
    return group_suitability(saved, search_languages(intake.get("product"))) == "ELIGIBLE"
