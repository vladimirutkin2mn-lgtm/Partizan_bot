"""P5 non-authorizing integration: trusted pool, strategy, current plan and P4.

The preview is read-only. A separate, internal reviewer can persist an exact
decision with version checks and renew a settled synthetic schedule. No HTTP
write, external action, or new assignment is authorized by a decision.
"""
from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.account_pool_telegram import parse_telegram_applications
from app.community_catalog import LANGUAGES, MARKETS
from app.community_catalog_planning import CatalogPlan, CatalogRequest, plan_catalog
from app.community_evidence_revision import evidence_guard
from app.community_targets import ACCESS_NAMESPACE, AccountIdentity, CommunityTargets, TargetCandidate
from app.config import Settings
from app.profile_allocation_planner import AllocationPlan, ProfileSlot, plan_allocation
from app.project_growth_plan_store import GrowthPlanVersionStore, fingerprint
from app.project_growth_planner import PlanningRequest, PlanningSnapshot
from app.project_growth_progress import isolated_execution
from app.project_profile_assignments import (
    BINDINGS,
    CLAIMS,
    SCOPES,
    ProfileAssignments,
    ReadyPoolAccount,
    scope_open,
)
from app.project_profile_strategy import (
    StrategyContext,
    StrategyRequirement,
    StrategyVersion,
    StrategyVersionStore,
    resolve_strategy_plan,
)
from app.runtime_store import RuntimeStateStore

CAPACITY_NAMESPACE = "profile_allocation_capacity_v1"
ALLOCATION_DECISION_NAMESPACE = "profile_allocation_decision_v1"
ALLOCATION_DECISION_HISTORY = "profile_allocation_decision_history_v1"
_MAX_EVIDENCE_AGE = timedelta(hours=24)
_MAX_CANDIDATES = 200
_MAX_PROFILES = 3
_MAX_SLOTS_PER_ACCOUNT = 10


def _time(value: str | datetime) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime) or parsed.utcoffset() is None:
        raise ValueError("INVALID_CAPACITY_TIME")
    return parsed.astimezone(UTC)


def _uuid(value: object) -> str:
    return str(UUID(str(value)))


def _nonnegative(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _positive(value: object) -> bool:
    return _nonnegative(value) and value > 0


def capacity_evidence(
    store: RuntimeStateStore, context: StrategyContext, version: StrategyVersion, *, now: datetime,
) -> dict | None:
    """Return the exact scoped, reviewed capacity row or deny it entirely.

    A reviewed internal record is not a mandate, provider license or verified
    future right. Slot timestamps are explicitly supplied and bounded.
    """
    now = _time(now)
    row = deepcopy(store.get(CAPACITY_NAMESPACE, context.project_id))
    expected = {
        "project_id": context.project_id, "product_id": context.product_id,
        "product_revision": context.product_revision, "segment_id": context.segment_id,
        "segment_revision": context.segment_revision, "goal_revision": context.goal_revision,
        "plan_id": context.plan_id, "plan_revision": context.plan_revision,
        "input_digest": context.input_digest, "strategy_id": version.strategy_id,
        "strategy_revision": version.revision,
    }
    if not isinstance(row, dict) or any(row.get(key) != value for key, value in expected.items()):
        return None
    try:
        if row.get("approved") is not True or not _positive(row.get("revision")):
            return None
        if not _uuid(row["reviewed_by"]):
            return None
        observed, until = (_time(row[key]) for key in ("observed_at", "valid_until"))
        if not observed <= now < until <= observed + _MAX_EVIDENCE_AGE:
            return None
        if until > _time(version.spec.valid_until):
            return None
        accounts, limits = row["accounts"], row["community_limits"]
        if (
            not isinstance(accounts, list) or len(accounts) > _MAX_PROFILES
            or not isinstance(limits, dict) or len(limits) > _MAX_CANDIDATES
            or any(
                not isinstance(key, str)
                or not re.fullmatch(r"TELEGRAM:(CHAT|CHANNEL):[1-9][0-9]{0,18}", key)
                or not _nonnegative(value)
                for key, value in limits.items()
            )
        ):
            return None
        ids, identities = set(), set()
        for account in accounts:
            account_id = _uuid(account["account_id"])
            native = account["native_id"]
            if (
                account_id != account["account_id"] or account_id in ids
                or not _positive(native) or native in identities
                or not _nonnegative(account["account_revision"])
                or not _nonnegative(account["session_revision"])
                or any(
                    not isinstance(account[field], list)
                    or any(type(value) is not str or value not in allowed for value in account[field])
                    for field, allowed in (("languages", LANGUAGES), ("markets", MARKETS))
                )
                or not isinstance(account["slots"], list)
                or len(account["slots"]) > _MAX_SLOTS_PER_ACCOUNT
            ):
                return None
            slots = tuple(_time(value) for value in account["slots"])
            if len(set(slots)) != len(slots) or any(not observed <= slot < until for slot in slots):
                return None
            ids.add(account_id)
            identities.add(native)
        return row
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def capacity_account(
    evidence: dict, ready: ReadyPoolAccount, spec, *, now: datetime,
) -> tuple[datetime, ...] | None:
    """Match evidence to exact current pool identity/session and strategy."""
    row = next(
        (item for item in evidence["accounts"] if item["account_id"] == ready.account_id), None,
    )
    if (
        row is None or row["native_id"] != ready.identity.native_account_id
        or row["account_revision"] != ready.account_revision
        or row["session_revision"] != ready.session_revision
        or spec.language not in row["languages"] or spec.market not in row["markets"]
    ):
        return None
    now = _time(now)
    return tuple(sorted(slot for value in row["slots"] if (slot := _time(value)) >= now))


@dataclass(frozen=True)
class _Projection:
    context: StrategyContext
    version: StrategyVersion
    evidence: dict
    profiles: tuple[ReadyPoolAccount, ...]
    slots: tuple[ProfileSlot, ...]
    catalog: CatalogPlan
    pricing: PlanningSnapshot
    scenario: dict
    count_ready: int
    count_compatible: int
    community_limits: dict[str, int]
    assignment_scope: dict | None
    daily_limit: int
    claims: tuple[dict, ...]
    access_digest: str
    review_valid_until: datetime


def _compatible_binding(account: ReadyPoolAccount, ctx: StrategyContext, version: StrategyVersion) -> bool:
    binding = account.binding
    return binding is None or (
        binding.project_id == ctx.project_id and binding.product_id == ctx.product_id
        and binding.plan_revision == ctx.plan_revision
        and binding.strategy_id == version.strategy_id and binding.strategy_revision == version.revision
    )


def _catalog_snapshot(
    store: RuntimeStateStore, context: StrategyContext, version: StrategyVersion,
    profiles: tuple[AccountIdentity, ...], candidates: tuple[TargetCandidate, ...], *, now: datetime,
) -> CatalogPlan:
    return plan_catalog(store, CatalogRequest(
        project_id=context.project_id, product_id=context.product_id,
        product_revision=context.product_revision, segment_id=context.segment_id,
        segment_revision=context.segment_revision, method=version.spec.method,
        filters=version.spec.filters, profiles=profiles, candidates=candidates,
    ), now=now)


def _empty_result(
    reason: str, *, plan_revision: int, count_ready: int = 0, count_compatible: int = 0,
) -> dict:
    return {
        "status": reason, "plan_revision": plan_revision, "ready_profiles": count_ready,
        "compatible_profiles": count_compatible, "options": [], "selected": None,
        "evaluated": 0, "paid_searches": 0, "execution_authorized": False,
        "allocation_authorized": False,
    }


def _read_projection(
    store: RuntimeStateStore, settings: Settings, *, project_id: UUID, expected_plan_revision: int,
    segment_id: UUID, requirement: StrategyRequirement, candidates: tuple[TargetCandidate, ...],
    now: datetime,
) -> _Projection | dict:
    context, snapshot, scenario = resolve_strategy_plan(
        store, project_id, segment_id, now=now, expected_plan_revision=expected_plan_revision,
    )
    selection = StrategyVersionStore(store).select(context, requirement, now=now)
    version = selection.version
    if version is None:
        return _empty_result("STRATEGY_REVIEW_REQUIRED", plan_revision=context.plan_revision)
    if not settings.account_pool_enabled:
        return _empty_result("POOL_DISABLED", plan_revision=context.plan_revision)
    managed_preview = "managed_forecast_only" in snapshot.diagnostics
    if managed_preview:
        from app.project_growth_supply import operational_candidates, operational_capacity

        # A managed forecast has no grant to use the customer's session or
        # replace the approved capacity record. Scope both inputs to P2.
        evidence = operational_capacity(store, context, version, now=now)
        permitted = tuple(
            c for c in operational_candidates(store, context, version, now=now)
            if c.format in requirement.formats
        )
        if candidates and not set(candidates).issubset(permitted):
            raise ValueError("INVALID_CAPACITY_TARGET")
        candidates = candidates or permitted
    else:
        evidence = capacity_evidence(store, context, version, now=now)
    if evidence is None:
        return _empty_result("CAPACITY_EVIDENCE_REQUIRED", plan_revision=context.plan_revision)
    # No arbitrary native IDs or permission claims accepted from callers.
    applications = parse_telegram_applications(settings.account_pool_telegram_applications)
    saved = GrowthPlanVersionStore(store).get_current(context.project_id, context.product_id)
    if not saved or saved["id"] != context.plan_id:
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    plan_start = _time(saved["created_at"])
    plan_end = plan_start + timedelta(days=scenario["days"])
    if not plan_start <= now < plan_end:
        raise ValueError("ALLOCATION_PLAN_PERIOD_EXPIRED")
    review_valid_until = min(
        _time(evidence["valid_until"]), _time(version.spec.valid_until), plan_end,
        _time(snapshot.planning_evidence_valid_until) if snapshot.planning_evidence_valid_until else plan_end,
    )
    assignment_scope = store.get(SCOPES, context.project_id)
    active_claims = tuple(
        row for row in store.list_namespace(CLAIMS, match={"project_id": context.project_id})
        if row["status"] != "PROVEN_NO_EFFECT"
    )
    occupied_slots = {(row["native_key"], _time(row["slot_at"])) for row in active_claims}
    claimed_keys = {row["target_key"] for row in active_claims}
    authorization = store.get("customer_telegram_automation_authorization", context.project_id) or {}
    daily_limit = evidence["daily_limit"] if managed_preview else authorization.get("max_publishes_per_day")
    pricing = snapshot.planning
    if (
        pricing.project_limit is None or not _positive(daily_limit) or daily_limit > 10
        or (not managed_preview and (
            authorization.get("project_id") != context.project_id
            or authorization.get("status") != "ENABLED" or not snapshot.telegram_authorization_revision
        ))
    ):
        return _empty_result("PLAN_ECONOMICS_OR_LIMITS_REQUIRED", plan_revision=context.plan_revision)
    profile_daily_limit = (
        min(pricing.actions_per_profile_day, daily_limit)
        if snapshot.planning_evidence_revision else daily_limit
    )
    assignment_service = ProfileAssignments(store, applications)
    ready = tuple(
        row for row in assignment_service.available_accounts(
            context.project_id, "PUBLISH", now=now,
        ) if row.status == "AUTHORIZED"
    )
    compatible = []
    schedule_times: dict[AccountIdentity, tuple[datetime, ...]] = {}
    for account in ready:
        if managed_preview and account.binding is not None:
            continue
        slots = capacity_account(evidence, account, version.spec, now=now)
        if slots:
            slots = tuple(
                slot for slot in slots
                if (account.identity.key, slot) not in occupied_slots and slot < review_valid_until
                and assignment_service.ready_account(account.account_id, "PUBLISH", now=slot) is not None
            )
        if slots and _compatible_binding(account, context, version):
            compatible.append(account)
            schedule_times[account.identity] = slots
    # Use the earliest usable slot, consistently with the P2 supply window.
    # An old reservation is still charged to the quota until it ages out.
    earliest = min((at for times in schedule_times.values() for at in times), default=now)
    recent = tuple(
        row for row in active_claims
        if row["status"] == "UNKNOWN"
        or earliest - _MAX_EVIDENCE_AGE <= _time(row["slot_at"]) < _time(evidence["valid_until"])
    )
    for identity, times in schedule_times.items():
        used = sum(row["native_key"] == identity.key for row in recent)
        schedule_times[identity] = times[:max(0, profile_daily_limit - used)]
    compatible = [account for account in compatible if schedule_times[account.identity]]
    # Evidence is capped to three unique account IDs, with existing compatible
    # bindings listed first. No unrelated account data leaves the operator API.
    profiles = tuple(sorted(compatible, key=lambda item: (item.binding is None, item.account_id)))
    if not profiles:
        return _empty_result(
            "NO_COMPATIBLE_PROFILES", plan_revision=context.plan_revision, count_ready=len(ready),
        )
    identities = tuple(item.identity for item in profiles)
    # Include all reviewed identities in P4's restriction capture, even if a
    # candidate account has since become unavailable. Selecting a different
    # account may not shed a restriction attached to the first profile.
    reviewed_identities = tuple(AccountIdentity(account["native_id"]) for account in evidence["accounts"])
    if any(candidate.format not in requirement.formats or candidate.format not in version.spec.formats
           for candidate in candidates):
        raise ValueError("INVALID_STRATEGY_FORMAT")
    catalog = _catalog_snapshot(store, context, version, reviewed_identities, candidates, now=now)
    # A reviewed slot is not itself evidence of access. Only keep canonical
    # positively observed targets, and ensure the same source/fit/access still
    # survives the conservative last reviewed slot. No future check can
    # promote a target that did not qualify now.
    times = sorted({slot for values in schedule_times.values() for slot in values})
    latest = _catalog_snapshot(store, context, version, reviewed_identities, candidates, now=times[-1])
    current_keys = {
        (row.account, row.candidate, row.target.key)
        for row in catalog.snapshot.evaluations if row.allowed and row.target is not None
    }
    latest_keys = {
        (row.account, row.candidate, row.target.key)
        for row in latest.snapshot.evaluations if row.allowed and row.target is not None
    }
    stable_keys = {
        row for row in current_keys & latest_keys if row[0] in identities and row[2] not in claimed_keys
    }
    access_rows = [
        (account.key, candidate.key,
         store.get(ACCESS_NAMESPACE, CommunityTargets._access_key(account, candidate)))
        for account in reviewed_identities for candidate in sorted(set(candidates), key=lambda item: item.key)
    ]
    access_digest = fingerprint({"rows": access_rows})
    # Retain denials, including cross-account restrictions, even if the slot
    # horizon exceeds the source grant. No late access is manufactured.
    checked_rows = tuple(
        replace(row, allowed=False, reasons=("write_unknown",))
        if (
            row.allowed and row.target is not None
            and (row.account, row.candidate, row.target.key) not in stable_keys
        )
        else row for row in catalog.snapshot.evaluations if row.account in identities
    )
    catalog = replace(
        catalog, profiles=identities, snapshot=replace(catalog.snapshot, evaluations=checked_rows),
    )
    slots = tuple(
        ProfileSlot(
            identity, at, tuple(sorted({key for account, _, key in stable_keys if account == identity})),
        )
        for identity in identities for at in schedule_times[identity]
    )
    # The reviewed 24h horizon cannot multiply the project-wide daily bound.
    # P5 claims (including UNKNOWN) are deducted before comparing leftovers.
    # Re-saving a forecast (for example, after funding) is not a fresh quota.
    # Keep the project's full usage until a period rollover is reconciled.
    used = len(active_claims)
    remaining = max(0, min(
        pricing.project_limit - used, version.spec.max_placements - used,
        daily_limit - len(recent),
    ))
    if used and scenario["target_customers"] and pricing.customers_per_action:
        from fractions import Fraction
        from math import ceil

        required = ceil(Fraction(scenario["target_customers"]) / Fraction(pricing.customers_per_action))
        remaining = min(remaining, max(0, required - used))
    community_limits = {
        peer: max(0, cap - sum(
            peer in (row["community_key"], row.get("surface_community_key"),
                     row.get("actual_community_key")) for row in active_claims
        ))
        for peer, cap in evidence["community_limits"].items()
    }
    # Historical legacy supply is not a policy quota. New distinct targets
    # must be independently checked by P4; retain every genuine project cap.
    pricing = replace(
        pricing, available_profiles=len(profiles), unique_targets=None,
        actions_per_profile_day=profile_daily_limit,
        project_limit=remaining, profile_capacities=None,
    )
    if store.get(SCOPES, context.project_id) != assignment_scope:
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    return _Projection(
        context, version, evidence, profiles, slots, catalog, pricing, scenario,
        len(ready), len(profiles), community_limits, assignment_scope, daily_limit,
        active_claims, access_digest, review_valid_until,
    )


def _stable_digest(projection: _Projection) -> str:
    # Never export the evidence, application config, identities, targets or
    # stored notes. The digest can be compared on a retry, not spent.
    normalized = json.loads(json.dumps(asdict(projection), default=str, sort_keys=True))
    # A later read with identical eligibility/slots should return the same
    # digest. Eligibility, expiry and active calendar effects are still bound.
    normalized["catalog"]["snapshot"].pop("as_of", None)
    return fingerprint(normalized)


def calculate_profile_allocation(
    store: RuntimeStateStore, settings: Settings, *, project_id: UUID, expected_plan_revision: int,
    segment_id: UUID, requirement: StrategyRequirement, candidates: tuple[TargetCandidate, ...],
    now: datetime,
) -> tuple[_Projection, AllocationPlan] | dict:
    now = _time(now)
    if (
        not isinstance(candidates, tuple) or len(candidates) > _MAX_CANDIDATES
        or not all(isinstance(row, TargetCandidate) for row in candidates)
        or not isinstance(requirement, StrategyRequirement)
        or not _positive(expected_plan_revision)
    ):
        raise ValueError("INVALID_ALLOCATION_REQUEST")
    args = dict(
        project_id=project_id, expected_plan_revision=expected_plan_revision, segment_id=segment_id,
        requirement=requirement, candidates=candidates, now=now,
    )
    projection = _read_projection(store, settings, **args)
    if isinstance(projection, dict):
        return projection
    context, version = projection.context, projection.version
    scenario = projection.scenario
    # An explicit budget caps the scenario further at the reviewed strategy
    # budget. A strategy cannot increase a customer's saved budget.
    budget = scenario["budget_usd"]
    cap = version.spec.max_test_spend_usd
    if cap is not None:
        budget = min(Decimal(str(budget)), Decimal(str(cap))) if budget is not None else cap
    price = projection.pricing.price_per_action_usd
    if budget is not None and price is not None and projection.claims:
        # A quote values existing obligations at the current rate. A new
        # decision requires proof of that exact rate and terminal outcomes.
        budget = max(Decimal(0), Decimal(budget) - Decimal(price) * len(projection.claims))
    request = PlanningRequest(
        days=scenario["days"], goal_event=context.goal_event, budget_usd=budget,
        target_customers=scenario["target_customers"], max_cac_usd=scenario["max_cac_usd"],
    )
    plan = plan_allocation(
        request, projection.pricing, evidence=projection.catalog.snapshot,
        profiles=tuple(item.identity for item in projection.profiles), slots=projection.slots,
        community_limits=projection.community_limits,
        existing_profiles=tuple(item.identity for item in projection.profiles if item.binding is not None),
    )
    checked = _read_projection(store, settings, **args)
    if isinstance(checked, dict) or _stable_digest(checked) != _stable_digest(projection):
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    return projection, plan


def preview_profile_allocation(
    store: RuntimeStateStore, settings: Settings, *, project_id: UUID, expected_plan_revision: int,
    segment_id: UUID, requirement: StrategyRequirement, candidates: tuple[TargetCandidate, ...],
    now: datetime,
) -> dict:
    result = calculate_profile_allocation(
        store, settings, project_id=project_id, expected_plan_revision=expected_plan_revision,
        segment_id=segment_id, requirement=requirement, candidates=candidates, now=now,
    )
    if isinstance(result, dict):
        return result
    projection, plan = result
    summary = plan.summary()
    context, version = projection.context, projection.version
    return {
        **summary,
        "status": "PREVIEW", "quote_status": summary["status"], "plan_revision": context.plan_revision,
        "strategy_revision": version.revision, "snapshot_hash": _stable_digest(projection),
        "ready_profiles": projection.count_ready, "compatible_profiles": projection.count_compatible,
        "verified_horizon_end": max(slot.at for slot in projection.slots).isoformat(),
        "evaluated": 0, "paid_searches": 0, "execution_authorized": False,
        "allocation_authorized": False,
    }


def _decision_scope(context: StrategyContext, version: StrategyVersion) -> dict:
    return {
        "project_id": context.project_id, "product_id": context.product_id,
        "product_revision": context.product_revision, "segment_id": context.segment_id,
        "segment_revision": context.segment_revision, "goal_revision": context.goal_revision,
        "plan_id": context.plan_id, "plan_revision": context.plan_revision,
        "input_digest": context.input_digest, "strategy_id": version.strategy_id,
        "strategy_revision": version.revision,
    }


def reviewed_allocation(
    store: RuntimeStateStore, context: StrategyContext, version: StrategyVersion, *, now: datetime,
) -> dict | None:
    """A reviewed decision is an upper bound for logical assignment only.

    Every reserve still has to revalidate exact slot/target, current rights,
    strategy, capacity, binding, account and remaining limits. No authorization.
    """
    decision = deepcopy(store.get(ALLOCATION_DECISION_NAMESPACE, context.project_id))
    evidence = capacity_evidence(store, context, version, now=now)
    if (
        not decision or not evidence or decision.get("approved") is not True
        or decision.get("execution_authorized") is not False
        or decision.get("capacity_revision") != evidence["revision"]
        or decision.get("capacity_digest") != fingerprint(evidence)
        or any(decision.get(key) != value for key, value in _decision_scope(context, version).items())
    ):
        return None
    try:
        approved_accounts = {row["account_id"]: row for row in evidence["accounts"]}
        spend = Decimal(decision["selected_spend_usd"])
        selected = decision["eligible_account_ids"]
        slots = decision["slots"]
        reviewed_at, valid_until = _time(decision["reviewed_at"]), _time(decision["verified_until"])
        if (
            not _uuid(decision["reviewed_by"]) or not _positive(decision["revision"])
            or not _positive(decision["selected_profiles"]) or decision["selected_profiles"] > _MAX_PROFILES
            or not _positive(decision["selected_actions"]) or not _positive(decision["daily_limit"])
            or decision["daily_limit"] > 10
            or decision["selected_actions"] > min(version.spec.max_placements, decision["daily_limit"])
            or not reviewed_at <= _time(now) < valid_until
            or valid_until > min(_time(evidence["valid_until"]), _time(version.spec.valid_until))
            or not isinstance(selected, list) or len(set(selected)) != decision["selected_profiles"]
            or len(selected) != decision["selected_profiles"] or not set(selected).issubset(approved_accounts)
            or not isinstance(slots, list) or len(slots) != decision["selected_actions"]
            or len({row["target_key"] for row in slots}) != decision["selected_actions"]
            or not spend.is_finite() or not 0 <= spend <= version.spec.max_test_spend_usd
            or context.budget_usd is not None and spend > context.budget_usd
        ):
            return None
        used = set()
        for slot in slots:
            account = approved_accounts[slot["account_id"]]
            at = _time(slot["at"])
            if (
                account["account_id"] not in selected or slot["native_id"] != account["native_id"]
                or not reviewed_at <= at < valid_until
                or at not in {_time(value) for value in account["slots"]}
                or not isinstance(slot["target_key"], str)
                or not slot["target_key"].startswith(context.project_id + ":TELEGRAM:")
                or not isinstance(slot["candidate_key"], str) or not slot["candidate_key"]
                or slot["community_key"] not in evidence["community_limits"]
                or slot.get("actual_community_key", slot["community_key"]) not in evidence["community_limits"]
                or (slot["account_id"], at) in used
            ):
                return None
            used.add((slot["account_id"], at))
        if {account_id for account_id, _ in used} != set(selected):
            return None
    except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
        return None
    if store.get(ALLOCATION_DECISION_HISTORY, f"{context.project_id}:{decision['revision']}") != decision:
        return None
    return decision


def save_reviewed_allocation(
    store: RuntimeStateStore, settings: Settings, *, project_id: UUID, expected_plan_revision: int,
    segment_id: UUID, requirement: StrategyRequirement, candidates: tuple[TargetCandidate, ...],
    now: datetime, expected_revision: int, expected_snapshot_hash: str, reviewer_id: UUID,
) -> dict:
    """Internal reviewed decision from a freshly computed feasible P5 schedule.

    No public writer. An explicit reviewer and optimistic scope guards are
    required. Persisted bindings/claims still independently re-check rights.
    """
    now = _time(now)
    if not _nonnegative(expected_revision) or not re.fullmatch(r"[0-9a-f]{64}", expected_snapshot_hash):
        raise ValueError("INVALID_ALLOCATION_REVIEW")
    reviewer = _uuid(reviewer_id)
    intent = fingerprint({
        "project": str(project_id), "plan_revision": expected_plan_revision,
        "segment": str(segment_id), "requirement": asdict(requirement),
        "candidates": sorted(candidate.key for candidate in candidates),
        "snapshot_hash": expected_snapshot_hash, "expected_revision": expected_revision, "reviewer": reviewer,
    })
    existing = store.get(ALLOCATION_DECISION_NAMESPACE, str(project_id))
    if (existing and existing.get("revision") == expected_revision + 1
            and existing.get("review_intent") == intent):
        context, _, _ = resolve_strategy_plan(
            store, project_id, segment_id, now=now, expected_plan_revision=expected_plan_revision,
        )
        selection = StrategyVersionStore(store).select(context, requirement, now=now)
        if selection.version and reviewed_allocation(store, context, selection.version, now=now) == existing:
            return deepcopy(existing)
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    catalog_guard = evidence_guard(store)
    result = calculate_profile_allocation(
        store, settings, project_id=project_id, expected_plan_revision=expected_plan_revision,
        segment_id=segment_id, requirement=requirement, candidates=candidates, now=now,
    )
    if isinstance(result, dict):
        raise ValueError("ALLOCATION_REVIEW_NOT_READY")
    projection, plan = result
    if _stable_digest(projection) != expected_snapshot_hash:
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    selected = plan.selected
    if (
        projection.evidence.get("preview_only") is True or plan.quote.status == "pilot_required"
        or selected is None or not selected.profiles or not selected.schedule
        or plan.quote.selected is None or plan.quote.selected.feasible is not True
        or plan.quote.selected.spend_usd is None
        or len(selected.schedule) != selected.planned_actions
    ):
        raise ValueError("ALLOCATION_REVIEW_NOT_READY")
    context, version = projection.context, projection.version
    current, guards = StrategyVersionStore(store).guard_current(
        context, version.strategy_id, version.revision, requirement, now=now,
    )
    if current != version:
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    account_keys = {item.identity: item.account_id for item in projection.profiles}
    old = store.get(ALLOCATION_DECISION_NAMESPACE, context.project_id)
    if (old or {}).get("revision", 0) != expected_revision:
        raise ValueError("ALLOCATION_REVISION_CHANGED")
    carried_micros = _renewal_guards(store, projection, selected.profiles, old, now, guards)
    applications = parse_telegram_applications(settings.account_pool_telegram_applications)
    service = ProfileAssignments(store, applications)
    for item in projection.profiles:
        evidence = service._read_ready(item.account_id, "PUBLISH", now)
        if not evidence or evidence[0] != replace(item, binding=None):
            raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
        guards.extend(evidence[1])
    valid_until = projection.review_valid_until
    row = {
        **_decision_scope(context, version), "approved": True, "reviewed_by": reviewer,
        "reviewed_at": now.isoformat(), "verified_until": valid_until.isoformat(),
        "revision": expected_revision + 1, "snapshot_hash": expected_snapshot_hash,
        "review_intent": intent,
        "capacity_revision": projection.evidence["revision"],
        "capacity_digest": fingerprint(projection.evidence),
        "selected_profiles": len(selected.profiles), "selected_actions": len(selected.schedule),
        "daily_limit": projection.daily_limit, "selected_spend_usd": str(plan.quote.selected.spend_usd),
        "carried_fee_micros": carried_micros,
        "eligible_account_ids": [account_keys[account] for account in selected.profiles],
        "slots": [
            {
                "account_id": account_keys[slot.account], "native_id": slot.account.native_account_id,
                "at": slot.at.isoformat(), "target_key": slot.target.key,
                "community_key": slot.target.community.key, "candidate_key": slot.candidate.key,
                "actual_community_key": slot.candidate.community.key,
            }
            for slot in selected.schedule
        ],
        "execution_authorized": False,
    }
    scope = projection.assignment_scope
    if not scope_open(scope):
        raise ValueError("PROJECT_SCOPE_STOPPED")
    next_scope = {**deepcopy(scope or {}), "project_id": context.project_id,
                  "revision": (scope or {}).get("revision", 0) + 1}
    unique = {}
    for change in [*guards, catalog_guard]:
        key = change[:2]
        if key in unique and unique[key] != change:
            raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
        unique[key] = change
    if not store.replace_snapshots([
        *unique.values(),
        (CAPACITY_NAMESPACE, context.project_id, projection.evidence, projection.evidence),
        (SCOPES, context.project_id, scope, next_scope),
        (ALLOCATION_DECISION_HISTORY, f"{context.project_id}:{row['revision']}", None, row),
        (ALLOCATION_DECISION_NAMESPACE, context.project_id, old, row),
    ]):
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    return deepcopy(row)


def _retain_profiles(store, projection, selected, old, now, guards):
    """Move only verified, selected ACTIVE profiles within the very same plan.

    The original generation and attribution survive. A new binding revision
    invalidates old approvals and work. No profile is implicitly released.
    """
    from app.project_profile_lifecycle import active_profile_guards

    context = projection.context
    rows = store.list_namespace(BINDINGS, match={"project_id": context.project_id})
    if not rows:
        return {}
    if (
        not isolated_execution(store) or not old or _time(old["verified_until"]) > now
        or any(old.get(k) != v for k, v in _decision_scope(context, projection.version).items())
    ):
        raise ValueError("ALLOCATION_REVIEW_IN_USE")

    accounts = {p.identity: p for p in projection.profiles if p.identity in selected}
    retained = {}
    for row in rows:
        native = AccountIdentity(**row["identity"])
        ready = accounts.get(native)
        proof = active_profile_guards(store, row)
        if (
            not ready or not ready.binding or not proof or ready.binding.id != row["id"]
            or ready.binding.generation != row["generation"] or row["role"] != "PUBLISH"
            or row["account_id"] != ready.account_id or row["account_id"] not in old["eligible_account_ids"]
            or row["allocation_revision"] != old["revision"] or _time(row["updated_at"]) > now
            or row["plan_revision"] != context.plan_revision or row["segment_id"] != context.segment_id
            or row["product_id"] != context.product_id
            or row["strategy_id"] != old["strategy_id"]
            or row["strategy_revision"] != old["strategy_revision"]
        ):
            raise ValueError("ALLOCATION_REVIEW_IN_USE")
        updated = {
            **row, "revision": row["revision"] + 1, "allocation_revision": old["revision"] + 1,
            "updated_at": now.isoformat(),
        }
        guards.extend(proof)
        guards.append((BINDINGS, native.key, row, updated))
        retained[(row["id"], row["generation"])] = row
    return retained


def _renewal_guards(store, projection, selected, old, now, guards) -> int:
    """Keep every old claim, profile generation, decision and fee auditable."""
    from app.project_profile_execution import settled_publication_fees
    from app.project_profile_lifecycle import CLOSED

    project = projection.context.project_id
    claims = store.list_namespace(CLAIMS, match={"project_id": project})
    retained = _retain_profiles(store, projection, selected, old, now, guards)
    if claims and (not old or not isolated_execution(store)):
        raise ValueError("ALLOCATION_RECONCILIATION_REQUIRED")
    if not old:
        return 0
    history_key = f"{project}:{old['revision']}"
    if store.get(ALLOCATION_DECISION_HISTORY, history_key) != old or _time(old["reviewed_at"]) > now:
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")
    guards.append((ALLOCATION_DECISION_HISTORY, history_key, old, old))
    if any(row.get("status") not in {"PROVEN_NO_EFFECT", "SIMULATED_CONFIRMED"} for row in claims):
        raise ValueError("ALLOCATION_REVIEW_IN_USE")
    if tuple(row for row in claims if row["status"] == "SIMULATED_CONFIRMED") != projection.claims:
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")

    history = {old["revision"]: old}
    for claim in claims:
        revision = claim["allocation_revision"]
        if revision not in history:
            key = f"{project}:{revision}"
            prior = store.get(ALLOCATION_DECISION_HISTORY, key)
            if not prior or prior["revision"] != revision or revision >= old["revision"]:
                raise ValueError("ALLOCATION_RECONCILIATION_REQUIRED")
            history[revision] = prior
            guards.append((ALLOCATION_DECISION_HISTORY, key, prior, prior))
        previous = history[revision]
        key = f"{claim['binding_id']}:{claim['generation']}"
        binding = retained.get((claim["binding_id"], claim["generation"]))
        if not binding:
            closed = store.get(CLOSED, key)
            binding = (closed or {}).get("binding") or {}
            if binding.get("status") != "CLOSED" or _time(closed["verified_at"]) > now:
                raise ValueError("ALLOCATION_RECONCILIATION_REQUIRED")
            guards.append((CLOSED, key, closed, closed))
        if (
            binding.get("project_id") != project or binding.get("product_id") != projection.context.product_id
            or binding.get("id") != claim["binding_id"] or binding.get("generation") != claim["generation"]
            or binding.get("allocation_revision", 0) < revision
            or any(previous.get(k) != claim[k] or binding.get(k) != claim[k] for k in (
                "project_id", "plan_revision", "strategy_id", "strategy_revision",
            ))
            or not any(
                slot["account_id"] == binding["account_id"] and slot["target_key"] == claim["target_key"]
                and slot["at"] == claim["slot_at"] for slot in previous["slots"]
            )
        ):
            raise ValueError("ALLOCATION_RECONCILIATION_REQUIRED")

    # Do not silently reprice a fixed fee or carry charges into a different strategy.
    if projection.claims and (
        projection.pricing.fixed_cost_usd != 0
        or any(row["strategy_id"] != projection.version.strategy_id
               or row["strategy_revision"] != projection.version.revision for row in projection.claims)
    ):
        raise ValueError("ALLOCATION_RECONCILIATION_REQUIRED")
    return settled_publication_fees(store, project, claims, projection.pricing.price_per_action_usd, guards)
