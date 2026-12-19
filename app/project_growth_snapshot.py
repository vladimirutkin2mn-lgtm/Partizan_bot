"""Read-only inputs for P2's project growth quote.

The caller must authorize the project first. Only persisted product facts,
result evidence, Telegram state, reviewed supply and wallet records are read.
This adapter never requests Telegram, Stripe, Meta, LLMs or provider credentials.
"""

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Context, Decimal, InvalidOperation, localcontext
from typing import Protocol
from uuid import UUID

from app.project_growth_planner import MeasurementStatus, PlanningSnapshot

_PROJECTS = "customer_acquisition_projects"
_PRODUCTS = "product_intake"
_RESULTS = "customer_results_connection"
_RESULTS_TEST = "customer_results_connection_test"
_EVENT_KEY = "distribution_event_ingestion_key"
_EXPERIMENTS = "distribution_experiment"
_ACTIONS = "distribution_action"
_EVENTS = "distribution_analytics_event"
_SPEND = "distribution_experiment_spend"
_ASSIGNMENTS = "managed_distribution_assignment"
_CHARGES = "customer_growth_balance_service_charges"
_CONNECTION = "customer_telegram_connection"
_AUTHORIZATION = "customer_telegram_automation_authorization"
_RECEIPT = "customer_telegram_publish_receipt"
PLANNING_EVIDENCE_NAMESPACE = "project_growth_planning_evidence"
_PLATFORMS = frozenset({"TELEGRAM", "INSTAGRAM", "REDDIT", "TIKTOK"})
_COMMUNITY_ACTIONS = frozenset({"COMMENT", "REPLY", "STANDALONE_POST"})
_RESULT_EVENTS = {
    "website": {"SIGNUP", "ACTIVATED", "PAID"},
    "bot": {"BOT_START", "ACTIVATED", "PAID"},
    "group": {"JOIN"},
    "channel": {"JOIN"},
}
# The existing single-account publisher's hard upper bound, independent of
# the smaller project authorization. This is not a permitted placement rate.
_LEGACY_PUBLISHER_DAILY_BOUND = 10


class _ReadableStore(Protocol):
    ephemeral: bool

    def get(self, namespace: str, entity_key: str) -> dict | None: ...

    def list_namespace(self, namespace: str, *, match: dict[str, object] | None = None) -> list[dict]: ...


class _ReadOnlyStore:
    """Give downstream ledger helpers no write capability, including in memory mode."""

    def __init__(self, store: _ReadableStore) -> None:
        self._store = store
        self.ephemeral = store.ephemeral
        self.synthetic_execution_isolated = getattr(store, "synthetic_execution_isolated", False) is True

    def get(self, namespace: str, entity_key: str) -> dict | None:
        return deepcopy(self._store.get(namespace, entity_key))

    def list_namespace(self, namespace: str, *, match: dict[str, object] | None = None) -> list[dict]:
        return deepcopy(self._store.list_namespace(namespace, match=match))


class _WalletStore(_ReadOnlyStore):
    """Restrict the existing ledger projection's list reads to this project.

    Existing GrowthBalance and MetaBudget methods filter global lists in
    Python. The planner supplies equivalent store matches at the query boundary.
    """

    _PROJECT_LEDGER = frozenset({
        "customer_growth_balance_topups", "customer_growth_balance_transactions",
        "customer_growth_balance_service_charges", "customer_growth_balance_fee_holds",
        "meta_direct_billing_budgets",
    })

    def __init__(self, store, project_id, product_id, experiments):
        super().__init__(store)
        self._project_id, self._product_id, self._experiments = project_id, product_id, experiments

    def list_namespace(self, namespace: str, *, match: dict[str, object] | None = None) -> list[dict]:
        match = dict(match or {})
        if namespace in self._PROJECT_LEDGER:
            if "project_id" in match and str(match["project_id"]) != self._project_id:
                return []
            return super().list_namespace(namespace, match={**match, "project_id": self._project_id})
        if namespace == _EXPERIMENTS:
            if not self._product_id or ("product_id" in match and match["product_id"] != self._product_id):
                return []
            return super().list_namespace(namespace, match={**match, "product_id": self._product_id})
        if namespace == _SPEND:
            return [
                row
                for experiment in self._experiments
                if "experiment_id" not in match or match["experiment_id"] == experiment
                for row in super(_WalletStore, self).list_namespace(
                    namespace, match={**match, "experiment_id": experiment},
                )
            ]
        # Fail closed if a future ledger projection unexpectedly asks for a
        # global list outside its reviewed customer-scoped source set.
        raise ValueError("Unsupported wallet snapshot source")


@dataclass(frozen=True, slots=True)
class GrowthWalletSnapshot:
    funded_usd: Decimal | None = None
    used_usd: Decimal | None = None
    reserved_usd: Decimal | None = None
    available_usd: Decimal | None = None
    launch_limit_usd: Decimal | None = None
    launch_limit_remaining_usd: Decimal | None = None
    spendable_usd: Decimal | None = None
    reconciliation_required: bool | None = None


@dataclass(frozen=True, slots=True)
class GrowthFacts:
    period_days: int
    goal_observation_state: str
    goal_count: int | None
    telegram_goal_count: int | None
    confirmed_telegram_publications: int
    legacy_connected_profiles: int
    known_communities: int | None
    telegram_execution_fee_usd: Decimal | None
    price_source: str | None
    conversion_source: str | None
    observed_telegram_execution_fees_usd: Decimal | None
    sample_placements: int | None = None
    sample_customers: int | None = None


@dataclass(frozen=True, slots=True)
class ProjectGrowthSnapshot:
    project_id: str
    product_id: str | None
    product_revision: str | None
    goal_event: str | None
    goal_revision: str | None
    goal_selected_at: str | None
    goal_key_issued_at: str | None
    as_of: datetime
    allowed_channels: tuple[str, ...]
    mechanism_supported: bool
    configured_budget_usd: Decimal | None
    configured_max_cac_usd: Decimal | None
    planning: PlanningSnapshot
    wallet: GrowthWalletSnapshot
    facts: GrowthFacts
    diagnostics: tuple[str, ...]
    telegram_connection_revision: str | None = None
    telegram_authorization_revision: str | None = None
    planning_evidence_revision: str | None = None
    planning_evidence_valid_until: str | None = None
    planning_evidence_horizon_start: str | None = None
    planning_evidence_horizon_end: str | None = None
    prior_placements: int = 0
    next_slot_at: str | None = None

    def version_input(self):
        values = asdict(self)
        values.pop("as_of")
        # Only used for the UI refresh deadline. The supply digest binds all slots.
        values.pop("next_slot_at")
        # Preserve digests for existing forecasts without pooled obligations.
        if not self.prior_placements:
            values.pop("prior_placements")
        return values


@dataclass(frozen=True, slots=True)
class _ApprovedPlanningEvidence:
    planning: PlanningSnapshot
    revision: str
    horizon_start: datetime
    horizon_end: datetime
    valid_until: datetime
    sample_placements: int | None
    sample_customers: int | None
    prior_placements: int = 0
    next_slot_at: str | None = None


def _at(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _amount(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() and result >= 0 else None


def _uuid(value: object) -> str | None:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        return None


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _fingerprint(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _source_revision(row: dict, fields: tuple[str, ...]) -> str | None:
    return _fingerprint({field: row.get(field) for field in fields}) if row else None


def _explicit_amount(value: object) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ValueError("explicit decimal amount required")
    amount = _amount(value)
    if amount is None:
        raise ValueError("invalid amount")
    return amount


def _count(value: object, *, positive=False) -> int:
    if type(value) is not int or value < int(positive):
        raise ValueError("integer count required")
    return value


def _observed_event(row: dict) -> bool:
    props = row.get("properties", {})
    return isinstance(props, dict) and not (
        props.get("synthetic") is True
        or props.get("test") is True
        or props.get("evidence_kind") in ("SYNTHETIC", "ESTIMATE")
    )


def _balance_projection(store: _ReadableStore, project_id: UUID, spend: Decimal):
    from app.growth_balance import GrowthBalanceService

    # summary() uses the same store-only ledger calculation as execution.
    # Default settlement readiness reads configuration and the saved rail only;
    # it does not provision a rail or call provider funding readiness.
    return GrowthBalanceService(store).summary(project_id, float(spend))


class ProjectGrowthSnapshotService:
    def __init__(
        self,
        store: _ReadableStore,
        *,
        balance_reader: Callable = _balance_projection,
        execution_fee_reader: Callable | None = None,
    ) -> None:
        self._store = _ReadOnlyStore(store)
        self._balance_reader = balance_reader
        self._execution_fee_reader = execution_fee_reader or self._execution_fee

    def capture(self, project: dict, *, days: int, now: datetime) -> ProjectGrowthSnapshot:
        from app.product_revisions import product_revision

        if type(days) is not int or days <= 0:
            raise ValueError("days must be positive")
        project_id = _uuid(project.get("id"))
        if project_id is None:
            raise ValueError("project id required")
        current = _at(now)
        if current is None:
            raise ValueError("snapshot time required")
        start = current - timedelta(days=days)
        diagnostics: list[str] = []
        product_id = _uuid(project.get("product_id"))
        owned = product_id is not None and self._product_belongs_to_project(project_id, product_id)
        if product_id is not None and not owned:
            diagnostics.append("product_scope_ambiguous")
        product = _object(_object(self._store.get(_PRODUCTS, product_id)).get("product")) if owned else {}
        product_confirmed = product.get("status") == "CONFIRMED" and _uuid(product.get("id")) == product_id
        revision = product_revision(product) if product_confirmed else None
        if not product_confirmed:
            diagnostics.append("product_not_confirmed")

        allowed = self._allowed_channels(project, product) if product_confirmed else ()
        telegram_supported = "TELEGRAM" in allowed
        preference = _object(project.get("channel_preferences")).get("TELEGRAM")
        if not telegram_supported:
            # The product list bounds the *forecast*. A legacy or incomplete
            # list says nothing about the channel switch or approval policy.
            channels = product.get("allowed_channels")
            if str(preference).strip().upper() == "OFF":
                diagnostics.append("telegram_channel_off")
            elif product_confirmed:
                if not isinstance(channels, (list, tuple)) or not any(
                    isinstance(value, str) and value.strip() for value in channels
                ):
                    diagnostics.append("forecast_channels_missing")
                else:
                    diagnostics.append("telegram_excluded_from_forecast")

        if project.get("autopilot_pause_reason") == "CUSTOMER":
            diagnostics.append("project_paused")
        raw_goal = self._store.get(_RESULTS, product_id) if owned else None
        selection = _object(raw_goal)
        event, goal_revision, selected_at = self._selection(selection, project_id, current)
        if event is None:
            diagnostics.append("goal_selection_required")
            if raw_goal is not None:
                diagnostics.append("goal_selection_invalid")
        key = _object(self._store.get(_EVENT_KEY, product_id)) if event else {}
        key_at = _at(key.get("created_at"))
        issued_at = str(key.get("created_at")) if key_at and key_at <= current else None
        # The event key's issuance and the selected goal's revision must both
        # match current evidence. A key digest/hint never leaves this adapter.
        verification = self._store.get(_RESULTS_TEST, f"{goal_revision}:{issued_at}") if issued_at else None
        verified_at = _at((_object(verification)).get("verified_at"))
        verified = verified_at is not None and max(selected_at, key_at) <= verified_at <= current

        experiments = self._experiments(product_id, project_id) if owned else {}
        goal_count, telegram_goal_count, received = self._goal_facts(
            experiments, event, goal_revision, selected_at, key_at, current, start
        )
        measurement = MeasurementStatus.DISCONNECTED
        observation_state = "not_connected"
        if event is not None:
            observation_state = "awaiting_test"
            if verified or received:
                # Delivery or test proof confirms the integration, not cohort
                # completeness. An event stream has no mature zero-outcome
                # denominator here, and PROFILE attribution may span actions.
                observation_state = "observed" if received else "verified"
                measurement = MeasurementStatus.INSUFFICIENT
        if measurement == MeasurementStatus.DISCONNECTED:
            diagnostics.append("goal_measurement_required")
        else:
            diagnostics.append("goal_cohort_unavailable")

        connection = _object(self._store.get(_CONNECTION, project_id))
        connected = int(
            connection.get("project_id") == project_id
            and connection.get("status") == "ACTIVE"
            and type(connection.get("telegram_user_id")) is int
            and connection["telegram_user_id"] > 0
        )
        if not connected:
            diagnostics.append("telegram_connection_unavailable")
        authorization = _object(self._store.get(_AUTHORIZATION, project_id))
        daily = authorization.get("max_publishes_per_day")
        authorized = (
            authorization.get("project_id") == project_id
            and authorization.get("status") == "ENABLED"
            and type(daily) is int
            and 0 < daily <= _LEGACY_PUBLISHER_DAILY_BOUND
        )
        if not authorized:
            diagnostics.append("telegram_authorization_missing")
        connected_at = _at(connection.get("connected_at"))
        authorized_at = _at(authorization.get("authorized_at"))
        connection_revision = (
            _source_revision(connection, ("status", "connected_at", "last_verified_at"))
            if connected_at and connected_at <= current else None
        )
        authorization_revision = (
            _source_revision(authorization, (
                "status", "authorized_at", "paused_at", "revoked_at", "max_publishes_per_day",
            ))
            if authorized_at and authorized_at <= current else None
        )
        publisher = _object(project.get("channel_publisher_modes")).get("TELEGRAM")
        managed = (
            telegram_supported and publisher == "PARTIZAN_MANAGED"
            and preference in ("AUTO", "RESEARCH_ONLY")
        )
        legacy_available = int(
            telegram_supported and connected and authorized
            and preference == "AUTO" and publisher == "CLIENT_OWNED"
        )
        # The daily authorization bounds the project's work, not actual
        # supply. P3/P5 must verify sessions and create compatible bindings.
        project_limit = daily * days if authorized and telegram_supported else None
        actions_per_day = daily if legacy_available else 0
        diagnostics.append("telegram_capacity_unverified")

        fee = _amount(self._execution_fee_reader()) if telegram_supported else None
        if telegram_supported:
            diagnostics.append("telegram_tariff_incomplete")
        # The known per-executed-action charge is only one price component.
        # Research, production and provider work have no all-in tariff here.
        # Do not promote the charge, or observed internal costs, to total H.
        planning = PlanningSnapshot(
            available_profiles=legacy_available,
            actions_per_profile_day=actions_per_day,
            unique_targets=None,
            project_limit=project_limit,
            fixed_cost_usd=None,
            price_per_action_usd=None,
            customers_per_action=None,
            measurement_status=measurement,
        )

        evidence = self._approved_evidence(
            project_id=project_id,
            product_id=product_id if owned else None,
            product_revision=revision,
            goal_event=event,
            goal_revision=goal_revision,
            goal_key_issued_at=key_at.isoformat() if issued_at else None,
            telegram_connection_revision=connection_revision,
            telegram_authorization_revision=authorization_revision,
            selected_at=selected_at,
            key_at=key_at,
            now=current,
            days=days,
            legacy=planning,
            managed=managed,
        )
        if evidence:
            planning = evidence.planning
            resolved = {"telegram_capacity_unverified", "telegram_tariff_incomplete"}
            if evidence.sample_placements is not None:
                resolved.add("goal_cohort_unavailable")
            if managed:
                # Pool forecasts do not depend on the customer's own session.
                # No execution rights are inferred from an operator estimate.
                resolved.update(("telegram_connection_unavailable", "telegram_authorization_missing"))
                diagnostics.append("managed_forecast_only")
            diagnostics = [code for code in diagnostics if code not in resolved]
        elif not managed and self._store.get(PLANNING_EVIDENCE_NAMESPACE, project_id) is not None:
            diagnostics.append("planning_evidence_invalid")

        wallet = self._wallet(
            project_id, product_id, experiments, not project.get("product_id") or owned, diagnostics,
        )
        facts = GrowthFacts(
            period_days=days,
            goal_observation_state=observation_state,
            goal_count=goal_count,
            telegram_goal_count=telegram_goal_count,
            confirmed_telegram_publications=self._publication_count(experiments, start, current),
            legacy_connected_profiles=connected,
            known_communities=self._known_communities(product_id) if revision else None,
            telegram_execution_fee_usd=fee,
            price_source=(
                "verified_customer_tariff" if evidence
                else "configured_telegram_execution_fee_only" if fee is not None else None
            ),
            conversion_source=(
                "verified_mature_unique_cohort"
                if evidence and evidence.sample_placements is not None else None
            ),
            observed_telegram_execution_fees_usd=self._observed_charges(project_id, start, current),
            sample_placements=evidence.sample_placements if evidence else None,
            sample_customers=evidence.sample_customers if evidence else None,
        )
        # A stricter confirmed limit remains binding even if the owner clears
        # the scenario field. Never borrow a mandate from another product.
        limits = []
        if revision:
            mandate = _object(self._store.get("growth_mandate", product_id))
            for value in (
                product.get("max_cac"),
                project.get("autopilot_target_max_cac")
                if project.get("autopilot_spend_confirmed") is True else None,
                mandate.get("target_max_cac")
                if mandate.get("product_id") == product_id and mandate.get("status") == "ACTIVE" else None,
            ):
                if value is not None:
                    cap = _amount(value)
                    if cap is None:
                        diagnostics.append("configured_max_cac_invalid")
                    else:
                        limits.append(cap)
        return ProjectGrowthSnapshot(
            project_id=project_id,
            product_id=product_id if owned else None,
            product_revision=revision,
            goal_event=event,
            goal_revision=goal_revision,
            goal_selected_at=selected_at.isoformat() if selected_at else None,
            goal_key_issued_at=key_at.isoformat() if issued_at else None,
            as_of=current,
            allowed_channels=allowed,
            mechanism_supported=telegram_supported,
            configured_budget_usd=_amount(project.get("budget_usd")),
            configured_max_cac_usd=min(limits, default=None),
            next_slot_at=evidence.next_slot_at if evidence else None,
            planning=planning,
            wallet=wallet,
            facts=facts,
            diagnostics=tuple(diagnostics),
            telegram_connection_revision=connection_revision,
            telegram_authorization_revision=authorization_revision,
            prior_placements=evidence.prior_placements if evidence else 0,
            planning_evidence_revision=evidence.revision if evidence else None,
            planning_evidence_valid_until=evidence.valid_until.isoformat() if evidence else None,
            planning_evidence_horizon_start=evidence.horizon_start.isoformat() if evidence else None,
            planning_evidence_horizon_end=evidence.horizon_end.isoformat() if evidence else None,
        )

    def _approved_evidence(
        self, *, selected_at, key_at, goal_event, goal_revision, goal_key_issued_at,
        telegram_connection_revision, telegram_authorization_revision,
        now, days, legacy, managed, **scope,
    ):
        """Accept independently reviewed work inputs without requiring a cohort.

        A bundled conversion approval must still pass its entire original
        contract. Never downgrade an invalid combined approval to work-only.
        """
        if any(value is None for value in scope.values()):
            return None
        if managed:
            from app.project_growth_supply import operational_supply

            row = _object(operational_supply(self._store, **scope, days=days, now=now))
            operational_revision = row.get("operational_revision")
            if (
                not isinstance(operational_revision, str) or not operational_revision
                or "conversion" in row
            ):
                return None
        else:
            if (
                legacy.available_profiles != 1 or legacy.project_limit is None
                or not telegram_connection_revision or not telegram_authorization_revision
            ):
                return None
            scope.update(
                telegram_connection_revision=telegram_connection_revision,
                telegram_authorization_revision=telegram_authorization_revision,
            )
            row = _object(self._store.get(PLANNING_EVIDENCE_NAMESPACE, scope["project_id"]))
        goal = {
            "goal_event": goal_event, "goal_revision": goal_revision,
            "goal_key_issued_at": goal_key_issued_at,
        }
        measured = "conversion" in row
        if measured:
            if (
                any(value is None for value in goal.values()) or selected_at is None or key_at is None
                or legacy.measurement_status != MeasurementStatus.INSUFFICIENT
            ):
                return None
            scope.update(goal)
        elif any(row.get(key) is not None for key in goal):
            # An approval explicitly scoped to a goal cannot outlive that scope.
            scope.update(goal)
        if (
            row.get("approved") is not True or row.get("mechanism") != "TELEGRAM_COMMUNITY"
            or type(row.get("days")) is not int or row["days"] != days
            or any(row.get(key) != value for key, value in scope.items())
        ):
            return None

        observed_at, horizon_start, horizon_end, valid_until = (
            _at(row.get(key)) for key in ("observed_at", "horizon_start", "horizon_end", "valid_until")
        )
        if (
            None in (observed_at, horizon_start, horizon_end, valid_until)
            or not observed_at <= horizon_start <= now < valid_until <= horizon_end
            or horizon_end - horizon_start != timedelta(days=days)
            or (measured and observed_at < max(selected_at, key_at))
        ):
            return None

        tariff, capacity, conversion = (_object(row.get(key)) for key in (
            "tariff", "capacity", "conversion",
        ))
        if (
            tariff.get("source") != "verified_customer_tariff"
            or tariff.get("all_in_confirmed") is not True
            or type(tariff.get("free_tariff_allowed")) is not bool
            or capacity.get("source") != "verified_compatible_schedule"
            or any(not isinstance(item.get("revision"), str) or not item["revision"] for item in (
                tariff, capacity,
            ))
        ):
            return None

        placements = customers = rate = None
        cohort = None
        revisions = [tariff["revision"], capacity["revision"]]
        if managed:
            revisions.append(operational_revision)
        try:
            fixed = _explicit_amount(tariff.get("fixed_cost_usd"))
            price = _explicit_amount(tariff.get("price_per_action_usd"))
            if price == 0 and not tariff["free_tariff_allowed"]:
                return None
            profiles = _count(capacity.get("available_profiles"))
            daily = _count(capacity.get("actions_per_profile_day"))
            project_limit = _count(capacity.get("project_limit"))
            unique = _count(capacity.get("unique_targets"))
            schedule = capacity.get("profile_capacities")
            if (
                (not managed and profiles > legacy.available_profiles)
                or (not managed and daily > legacy.actions_per_profile_day)
                or (legacy.project_limit is not None and project_limit > legacy.project_limit)
                or not isinstance(schedule, list)
                or len(schedule) != profiles + 1
                or any(type(value) is not int or value < 0 for value in schedule)
                or schedule[0] != 0
                or any(a > b for a, b in zip(schedule, schedule[1:], strict=False))
                or any(value > min(n * daily * days, unique, project_limit)
                       for n, value in enumerate(schedule))
            ):
                return None
            if measured:
                cohort = [_at(conversion.get(key)) for key in ("cohort_start", "cohort_end", "matured_at")]
                if (
                    conversion.get("source") != "verified_mature_unique_cohort"
                    or conversion.get("coverage_complete") is not True
                    or conversion.get("attribution_level") != "ACTION"
                    or not isinstance(conversion.get("revision"), str) or not conversion["revision"]
                    or None in cohort
                    or not max(selected_at, key_at) <= cohort[0] < cohort[1] < cohort[2] <= observed_at
                ):
                    return None
                revisions.append(conversion["revision"])
                placements = _count(conversion.get("confirmed_placements"), positive=True)
                customers = _count(conversion.get("unique_customers"))
                # Round down so representation cannot inflate a forecast or lower CAC.
                with localcontext(Context(prec=34, rounding=ROUND_DOWN)):
                    rate = Decimal(customers) / Decimal(placements)
                if rate == 0 and customers != 0:
                    return None
        except (ValueError, ArithmeticError):
            return None

        planning = PlanningSnapshot(
            available_profiles=profiles,
            actions_per_profile_day=daily,
            unique_targets=unique,
            project_limit=project_limit,
            fixed_cost_usd=fixed,
            price_per_action_usd=price,
            customers_per_action=rate,
            measurement_status=MeasurementStatus.RELIABLE if measured else legacy.measurement_status,
            profile_capacities=tuple(schedule),
            free_tariff_allowed=tariff["free_tariff_allowed"],
        )
        # Only a digest of source revision labels leaves the server. The
        # request/response digest also includes every numeric planning input.
        evidence_revision = _fingerprint({
            "source_revisions": revisions,
            "observed_at": observed_at, "horizon_start": horizon_start, "horizon_end": horizon_end,
            "valid_until": valid_until, "cohort": cohort,
        })
        # In a reviewed customer schedule the original capacity is gross.
        # A quote must account for work already committed, just like P5.
        # The managed source supplies its own deduplicated claim count.
        prior = 0
        if managed:
            prior = row["prior_placements"]
        elif not measured and (self._store.ephemeral or self._store.synthetic_execution_isolated):
            from app.project_profile_assignments import CLAIMS

            prior = sum(
                claim.get("status") != "PROVEN_NO_EFFECT"
                for claim in self._store.list_namespace(CLAIMS, match={"project_id": scope["project_id"]})
            )
        return _ApprovedPlanningEvidence(
            planning, evidence_revision, horizon_start, horizon_end, valid_until, placements, customers,
            prior, row["next_slot_at"] if managed else None,
        )

    def _product_belongs_to_project(self, project_id: str, product_id: str) -> bool:
        # Legacy goal selections can be product-only. If the product id is
        # attached to another project, do not surface the shared history.
        matches = self._store.list_namespace(_PROJECTS, match={"product_id": product_id})
        return {_uuid(row.get("id")) for row in matches} == {project_id}

    @staticmethod
    def _allowed_channels(project: dict, product: dict) -> tuple[str, ...]:
        channels = product.get("allowed_channels")
        if not isinstance(channels, (list, tuple)):
            return ()
        selected = {str(value).strip().upper() for value in channels}
        preferences = _object(project.get("channel_preferences"))
        return tuple(sorted(
            platform for platform in selected & _PLATFORMS
            if str(preferences.get(platform, "")).strip().upper() != "OFF"
        ))

    @staticmethod
    def _selection(selection: dict, project_id: str, now: datetime):
        event, revision, selected_at = (
            selection.get("event_type"), selection.get("revision"), _at(selection.get("selected_at"))
        )
        if (
            not isinstance(event, str)
            or event not in _RESULT_EVENTS.get(str(selection.get("asset_type")), set())
            or not isinstance(revision, str) or not revision
            or selected_at is None or selected_at > now
            or (selection.get("project_id") and selection["project_id"] != project_id)
        ):
            return None, None, None
        return event, revision, selected_at

    def _experiments(self, product_id: str, project_id: str) -> dict[str, dict]:
        experiments = {}
        for row in self._store.list_namespace(_EXPERIMENTS, match={"product_id": product_id}):
            experiment_id, action_id = _uuid(row.get("id")), _uuid(row.get("action_id"))
            if experiment_id is None:
                continue
            action = _object(self._store.get(_ACTIONS, action_id)) if action_id else {}
            # The experiment owns the product. Channel facts additionally
            # require a matching saved action, never event properties.
            metadata = _object(action.get("operational_metadata"))
            if (
                _uuid(action.get("id")) != action_id
                or _uuid(action.get("experiment_id")) != experiment_id
                or any(
                    metadata.get(key) and str(metadata[key]) != project_id
                    for key in ("customer_project_id", "project_id")
                )
                or (
                    any(metadata.get(key) for key in (
                        "telegram_group_review_only", "telegram_group_review_previous_play",
                    ))
                    and str(metadata.get("customer_project_id")) != project_id
                )
            ):
                action = {}
            experiments[experiment_id] = action
        return experiments

    def _goal_facts(self, experiments, event, revision, selected_at, issued_at, now, start):
        if event is None or issued_at is None:
            return None, None, False
        earliest: dict[str, tuple[datetime, str, str | None, bool]] = {}
        received = False
        for experiment_id, row in self._experiment_rows(_EVENTS, experiments):
            action = experiments.get(experiment_id)
            if not action or row.get("event_type") != event or not _observed_event(row):
                continue
            actor = str(row.get("actor_id") or "").strip()
            event_at = _at(row.get("occurred_at"))
            received_at = _at(row.get("results_received_at"))
            platform = action.get("platform")
            if event_at is None or event_at > now or platform not in _PLATFORMS:
                continue
            current_evidence = (
                row.get("results_revision") == revision
                and _at(row.get("results_key_at")) == issued_at
                and row.get("results_source") == platform
                and received_at is not None
                and max(selected_at, issued_at, event_at) <= received_at <= now
                and event_at >= max(selected_at, issued_at)
            )
            received |= current_evidence
            if not actor or _object(row.get("properties")).get("count") is not None:
                continue
            # An earlier known event of the same type excludes this person
            # from a second 'new customer' result even after key rotation.
            record = (event_at, str(row.get("event_id", "")), platform, current_evidence)
            old = earliest.get(actor)
            if old is None or record[:2] < old[:2]:
                earliest[actor] = record

        observed = [
            row for row in earliest.values()
            if start <= row[0] <= now and row[3]
        ]
        # Without complete cohort coverage, absence of recorded new outcomes
        # does not establish zero real customers.
        all_count = len(observed) if observed else None
        telegram_count = sum(row[2] == "TELEGRAM" for row in observed)
        return all_count, telegram_count or None, received

    def _known_communities(self, product_id: str) -> int:
        from app.telegram_community_registry import TelegramCommunityRegistry

        registry = TelegramCommunityRegistry(self._store)
        unique = set()
        for row in registry.list_for_product(product_id):
            metadata = registry.hydrate_metadata(row)
            entity_id = metadata.get("telegram_entity_id")
            if metadata.get("audience_decision") == "CONFIRMED" and entity_id is not None:
                # Aliases and changed usernames do not add new communities.
                unique.add(str(entity_id))
        return len(unique)

    def _publication_count(self, experiments, start, now) -> int:
        actions = {
            str(action["id"])
            for action in experiments.values()
            if action.get("platform") == "TELEGRAM" and action.get("action_type") in _COMMUNITY_ACTIONS
        }
        confirmed = set()
        for action_id in actions:
            row = _object(self._store.get(_RECEIPT, action_id))
            published = _at(row.get("published_at"))
            if (
                str(row.get("action_id")) in actions and row.get("outcome") == "EXECUTED"
                and published is not None and start <= published <= now
            ):
                confirmed.add(str(row["action_id"]))
        return len(confirmed)

    def _observed_charges(self, project_id, start, now) -> Decimal | None:
        micros = 0
        for row in self._store.list_namespace(_CHARGES, match={"project_id": project_id}):
            if row.get("category") != "TELEGRAM_EXECUTION_FEE":
                continue
            at = _at(row.get("created_at"))
            amount = row.get("amount_micros")
            if at is None or type(amount) is not int or amount < 0:
                return None
            if start <= at <= now:
                micros += amount
        return Decimal(micros) / Decimal(1_000_000)

    def _experiment_rows(self, namespace: str, experiments: dict):
        # Snapshot store supports equality filters. One scoped read per owned
        # experiment avoids loading another customer's event/spend history.
        for experiment_id in experiments:
            for row in self._store.list_namespace(namespace, match={"experiment_id": experiment_id}):
                yield experiment_id, row

    def _observed_provider_spend(self, experiments: dict) -> Decimal | None:
        total = Decimal(0)
        provider_actions = set()
        for experiment_id, row in self._experiment_rows(_SPEND, experiments):
            if (
                (row.get("category") or "DISTRIBUTION_SPEND") != "DISTRIBUTION_SPEND"
                or (row.get("evidence_kind") or "OBSERVED") != "OBSERVED"
            ):
                continue
            amount = _amount(row.get("amount"))
            if amount is None:
                return None
            total += amount
            action = experiments.get(experiment_id)
            if action and amount > 0:
                provider_actions.add(str(action["id"]))
        # Managed assignment receipts supplement the existing analytics
        # ledger. Do not expose operational costs or management margin.
        action_ids = {str(action["id"]) for action in experiments.values() if action}
        fulfilled = set()
        for action in action_ids:
            for row in self._store.list_namespace(_ASSIGNMENTS, match={"action_id": action}):
                if row.get("status") != "FULFILLED":
                    continue
                if action in fulfilled:
                    return None
                fulfilled.add(action)
                amount = _amount(_object(row.get("cost")).get("distribution_spend_usd"))
                # No authoritative reconciliation identifier links a manual
                # assignment liability to an observed spend projection yet.
                # Refuse an ambiguous double debit rather than estimate.
                if amount is None or (amount > 0 and action in provider_actions):
                    return None
                total += amount
        return total

    def _wallet(self, project_id, product_id, experiments, scoped, diagnostics) -> GrowthWalletSnapshot:
        spend = self._observed_provider_spend(experiments) if scoped else None
        if spend is None:
            diagnostics.append("wallet_unavailable")
            return GrowthWalletSnapshot()
        try:
            wallet_store = _WalletStore(self._store, project_id, product_id, experiments)
            summary = self._balance_reader(wallet_store, UUID(project_id), spend)
            result = GrowthWalletSnapshot(
                funded_usd=_amount(summary.funded_usd),
                used_usd=_amount(summary.used_usd),
                reserved_usd=_amount(summary.reserved_usd),
                available_usd=_amount(summary.available_usd),
                launch_limit_usd=_amount(summary.launch_limit_usd),
                launch_limit_remaining_usd=_amount(summary.launch_limit_remaining_usd),
                spendable_usd=_amount(summary.spendable_usd),
                reconciliation_required=bool(summary.launch_limit_reconciliation_required),
            )
        except (ValueError, ArithmeticError, KeyError, TypeError):
            diagnostics.append("wallet_unavailable")
            return GrowthWalletSnapshot()
        if result.reconciliation_required:
            diagnostics.append("wallet_reconciliation_required")
        booked = _amount(summary.acquisition_spend_usd)
        if booked is None or (booked < spend and not result.reconciliation_required):
            # Legacy issuing/direct reconciliation can expose an observed
            # obligation before the wallet records it. No spendable quote
            # is safe while a difference is unexplained.
            diagnostics.append("wallet_unavailable")
            return GrowthWalletSnapshot()
        return result

    @staticmethod
    def _execution_fee() -> object:
        from app.config import get_settings

        return get_settings().partizan_telegram_execution_fee_usd
