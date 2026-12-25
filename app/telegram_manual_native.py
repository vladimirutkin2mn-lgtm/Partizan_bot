"""Isolated Telegram source checks. Only the reservation and lead registry are shared."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_research import UnavailableTelegramResearchTransport, get_telegram_research_connector
from app.telegram_search_languages import _ADDRESS, _UNSAFE, _WORD, _analyst_label
from app.telegram_searxng_client import public_handle


def operator_handle(value: object) -> bool:
    """Share the strict public-address filter with the web journal."""
    return isinstance(value, str) and public_handle(f"https://t.me/{value}") == value


def safe_native_query(value: object) -> str | None:
    """Accept the plain words of a localized topic only, including on a later read."""
    # The anchor is at most 55 characters, followed by " сообщество" or a shorter suffix.
    if not isinstance(value, str) or not 2 <= len(value) <= 66:
        return None
    if _UNSAFE.search(value) or _ADDRESS.search(value) or _analyst_label(value):
        return None
    if sum(ch.isdigit() for ch in value) > 6:
        return None
    for word in value.split(" "):
        if not 2 <= len(word) <= 24 or not any(script.fullmatch(word) for script in _WORD.values()):
            return None
    return value


def _available(connector, similar):
    method = "recommend_public_channels" if similar else "discover"
    return (
        callable(getattr(connector, method, None))
        and not isinstance(getattr(connector, "_transport", None), UnavailableTelegramResearchTransport)
        and (not similar or getattr(connector, "supports_channel_recommendations", False) is True)
    )


def native_options(store, product_id, now) -> dict[str, dict]:
    """Read-only snapshot. No seed selection, queue changes or Telegram calls."""
    from app.community_first_telegram_adapter import (
        TELEGRAM_NATIVE_REPLENISH_COOLDOWN,
        TELEGRAM_NATIVE_REPLENISH_NAMESPACE,
        CommunityFirstTelegramDiscoveryAdapter,
    )

    key = str(product_id)
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, key) or {}
    actions = (store.get("growth_mandate", key) or {}).get("allowed_actions") or []
    connector = get_telegram_research_connector()
    stamp = CommunityFirstTelegramDiscoveryAdapter._replenishment_timestamp
    due = max(
        stamp(state.get("last_attempt_at")) + TELEGRAM_NATIVE_REPLENISH_COOLDOWN,
        stamp(state.get("next_attempt_at")),
    )
    flood = research_flood_wait_until(store, now=now, clear_expired=False)
    result = {}
    for source in ("NATIVE", "SIMILAR"):
        similar = source == "SIMILAR"
        if similar and "COMMENT" not in actions:
            result[source] = {"reason": "NO_CHANNELS"}
        elif not _available(connector, similar):
            result[source] = {"reason": "DISABLED"}
        elif flood:
            result[source] = {"reason": "FLOOD_WAIT", "retry_at": flood.isoformat()}
        elif now < due:
            result[source] = {"reason": "COOLDOWN", "retry_at": due.isoformat()}
        elif similar and state.get("last_query_kind") == "SIMILAR_CHANNELS":
            result[source] = {"reason": "SIMILAR_NEEDS_TEXT_SEARCH"}
        else:
            result[source] = {}
    return result


@dataclass(slots=True)
class ManualNativeAttempt:
    similar: bool
    allowed: tuple[str, ...]
    attempted: bool = False
    result: dict = field(default_factory=dict)
    seed: str | None = None
    handles: list[str] = field(default_factory=list)
    rejected: Counter = field(default_factory=Counter)

    def keep(self, handle):
        if operator_handle(handle) and handle not in self.handles and len(self.handles) < 20:
            self.handles.append(handle)

    def accepts(self, kind):
        if kind in self.allowed:
            return True
        self.rejected["FORMAT_DISABLED"] += 1
        return False

    def mark(self, status, reason, *, query, language, count, due, inspection):
        """Project the single selected operation, without persisting a scheduler stage."""
        if status == "FAILED_RETRYABLE":
            status, reason = "FAILED", "RETRYABLE_FAILED"
        elif status == "DEFERRED_RATE_LIMIT" and self.attempted:
            status = "FAILED"
        elif status in {"COMPLETED", "STAGED_UNVERIFIED"} and reason != "SIMILAR_SEED_UNAVAILABLE":
            status = "COMPLETED"
            self.result.update(added=count, handles=self.handles)
            if self.rejected:
                self.result["rejected"] = dict(self.rejected)
            if self.similar:
                self.result.update(checked=1, found=inspection["similar_returned"])
            elif "inspected_count" in inspection:
                self.result.update(checked=inspection["inspected_count"], found=inspection["unseen_count"])
        else:
            status = "SKIPPED"
        self.result.update(status=status, reason=reason, attempted=self.attempted)
        if inspection.get("recommendation_requested") is True and operator_handle(self.seed):
            self.result["seed"] = self.seed
        if due is not None:
            self.result["retry_at"] = due.isoformat()
        if self.attempted and (topic := safe_native_query(query)):
            # The seed is a separate field and never a free-text query.
            self.result["query"] = topic
            if language in {"en", "ru"}:
                self.result["language"] = language


async def run_native(adapter, product, icps, *, similar: bool, allowed: tuple[str, ...], now):
    allowed = tuple(kind for kind in ("CHANNEL", "GROUP") if kind in allowed)
    if not allowed or (similar and "CHANNEL" not in allowed):
        reason = "SIMILAR_CHANNELS_DISABLED" if similar else "NATIVE_QUERY_NOT_PLANNED"
        return {"status": "SKIPPED", "reason": reason, "attempted": False}
    if not _available(adapter._research_connector, similar):
        return {"status": "SKIPPED", "reason": "NATIVE_RESEARCH_UNAVAILABLE", "attempted": False}
    manual = ManualNativeAttempt(similar, allowed)
    await adapter.replenish_native(
        product, icps, confirmed_count=None, now=now, prospect_only=True,
        allow_topic_fallback=True, manual=manual,
    )
    return manual.result
