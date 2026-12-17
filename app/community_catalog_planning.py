"""Read-only Telegram catalog preview, before starting discovery or reserving spend.

The operator supplies a set of possible targets and up to two hypothetical
profiles. P5 can compare three internally on the same snapshot. All evidence,
including alias resolution, must come from the store.
A preview is neither a delivery authorization nor a request to fill a deficit.
No legacy metadata, paid provider, Telegram client or writer is used here.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import product

from app.community_catalog import (
    CommunityCatalog,
    CommunityFacts,
    CommunityIdentity,
    FactAttributes,
    FitAssessment,
    FitContext,
)
from app.community_targets import (
    AccountIdentity,
    CommunityTargets,
    TargetCandidate,
    TargetEligibility,
    TargetSnapshot,
    compare_profiles,
)
from app.runtime_store import RuntimeStateStore

# Only controlled codes may become response keys, even if stored observations
# are malformed. Never reflect a provider error or a free-form operator note.
_EXCLUSIONS = frozenset({
    "UNKNOWN_TARGET", "NO_REUSABLE_FACTS", "FILTER_MISMATCH", "FIT_UNKNOWN", "FIT_REJECTED",
    "theme_unapproved", "theme_window_inactive", "alias_conflict", "alias_unverified",
    "read_denied", "read_unknown", "write_denied", "write_unknown",
    "account_restriction", "platform_restriction", "project_restriction", "unknown_restriction",
    "restriction_review_required", "human_rejected", "target_processed", "target_claimed",
    "target_outcome_unknown",
})


@dataclass(frozen=True)
class CatalogRequest:
    project_id: str
    product_id: str
    product_revision: str
    segment_id: str
    segment_revision: str
    method: str
    filters: FactAttributes
    profiles: tuple[AccountIdentity, ...]
    candidates: tuple[TargetCandidate, ...]

    def __post_init__(self) -> None:
        for token in (self.project_id, self.product_id, self.segment_id, self.method):
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token):
                raise ValueError("INVALID_CATALOG_SCOPE")
        for revision in (self.product_revision, self.segment_revision):
            if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
                raise ValueError("INVALID_CATALOG_REVISION")
        if not isinstance(self.filters, FactAttributes):
            raise ValueError("INVALID_CATALOG_FILTER")
        if (
            not isinstance(self.profiles, tuple) or not 1 <= len(self.profiles) <= 3
            or not all(isinstance(profile, AccountIdentity) for profile in self.profiles)
            or len(set(self.profiles)) != len(self.profiles)
        ):
            raise ValueError("INVALID_CATALOG_PROFILES")
        if not isinstance(self.candidates, tuple) or not all(
            isinstance(candidate, TargetCandidate) for candidate in self.candidates
        ):
            raise ValueError("INVALID_CATALOG_TARGETS")

    def context(self, facts: CommunityFacts) -> FitContext:
        return FitContext(
            project_id=self.project_id, product_id=self.product_id, product_revision=self.product_revision,
            segment_id=self.segment_id, segment_revision=self.segment_revision,
            identity=facts.identity, fact_revision=facts.revision,
        )


@dataclass(frozen=True)
class CatalogDecision:
    context: FitContext
    decision: str
    status: str


@dataclass(frozen=True)
class CatalogPlan:
    """Internal per-profile results. Return only summary() across an HTTP boundary."""

    permitted_communities: int
    decisions: tuple[CatalogDecision, ...]
    profiles: tuple[AccountIdentity, ...]
    snapshot: TargetSnapshot

    def summary(self) -> dict:
        """Aggregate canonical targets, and count exclusion reasons per profile and candidate."""
        rows = self.snapshot.evaluations
        if len(self.profiles) == 2:
            comparison = compare_profiles(self.snapshot, *self.profiles)
            totals = {
                name: len(getattr(comparison, name))
                for name in ("primary", "secondary", "intersection", "union", "added")
            }
        else:
            # For the internal three-profile case, secondary denotes the union
            # of the additional profiles. Public P4 still accepts 1–2.
            primary = {row.target.key for row in rows if row.allowed and row.target is not None
                       and row.account == self.profiles[0]}
            secondary = {row.target.key for row in rows if row.allowed and row.target is not None
                         and row.account in self.profiles[1:]}
            totals = {
                "primary": len(primary), "secondary": len(secondary),
                "intersection": len(primary & secondary), "union": len(primary | secondary),
                "added": len(secondary - primary),
            }
        decisions = Counter(row.decision for row in self.decisions)
        return {
            "permitted_communities": self.permitted_communities,
            "matched_communities": len(self.decisions),
            "confirmed": decisions["CONFIRMED"],
            "rejected": decisions["REJECTED"],
            "unknown": decisions["UNKNOWN"],
            "cached": sum(row.status == "CACHED" for row in self.decisions),
            "evaluated": sum(row.status == "SIMULATED" for row in self.decisions),
            "unassessed": dict(Counter(
                "CACHED_UNKNOWN" if row.status == "CACHED" else row.status
                for row in self.decisions if row.decision == "UNKNOWN"
            )),
            "exclusions": dict(Counter(
                reason if reason in _EXCLUSIONS else "UNKNOWN_BLOCKER"
                for row in rows if not row.allowed for reason in row.reasons
            )),
            "paid_searches": 0,
            "execution_authorized": False,
            **totals,
        }


def _matches(facts: CommunityFacts, filters: FactAttributes) -> bool:
    # Within a dimension any selected code matches. Missing evidence cannot
    # satisfy a requested dimension. No free-text inference or implied synonyms.
    for field in ("languages", "topics", "markets", "audiences"):
        selected = getattr(filters, field)
        if selected and set(selected).isdisjoint(getattr(facts.attributes, field)):
            return False
    return True


def _exclude(row: TargetEligibility, reason: str) -> TargetEligibility:
    return replace(row, allowed=False, reasons=(reason,))


def _filter_target(
    row: TargetEligibility,
    permitted: set[CommunityIdentity],
    decisions: dict[CommunityIdentity, CatalogDecision],
) -> TargetEligibility:
    if row.target is None:
        # Never disclose profile access to an unresolved target.
        return _exclude(row, "UNKNOWN_TARGET")
    identity = row.target.community
    if identity not in permitted:
        return _exclude(row, "NO_REUSABLE_FACTS")
    decision = decisions.get(identity)
    if decision is None:
        return _exclude(row, "FILTER_MISMATCH")
    if not row.allowed or decision.decision == "CONFIRMED":
        return row
    return _exclude(row, "FIT_" + decision.decision)


def plan_catalog(store: RuntimeStateStore, request: CatalogRequest, *, now: datetime) -> CatalogPlan:
    """Operator entry point. Only read existing decisions, never initiate evaluation."""
    return _plan(store, request, now=now, evaluator=None, max_evaluations=0)


def simulate_catalog(
    store: RuntimeStateStore,
    request: CatalogRequest,
    *,
    now: datetime,
    evaluator: Callable[[FactAttributes], FitAssessment],
    max_evaluations: int,
) -> CatalogPlan:
    """Exercise the future evaluation gate offline, without storing simulated decisions."""
    if store.ephemeral is not True or not callable(evaluator):
        raise ValueError("OFFLINE_SIMULATION_ONLY")
    if type(max_evaluations) is not int or max_evaluations < 0:
        raise ValueError("INVALID_EVALUATION_BUDGET")
    return _plan(store, request, now=now, evaluator=evaluator, max_evaluations=max_evaluations)


def _plan(
    store: RuntimeStateStore,
    request: CatalogRequest,
    *,
    now: datetime,
    evaluator: Callable[[FactAttributes], FitAssessment] | None,
    max_evaluations: int,
) -> CatalogPlan:
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("INVALID_PREVIEW_TIME")
    catalog = CommunityCatalog(store)
    permitted = catalog.list_facts(project_id=request.project_id, purpose="REUSE", now=now)
    matched = sorted(
        (facts for facts in permitted if _matches(facts, request.filters)),
        key=lambda facts: facts.identity.key,
    )
    targets = CommunityTargets(store)
    snapshot = targets.capture(
        request.project_id, product(request.profiles, request.candidates), as_of=now,
    )
    accessible = {
        row.target.community for row in snapshot.evaluations if row.allowed and row.target is not None
    }
    decisions = {}
    observed_fits = {}
    for facts in matched:
        context = request.context(facts)
        cached = catalog.get_fit(context, method=request.method, now=now)
        observed_fits[context] = cached
        if cached is not None:
            result = CatalogDecision(context, cached.decision, "CACHED")
        elif facts.identity not in accessible:
            result = CatalogDecision(context, "UNKNOWN", "NO_ELIGIBLE_TARGET")
        else:
            for_llm = catalog.get_facts(
                facts.identity, project_id=request.project_id, purpose="LLM", now=now,
            )
            if for_llm != facts:
                result = CatalogDecision(context, "UNKNOWN", "LLM_NOT_PERMITTED")
            elif evaluator is None:
                result = CatalogDecision(context, "UNKNOWN", "NOT_EVALUATED")
            elif not max_evaluations:
                result = CatalogDecision(context, "UNKNOWN", "BUDGET_EXHAUSTED")
            elif not _synthetic_grant(catalog, facts, request.project_id, now):
                result = CatalogDecision(context, "UNKNOWN", "OFFLINE_SIMULATION_ONLY")
            else:
                max_evaluations -= 1
                assessment = evaluator(for_llm.attributes)
                if not isinstance(assessment, FitAssessment):
                    raise ValueError("INVALID_ASSESSMENT")
                result = CatalogDecision(context, assessment.decision, "SIMULATED")
        decisions[facts.identity] = result

    # RuntimeStateStore reads span several queries. Reject a moving evidence
    # set before returning any counts. Never rerun the injected evaluator.
    if (
        targets.capture(request.project_id, product(request.profiles, request.candidates), as_of=now)
        != snapshot
        or any(
            catalog.get_fit(context, method=request.method, now=now) != fit
            for context, fit in observed_fits.items()
        )
        or catalog.list_facts(project_id=request.project_id, purpose="REUSE", now=now) != permitted
    ):
        raise ValueError("CATALOG_SNAPSHOT_CHANGED")

    communities = {facts.identity for facts in permitted}
    rows = tuple(_filter_target(row, communities, decisions) for row in snapshot.evaluations)
    return CatalogPlan(
        len(permitted), tuple(decisions.values()), request.profiles, replace(snapshot, evaluations=rows),
    )


def _synthetic_grant(
    catalog: CommunityCatalog, facts: CommunityFacts, project_id: str, now: datetime,
) -> bool:
    grant = catalog.get_permission(facts.source_id, project_id=project_id, purpose="LLM", now=now)
    return bool(
        grant is not None and grant.source_kind == "SYNTHETIC"
        and grant.revision == facts.permission_revision and grant.source_revision == facts.source_revision
    )
