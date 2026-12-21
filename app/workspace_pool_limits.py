"""Read-only constraints for assigning internal Telegram draft work on one workspace.

The caller authenticates the workspace and verifies the senders independently.
A slot may support a draft. It is never a right to publish, join or spend.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.project_growth_snapshot import PLANNING_EVIDENCE_NAMESPACE, ProjectGrowthSnapshotService
from app.project_profile_assignments import CLAIMS
from app.runtime_store import RuntimeStateStore, SnapshotChange
from app.telegram_client_publishing import _MAX_PUBLISHES_PER_DAY, _MIN_PUBLISH_INTERVAL
from app.telegram_message_cadence import (
    AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS,
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    TELEGRAM_ACCOUNT_MESSAGE_INTERVAL,
)
from app.telegram_processed_targets import POOL_DRAFTS
from app.telegram_review_policy import telegram_review_policy

_DAY = timedelta(days=1)
_AUTH = "customer_telegram_automation_authorization"
_PROJECT = "customer_acquisition_projects"
_GUARD = "customer_telegram_publish_guard"
_FORMATS = ("COMMENT", "REPLY", "STANDALONE_POST")
_INVALID = (ValueError, TypeError, ArithmeticError, AttributeError, KeyError, OverflowError)


@dataclass(frozen=True, slots=True)
class PoolLimits:
    valid_until: datetime
    primary_grant_revision: tuple[str, bool, int] | None = field(default=None, repr=False)
    project_limit: int | None = None
    confirmed_24h: int = 0
    drafts_24h: int = 0
    unresolved: int = 0
    spendable_usd: Decimal | None = None
    execution_fee_usd: Decimal | None = None
    price_usd: Decimal | None = None
    fixed_usd: Decimal | None = None
    budget_limit: int | None = None
    fee_ceiling: int | None = None
    allowed_actions: tuple[str, ...] = ()
    slots: dict[int, tuple[datetime, ...]] = field(default_factory=dict)
    draft_blockers: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    # May include sensitive storage records. Never serialize the dataclass to an API.
    guards: tuple[SnapshotChange, ...] = field(default=(), repr=False, compare=False)

    @property
    def remaining_limit(self) -> int:
        return max(0, (self.project_limit or 0) - self.confirmed_24h - self.unresolved - self.drafts_24h)


def _money(raw):
    amount = Decimal(str(raw))
    if not amount.is_finite() or amount < 0 or amount > 10**12:
        raise ValueError
    return amount


def _current_draft(action, experiment, plays, now):
    # Old-plan texts and preview-only groups cannot consume the new work quota.
    if action.get("platform") != "TELEGRAM" or action.get("status") not in {"PREPARED", "APPROVED"}:
        return False
    play = plays.get(experiment.get("distribution_play_id"))
    prepared = timestamp(action.get("prepared_at"))
    return bool(
        play and prepared and now - _DAY <= prepared <= now
        and action.get("id") == experiment["action_id"] and action.get("experiment_id") == experiment["id"]
        and action.get("opportunity_id") == experiment.get("opportunity_id") == play["opportunity_id"]
        and action.get("action_type") == play["action_type"]
        and action.get("distribution_identity_id") == play["selected_identity_id"]
        and not (action.get("operational_metadata") or {}).get("telegram_group_review_only")
    )


def _budget_and_drafts(store, snapshot, project, mandate, now, blockers, consumed, guards):
    # Growth Balance already subtracts holds and the launch limit. Compare
    # the independent mandate headroom, never debit a reservation twice.
    wallet = snapshot.wallet
    if wallet.reconciliation_required:
        blockers.append("wallet_reconciliation_required")
    if wallet.spendable_usd is None or wallet.used_usd is None or wallet.reserved_usd is None:
        raise ValueError
    generation = store.get("distribution_play_generation", snapshot.product_id) or {}
    plays = {
        p["id"]: p for p in generation.get("plays", [])
        if generation.get("product_id") == snapshot.product_id
        and generation.get("product_revision_id") == snapshot.product_revision
        and p.get("platform") == "TELEGRAM" and p.get("status") == "READY"
        and p.get("action_type") in _FORMATS and p.get("selected_identity_id")
    }
    drafts = set()
    for preview in store.list_namespace(POOL_DRAFTS, match={"project_id": snapshot.project_id}):
        if preview.get("product_id") != snapshot.product_id:
            continue
        at = timestamp(preview.get("created_at"))
        if not at or at > now:
            raise ValueError
        if preview["status"] in {"READY", "UNKNOWN", "RESERVED"} and now - _DAY <= at:
            drafts.add(preview["id"])
    total, today, running = Decimal(0), Decimal(0), 0
    for row in store.list_namespace("distribution_experiment", match={"product_id": snapshot.product_id}):
        running += row.get("status") == "RUNNING"
        matching = {"experiment_id": row["id"]}
        for entry in store.list_namespace("distribution_experiment_spend", match=matching):
            amount = _money(entry["amount"])
            at = timestamp(entry["occurred_at"])
            if not at or at > now:
                raise ValueError
            total += amount
            if at.date() == now.date():
                today += amount
        action = store.get("distribution_action", str(row.get("action_id"))) or {}
        if _current_draft(action, row, plays, now) and action["id"] not in consumed:
            drafts.add(action["id"])
            guards.append(("distribution_action", action["id"], action, action))
        if action.get("action_type") == "PAID_CAMPAIGN" and action.get("platform") in {"INSTAGRAM", "TIKTOK"}:
            from app.paid_lifecycle_audit import PaidLifecycleService

            state = PaidLifecycleService(store).get(UUID(action["id"]))
            if state.requires_reconciliation or state.state in {
                "UNKNOWN", "ACTIVATION_ATTEMPTED", "RECONCILIATION_REQUIRED",
            }:
                blockers.append("wallet_reconciliation_required")
    maximum = mandate.get("max_concurrent_running_experiments")
    if maximum is not None and (type(maximum) is not int or running >= maximum):
        blockers.append("experiment_limit_reached")
    cap = _money(mandate["total_budget_cap"])
    if project.get("budget_usd") is not None:
        cap = min(cap, _money(project["budget_usd"]))
    headroom = cap - max(total, wallet.used_usd) - wallet.reserved_usd
    daily = _money(mandate["max_autonomous_spend_per_day"]) - today
    return max(Decimal(0), min(wallet.spendable_usd, headroom, daily)), len(drafts)


def _history(store, project, accounts, guard, now, blockers):
    # The guard and the legacy receipt describe the same confirmed send.
    # Use the higher count instead of counting both; the guard has no action ID.
    cutoff = now - _DAY
    project_times = []
    if guard is not None:
        if guard.get("project_id") != project or not isinstance(guard.get("history"), list):
            raise ValueError
        for item in guard["history"]:
            at = timestamp(item["published_at"])
            if not at or at > now:
                raise ValueError
            if at >= cutoff:
                project_times.append(at)
    first = max(project_times, default=now - _DAY) + _MIN_PUBLISH_INTERVAL
    latest = dict.fromkeys(accounts, now - _DAY)
    executed, pending = set(), set()
    for author in accounts:
        match = None if store.ephemeral else {"metadata": {"telegram_user_id": author}}
        for row in store.list_namespace(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, match=match):
            meta = row.get("metadata") or {}
            if meta.get("telegram_user_id") != author:
                continue
            outcome = row["outcome"]
            at = timestamp(row.get("published_at") or row.get("created_at"))
            if not at or at > now:
                raise ValueError
            if outcome == "UNAVAILABLE":
                continue
            if outcome == "FAILED" and not (
                meta.get("provider_error_type") or meta.get("error_code") in AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS
            ):
                continue
            if outcome not in {"EXECUTED", "IN_PROGRESS", "FAILED"}:
                raise ValueError
            # The old publisher only keeps a rolling guard for failed attempts.
            # A still-open call and explicit P7 UNKNOWN require reconciliation.
            if at < cutoff and outcome != "IN_PROGRESS":
                continue
            if outcome == "EXECUTED":
                executed.add(row["action_id"])
                first = max(first, at + _MIN_PUBLISH_INTERVAL)
            else:
                pending.add(row["action_id"])
            latest[author] = max(latest[author], at)
    confirmed = max(len(project_times), len(executed))
    for claim in store.list_namespace(CLAIMS, match={"project_id": project}):
        if claim["status"] == "PROVEN_NO_EFFECT":
            continue
        at = timestamp(claim.get("closed_at") or claim["slot_at"])
        if not at:
            raise ValueError
        if claim["status"] in {"UNKNOWN", "RESERVED"}:
            pending.add(claim["action_id"])
        elif claim["status"] == "SIMULATED_CONFIRMED" and cutoff <= at <= now:
            if claim["action_id"] not in executed:
                confirmed += 1
                executed.add(claim["action_id"])
        elif claim["status"] != "SIMULATED_CONFIRMED" or at > now:
            raise ValueError
        for author in accounts:
            if claim["native_key"] == f"TELEGRAM:{author}":
                latest[author] = max(latest[author], at)
    if pending:
        blockers.append("telegram_outcome_unknown")
    first_by_sender = {
        a: max(now, first, t + TELEGRAM_ACCOUNT_MESSAGE_INTERVAL) for a, t in latest.items()
    }
    return confirmed, len(pending), first_by_sender, pending | executed


def workspace_limits(
    store: RuntimeStateStore, project_id: UUID | str, account_ids: tuple[int, ...], *, now: datetime,
) -> PoolLimits:
    if now.utcoffset() is None or any(type(a) is not int or a <= 0 for a in account_ids):
        raise ValueError("invalid_planning_inputs")
    key, now = str(project_id), now.astimezone(UTC)
    until = now + _DAY
    guards: list[SnapshotChange] = []

    def read(namespace, ident):
        row = store.get(namespace, ident)
        if row is not None:
            guards.append((namespace, ident, row, row))
        return row

    project = read(_PROJECT, key) or {}
    product = project.get("product_id")
    if (
        not product or project.get("id") != key or project.get("archived_at") or project.get("deleted_at")
        or project.get("status") in {"ARCHIVED", "DELETED"}
    ):
        return PoolLimits(now, reasons=("project_inactive",), draft_blockers=("project_inactive",))
    blockers, warnings = [], []
    if project.get("autopilot_pause_reason") or project.get("status") == "PAUSED":
        blockers.append("project_paused")
    channels, publishers = project.get("channel_preferences"), project.get("channel_publisher_modes")
    if (
        not isinstance(channels, dict) or channels.get("TELEGRAM") != "AUTO"
        or not isinstance(publishers, dict) or publishers.get("TELEGRAM") != "CLIENT_OWNED"
    ):
        blockers.append("telegram_channel_inactive")
    if telegram_review_policy(project) != "REQUIRE_APPROVAL" or project.get("telegram_review_policy") not in (
        None, "REQUIRE_APPROVAL",
    ):
        blockers.append("telegram_manual_review_required")
    auth = read(_AUTH, key) or {}
    authorized = timestamp(auth.get("authorized_at"))
    if (
        auth.get("project_id") != key or auth.get("status") != "ENABLED"
        or not authorized or authorized > now or auth.get("paused_at") or auth.get("revoked_at")
    ):
        blockers.append("telegram_authorization_missing")
    # The connected sender's membership scope is independent of the pool's
    # private draft permission. Never pass that scope to a candidate account.
    joins = auth.get("allow_community_joins", False)
    if type(joins) is not bool:
        blockers.append("telegram_authorization_missing")
    limit = auth.get("max_publishes_per_day")
    if type(limit) is not int or not 1 <= limit <= _MAX_PUBLISHES_PER_DAY:
        limit = None
        blockers.append("telegram_limit_unknown")
    grant_revision = (
        (authorized.isoformat(), joins, limit)
        if authorized and type(joins) is bool and limit is not None else None
    )
    mandate = read("growth_mandate", product) or {}
    start, end = (timestamp(mandate.get(k)) for k in ("effective_from", "effective_until"))
    if (
        mandate.get("status") != "ACTIVE" or mandate.get("product_id") != product
        or not isinstance(mandate.get("allowed_platforms"), list)
        or "TELEGRAM" not in mandate["allowed_platforms"]
        or (mandate.get("effective_from") is not None and (not start or start > now))
        or (mandate.get("effective_until") is not None and (not end or end <= now))
    ):
        blockers.append("telegram_mandate_inactive")
    if end:
        until = min(until, end)
    allowed = mandate.get("allowed_actions")
    actions = tuple(a for a in _FORMATS if isinstance(allowed, list) and a in allowed)
    if not actions or mandate.get("autonomous_prepare") is not True:
        blockers.append("telegram_drafts_disabled")
    try:
        confirmed, unresolved, first, consumed = _history(
            store, key, tuple(dict.fromkeys(account_ids)), read(_GUARD, key), now, blockers,
        )
    except _INVALID:
        confirmed, unresolved, first, consumed = 0, 0, {}, set()
        blockers.append("telegram_history_invalid")

    drafts = 0
    budget = price = fixed = fee = budget_limit = fee_ceiling = None
    try:
        read("product_intake", product)
        read(PLANNING_EVIDENCE_NAMESPACE, key)
        read("customer_growth_balance_launch_limits", key)
        snapshot = ProjectGrowthSnapshotService(store).capture(project, days=1, now=now)
        if snapshot.product_id != product or not snapshot.product_revision:
            blockers.append("project_inactive")
        if not snapshot.mechanism_supported and "forecast_channels_missing" not in snapshot.diagnostics:
            blockers.append("telegram_channel_inactive")
        if not snapshot.facts.legacy_connected_profiles:
            blockers.append("telegram_authorization_missing")
        confirmed = max(confirmed, snapshot.facts.confirmed_telegram_publications)
        if (snapshot.configured_max_cac_usd is not None
                or "configured_max_cac_invalid" in snapshot.diagnostics):
            warnings.append("tracking_required")
        budget, drafts = _budget_and_drafts(
            store, snapshot, project, mandate, now, blockers, consumed, guards,
        )
        # The ongoing customer channel can have a legacy empty list of
        # forecasting channels. Use its configured execution charge even then.
        fee = _money(get_settings().partizan_telegram_execution_fee_usd)
        fee_ceiling = int(budget // fee) if fee else None
        if snapshot.planning_evidence_revision:
            until = min(until, timestamp(snapshot.planning_evidence_valid_until))
            if limit is not None:
                limit = min(limit, snapshot.planning.project_limit)
            price = _money(snapshot.planning.price_per_action_usd)
            fixed = _money(snapshot.planning.fixed_cost_usd)
            budget_limit = int((budget - fixed) // price) if price and budget >= fixed else 0
            if not price and budget >= fixed and snapshot.planning.free_tariff_allowed:
                budget_limit = limit
        else:
            warnings.append("telegram_tariff_incomplete")
        if budget <= 0 or fee_ceiling == 0 or budget_limit == 0:
            blockers.append("budget_exhausted")
    except _INVALID:
        blockers.append("wallet_unavailable")

    remaining = max(0, (limit or 0) - confirmed - unresolved - drafts)
    if limit is not None and not remaining:
        blockers.append("telegram_limit_reached")
    slots = {
        a: tuple(slot for i in range(remaining)
                 if (slot := at + i * TELEGRAM_ACCOUNT_MESSAGE_INTERVAL) < until)
        for a, at in first.items()
    }
    return PoolLimits(
        valid_until=until, primary_grant_revision=grant_revision,
        project_limit=limit, confirmed_24h=confirmed, unresolved=unresolved,
        drafts_24h=drafts,
        spendable_usd=budget, execution_fee_usd=fee, price_usd=price, fixed_usd=fixed,
        budget_limit=budget_limit, fee_ceiling=fee_ceiling, allowed_actions=actions, slots=slots,
        draft_blockers=tuple(dict.fromkeys(blockers)), reasons=tuple(dict.fromkeys(blockers + warnings)),
        guards=tuple(guards),
    )


def limits_still_valid(
    store: RuntimeStateStore, project_id: UUID | str, limits: PoolLimits, *, now: datetime,
) -> bool:
    """Cheap revocation check between probes, never a substitute for the final full capture."""
    if (now.utcoffset() is None or now >= limits.valid_until or limits.draft_blockers
            or not limits.remaining_limit or not set(_FORMATS).intersection(limits.allowed_actions)):
        return False
    key = str(project_id)
    rows = {(ns, k): old for ns, k, old, _ in limits.guards}
    project = rows.get((_PROJECT, key))
    if not project or project.get("id") != key or not project.get("product_id"):
        return False
    product = project["product_id"]
    required = ((_PROJECT, key), (_AUTH, key), ("growth_mandate", product), ("product_intake", product))
    optional = ((_GUARD, key), ("customer_growth_balance_launch_limits", key),
                (PLANNING_EVIDENCE_NAMESPACE, key))
    # An absent guard (e.g. the very first publication) is significant too.
    return all(k in rows for k in required) and all(
        store.get(*k) == rows.get(k) for k in (*required, *optional)
    )
