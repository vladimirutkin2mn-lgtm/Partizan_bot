"""Versioned reviewed strategy hypotheses for P5; never an execution grant.

Trusted internal callers authorize the project before using this module. P2's
saved forecast and current facts determine scope, not the caller's strategy
metadata. A preview reads only. Review requests and reviewed strategy versions
are separate explicit local writes; there is no LLM/provider implementation.
"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from uuid import UUID, uuid4

from app.community_catalog import LANGUAGES, MARKETS, FactAttributes
from app.product_revisions import product_revision
from app.project_growth_plan_store import HEAD_NAMESPACE, VERSION_NAMESPACE, fingerprint
from app.project_growth_planner import ALGORITHM_VERSION, MeasurementStatus
from app.project_growth_progress import normalize_settled_progress, pin_obligations
from app.project_growth_snapshot import ProjectGrowthSnapshot, ProjectGrowthSnapshotService
from app.runtime_store import RuntimeStateStore, SnapshotChange
from app.telegram_audience_decisions import audience_fingerprint

STRATEGY_HEADS = "project_profile_strategy_heads_v1"
STRATEGY_VERSIONS = "project_profile_strategy_versions_v1"
STRATEGY_IDEMPOTENCY = "project_profile_strategy_idem_v1"
STRATEGY_REVIEW_REQUESTS = "project_profile_strategy_review_v1"
_FORMATS = frozenset({"COMMENT", "DISCUSSION", "STANDALONE"})
_MAX_TTL = timedelta(days=366)


class StrategyError(ValueError):
    """Safe reason code, never free-form strategy or product text."""


class StrategyConflict(StrategyError):
    """A scope or revision changed; replan before retrying."""


def _uuid(value: UUID | str) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise StrategyError("INVALID_SCOPE") from None


def _token(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise StrategyError("INVALID_STRATEGY_CODE")
    return value


def _text(value: str) -> str:
    # These are reviewed product-side hypotheses, not imported community text,
    # contact details, URLs, session data, credentials or provider results.
    if (
        not isinstance(value, str) or not value.strip() or len(value) > 1000
        or any(ord(ch) < 32 for ch in value)
        or re.search(r"https?://|t\.me/|tg://", value, flags=re.IGNORECASE)
    ):
        raise StrategyError("INVALID_HYPOTHESIS_TEXT")
    return value.strip()


def _now(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise StrategyError("AWARE_TIME_REQUIRED")
    return value.astimezone(UTC)


def _count(value: int, *, zero: bool = False) -> int:
    if type(value) is not int or not int(not zero) <= value < 2**63:
        raise StrategyError("INVALID_COUNT")
    return value


def _amount(value: str | Decimal | int) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, Decimal, int)):
        raise StrategyError("INVALID_TEST_LIMIT")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise StrategyError("INVALID_TEST_LIMIT") from None
    if not result.is_finite() or result < 0 or result > Decimal("1000000000"):
        raise StrategyError("INVALID_TEST_LIMIT")
    if result.as_tuple().exponent < -6:
        raise StrategyError("INVALID_TEST_LIMIT")
    return result


def _formats(values: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(values, tuple) or not values or not all(
        isinstance(v, str) and v in _FORMATS for v in values
    ):
        raise StrategyError("INVALID_FORMATS")
    return tuple(sorted(set(values)))


def _json_value(value):
    # Identical to the P2 saved input digest normalization. In particular do
    # not use floats for money or include the dynamic capture clock.
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return _now(value).isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def _key(**fields) -> str:
    return fingerprint(fields)


@dataclass(frozen=True, slots=True)
class StrategyContext:
    project_id: str
    product_id: str
    product_revision: str
    segment_id: str
    segment_revision: str
    goal_event: str | None
    goal_revision: str | None
    plan_id: str
    plan_revision: int
    input_digest: str
    allowed_channels: tuple[str, ...]
    budget_usd: Decimal | None

    @property
    def scope_key(self) -> str:
        # A new compatible plan may reuse the same reviewed hypothesis. It
        # must still bind the new plan revision in every subsequent claim.
        return _key(
            project=self.project_id, product=self.product_id, product_revision=self.product_revision,
            segment=self.segment_id, segment_revision=self.segment_revision,
            event=self.goal_event, goal_revision=self.goal_revision,
        )


@dataclass(frozen=True, slots=True)
class StrategyRequirement:
    language: str
    market: str
    formats: tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.language, str) or self.language not in LANGUAGES:
            raise StrategyError("INVALID_LANGUAGE")
        if not isinstance(self.market, str) or self.market not in MARKETS:
            raise StrategyError("INVALID_MARKET")
        object.__setattr__(self, "formats", _formats(self.formats))


@dataclass(frozen=True, slots=True)
class StrategySpec:
    """Reviewed neutral product-side hypothesis, Telegram P5 only."""

    language: str
    market: str
    formats: tuple[str, ...]
    method: str
    filters: FactAttributes
    need: str
    positioning: str
    offer: str
    interest_mechanism: str
    event_path: str
    success_criterion: str
    stop_condition: str
    sample_size: int
    max_placements: int
    max_test_spend_usd: Decimal
    valid_until: datetime
    approval_ref: str

    def __post_init__(self):
        requirement = StrategyRequirement(self.language, self.market, self.formats)
        object.__setattr__(self, "formats", requirement.formats)
        _token(self.method)
        _token(self.approval_ref)
        if not isinstance(self.filters, FactAttributes):
            raise StrategyError("INVALID_FILTERS")
        if self.filters.languages != (self.language,) or self.filters.markets != (self.market,):
            raise StrategyError("FILTER_SCOPE_MISMATCH")
        for field in ("need", "positioning", "offer", "interest_mechanism", "event_path",
                      "success_criterion", "stop_condition"):
            object.__setattr__(self, field, _text(getattr(self, field)))
        if _count(self.sample_size) > _count(self.max_placements):
            raise StrategyError("INVALID_SAMPLE_LIMIT")
        object.__setattr__(self, "max_test_spend_usd", _amount(self.max_test_spend_usd))
        object.__setattr__(self, "valid_until", _now(self.valid_until))

    @property
    def role(self) -> str:
        return "PUBLISH"


@dataclass(frozen=True, slots=True)
class StrategyVersion:
    strategy_id: str
    revision: int
    context: StrategyContext
    spec: StrategySpec
    reviewed_at: datetime


@dataclass(frozen=True, slots=True)
class StrategySelection:
    status: str
    version: StrategyVersion | None
    review_key: str
    execution_authorized: bool = False


def _context_row(ctx: StrategyContext) -> dict:
    return _json_value(asdict(ctx))


def _spec_row(spec: StrategySpec) -> dict:
    return _json_value(asdict(spec))


def _version(row: dict) -> StrategyVersion:
    ctx = deepcopy(row["context"])
    ctx["allowed_channels"] = tuple(ctx["allowed_channels"])
    ctx["budget_usd"] = _amount(ctx["budget_usd"]) if ctx["budget_usd"] is not None else None
    spec = deepcopy(row["spec"])
    spec["filters"] = FactAttributes(**{k: tuple(v) for k, v in spec["filters"].items()})
    spec["formats"] = tuple(spec["formats"])
    spec["valid_until"] = datetime.fromisoformat(spec["valid_until"])
    return StrategyVersion(
        _uuid(row["strategy_id"]), _count(row["revision"]), StrategyContext(**ctx),
        StrategySpec(**spec), _now(datetime.fromisoformat(row["reviewed_at"])),
    )


def _guard(namespace: str, key: str, row: dict) -> SnapshotChange:
    saved = deepcopy(row)
    return namespace, key, saved, saved


def _active(row: dict) -> bool:
    return (
        not row.get("deleted_at") and not row.get("archived_at")
        and row.get("status") not in {"ARCHIVED", "DELETED"}
    )


def _read_strategy_plan(
    store: RuntimeStateStore, project_id: UUID | str, segment_id: UUID | str, *,
    now: datetime, expected_plan_revision: int | None, execution_recheck: bool = False,
) -> tuple[StrategyContext, ProjectGrowthSnapshot, dict, list[SnapshotChange]]:
    project_id, segment_id = _uuid(project_id), _uuid(segment_id)
    now = _now(now)
    project = deepcopy(store.get("customer_acquisition_projects", project_id))
    if not project or not _active(project) or str(project.get("id")) != project_id:
        raise StrategyError("PROJECT_NOT_CURRENT")
    product_id = _uuid(project.get("product_id"))
    active = [
        row for row in store.list_namespace("customer_acquisition_projects", match={"product_id": product_id})
        if _active(row)
    ]
    if len(active) != 1 or str(active[0].get("id")) != project_id:
        raise StrategyError("PRODUCT_SCOPE_AMBIGUOUS")

    intake = deepcopy(store.get("product_intake", product_id))
    product = (intake or {}).get("product")
    if not product or product.get("status") != "CONFIRMED" or str(product.get("id")) != product_id:
        raise StrategyError("PRODUCT_NOT_CONFIRMED")
    product_rev = product_revision(product)
    audience = deepcopy(store.get("icp_generation", product_id))
    if (
        not audience or audience.get("product_revision_id") != product_rev
        or audience.get("product_id") != product_id
    ):
        raise StrategyConflict("AUDIENCE_REVISION_STALE")
    segments = [row for row in audience.get("icps", []) if str(row.get("id")) == segment_id]
    if len(segments) != 1 or segments[0].get("product_id") != product_id:
        raise StrategyError("SEGMENT_NOT_CURRENT")
    segment_rev = audience_fingerprint(segments)
    if segment_rev is None:
        raise StrategyError("SEGMENT_NOT_CURRENT")

    plan_scope = f"{project_id}:{product_id}"
    head = deepcopy(store.get(HEAD_NAMESPACE, plan_scope))
    if not head or head.get("project_id") != project_id or head.get("product_id") != product_id:
        raise StrategyError("GROWTH_PLAN_REQUIRED")
    plan_rev = _count(head.get("revision"))
    if expected_plan_revision is not None and _count(expected_plan_revision) != plan_rev:
        raise StrategyConflict("GROWTH_PLAN_CHANGED")
    version_key = f"{plan_scope}:{plan_rev}"
    plan = deepcopy(store.get(VERSION_NAMESPACE, version_key))
    if (
        not plan or plan.get("revision") != plan_rev or plan.get("project_id") != project_id
        or plan.get("product_id") != product_id
    ):
        raise StrategyConflict("GROWTH_PLAN_CHANGED")
    payload = plan["payload"]
    request = payload["request"]
    persisted = payload["snapshot"]
    if (
        set(request) != {"days", "budget_usd", "target_customers", "max_cac_usd"}
        or not 1 <= _count(request["days"]) <= 366
        or payload["input_digest"] != fingerprint({"snapshot": persisted, "request": request})
        or payload["goal_event"] != persisted["goal_event"]
    ):
        raise StrategyConflict("GROWTH_PLAN_CHANGED")
    created_at = _now(datetime.fromisoformat(plan["created_at"]))
    if not created_at <= now < created_at + timedelta(days=request["days"]):
        raise StrategyConflict("GROWTH_PLAN_PERIOD_EXPIRED")
    goal = deepcopy(store.get("customer_results_connection", product_id))
    fresh = ProjectGrowthSnapshotService(store).capture(project, days=request["days"], now=now)
    ceiling = fresh.configured_max_cac_usd
    if ceiling is not None and (
        request["max_cac_usd"] is None or _amount(request["max_cac_usd"]) > ceiling
    ):
        raise StrategyConflict("GROWTH_PLAN_STALE")
    if goal is None:
        # A real saved work quote, never a missing/stale results record on a
        # conversion plan. No placeholder result or conversion revision.
        quote = payload.get("quote") or {}
        if (
            fresh.goal_event is not None or fresh.goal_revision is not None
            or request["budget_usd"] is None or request["target_customers"] is not None
            or request["max_cac_usd"] is not None or ceiling is not None
            or fresh.planning.measurement_status != MeasurementStatus.DISCONNECTED
            or quote.get("algorithm_version") != ALGORITHM_VERSION
            or not (quote.get("selected") or {}).get("actions")
            or (quote.get("selected") or {}).get("feasible") is not True
        ):
            raise StrategyConflict("GROWTH_PLAN_STALE")
    elif (
        not fresh.goal_revision or not fresh.goal_event
        or goal.get("revision") != fresh.goal_revision or goal.get("event_type") != fresh.goal_event
    ):
        raise StrategyConflict("GROWTH_PLAN_STALE")
    serialized = _json_value(fresh.version_input())
    progress_guards = []
    if execution_recheck:
        # A reviewed schedule remains an upper bound when its own holds and
        # settled fees change the wallet. P7 separately checks live spendable,
        # obligations and tariff under the shared wallet lock. All other
        # inputs (including price, goal, source and rights) still match.
        if fresh.wallet.spendable_usd is None or fresh.wallet.reconciliation_required is not False:
            raise StrategyConflict("WALLET_RECHECK_REQUIRED")
        # The reviewed cap stays fixed. P5 deducts current claims and P7
        # verifies remaining obligations independently at reserve/dispatch.
        pin_obligations(serialized, persisted)
    else:
        normalize_settled_progress(store, plan, fresh, serialized, progress_guards)
    if (
        fingerprint({"snapshot": serialized, "request": request}) != payload["input_digest"]
        or fresh.product_id != product_id or fresh.product_revision != product_rev
        or "TELEGRAM" not in fresh.allowed_channels or not fresh.mechanism_supported
    ):
        raise StrategyConflict("GROWTH_PLAN_STALE")
    budget = request["budget_usd"]
    if budget is None:
        selected = (payload.get("quote") or {}).get("selected") or {}
        budget = selected.get("spend_usd")
    context = StrategyContext(
        project_id, product_id, product_rev, segment_id, segment_rev, fresh.goal_event,
        _token(fresh.goal_revision) if goal is not None else None,
        _uuid(plan["id"]), plan_rev, payload["input_digest"],
        fresh.allowed_channels, _amount(budget) if budget is not None else None,
    )
    guards = [
        *progress_guards,
        _guard("customer_acquisition_projects", project_id, project),
        _guard("product_intake", product_id, intake),
        _guard("icp_generation", product_id, audience),
        _guard(HEAD_NAMESPACE, plan_scope, head),
        _guard(VERSION_NAMESPACE, version_key, plan),
    ]
    # No synthetic results record is inserted for a placement plan. A newly
    # configured event invalidates the old plan on every subsequent read.
    if goal is not None:
        guards.append(_guard("customer_results_connection", product_id, goal))
    elif store.get("customer_results_connection", product_id) is not None:
        raise StrategyConflict("STRATEGY_CONTEXT_CHANGED")
    if any(store.get(namespace, key) != expected for namespace, key, expected, _ in guards):
        raise StrategyConflict("STRATEGY_CONTEXT_CHANGED")
    return context, fresh, deepcopy(request), guards


def resolve_strategy_plan(
    store: RuntimeStateStore, project_id: UUID | str, segment_id: UUID | str, *,
    now: datetime, expected_plan_revision: int | None = None, execution_recheck: bool = False,
) -> tuple[StrategyContext, ProjectGrowthSnapshot, dict]:
    context, snapshot, request, _ = _read_strategy_plan(
        store, project_id, segment_id, now=now, expected_plan_revision=expected_plan_revision,
        execution_recheck=execution_recheck,
    )
    return context, snapshot, request


def resolve_strategy_context(
    store: RuntimeStateStore, project_id: UUID | str, segment_id: UUID | str, *,
    now: datetime, expected_plan_revision: int | None = None, execution_recheck: bool = False,
) -> StrategyContext:
    return resolve_strategy_plan(
        store, project_id, segment_id, now=now, expected_plan_revision=expected_plan_revision,
        execution_recheck=execution_recheck,
    )[0]


def _family(ctx: StrategyContext, requirement: StrategyRequirement) -> str:
    # One reviewed hypothesis family for this language and market; formats
    # are not a strategy partition. A revision can widen them explicitly.
    return _key(scope=ctx.scope_key, language=requirement.language, market=requirement.market)


def _review_key(ctx: StrategyContext, requirement: StrategyRequirement) -> str:
    # Not per account, job, format, or plan revision. No duplicate queue
    # entries merely because a compatible forecast was saved again.
    return _family(ctx, requirement)


def _version_key(strategy_id: str, revision: int) -> str:
    return f"{strategy_id}:{revision}"


def _compatible(
    version: StrategyVersion, context: StrategyContext, requirement: StrategyRequirement,
    now: datetime,
) -> bool:
    return (
        version.context.scope_key == context.scope_key and version.spec.language == requirement.language
        and version.spec.market == requirement.market
        and set(requirement.formats).issubset(version.spec.formats)
        and version.reviewed_at <= now < version.spec.valid_until
        and context.budget_usd is not None and version.spec.max_test_spend_usd <= context.budget_usd
        and "TELEGRAM" in context.allowed_channels
    )


class StrategyVersionStore:
    def __init__(self, store: RuntimeStateStore) -> None:
        self.store = store

    def _current(
        self, context: StrategyContext, now: datetime, *, execution_recheck: bool = False,
    ) -> list[SnapshotChange]:
        current, _, _, guards = _read_strategy_plan(
            self.store, context.project_id, context.segment_id,
            now=now, expected_plan_revision=context.plan_revision, execution_recheck=execution_recheck,
        )
        if current != context:
            raise StrategyConflict("STRATEGY_CONTEXT_CHANGED")
        return guards

    def _family_version(self, context: StrategyContext, requirement: StrategyRequirement):
        key = _family(context, requirement)
        head = deepcopy(self.store.get(STRATEGY_HEADS, key))
        if head is None:
            return None, None, None
        strategy_id, revision = _uuid(head["strategy_id"]), _count(head["revision"])
        row = deepcopy(self.store.get(STRATEGY_VERSIONS, _version_key(strategy_id, revision)))
        if row is None:
            raise StrategyConflict("STRATEGY_REVISION_CHANGED")
        result = _version(row)
        if (
            result.strategy_id != strategy_id or result.revision != revision
            or result.context.scope_key != context.scope_key
            or result.spec.language != requirement.language or result.spec.market != requirement.market
            or head.get("family") != key
        ):
            raise StrategyConflict("STRATEGY_REVISION_CHANGED")
        return result, head, row

    def select(
        self, context: StrategyContext, requirement: StrategyRequirement, *, now: datetime,
    ) -> StrategySelection:
        now = _now(now)
        self._current(context, now)
        version, head, _ = self._family_version(context, requirement)
        self._current(context, now)
        if self.store.get(STRATEGY_HEADS, _family(context, requirement)) != head:
            raise StrategyConflict("STRATEGY_REVISION_CHANGED")
        key = _review_key(context, requirement)
        if version is not None and _compatible(version, context, requirement, now):
            return StrategySelection("REUSE", version, key)
        return StrategySelection("NEEDS_REVIEW", None, key)

    def request_review(
        self, context: StrategyContext, requirement: StrategyRequirement, *, now: datetime,
    ) -> dict | None:
        """One explicit review-only request per compatible family; never dispatches an LLM.

        The request stores a canonical union of desired formats. New format
        demand updates this same queue row, never creates a new hypothesis/task.
        """
        now = _now(now)
        guards = self._current(context, now)
        version, head, row = self._family_version(context, requirement)
        if version is not None and _compatible(version, context, requirement, now):
            return None
        key = _review_key(context, requirement)
        old = deepcopy(self.store.get(STRATEGY_REVIEW_REQUESTS, key))
        formats = tuple(sorted(set(requirement.formats) | set((old or {}).get("formats", []))))
        if old is not None and tuple(old["formats"]) == formats and old["status"] == "NEEDS_REVIEW":
            return deepcopy(old)
        item = {
            "review_key": key, "project_id": context.project_id, "product_id": context.product_id,
            "scope_key": context.scope_key, "language": requirement.language, "market": requirement.market,
            "formats": list(formats), "status": "NEEDS_REVIEW", "paid_call_enabled": False,
            "execution_authorized": False,
        }
        # An absent strategy head cannot be used as a PostgreSQL CAS noop.
        # The review request is harmless even if concurrent approval appears;
        # the next selection always prefers the saved current strategy.
        if head is not None and row is not None:
            guards += [
                _guard(STRATEGY_HEADS, _family(context, requirement), head),
                _guard(STRATEGY_VERSIONS, _version_key(version.strategy_id, version.revision), row),
            ]
        if not self.store.replace_snapshots([
            *guards, (STRATEGY_REVIEW_REQUESTS, key, old, item),
        ]):
            latest = self.store.get(STRATEGY_REVIEW_REQUESTS, key)
            if latest == item:
                return deepcopy(latest)
            raise StrategyConflict("STRATEGY_REVIEW_CHANGED")
        return deepcopy(item)

    def save_reviewed(
        self, context: StrategyContext, spec: StrategySpec, *, expected_revision: int,
        idempotency_key: str, now: datetime, strategy_id: str | None = None,
    ) -> StrategyVersion:
        """Persist a human-reviewed explicit hypothesis, not a generated action.

        There is no public route for this write in P5. Trusted callers must
        check scope and provenance of the reviewed product facts first.
        """
        now = _now(now)
        guards = self._current(context, now)
        _count(expected_revision, zero=True)
        _token(idempotency_key)
        if strategy_id is not None:
            strategy_id = _uuid(strategy_id)
        req = StrategyRequirement(spec.language, spec.market, spec.formats)
        family = _family(context, req)
        if not now < spec.valid_until <= now + _MAX_TTL:
            raise StrategyError("INVALID_STRATEGY_EXPIRY")
        if context.budget_usd is None or spec.max_test_spend_usd > context.budget_usd:
            raise StrategyError("STRATEGY_TEST_LIMIT_UNSUPPORTED")
        current, head, _ = self._family_version(context, req)
        idem = _key(scope=context.scope_key, idempotency=idempotency_key)
        intent = _key(
            plan=context.plan_id, spec=_spec_row(spec), strategy=strategy_id, expected=expected_revision,
        )

        def replay():
            receipt = self.store.get(STRATEGY_IDEMPOTENCY, idem)
            if receipt is None:
                return None
            if receipt.get("intent") != intent:
                raise StrategyConflict("STRATEGY_IDEMPOTENCY_CONFLICT")
            saved = self.store.get(
                STRATEGY_VERSIONS, _version_key(receipt["strategy_id"], receipt["revision"]),
            )
            if saved is None:
                raise StrategyConflict("STRATEGY_REVISION_CHANGED")
            return _version(saved)

        existing = replay()
        if existing is not None:
            return existing
        if (
            (current.revision if current else 0) != expected_revision
            or (current.strategy_id if current else None) != strategy_id
        ):
            existing = replay()
            if existing is not None:
                return existing
            raise StrategyConflict("STRATEGY_REVISION_CHANGED")
        strategy_id = strategy_id or str(uuid4())
        revision = _count(expected_revision + 1)
        value = {
            "strategy_id": strategy_id, "revision": revision, "context": _context_row(context),
            "spec": _spec_row(spec), "reviewed_at": now.isoformat(),
            "project_id": context.project_id, "scope_key": context.scope_key,
        }
        new_head = {"family": family, "strategy_id": strategy_id, "revision": revision,
                    "project_id": context.project_id}
        receipt = {"intent": intent, "strategy_id": strategy_id, "revision": revision}
        old_review = deepcopy(self.store.get(STRATEGY_REVIEW_REQUESTS, family))
        changes: list[SnapshotChange] = [
            *guards,
            (STRATEGY_HEADS, family, head, new_head),
            (STRATEGY_VERSIONS, _version_key(strategy_id, revision), None, value),
            (STRATEGY_IDEMPOTENCY, idem, None, receipt),
        ]
        if old_review is not None and set(old_review["formats"]).issubset(spec.formats):
            changes.append((STRATEGY_REVIEW_REQUESTS, family, old_review, {
                **old_review, "status": "REVIEWED", "strategy_id": strategy_id, "revision": revision,
            }))
        if not self.store.replace_snapshots(changes):
            existing = replay()
            if existing is not None:
                return existing
            raise StrategyConflict("STRATEGY_REVISION_CHANGED")
        return _version(value)

    def guard_current(
        self, context: StrategyContext, strategy_id: str, strategy_revision: int,
        requirement: StrategyRequirement, *, now: datetime, execution_recheck: bool = False,
    ) -> tuple[StrategyVersion, list[SnapshotChange]]:
        """CAS guard for a logical assignment/claim, not execution authorization."""
        now = _now(now)
        guards = self._current(context, now, execution_recheck=execution_recheck)
        version, head, row = self._family_version(context, requirement)
        if (
            version is None or version.strategy_id != _uuid(strategy_id)
            or version.revision != _count(strategy_revision)
            or not _compatible(version, context, requirement, now)
        ):
            raise StrategyConflict("STRATEGY_REVISION_CHANGED")
        guards.extend([
            _guard(STRATEGY_HEADS, _family(context, requirement), head),
            _guard(STRATEGY_VERSIONS, _version_key(version.strategy_id, version.revision), row),
        ])
        return version, guards
