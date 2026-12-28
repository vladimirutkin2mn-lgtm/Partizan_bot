"""Size the next Telegram research batch from saved evidence only.

The caller checks current discovery permissions. This estimate is not an
execution grant, and work already awaiting review is not a second opportunity.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.customer_telegram_communities import SNAPSHOT_DISPLAY_WINDOW, timestamp
from app.runtime_store import RuntimeStateStore
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_target_selection import TelegramTargetSelection

VERIFICATION_BATCH = 3


@dataclass(frozen=True, slots=True)
class Demand:
    # A missing format justifies a free query even if no checks are affordable.
    gaps: tuple[str, ...]
    channels: int
    groups: int
    daily: int

    @property
    def ready(self) -> int:
        return self.channels + self.groups

    @property
    def needed(self) -> int:
        """Shared verification allowance, independent of the free collection queue."""
        return max(0, min(VERIFICATION_BATCH, self.daily - self.ready))


def _stock(selection: TelegramTargetSelection) -> dict[str, int]:
    # These two counters cover the full deduplicated selection, even when the
    # customer-visible trace stops at 50 rows. Never sum preflight READY counts.
    counts = {"CHANNEL": selection.draftable_channels, "GROUP": selection.draftable_groups}
    eligible, reserved = set(), set()
    for row in selection.targets:
        if not row.handle or row.access != "READY" or row.mode == "UNKNOWN":
            continue
        surface = "CHANNEL" if row.mode == "CHANNEL_COMMENT" else "GROUP"
        key = surface, row.handle
        if row.reason == "ELIGIBLE":
            # Two different group formats can refer to a single conversation.
            if surface == "GROUP" and key in eligible:
                counts[surface] -= 1
            eligible.add(key)
        elif (
            row.reason in {"PENDING", "GROUP_DRAFT_PENDING", "GROUP_DRAFT_AVAILABLE"}
            and row.comment_review in (None, "RESTORED")
            and row.draft_reason not in {"NO_FRESH_CONTEXT", "UNSUITABLE_CONTEXT", "HANDLED"}
        ):
            reserved.add(key)
    for surface, _ in reserved - eligible:
        counts[surface] += 1
    return counts


def demand_for(
    store: RuntimeStateStore, *, product_id, project_id, allowed: tuple[str, ...], now: datetime,
) -> Demand | None:
    """None means the last scan cannot establish a shortage. Zero is valid evidence."""
    key, project = str(product_id), str(project_id)
    if not allowed or not set(allowed) <= {"CHANNEL", "GROUP"}:
        return None
    now = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    run = store.get(REFRESH_NAMESPACE, key) or {}
    completed = timestamp(run.get("last_success_at"))
    started = timestamp(run.get("attempted_at", run.get("last_success_at")))
    eligible = run.get("telegram_draftable_target_count")
    if (
        run.get("status") != "REFRESHED" or run.get("product_id") != key
        or run.get("telegram_preflight_project_id") != project
        or not started or not completed or not started <= completed <= now
        or completed <= now - SNAPSHOT_DISPLAY_WINDOW or type(eligible) is not int or eligible < 0
    ):
        return None
    if "telegram_preflight_ready" in run:
        verified = run["telegram_preflight_ready"]
        if type(verified) is not int or verified < eligible:
            return None
    selection = TelegramTargetSelection.from_saved(run.get("telegram_target_selection"), eligible)
    if not selection or selection.draftable_channels is None or selection.draftable_groups is None:
        return None

    grant = store.get("customer_telegram_automation_authorization", project) or {}
    connection = store.get("customer_telegram_connection", project) or {}
    # Use the same one-per-day planning default as TelegramAutomationView for
    # projects with no explicit cap. An invalid configured cap is not a default.
    daily = grant.get("max_publishes_per_day", 1)
    if (
        type(daily) is not int or not 1 <= daily <= 10
        or grant.get("status") in {"PAUSED", "REVOKED"} or grant.get("paused_at") or grant.get("revoked_at")
    ):
        return None
    for record, field in ((grant, "authorized_at"), (connection, "connected_at")):
        if record.get("project_id", project) != project:
            return None
        if record.get(field) is not None:
            observed = timestamp(record[field])
            if not observed or observed > started:
                return None

    stock = _stock(selection)
    channels = stock["CHANNEL"] if "CHANNEL" in allowed else 0
    groups = stock["GROUP"] if "GROUP" in allowed else 0
    # Prefer the missing format. Broaden only when both are covered but the day is short.
    missing = tuple(kind for kind in allowed if not stock[kind])
    gaps = missing or (allowed if channels + groups < daily else ())
    return Demand(gaps, channels, groups, daily)
