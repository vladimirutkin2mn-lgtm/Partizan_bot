"""Read-only managed Telegram supply before choosing a strategy.

PROJECT_GROWTH_SUPPLY_JSON is a private, operator-reviewed envelope for one
project and one scheduling window. The envelope supplies an all-in tariff,
a profile calendar and limits only. Candidates come from saved P4 observations.
No client input, assumed conversion, registry count or execution fee can stand
in for those facts. Counts are never extrapolated beyond the reviewed window.
"""
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

from app.account_pool_telegram import TelegramLoginError, parse_telegram_applications
from app.community_catalog import CommunityCatalog, CommunityIdentity, FactAttributes
from app.community_catalog_planning import CatalogRequest, plan_catalog
from app.community_evidence_revision import evidence_guard
from app.community_targets import ACCESS_NAMESPACE, AccountIdentity, CommunityTargets, TargetCandidate
from app.config import get_settings
from app.product_revisions import product_revision as revision_of
from app.profile_allocation_planner import ProfileSlot, plan_allocation
from app.project_growth_plan_store import fingerprint
from app.project_growth_planner import MeasurementStatus, PlanningRequest, PlanningSnapshot
from app.project_profile_assignments import BINDINGS, CLAIMS, SCOPES, ProfileAssignments, scope_open
from app.telegram_audience_decisions import audience_fingerprint

_Count = Annotated[int, Field(strict=True, ge=0, lt=2**63)]
_Id = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_Code = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
_Peer = Annotated[str, Field(pattern=r"^TELEGRAM:(CHANNEL|CHAT):[1-9][0-9]{0,18}$")]
_USD = Annotated[str, Field(pattern=r"^[0-9]{1,9}(\.[0-9]{1,6})?$")]
_POST = re.compile(r"(TELEGRAM:(CHANNEL|CHAT):([1-9][0-9]{0,18})):(COMMENT|DISCUSSION):([1-9][0-9]{0,18})")
_INVALID = (
    ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, TelegramLoginError,
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class _Account(_Model):
    account_id: UUID
    account_revision: _Count
    native_id: _Id
    session_revision: _Count
    slots: list[AwareDatetime] = Field(min_length=1, max_length=10)


class _Tariff(_Model):
    source: Literal["verified_customer_tariff"]
    revision: _Code
    all_in_confirmed: StrictBool
    fixed_cost_usd: _USD
    price_per_action_usd: _USD
    free_tariff_allowed: StrictBool


class _Window(_Model):
    project_id: UUID
    product_id: UUID
    product_revision: _Digest
    segment_id: UUID
    segment_revision: _Digest
    method: _Code
    language: _Code
    market: _Code
    formats: list[Literal["COMMENT", "DISCUSSION"]] = Field(min_length=1, max_length=2)
    reviewed_by: UUID
    approved: StrictBool
    revision: _Id
    observed_at: AwareDatetime
    valid_until: AwareDatetime
    daily_limit: int = Field(strict=True, ge=1, le=10)
    accounts: list[_Account] = Field(min_length=1, max_length=3)
    community_limits: dict[_Peer, _Count] = Field(min_length=1, max_length=200)
    tariff: _Tariff

    @property
    def filters(self):
        return FactAttributes(languages=(self.language,), markets=(self.market,))


def _unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("duplicate supply key")
    return dict(items)


def _window(store, project_id, product_id, product_revision, now) -> _Window | None:
    settings = get_settings()
    raw = settings.project_growth_supply_json
    if not (raw and settings.account_pool_enabled and settings.community_catalog_preview_enabled
            and settings.profile_allocation_preview_enabled):
        return None
    data = raw.get_secret_value()
    if len(data) > 64 * 1024:
        return None
    w = _Window.model_validate(json.loads(data, object_pairs_hook=_unique))
    if (
        not w.approved or not w.tariff.all_in_confirmed
        or (not Decimal(w.tariff.price_per_action_usd) and not w.tariff.free_tariff_allowed)
        or str(w.project_id) != project_id or str(w.product_id) != product_id
        or w.product_revision != product_revision
        or not w.observed_at <= now < w.valid_until <= w.observed_at + timedelta(days=1)
        or len({a.account_id for a in w.accounts}) != len(w.accounts)
        or len({a.native_id for a in w.accounts}) != len(w.accounts)
        or any(len(set(a.slots)) != len(a.slots) or any(
            not w.observed_at <= slot < w.valid_until for slot in a.slots
        ) for a in w.accounts)
        or not scope_open(store.get(SCOPES, project_id))
    ):
        return None
    projects = store.list_namespace("customer_acquisition_projects", match={"product_id": product_id})
    active = [p for p in projects if not p.get("deleted_at") and not p.get("archived_at")
              and p.get("status") not in {"ARCHIVED", "DELETED"}]
    product = (store.get("product_intake", product_id) or {}).get("product", {})
    audience = store.get("icp_generation", product_id) or {}
    segments = [s for s in audience.get("icps", []) if s.get("id") == str(w.segment_id)]
    if (
        len(active) != 1 or active[0].get("id") != project_id
        or active[0].get("autopilot_pause_reason") == "CUSTOMER"
        or active[0].get("channel_publisher_modes", {}).get("TELEGRAM") != "PARTIZAN_MANAGED"
        or active[0].get("channel_preferences", {}).get("TELEGRAM") not in {"RESEARCH_ONLY", "AUTO"}
        or product.get("status") != "CONFIRMED" or product.get("id") != product_id
        or "TELEGRAM" not in product.get("allowed_channels", []) or revision_of(product) != product_revision
        or audience.get("product_id") != product_id or audience.get("product_revision_id") != product_revision
        or len(segments) != 1 or segments[0].get("product_id") != product_id
        or audience_fingerprint(segments) != w.segment_revision
    ):
        return None
    # A forecast needs no execution grant. Existing pauses and lower caps always win.
    auth = store.get("customer_telegram_automation_authorization", project_id)
    if auth is not None:
        limit = auth.get("max_publishes_per_day")
        if (auth.get("project_id") != project_id or auth.get("status") != "ENABLED"
                or type(limit) is not int or not 1 <= limit <= 10):
            return None
        w.daily_limit = min(w.daily_limit, limit)
    return w


def _candidates(store, w, now):
    # Only reconstruct typed post IDs on explicitly reviewed peers. No handles,
    # imported URLs, raw posts, estimated audience sizes or inferred aliases.
    candidates = {}
    for account in w.accounts:
        key = AccountIdentity(account.native_id).key
        for row in store.list_namespace(ACCESS_NAMESPACE, match={"account_key": key}):
            m = _POST.fullmatch(row["candidate_key"])
            if not m or m[1] not in w.community_limits or m[4] not in w.formats:
                continue
            checked_at = datetime.fromisoformat(row["checked_at"])
            if not checked_at <= now < datetime.fromisoformat(row["expires_at"]):
                continue
            peer = CommunityIdentity(int(m[3]), "CHANNEL" if m[4] == "COMMENT" else "GROUP", m[2])
            target = TargetCandidate(peer, m[4], int(m[5]))
            if row["key"] != f"{key}:{target.key}":
                raise ValueError("invalid access scope")
            candidates[target.key] = target
            if len(candidates) > 200:
                raise ValueError("too many access observations")
    return tuple(candidates[k] for k in sorted(candidates))


def _strategy_window(store, context, version, now):
    w = _window(store, context.project_id, context.product_id, context.product_revision, now)
    if (w and str(w.segment_id) == context.segment_id and w.segment_revision == context.segment_revision
            and w.method == version.spec.method and w.filters == version.spec.filters
            and w.valid_until <= version.spec.valid_until and set(w.formats).issubset(version.spec.formats)):
        return w
    return None


def operational_candidates(store, context, version, *, now):
    """Internal P5 candidate list. The allocation must still recheck P4."""
    try:
        w = _strategy_window(store, context, version, now)
        if not w:
            return ()
        _, _, times = _availability(store, w, now)
        if not times:
            return ()
        last = max(slot for slots in times.values() for slot in slots)
        permissions = _permitted(store, context.project_id, now) & _permitted(store, context.project_id, last)
        targets = CommunityTargets(store)
        return tuple(
            c for c in _candidates(store, w, now)
            if c.community in permissions
            and (target := targets.resolve(context.project_id, c)) is not None
            and target.community in permissions
        )
    except _INVALID:
        return ()


def operational_capacity(store, context, version, *, now):
    """An alternative for P5 preview only. Never persists approval or a binding."""
    try:
        w = _strategy_window(store, context, version, now)
        if not w:
            return None
        return {
            **{key: getattr(context, key) for key in (
                "project_id", "product_id", "product_revision", "segment_id", "segment_revision",
                "goal_revision", "plan_id", "plan_revision", "input_digest",
            )},
            "strategy_id": version.strategy_id, "strategy_revision": version.revision,
            "preview_only": True, "approved": True, "revision": w.revision,
            "reviewed_by": str(w.reviewed_by), "observed_at": w.observed_at.isoformat(),
            "valid_until": w.valid_until.isoformat(), "daily_limit": w.daily_limit,
            "community_limits": w.community_limits,
            "accounts": [
                {**a.model_dump(mode="json"), "languages": [w.language], "markets": [w.market]}
                for a in w.accounts
            ],
        }
    except _INVALID:
        return None


def _slots(store, w, now, recent):
    service = ProfileAssignments(
        store, parse_telegram_applications(get_settings().account_pool_telegram_applications),
    )
    available = {}
    for a in w.accounts:
        account = AccountIdentity(a.native_id)
        ready = service.ready_account(a.account_id, "PUBLISH", now=now)
        if (not ready or ready.status != "AUTHORIZED" or ready.identity != account
                or ready.session_revision != a.session_revision
                or ready.account_revision != a.account_revision
                or store.get(BINDINGS, account.key) is not None):
            continue
        used = {datetime.fromisoformat(c["slot_at"]) for c in recent if c["native_key"] == account.key}
        times = [slot for slot in sorted(a.slots) if slot >= now and slot not in used
                 and service.ready_account(a.account_id, "PUBLISH", now=slot) == ready]
        if times:
            available[account] = tuple(times)
    return available


def _permitted(store, project_id, at):
    # The catalog also accepts synthetic fixtures. They can only contribute
    # to a quote in an isolated in-memory test.
    catalog = CommunityCatalog(store)
    allowed = set()
    for fact in catalog.list_facts(project_id=project_id, now=at, purpose="REUSE"):
        grant = catalog.get_permission(fact.source_id, project_id=project_id, now=at)
        if grant and (grant.source_kind == "INDEPENDENT_LICENSED" or store.ephemeral is True):
            allowed.add(fact.identity)
    return allowed


def _availability(store, w, now):
    project = str(w.project_id)
    claims = [c for c in store.list_namespace(CLAIMS, match={"project_id": project})
              if c["status"] != "PROVEN_NO_EFFECT"]
    times = _slots(store, w, now, claims)
    # A 24h quota applies when the action can occur. Count all obligations
    # that overlap the earliest usable slot, including unknown outcomes.
    first = min((slot for slots in times.values() for slot in slots), default=now)
    recent = [c for c in claims if c["status"] == "UNKNOWN"
              or first - timedelta(days=1) <= datetime.fromisoformat(c["slot_at"]) < w.valid_until]
    return claims, recent, times


def _forecast(store, w, days, now, *, compare_posts=None):
    project = str(w.project_id)
    claims, recent, times = _availability(store, w, now)
    taken = {c["target_key"] for c in claims}
    remaining = max(0, min(w.daily_limit - len(recent), w.daily_limit * days - len(claims)))
    limits = {peer: max(0, limit - sum(
        peer in (c["community_key"], c.get("actual_community_key"), c.get("surface_community_key"))
        for c in claims
    )) for peer, limit in w.community_limits.items()}
    request = CatalogRequest(
        project, str(w.product_id), w.product_revision, str(w.segment_id), w.segment_revision, w.method,
        w.filters, tuple(AccountIdentity(a.native_id) for a in w.accounts), _candidates(store, w, now),
    )
    # Include unavailable profiles when resolving bans. No account switch can
    # discard a restriction. Require access now and at the latest reviewed slot.
    last = max((slot for slots in times.values() for slot in slots), default=now)
    first = plan_catalog(store, request, now=now).snapshot
    final = plan_catalog(store, request, now=last).snapshot if last > now else first
    permissions = _permitted(store, project, now) & _permitted(store, project, last)
    keys = {
        (r.account, r.candidate, r.target.key)
        for r in first.evaluations
        if r.allowed and r.target and r.target.key not in taken and r.target.community in permissions
        and r.candidate.community in permissions and r.account in times
        and limits.get(r.target.community.key) and limits.get(r.candidate.community.key)
    }.intersection(
        (r.account, r.candidate, r.target.key) for r in final.evaluations if r.allowed and r.target
    )
    slots = tuple(ProfileSlot(account, slot, tuple({key for a, _, key in keys if a == account}))
                  for account, window in times.items() for slot in window)
    rows = tuple(
        replace(r, allowed=False, reasons=("write_unknown",))
        if r.allowed and r.target and (r.account, r.candidate, r.target.key) not in keys else r
        for r in first.evaluations if r.account in times
    )
    # The flow computes max_capacity independently of the requested budget.
    # Request zero spend here. P2 applies the actual customer budget exactly once.
    allocation = plan_allocation(
        PlanningRequest(days, goal_event=None, budget_usd=0),
        PlanningSnapshot(
            len(times), w.daily_limit, None, remaining, w.tariff.fixed_cost_usd,
            w.tariff.price_per_action_usd, None, MeasurementStatus.DISCONNECTED,
            free_tariff_allowed=w.tariff.free_tariff_allowed,
        ),
        evidence=replace(first, evaluations=rows), profiles=tuple(times), slots=slots,
        community_limits=limits, compare_until=compare_posts,
    )
    # A profile may have been assigned elsewhere while the catalog was read.
    # Account/session changes are independent of the P4 evidence revision.
    if (claims, recent, times) != _availability(store, w, now):
        return None
    if compare_posts is not None:
        return {
            "fresh_confirmed_posts": len(compare_posts),
            "catalog_capacity_by_profiles": [o.max_capacity for o in allocation.options],
            "matched_capacity_by_profiles": list(allocation.matched_capacities),
            "execution_authorized": False, "evaluated": 0, "paid_searches": 0,
        }
    revision = fingerprint({
        "window": w.model_dump(mode="json"), "remaining": remaining, "limits": limits,
        "slots": sorted((s.account.key, s.at.isoformat()) for s in slots),
        "paths": sorted((a.key, c.key, key) for a, c, key in keys),
    })
    start = w.observed_at.astimezone(UTC)
    next_slot = min((slot.at for slot in slots), default=None)
    return {
        "project_id": project, "product_id": str(w.product_id), "product_revision": w.product_revision,
        "approved": True, "mechanism": "TELEGRAM_COMMUNITY", "days": days,
        "observed_at": start.isoformat(), "horizon_start": start.isoformat(),
        "horizon_end": (start + timedelta(days=days)).isoformat(), "valid_until": w.valid_until.isoformat(),
        "next_slot_at": next_slot.isoformat() if next_slot else None,
        "prior_placements": len(claims), "operational_revision": revision, "tariff": w.tariff.model_dump(),
        "capacity": {
            "source": "verified_compatible_schedule", "revision": revision,
            "available_profiles": len(times), "actions_per_profile_day": w.daily_limit,
            # Keep the period ceiling gross. The per-portfolio curves below
            # already exclude occupied slots and net the 24-hour quota.
            "unique_targets": len({key for _, _, key in keys}), "project_limit": w.daily_limit * days,
            "profile_capacities": [o.max_capacity for o in allocation.options],
        },
    }


def _reviewed_supply(store, *, project_id, product_id, product_revision, days, now, compare_posts=None):
    try:
        w = _window(store, project_id, product_id, product_revision, now)
        if not w or type(days) is not int or not 1 <= days <= 366:
            return None
        guard = evidence_guard(store)
        before = store.get(SCOPES, project_id)
        result = _forecast(store, w, days, now, compare_posts=compare_posts)
        if (guard != evidence_guard(store) or before != store.get(SCOPES, project_id)
                or w != _window(store, project_id, product_id, product_revision, now)):
            return None
        return result
    except _INVALID:
        return None


def operational_supply(store, *, project_id, product_id, product_revision, days, now) -> dict | None:
    """P2 gets aggregate numbers, never raw targets, session data or reviewer IDs."""
    return _reviewed_supply(
        store, project_id=project_id, product_id=product_id, product_revision=product_revision,
        days=days, now=now,
    )


def compare_search_schedule(
    store, *, project_id, product_id, product_revision, days, now, posts: dict[TargetCandidate, datetime],
) -> dict | None:
    """Operator-only overlap. An unavailable calendar is different from zero overlap."""
    if not isinstance(posts, dict) or any(not isinstance(p, TargetCandidate) for p in posts):
        return None
    return _reviewed_supply(
        store, project_id=project_id, product_id=product_id, product_revision=product_revision,
        days=days, now=now, compare_posts=posts,
    )
