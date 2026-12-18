"""P9c: reconcile the *same placement* against customer fees and their mirror.

The wallet service charge is the booking; the distribution analytics entry
is a projection of it, never a second cost. All output is aggregate and
read-only. This is not a complete cost ledger or authorization to spend.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_UP, Decimal, InvalidOperation, localcontext
from typing import Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

_CHARGES = "customer_growth_balance_service_charges"
_HOLDS = "customer_growth_balance_fee_holds"
_SPEND = "distribution_experiment_spend"
_FEE = "TELEGRAM_EXECUTION_FEE"
_MIRROR_SOURCE = "telegram_autonomous_execution"
_OTHER_CATEGORIES = frozenset({"RESEARCH_FEE", "DISTRIBUTION_SPEND", "OPERATING_COST"})
_MAX_ROWS = 50_000
_MAX_MICROS = 10**15


class Reader(Protocol):
    def get(self, namespace: str, key: str) -> dict | None: ...
    def list(self, namespace: str, match: dict, limit: int) -> list[dict]: ...


@dataclass(frozen=True, slots=True)
class PlacementCostRef:
    """Validated by P9b; never obtained from operator-supplied actions."""

    experiment_id: str
    action_id: str
    action_type: str
    published_at: datetime


def _dict(value):
    return value if isinstance(value, dict) else {}


def _uid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _at(value):
    try:
        dt = datetime.fromisoformat(value) if isinstance(value, str) else value
        return dt.astimezone(UTC) if isinstance(dt, datetime) and dt.utcoffset() is not None else None
    except (ValueError, OverflowError, TypeError):
        return None


def _integer_micros(value):
    return value if type(value) is int and 0 < value <= _MAX_MICROS else None


def _amount_micros(value):
    if not isinstance(value, (str, float, int, Decimal)) or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0 or amount > Decimal(_MAX_MICROS) / 1_000_000:
            return None
        with localcontext() as ctx:
            ctx.prec = 40
            micros = amount * 1_000_000
            if not 0 < micros <= _MAX_MICROS or micros != micros.to_integral_value():
                return None
            return int(micros)
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _key(action_id):
    return f"telegram-execution:{action_id}"


def _is_synthetic(row):
    meta = _dict(row.get("metadata"))
    props = _dict(row.get("properties"))
    return (
        row.get("synthetic") is True
        or row.get("test") is True
        or meta.get("p7_synthetic") is True
        or meta.get("synthetic") is True
        or meta.get("test") is True
        or props.get("synthetic") is True
        or props.get("test") is True
    )


def _valid_charge(row, project, placement, now):
    if not isinstance(row, dict):
        return None
    meta = _dict(row.get("metadata"))
    when = _at(row.get("created_at"))
    if (
        row.get("project_id") != project
        or row.get("category") != _FEE
        or row.get("charge_key") != _key(placement.action_id)
        or meta.get("platform") != "TELEGRAM"
        or meta.get("action_id") != placement.action_id
        or meta.get("experiment_id") != placement.experiment_id
        or when is None
        or not placement.published_at <= when <= now
        or _is_synthetic(row)
    ):
        return None
    return _integer_micros(row.get("amount_micros"))


def _valid_hold(row, project, action, *, storage_key):
    if not isinstance(row, dict):
        return None
    attempts = row.get("attempts")
    if (
        row.get("project_id") != project
        or row.get("storage_key") != storage_key
        or storage_key != f"{project}:{_key(action)}"
        or row.get("category") != _FEE
        or _is_synthetic(row)
        or not isinstance(attempts, list)
        or not attempts
        or any(_uid(a) != a for a in attempts)
        or len(set(attempts)) != len(attempts)
    ):
        return None
    return _integer_micros(row.get("amount_micros"))


def _observed_spend(row, placement, now):
    occurred = _at(row.get("occurred_at"))
    if (
        row.get("experiment_id") != placement.experiment_id
        or row.get("evidence_kind") != "OBSERVED"
        or _is_synthetic(row)
        or occurred is None
        or occurred > now
        or not isinstance(row.get("properties"), dict)
        or _uid(row.get("spend_id")) != row.get("spend_id")
    ):
        return None
    return _amount_micros(row.get("amount"))


def _claims_mirror(row, placement):
    props = _dict(row.get("properties"))
    return (
        row.get("spend_id") == str(uuid5(NAMESPACE_URL, _key(placement.action_id)))
        or props.get("growth_balance_charge_key") == _key(placement.action_id)
        or props.get("source") == _MIRROR_SOURCE
    )


def _valid_mirror(row, placement, charge, amount, now):
    props = _dict(row.get("properties"))
    when, booked_at = _at(row.get("occurred_at")), _at(charge.get("created_at"))
    return (
        row.get("spend_id") == str(uuid5(NAMESPACE_URL, _key(placement.action_id)))
        and row.get("category") == "EXECUTION_FEE"
        and row.get("action_type") == placement.action_type
        and props.get("source") == _MIRROR_SOURCE
        and props.get("growth_balance_charge_key") == _key(placement.action_id)
        and when is not None
        and booked_at <= when <= now
        and _observed_spend(row, placement, now) == amount
    )


def reconcile_placement_costs(
    reader: Reader, project: str, placements: tuple[PlacementCostRef, ...], *, now: datetime
) -> dict:
    """Match canonical bookings, holds and spend mirrors within one P9b snapshot.

    Costs follow the placement cohort, not the booking-date window: a fee
    booked later than the placement window is included as of 'now'.
    An empty or partially reconciled ledger is not zero cost or total CAC.
    """
    if (
        _uid(project) != project
        or _at(now) is None
        or len({p.action_id for p in placements}) != len(placements)
        or len({p.experiment_id for p in placements}) != len(placements)
        or any(
            _uid(p.action_id) != p.action_id
            or _uid(p.experiment_id) != p.experiment_id
            or p.action_type not in {"COMMENT", "REPLY", "STANDALONE_POST"}
            or _at(p.published_at) is None
            or p.published_at > now
            for p in placements
        )
    ):
        raise ValueError("INVALID_PLACEMENT_COST_SCOPE")
    diagnostics = Counter()
    charges_by_key = defaultdict(list)
    holds_by_key = defaultdict(list)
    # Filter at the storage boundary, not after loading another project.
    for row in reader.list(_CHARGES, {"project_id": project, "category": _FEE}, _MAX_ROWS):
        key = row.get("charge_key")
        if _is_synthetic(row):
            diagnostics["synthetic_charge_excluded"] += 1
        elif (
            isinstance(key, str)
            and key.startswith("telegram-execution:")
            and _uid(key.removeprefix("telegram-execution:")) == key.removeprefix("telegram-execution:")
        ):
            charges_by_key[key].append(row)
        else:
            diagnostics["unrecognized_project_fee"] += 1
    for row in reader.list(_HOLDS, {"project_id": project, "category": _FEE}, _MAX_ROWS):
        key = row.get("storage_key")
        if _is_synthetic(row) or (isinstance(key, str) and key.startswith(f"{project}:profile-p7:")):
            diagnostics["synthetic_hold_excluded"] += 1
        elif isinstance(key, str) and key.startswith(f"{project}:telegram-execution:"):
            holds_by_key[key].append(row)
        else:
            diagnostics["unrecognized_project_hold"] += 1

    result = {
        "status": "no_confirmed_placements" if not placements else "reconciliation_required",
        "currency": "USD",
        "cost_scope": "CONFIRMED_LEGACY_TELEGRAM_PLACEMENTS",
        "confirmed_placements": len(placements),
        "settled_fee_placements": 0,
        "reconciled_fee_placements": 0,
        "placements_missing_valid_fee": 0,
        "known_settled_placement_fee_micros": None,
        "reconciled_placement_fee_micros": None,
        "known_outstanding_placement_hold_micros": None,
        "analytics_mirror_micros": None,
        "unlinked_analytics_execution_fee_micros": None,
        "observed_other_analytics_micros": {category: None for category in sorted(_OTHER_CATEGORIES)},
        "fully_reconciled_placement_fee_micros": None,
        "mean_reconciled_fee_per_placement_usd": None,
        "full_cost_ledger_complete": False,
        "actual_cac_usd": None,
        "planning_evidence_approved": False,
        "execution_authorized": False,
    }

    booked = reconciled = hold_total = independent_execution = 0
    observed_categories = Counter()
    spend_rows = {}
    spend_id_counts = Counter()
    event_count = 0
    # Review identities across the entire scoped placement set before
    # accounting. A duplicate ID cannot be counted even once by iteration order.
    for p in placements:
        rows = reader.list(_SPEND, {"experiment_id": p.experiment_id}, _MAX_ROWS - event_count)
        event_count += len(rows)
        spend_rows[p.experiment_id] = rows
        spend_id_counts.update(_uid(row.get("spend_id")) for row in rows)
    cohort_keys = {_key(p.action_id) for p in placements}
    # Other project rows may be legitimate historic expenses. Never allocate
    # them to this cohort by date, platform, amount or project total alone.
    diagnostics["legacy_fee_keys_outside_cohort"] = len(set(charges_by_key) - cohort_keys)
    diagnostics["legacy_hold_keys_outside_cohort"] = len(
        set(holds_by_key) - {f"{project}:{key}" for key in cohort_keys}
    )

    for p in placements:
        key = _key(p.action_id)
        storage_key = f"{project}:{key}"
        charge_rows = charges_by_key.get(key, [])
        hold_rows = holds_by_key.get(storage_key, [])
        canonical_charge = reader.get(_CHARGES, storage_key)
        canonical_hold = reader.get(_HOLDS, storage_key)
        amount = None
        if len(charge_rows) == 1 and canonical_charge == charge_rows[0]:
            amount = _valid_charge(canonical_charge, project, p, now)
        if amount is None:
            result["placements_missing_valid_fee"] += 1
            diagnostics["missing_or_invalid_settled_fee"] += 1
        else:
            booked += amount
            result["settled_fee_placements"] += 1

        if canonical_hold is not None or hold_rows:
            h = None
            if len(hold_rows) == 1 and canonical_hold == hold_rows[0]:
                h = _valid_hold(canonical_hold, project, p.action_id, storage_key=storage_key)
            if h is None:
                diagnostics["invalid_fee_hold"] += 1
            elif charge_rows or canonical_charge is not None:
                # A stale hold is not a second cost or a safe available balance.
                diagnostics["hold_and_booking_overlap"] += 1
                if amount is not None and h != amount:
                    diagnostics["hold_booking_amount_conflict"] += 1
            else:
                hold_total += h
                diagnostics["outstanding_fee_hold"] += 1

        mirror_candidates = []
        for row in spend_rows[p.experiment_id]:
            spend_id = _uid(row.get("spend_id"))
            if spend_id is None or spend_id_counts[spend_id] != 1 or reader.get(_SPEND, spend_id) != row:
                diagnostics["duplicate_or_invalid_spend_identity"] += 1
                # Treat a duplicate mirror as ambiguity, not a valid single mirror.
                if _claims_mirror(row, p):
                    mirror_candidates.append(row)
                continue
            if _claims_mirror(row, p):
                mirror_candidates.append(row)
                continue
            observed = _observed_spend(row, p, now)
            if observed is None:
                diagnostics["nonobserved_or_invalid_analytics_spend"] += 1
                continue
            category = row.get("category")
            if category == "EXECUTION_FEE":
                independent_execution += observed
                diagnostics["unlinked_analytics_execution_fee"] += 1
            elif isinstance(category, str) and category in _OTHER_CATEGORIES:
                # Separate analytics observations. No assertion that they were
                # booked to the customer wallet or that the ledger is complete.
                observed_categories[category] += observed
            else:
                diagnostics["unrecognized_analytics_category"] += 1

        if amount is not None and len(mirror_candidates) == 1:
            mirror = mirror_candidates[0]
            persisted = reader.get(_SPEND, str(uuid5(NAMESPACE_URL, key)))
            if mirror == persisted and _valid_mirror(mirror, p, canonical_charge, amount, now):
                result["reconciled_fee_placements"] += 1
                reconciled += amount
                continue
        if amount is not None:
            diagnostics["missing_or_conflicting_analytics_mirror"] += 1
        elif mirror_candidates:
            diagnostics["mirror_without_valid_booking"] += 1

    result["known_settled_placement_fee_micros"] = booked or None
    result["reconciled_placement_fee_micros"] = reconciled or None
    result["analytics_mirror_micros"] = reconciled or None
    result["known_outstanding_placement_hold_micros"] = hold_total or None
    result["unlinked_analytics_execution_fee_micros"] = independent_execution or None
    result["observed_other_analytics_micros"] = {
        category: observed_categories[category] or None for category in sorted(_OTHER_CATEGORIES)
    }
    blocking = (
        "invalid_fee_hold",
        "hold_and_booking_overlap",
        "outstanding_fee_hold",
        "duplicate_or_invalid_spend_identity",
        "unlinked_analytics_execution_fee",
        "missing_or_conflicting_analytics_mirror",
        "mirror_without_valid_booking",
    )
    if (
        placements
        and result["reconciled_fee_placements"] == len(placements)
        and not any(diagnostics[k] for k in blocking)
    ):
        result["status"] = "placement_fee_reconciled"
        result["fully_reconciled_placement_fee_micros"] = reconciled
        with localcontext() as ctx:
            ctx.prec = 34
            ctx.rounding = ROUND_UP
            result["mean_reconciled_fee_per_placement_usd"] = str(
                Decimal(reconciled) / Decimal(len(placements) * 1_000_000)
            )
    result["diagnostic_counts"] = {key: value for key, value in sorted(diagnostics.items()) if value}
    return result
