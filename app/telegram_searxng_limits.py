"""Persistent request limits for the one private SearXNG instance."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta

from app.customer_telegram_activity import timestamp

ENGINES = ("duckduckgo", "bing")
SLOT = timedelta(minutes=45)
PROJECT_GAP = 2 * SLOT
DAY = timedelta(days=1)
_EPOCH = datetime.min.replace(tzinfo=UTC)


def project_due(state: dict) -> datetime:
    # Honour any longer local wait persisted by the previous release.
    return max(timestamp(state.get("next_attempt_at")) or _EPOCH,
               (timestamp(state.get("last_attempt_at")) or _EPOCH) + PROJECT_GAP)


def _recent(shared, now):
    # A failed or crashed request still occupied its slot. No midnight reset.
    return [
        row for row in shared.get("history", [])
        if (timestamp(row["at"]) or _EPOCH) > now - DAY
    ]


def _engine_due(shared, recent, engine):
    attempts = [timestamp(row["at"]) for row in recent if row["engine"] == engine]
    return max(
        timestamp(shared.get("engine_waits", {}).get(engine)) or _EPOCH,
        attempts[-16] + DAY if len(attempts) >= 16 else _EPOCH,
    )


def service_due(shared, now, *, engines=ENGINES):
    recent = _recent(shared, now)
    return max(
        timestamp(shared.get("next_attempt_at")) or _EPOCH,
        timestamp(recent[-1]["at"]) + SLOT if recent else _EPOCH,
        timestamp(recent[-4]["at"]) + 4 * SLOT if len(recent) >= 4 else _EPOCH,
        timestamp(recent[-32]["at"]) + DAY if len(recent) >= 32 else _EPOCH,
        min(_engine_due(shared, recent, engine) for engine in engines),
    )


def reserve_slot(shared, state, now, *, engines=ENGINES):
    """Prefer the less used engine, breaking ties by the project's rotation."""
    recent = _recent(shared, now)
    counts = Counter(row["engine"] for row in recent)
    engine = min(
        (e for e in engines if _engine_due(shared, recent, e) <= now),
        key=lambda e: (counts[e], state.get("engine") == e),
    )
    return engine, {
        **shared, "next_attempt_at": (now + SLOT).isoformat(),
        "history": [*recent, {"at": now.isoformat(), "engine": engine}],
    }


def apply_refusal(claim, engine, failure, now):
    """A local gateway error covers the installation. Engine errors cover just that engine."""
    status = failure.status
    wait = max(0, failure.retry_after_seconds or 0)
    if status in {"BLOCKED", "ENGINE_BLOCKED"}:
        wait = max(wait, 48 * 3600)
    elif status in {"RATE_LIMITED", "ENGINE_RATE_LIMITED"}:
        wait = max(wait, 24 * 3600)
    elif status == "ENGINE_UNAVAILABLE":
        wait = max(wait, 6 * 3600)
    if not wait:
        return claim, None
    try:
        due = now + timedelta(seconds=wait)
    except OverflowError:
        due = datetime.max.replace(tzinfo=UTC)
    if status.startswith("ENGINE_"):
        waits = {**claim.get("engine_waits", {}), engine: due.isoformat()}
        return {**claim, "engine_waits": waits}, due.isoformat()
    return {**claim, "next_attempt_at": max(due, timestamp(claim["next_attempt_at"])).isoformat()}, None
