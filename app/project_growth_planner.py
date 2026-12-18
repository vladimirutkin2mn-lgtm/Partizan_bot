"""Pure period-level planning for one homogeneous community-placement mechanism.

All amounts are USD. Inputs are explicit estimates of permitted work, not
platform limits or authorization to execute. No project or provider is queried.
"""

from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_EMIN, ROUND_HALF_EVEN, Context, Decimal, localcontext
from enum import StrEnum
from fractions import Fraction
from itertools import pairwise
from math import ceil

type DecimalInput = Decimal | str | int
ALGORITHM_VERSION = "community-volume-v2"


class MeasurementStatus(StrEnum):
    RELIABLE = "reliable"
    INSUFFICIENT = "insufficient"
    DISCONNECTED = "disconnected"


@dataclass(frozen=True, slots=True)
class PlanningRequest:
    days: int
    goal_event: str | None
    budget_usd: DecimalInput | None = None
    target_customers: int | None = None
    max_cac_usd: DecimalInput | None = None
    currency: str = "USD"

    @property
    def budget_only(self) -> bool:
        return (
            self.budget_usd is not None
            and self.target_customers is None
            and self.max_cac_usd is None
        )


@dataclass(frozen=True, slots=True)
class PlanningSnapshot:
    available_profiles: int
    actions_per_profile_day: int
    unique_targets: int | None
    project_limit: int | None
    fixed_cost_usd: DecimalInput | None
    price_per_action_usd: DecimalInput | None
    customers_per_action: DecimalInput | None
    measurement_status: MeasurementStatus
    # Maximum schedulable unique actions for each nested portfolio, including zero.
    # When omitted, profiles must be interchangeable. unique_targets is shared.
    profile_capacities: tuple[int, ...] | None = None
    free_tariff_allowed: bool = False


@dataclass(frozen=True, slots=True)
class PlanOption:
    profiles: int
    action_capacity: int | None
    actions: int | None
    spend_usd: Decimal | None
    expected_customers: Decimal | None
    unspent_usd: Decimal | None
    goal_gap: Decimal | None
    cac_usd: Decimal | None
    incremental_customers: Decimal | None
    incremental_spend_usd: Decimal | None
    incremental_cac_usd: Decimal | None
    feasible: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PlanQuote:
    status: str
    reasons: tuple[str, ...]
    selected: PlanOption | None
    options: tuple[PlanOption, ...]
    required_actions: int | None
    required_budget_usd: Decimal | None
    minimum_profiles: int | None
    budget_action_limit: int | None
    goal_event: str | None
    currency: str
    days: int
    algorithm_version: str = ALGORITHM_VERSION
    # Preview is never a mandate. Saved plan/wallet, permissions and internal
    # cost controls will be evaluated by the execution layer in later stages.
    execution_authorized: bool = False


def _count(value: int, field: str, *, positive: bool = False) -> int:
    if type(value) is not int or value < int(positive):
        raise ValueError(f"{field} must be a {'positive' if positive else 'nonnegative'} integer")
    return value


def _amount(value: DecimalInput | None, field: str) -> Fraction | None:
    if value is None:
        return None
    if not isinstance(value, (Decimal, str, int)) or isinstance(value, bool):
        raise ValueError(f"{field} must be an explicit decimal amount")
    try:
        decimal = Decimal(value)
    except ArithmeticError as exc:
        raise ValueError(f"{field} must be a finite nonnegative decimal") from exc
    if not decimal.is_finite() or decimal < 0:
        raise ValueError(f"{field} must be a finite nonnegative decimal")
    return Fraction(decimal)


def _decimal(value: Fraction | None) -> Decimal | None:
    """Exact for terminating decimal results, independent of caller context.

    CAC can be a recurring fraction. Its display value uses 34 significant
    digits. Decisions always use the original exact fraction.
    """
    if value is None:
        return None
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        with localcontext(Context(
            prec=34, rounding=ROUND_HALF_EVEN, Emin=MIN_EMIN, Emax=MAX_EMAX,
            capitals=1, clamp=0, flags=[], traps=[],
        )):
            return Decimal(value.numerator) / Decimal(value.denominator)
    places = max(twos, fives)
    coefficient = value.numerator * 2 ** (places - twos) * 5 ** (places - fives)
    # Decimal(int) and the tuple constructor do not round to context precision.
    digits = Decimal(coefficient).as_tuple()
    return Decimal((digits.sign, digits.digits, -places))


def _binding_limits(limits: dict[str, int], volume: int | None) -> tuple[str, ...]:
    return tuple(reason for reason, limit in limits.items() if limit == volume)


def _unique(*groups: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(reason for group in groups for reason in group))


def _measurement_reasons(status: MeasurementStatus, conversion: Fraction | None) -> tuple[str, ...]:
    if status == MeasurementStatus.DISCONNECTED:
        return ("tracking_required",)
    if status == MeasurementStatus.INSUFFICIENT or conversion is None:
        return ("pilot_required",)
    if conversion == 0:
        return ("review_required",)
    return ()


def _capacity(
    snapshot: PlanningSnapshot,
    n: int,
    days: int,
) -> tuple[int | None, dict[str, int]]:
    limits = {"profile_capacity": n * snapshot.actions_per_profile_day * days}
    if snapshot.unique_targets is not None:
        limits["supply_limited"] = snapshot.unique_targets
    if snapshot.project_limit is not None:
        limits["project_limit"] = snapshot.project_limit
    if snapshot.profile_capacities is not None:
        limits["schedule_limited"] = snapshot.profile_capacities[n]
    upper = min(limits.values())
    if upper == 0:
        return 0, limits
    if snapshot.project_limit is None or (
        snapshot.unique_targets is None and snapshot.profile_capacities is None
    ):
        return None, limits
    return upper, limits


def _validate(request: PlanningRequest, snapshot: PlanningSnapshot) -> None:
    _count(request.days, "days", positive=True)
    no_goal = (
        request.goal_event is None
        and request.budget_only
        and snapshot.measurement_status == MeasurementStatus.DISCONNECTED
    )
    if not no_goal and (not isinstance(request.goal_event, str) or not request.goal_event.strip()):
        raise ValueError("goal_event must identify the selected outcome")
    if request.currency != "USD":
        raise ValueError("only USD is supported")
    if request.target_customers is not None:
        _count(request.target_customers, "target_customers", positive=True)
    if request.budget_usd is None and request.target_customers is None:
        raise ValueError("budget_usd or target_customers is required")
    _count(snapshot.available_profiles, "available_profiles")
    _count(snapshot.actions_per_profile_day, "actions_per_profile_day")
    for field in ("unique_targets", "project_limit"):
        value = getattr(snapshot, field)
        if value is not None:
            _count(value, field)
    if not isinstance(snapshot.measurement_status, MeasurementStatus):
        raise ValueError("measurement_status must be a MeasurementStatus")
    if type(snapshot.free_tariff_allowed) is not bool:
        raise ValueError("free_tariff_allowed must be boolean")
    capacities = snapshot.profile_capacities
    if capacities is not None:
        if not isinstance(capacities, tuple) or len(capacities) != snapshot.available_profiles + 1:
            raise ValueError("profile_capacities must contain one capacity for each n, beginning at zero")
        for value in capacities:
            _count(value, "profile_capacities")
        if capacities[0] != 0 or any(a > b for a, b in pairwise(capacities)):
            raise ValueError("profile_capacities must begin at zero and be nondecreasing")


def plan(request: PlanningRequest, snapshot: PlanningSnapshot) -> PlanQuote:
    """Return a deterministic, non-authorizing quote for the supplied scenario.

    Options are ordered from zero to all available compatible profiles.
    With a budget alone, disconnected or insufficient measurement allows
    selection by work volume. Pilot limits and approvals are separate.
    Rejected CAC options retain their hypothetical economics for explanation.
    """
    _validate(request, snapshot)
    budget = _amount(request.budget_usd, "budget_usd")
    max_cac = _amount(request.max_cac_usd, "max_cac_usd")
    fixed = _amount(snapshot.fixed_cost_usd, "fixed_cost_usd")
    price = _amount(snapshot.price_per_action_usd, "price_per_action_usd")
    conversion = _amount(snapshot.customers_per_action, "customers_per_action")

    measurement_reasons = _measurement_reasons(snapshot.measurement_status, conversion)
    conversion = None if measurement_reasons else conversion
    price_reasons: tuple[str, ...] = ()
    if fixed is None or price is None:
        price_reasons = ("price_required",)
    elif price == 0 and not snapshot.free_tariff_allowed:
        price_reasons = ("free_tariff_confirmation_required",)
    priced = not price_reasons

    missing_capacity = snapshot.project_limit is None or (
        snapshot.unique_targets is None and snapshot.profile_capacities is None
    )
    # Preserve the missing input even if another limit proves zero work.
    capacity_reasons = ("capacity_required",) if missing_capacity else ()
    data_reasons = _unique(measurement_reasons, price_reasons, capacity_reasons)
    status = data_reasons[0] if data_reasons else "ready"
    # Measurement still blocks customer forecasts. It need not block a
    # placement quote with verified supply and price. A mature zero always
    # needs review and a customer goal or CAC ceiling must never be ignored.
    volume_only = request.budget_only and snapshot.measurement_status in (
        MeasurementStatus.DISCONNECTED, MeasurementStatus.INSUFFICIENT,
    )
    can_select = priced and not missing_capacity and (not measurement_reasons or volume_only)

    target = request.target_customers
    required = ceil(Fraction(target) / conversion) if target is not None and conversion else None
    required_budget = fixed + price * required if required is not None and priced else None
    per_profile = request.days * snapshot.actions_per_profile_day
    minimum_profiles = ceil(Fraction(required, per_profile)) if required is not None and per_profile else None

    budget_limit = None
    if budget is not None and priced:
        if budget < fixed:
            budget_limit = 0
        elif price:
            budget_limit = int((budget - fixed) // price)
        # Explicit free tariff with covered fixed fee: no budget-derived action cap.

    options: list[PlanOption] = []
    # Keep unrounded values for comparisons and marginal ratios.
    previous_result: Fraction | None = None
    previous_spend: Fraction | None = None
    selected: PlanOption | None = None
    selected_rank: tuple[int, Fraction, int] | None = None
    for n in range(snapshot.available_profiles + 1):
        capacity, limits = _capacity(snapshot, n, request.days)
        if required is not None:
            limits["goal_limit"] = required
        if budget_limit is not None:
            limits["budget_limited"] = budget_limit

        # A proven zero capacity or budget-derived limit proves zero work.
        upper = min(limits.values())
        actions = upper if upper == 0 or (capacity is not None and (priced or budget is None)) else None
        spend = Fraction(0) if actions == 0 else (
            fixed + price * actions if actions is not None and priced else None
        )
        result = conversion * actions if conversion is not None and actions is not None else None
        gap = max(Fraction(0), target - result) if target is not None and result is not None else None
        cac = spend / result if spend is not None and result else None
        reasons = _unique(data_reasons, _binding_limits(limits, actions))
        rejected = cac is not None and max_cac is not None and spend > max_cac * result
        if rejected:
            reasons = _unique(reasons, ("max_cac_exceeded",))
        if (
            can_select
            and n == snapshot.available_profiles
            and per_profile > 0
            and actions == limits["profile_capacity"]
            and all(limit > actions for reason, limit in limits.items() if reason != "profile_capacity")
        ):
            # Only the available profile count binds. Were another profile
            # compatible, one more action could fit the other known bounds.
            reasons = _unique(reasons, ("account_missing",))

        additional_result = None if result is None or previous_result is None else result - previous_result
        additional_spend = None if spend is None or previous_spend is None else spend - previous_spend
        additional_cac = additional_spend / additional_result if additional_result and (
            additional_spend is not None
        ) else None
        option = PlanOption(
            profiles=n,
            action_capacity=capacity,
            actions=actions,
            spend_usd=_decimal(spend),
            expected_customers=_decimal(result),
            unspent_usd=_decimal(budget - spend if budget is not None and spend is not None else None),
            goal_gap=_decimal(gap),
            cac_usd=_decimal(cac),
            incremental_customers=_decimal(additional_result),
            incremental_spend_usd=_decimal(additional_spend),
            incremental_cac_usd=_decimal(additional_cac),
            feasible=can_select and not rejected,
            reasons=reasons,
        )
        options.append(option)
        if option.feasible:
            # For a measured quote all options share one positive rate, so
            # maximizing actions also maximizes expected customers exactly.
            assert actions is not None and spend is not None
            rank = (-actions, spend, n)
            if selected_rank is None or rank < selected_rank:
                selected, selected_rank = option, rank
        previous_result, previous_spend = result, spend

    reasons = data_reasons
    if selected is not None:
        reasons = _unique(reasons, selected.reasons)
        rejected_better = tuple(
            option for option in options
            if "max_cac_exceeded" in option.reasons
            and option.expected_customers > selected.expected_customers
        )
        if rejected_better:
            # If CAC blocks all useful portfolios, explain the best rejected
            # one rather than mistaking the zero-profile baseline for a shortage.
            reasons = rejected_better[-1].reasons
    return PlanQuote(
        status=status,
        reasons=reasons,
        selected=selected,
        options=tuple(options),
        required_actions=required,
        required_budget_usd=_decimal(required_budget),
        minimum_profiles=minimum_profiles,
        budget_action_limit=budget_limit,
        goal_event=request.goal_event,
        currency=request.currency,
        days=request.days,
    )
