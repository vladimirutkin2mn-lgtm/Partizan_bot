"""Offline switchback design and paired accounting. No executor, store or permissions.

Freeze one plan before assignment. A future receipt adapter must derive the window
from actual execution, prove exclusive execution and complete coverage, and withhold
unverified observations. Shadow recommendations cannot supply these receipts.
"""

from datetime import UTC, datetime, timedelta
from random import Random
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt, model_validator

_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class Requests(_Record):
    native: NonNegativeInt
    similar: NonNegativeInt
    tgstat: NonNegativeInt
    paid: NonNegativeInt
    web: NonNegativeInt


class Plan(_Record):
    # Fingerprint project, product revision, goal, release, sender, rights, initial
    # inventory and shared source / cooldown policy. Never include the assigned arm.
    scope: _Digest
    objective: Literal["NEW_COMMUNITIES", "TARGET_ACTIONS"]
    seed: NonNegativeInt
    start: AwareDatetime
    pairs: int = Field(ge=1, le=1000)
    minutes: int = Field(ge=1, le=1440)
    caps: Requests
    budget_usd_cents: NonNegativeInt
    attribution_minutes: int = Field(ge=0, le=525600)

    @model_validator(mode="after")
    def check_objective(self):
        if (self.objective == "TARGET_ACTIONS") != (self.attribution_minutes > 0):
            raise ValueError("Only integrated experiments require an attribution period")
        return self


class Window(_Record):
    plan: Plan
    start: AwareDatetime
    end: AwareDatetime
    arm: Literal["A", "B"]


def schedule(plan: Plan) -> tuple[Window, ...]:
    """Reproducible, adjacent [start, end) windows. Duration is elapsed UTC time."""
    rng = Random(plan.seed)
    start = plan.start.astimezone(UTC)
    duration = timedelta(minutes=plan.minutes)
    windows = []
    for _ in range(plan.pairs):
        for arm in rng.choice(("AB", "BA")):
            end = start + duration
            windows.append(Window(plan=plan, start=start, end=end, arm=arm))
            start = end
    return tuple(windows)


class Community(_Record):
    """Confirmed READY + ELIGIBLE post or group opportunity, including full address history."""

    peer: int = Field(gt=0, lt=2**63)
    kind: Literal["channels", "groups"]
    first_address: AwareDatetime  # earliest discovery, including any web reserve
    first_registration: AwareDatetime  # earliest across all aliases of this product
    eligible_at: AwareDatetime


class TargetAction(_Record):
    """Directly attributed first confirmed goal per actor in the product's full history."""

    event: _Digest
    actor: _Digest
    published_at: AwareDatetime
    occurred_at: AwareDatetime


class Observation(_Record):
    """One closed window. Missing or partial evidence is None, a measured empty cohort is ()."""

    window: Window
    requests: Requests | None
    billed_usd_cents: NonNegativeInt | None
    communities: tuple[Community, ...] | None = None
    actions: tuple[TargetAction, ...] | None = None


def compare(plan: Plan, observations: tuple[Observation, ...], *, as_of: datetime) -> dict:
    """Report paired descriptive differences only after all assigned windows have matured."""
    if as_of.utcoffset() is None:
        raise ValueError("Expected an aware cutoff")
    expected = schedule(plan)
    delay = timedelta(minutes=plan.attribution_minutes)
    report = {
        "objective": plan.objective, "pairs": plan.pairs, "received_windows": len(observations),
        "A": None, "B": None, "delta_b_minus_a": None, "pair_deltas": None,
    }
    if as_of.astimezone(UTC) < expected[-1].end + delay:
        return {**report, "status": "PENDING"}
    ordered = sorted(observations, key=lambda row: row.window.start.astimezone(UTC))
    if len(ordered) != len(expected):
        return {**report, "status": "WINDOW_COUNT_MISMATCH"}

    totals = {}
    for arm in "AB":
        totals[arm] = {
            "outcome": 0, "billed_usd_cents": 0, "requests": dict.fromkeys(Requests.model_fields, 0),
            **({"channels": 0, "groups": 0, "carried_addresses": 0} if not delay else {}),
        }
    history, events, actors = {}, {}, {}
    differences = []
    for index, (window, row) in enumerate(zip(expected, ordered, strict=True)):
        if row.window != window:
            return {**report, "status": "ASSIGNMENT_MISMATCH"}
        if row.requests is None or row.billed_usd_cents is None:
            return {**report, "status": "MISSING_RECEIPT"}
        if (row.billed_usd_cents > plan.budget_usd_cents
                or any(n > getattr(plan.caps, key) for key, n in row.requests.model_dump().items())):
            return {**report, "status": "CAP_EXCEEDED"}

        start, end = window.start, window.end
        total = totals[window.arm]
        total["billed_usd_cents"] += row.billed_usd_cents
        for key, count in row.requests.model_dump().items():
            total["requests"][key] += count
        before = total["outcome"]
        if not delay:
            if row.communities is None:
                return {**report, "status": "INCOMPLETE_COMMUNITIES"}
            # One category per ID, by earliest confirmed eligibility even across format changes.
            for peer in sorted(
                row.communities, key=lambda item: (item.eligible_at.astimezone(UTC), item.kind)
            ):
                origin = (peer.first_address.astimezone(UTC), peer.first_registration.astimezone(UTC))
                if not (origin[0] <= origin[1] <= peer.eligible_at and start <= peer.eligible_at < end):
                    return {**report, "status": "INVALID_HISTORY"}
                if peer.peer in history:
                    if history[peer.peer] != origin:
                        return {**report, "status": "CONFLICTING_HISTORY"}
                    continue
                history[peer.peer] = origin
                if peer.first_address < start:
                    if peer.first_registration >= start:
                        total["carried_addresses"] += 1
                    continue
                total[peer.kind] += 1
                total["outcome"] += 1
        else:
            if row.actions is None:
                return {**report, "status": "INCOMPLETE_ATTRIBUTION"}
            for action in row.actions:
                published = action.published_at.astimezone(UTC)
                if not (start <= published < end and published <= action.occurred_at < published + delay):
                    return {**report, "status": "INVALID_ATTRIBUTION"}
                if (events.setdefault(action.event, action) != action
                        or actors.setdefault(action.actor, action) != action):
                    return {**report, "status": "CONFLICTING_ATTRIBUTION"}
            total["outcome"] = before + len(set(row.actions))
        if index % 2 == 0:
            differences.append(0)
        differences[-1] += (total["outcome"] - before) * (1 if window.arm == "B" else -1)
    return {**report, **totals, "status": "COMPLETE", "pair_deltas": differences,
            "delta_b_minus_a": sum(differences)}
