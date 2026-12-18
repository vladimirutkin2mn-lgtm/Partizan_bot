"""P9a: isolated learning from a closed, reviewed, action-attributed cohort.

P7 and P6 are synthetic; a synthetic result can NEVER become P2 approved
planning evidence. This is an internal replayable proposal, not an execution,
new strategy, plan, mandate, provider integration or public result endpoint.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Context, Decimal, InvalidOperation, localcontext
from uuid import UUID

from app.product_revisions import product_revision
from app.project_growth_plan_store import HEAD_NAMESPACE, VERSION_NAMESPACE, fingerprint
from app.project_growth_version_provenance import (
    VERSION_PROVENANCE,
    VersionProvenanceError,
    verify_version_provenance,
)
from app.project_profile_assignments import LIFECYCLE_GATE, SCOPES
from app.project_profile_execution import ACTION_IDS, APPROVALS, CHARGES, HOLDS, OPERATIONS, RECEIPTS
from app.project_profile_lifecycle import ATTRIBUTION
from app.project_profile_strategy import STRATEGY_HEADS, STRATEGY_VERSIONS, audience_fingerprint
from app.runtime_store import RuntimeStateStore

LEARNING_HEADS = "project_growth_learning_heads_v1"
LEARNING_VERSIONS = "project_growth_learning_versions_v1"
_MAX_ACTIONS = 10_000
_MAX_EVENTS = 100_000
_ALGORITHM = "mature-action-cohort-v1"


class LearningError(ValueError):
    """Stable reason code. No content, credentials or raw event IDs in errors."""


def _uuid(value) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise LearningError("invalid_identifier") from None


def _time(value) -> datetime:
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(when, datetime) or when.utcoffset() is None:
            raise ValueError
        return when.astimezone(UTC)
    except (ValueError, TypeError):
        raise LearningError("aware_time_required") from None


def _count(value, *, minimum=0, maximum=10**15) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise LearningError("invalid_count")
    return value


def _decimal(value) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise LearningError("explicit_decimal_required")
    try:
        result = Decimal(value)
        if not result.is_finite() or result < 0:
            raise ValueError
        return result
    except (ValueError, InvalidOperation):
        raise LearningError("invalid_rate") from None


def _rate(customers: int, placements: int) -> Decimal | None:
    if not placements:
        return None
    with localcontext(Context(prec=34, rounding=ROUND_DOWN)):
        return Decimal(customers) / Decimal(placements)


def _change_exceeds(rate, prior, delta):
    with localcontext(Context(prec=34, rounding=ROUND_DOWN)):
        return rate != prior and abs(rate - prior) >= delta


def _json(value):
    if isinstance(value, (Decimal, datetime)):
        return str(value) if isinstance(value, Decimal) else _time(value).isoformat()
    if isinstance(value, (tuple, list)):
        return [_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _json(item) for key, item in value.items()}
    return value


@dataclass(frozen=True, slots=True)
class LearningWindow:
    project_id: str
    product_id: str
    plan_revision: int
    strategy_id: str
    strategy_revision: int
    start: datetime
    end: datetime
    attribution_days: int
    min_placements: int
    min_new_placements: int
    min_absolute_rate_change: Decimal | str


@dataclass(frozen=True, slots=True)
class SyntheticGoalEvent:
    """Explicit action-level fixture proof. Profile-only events are not inferred.

    IDs are fixture UUIDs, not raw customer identifiers or public tracking keys.
    """

    event_id: str
    customer_id: str
    project_id: str
    product_id: str
    goal_revision: str
    event_type: str
    action_id: str
    generation: str
    occurred_at: datetime
    received_at: datetime


@dataclass(frozen=True, slots=True)
class SyntheticCoverage:
    """Reviewed fixture inventory, not a claim of real source completeness."""

    source_revision: str
    reviewer_id: str
    observed_at: datetime
    complete_through: datetime
    complete: bool
    attribution_level: str
    first_goal_event_only: bool
    covered_action_ids: tuple[str, ...]


def _active(project):
    return (
        project
        and not project.get("deleted_at")
        and not project.get("archived_at")
        and (project.get("status") not in {"ARCHIVED", "DELETED"})
    )


def _guard(namespace, key, row):
    return namespace, key, row, row


class ProjectGrowthLearning:
    def __init__(self, store: RuntimeStateStore):
        # No production writer even if a synthetic-looking row is injected.
        # P9b must implement and separately review real observation adapters.
        if not store.ephemeral:
            raise LearningError("isolated_synthetic_store_required")
        self.store = store

    def _get(self, namespace, key):
        return deepcopy(self.store.get(namespace, key))

    def _scope(self, w: LearningWindow, now):
        project, product, strategy = map(_uuid, (w.project_id, w.product_id, w.strategy_id))
        plan_revision = _count(w.plan_revision, minimum=1)
        strategy_revision = _count(w.strategy_revision, minimum=1)
        start, end = _time(w.start), _time(w.end)
        days = _count(w.attribution_days, minimum=1, maximum=90)
        _count(w.min_placements, minimum=1, maximum=_MAX_ACTIONS)
        _count(w.min_new_placements, minimum=1, maximum=_MAX_ACTIONS)
        delta = _decimal(w.min_absolute_rate_change)
        if not start < end <= now or end - start > timedelta(days=366):
            raise LearningError("invalid_cohort_window")

        plan_scope = f"{project}:{product}"
        plan_key = f"{plan_scope}:{plan_revision}"
        version = self._get(VERSION_NAMESPACE, plan_key)
        if not version or any(
            version.get(k) != v
            for k, v in (
                ("project_id", project),
                ("product_id", product),
                ("revision", plan_revision),
            )
        ):
            raise LearningError("plan_not_found")
        payload = version["payload"]
        snapshot, request = payload["snapshot"], payload["request"]
        if (
            fingerprint({"snapshot": snapshot, "request": request}) != payload["input_digest"]
            or snapshot["project_id"] != project
            or snapshot["product_id"] != product
            or payload["goal_event"] != snapshot["goal_event"]
            or not snapshot["goal_event"]
            or not snapshot["goal_revision"]
            or not snapshot["product_revision"]
            or "TELEGRAM" not in snapshot["allowed_channels"]
        ):
            raise LearningError("invalid_plan_snapshot")
        created = _time(version["created_at"])
        if (
            not created
            <= start
            < end
            <= created + timedelta(days=_count(request["days"], minimum=1, maximum=366))
        ):
            raise LearningError("cohort_outside_plan_period")

        strategy_key = f"{strategy}:{strategy_revision}"
        sv = self._get(STRATEGY_VERSIONS, strategy_key)
        if not sv or sv.get("strategy_id") != strategy or sv.get("revision") != strategy_revision:
            raise LearningError("strategy_not_found")
        context = sv["context"]
        expected_context = {
            "project_id": project,
            "product_id": product,
            "product_revision": snapshot["product_revision"],
            "goal_event": snapshot["goal_event"],
            "goal_revision": snapshot["goal_revision"],
        }
        if any(context.get(k) != v for k, v in expected_context.items()) or _time(sv["reviewed_at"]) > start:
            raise LearningError("strategy_scope_mismatch")
        if not context.get("segment_id") or not context.get("segment_revision"):
            raise LearningError("strategy_scope_mismatch")
        plan_id = _uuid(version["id"])
        # Historical observations bind to the original revision, even if the
        # active plan, source key, product, audience or goal now differs.
        scope = {
            **expected_context,
            "plan_id": plan_id,
            "plan_revision": plan_revision,
            "segment_id": context["segment_id"],
            "segment_revision": context["segment_revision"],
            "strategy_id": strategy,
            "strategy_revision": strategy_revision,
            "mechanism": "TELEGRAM_COMMUNITY",
        }
        head = self._get(HEAD_NAMESPACE, plan_scope)
        current_project = self._get("customer_acquisition_projects", project)
        lifecycle_scope = self._get(SCOPES, project)
        gate = (lifecycle_scope or {}).get(LIFECYCLE_GATE) or {}
        intake = self._get("product_intake", product)
        current_product = (intake or {}).get("product") or {}
        goal = self._get("customer_results_connection", product)
        current_key = self._get("distribution_event_ingestion_key", product)
        audience = self._get("icp_generation", product)
        segments = [
            row
            for row in (audience or {}).get("icps", [])
            if row.get("id") == context["segment_id"] and row.get("product_id") == product
        ]
        heads = self.store.list_namespace(
            STRATEGY_HEADS, match={"project_id": project, "strategy_id": strategy}
        )
        owners = self.store.list_namespace("customer_acquisition_projects", match={"product_id": product})
        current = bool(
            head
            and head.get("revision") == plan_revision
            and _active(current_project)
            and gate.get("deleted") is not True
            and current_project.get("product_id") == product
            and len([row for row in owners if _active(row)]) == 1
            and current_product.get("status") == "CONFIRMED"
            and current_product.get("id") == product
            and product_revision(current_product) == snapshot["product_revision"]
            and goal
            and goal.get("project_id") == project
            and goal.get("revision") == snapshot["goal_revision"]
            and goal.get("event_type") == snapshot["goal_event"]
            and current_key
            and snapshot.get("goal_key_issued_at")
            and _time(current_key["created_at"]) == _time(snapshot["goal_key_issued_at"])
            and audience
            and audience.get("product_revision_id") == snapshot["product_revision"]
            and len(segments) == 1
            and audience_fingerprint(segments) == context["segment_revision"]
            and len(heads) == 1
            and heads[0].get("revision") == strategy_revision
        )
        guards = [
            _guard(VERSION_NAMESPACE, plan_key, version),
            _guard(STRATEGY_VERSIONS, strategy_key, sv),
            _guard(HEAD_NAMESPACE, plan_scope, head),
            _guard(SCOPES, project, lifecycle_scope),
            _guard("customer_acquisition_projects", project, current_project),
            _guard("product_intake", product, intake),
            _guard("customer_results_connection", product, goal),
            _guard("distribution_event_ingestion_key", product, current_key),
            _guard("icp_generation", product, audience),
        ]
        if current:
            guards.append(_guard(STRATEGY_HEADS, heads[0]["family"], deepcopy(heads[0])))
        old_rate = snapshot["planning"].get("customers_per_action")
        prior = (
            _decimal(old_rate)
            if old_rate is not None and snapshot["planning"].get("measurement_status") == "reliable"
            else None
        )
        return scope, start, end, timedelta(days=days), delta, prior, current, guards

    def _inventory(self, scope, start, end, now):
        project, product = scope["project_id"], scope["product_id"]
        match = {
            "project_id": project,
            "product_id": product,
            "plan_id": scope["plan_id"],
            "plan_revision": scope["plan_revision"],
            "strategy_id": scope["strategy_id"],
            "strategy_revision": scope["strategy_revision"],
            "goal_revision": scope["goal_revision"],
            "kind": "PUBLISH",
        }
        operations = self.store.list_namespace(OPERATIONS, match=match)
        proofs = self.store.list_namespace(VERSION_PROVENANCE, match=match)
        if len(operations) > _MAX_ACTIONS or len(proofs) > _MAX_ACTIONS:
            raise LearningError("cohort_too_large")
        # The independently pinned reservation inventory catches a mutable
        # operation moved to another revision or removed after dispatch.
        try:
            proof_ids = [
                _uuid(row["action_id"]) for row in proofs if start <= _time(row["slot_at"]) < end
            ]
        except (KeyError, ValueError, TypeError):
            raise LearningError("version_provenance_invalid") from None
        if len(proof_ids) != len(set(proof_ids)):
            raise LearningError("version_provenance_invalid")
        confirmed, pending, guards = {}, 0, []
        fees = internal = 0
        targets, seen = set(), set()
        for op in operations:
            stamp = _time(op.get("dispatched_at") or op["slot_at"])
            if not start <= stamp < end:
                continue
            aid, generation = _uuid(op["action_id"]), _uuid(op["generation"])
            op_key = f"{project}:{aid}"
            if (
                aid in seen
                or op.get("synthetic") is not True
                or op.get("execution_authorized") is not False
                or _time(op["updated_at"]) > now
                or self._get(OPERATIONS, op_key) != op
            ):
                raise LearningError("operation_evidence_invalid")
            seen.add(aid)
            guards.append(_guard(OPERATIONS, op_key, deepcopy(op)))
            try:
                guards.extend(verify_version_provenance(self.store, op, approval_namespace=APPROVALS))
            except VersionProvenanceError as exc:
                raise LearningError(str(exc)) from None
            action_index = self._get(ACTION_IDS, aid)
            if action_index != {"operation_key": op_key}:
                raise LearningError("operation_evidence_invalid")
            guards.append(_guard(ACTION_IDS, aid, action_index))
            status = op["status"]
            if status in {"RESERVED", "DISPATCHING", "UNKNOWN"}:
                pending += 1
                continue
            if status == "CANCELLED" and not op.get("dispatched_at"):
                continue
            if status not in {"CONFIRMED", "PROVEN_NO_EFFECT"}:
                raise LearningError("operation_evidence_invalid")
            if not op.get("dispatched_at"):
                raise LearningError("operation_evidence_invalid")
            receipt_id = _uuid(op.get("last_receipt_id"))
            wrapper = self._get(RECEIPTS, receipt_id)
            receipt = (wrapper or {}).get("receipt") or {}
            if (
                receipt.get("project_id") != project
                or receipt.get("action_id") != aid
                or receipt.get("generation") != generation
                or receipt.get("outcome") != status
                or receipt.get("receipt_id") != receipt_id
                or type(receipt.get("internal_cost_micros")) is not int
                or receipt.get("internal_cost_micros") != op["actual_internal_micros"]
                or not stamp <= _time(wrapper["received_at"]) <= now
            ):
                raise LearningError("receipt_evidence_invalid")
            guards.append(_guard(RECEIPTS, receipt_id, wrapper))
            internal += _count(op["actual_internal_micros"])
            # Terminal customer booking is independent of the operation price.
            # Confirm the exact P7 synthetic booking; no double-count from
            # receipt, operation, or hold. No-effect must have no booking.
            price = _count(op["price_micros"])
            fee_key = f"{project}:profile-p7:{aid}"
            booking = self._get(CHARGES, fee_key)
            hold = self._get(HOLDS, fee_key)
            expected_booking = {
                "project_id": project,
                "charge_key": f"profile-p7:{aid}",
                "amount_micros": price,
                "category": "TELEGRAM_EXECUTION_FEE",
                "metadata": {
                    "p7_synthetic": True, "action_id": aid,
                    "generation": generation, "platform": "TELEGRAM",
                },
                "created_at": wrapper["received_at"],
            } if status == "CONFIRMED" and price else None
            if (
                booking != expected_booking
                or (booking is not None and type(booking.get("amount_micros")) is not int)
                or hold is not None
            ):
                raise LearningError("publication_fee_evidence_invalid")
            # Memory store supports read-guards for absent rows; do not create
            # a booking or hold during proposal persistence.
            guards.append(_guard(CHARGES, fee_key, booking))
            guards.append(_guard(HOLDS, fee_key, hold))
            if status == "PROVEN_NO_EFFECT":
                continue
            # A profile tag can only corroborate the original generation.
            # It cannot itself turn a profile visit or conversion into an action event.
            tags = self.store.list_namespace(
                ATTRIBUTION,
                match={
                    "project_id": project,
                    "product_id": product,
                    "generation": generation,
                    "binding_id": op["binding_id"],
                    "goal_revision": scope["goal_revision"],
                },
            )
            if len(tags) != 1 or tags[0].get("status") not in {"ACTIVE", "RETIRED"}:
                raise LearningError("attribution_evidence_invalid")
            tag = deepcopy(tags[0])
            guards.append(_guard(ATTRIBUTION, tag["token"], tag))
            target = op.get("target_key")
            if not target or target in targets:
                raise LearningError("duplicate_confirmed_target")
            targets.add(target)
            fees += price
            confirmed[aid] = (generation, stamp)
        if seen != set(proof_ids):
            raise LearningError("version_provenance_inventory_mismatch")
        if len(seen) > _MAX_ACTIONS:
            raise LearningError("cohort_too_large")
        return confirmed, pending, fees, internal, guards

    def _observations(self, scope, confirmed, events, coverage, delay, now):
        if not isinstance(events, tuple) or len(events) > _MAX_EVENTS:
            raise LearningError("invalid_events")
        unique, customers = {}, set()
        if coverage is None:
            if events:
                raise LearningError("coverage_required")
            return None, None
        if not isinstance(coverage, SyntheticCoverage):
            raise LearningError("coverage_required")
        _uuid(coverage.source_revision)
        _uuid(coverage.reviewer_id)
        through, observed = _time(coverage.complete_through), _time(coverage.observed_at)
        if through > observed or observed > now or type(coverage.complete) is not bool:
            raise LearningError("invalid_coverage")
        if (
            coverage.attribution_level not in {"ACTION", "PROFILE"}
            or type(coverage.first_goal_event_only) is not bool
        ):
            raise LearningError("invalid_coverage")
        if (
            not isinstance(coverage.covered_action_ids, tuple)
            or len(coverage.covered_action_ids) > _MAX_ACTIONS
        ):
            raise LearningError("invalid_coverage")
        covered = {_uuid(aid) for aid in coverage.covered_action_ids}
        if len(covered) != len(coverage.covered_action_ids) or not covered <= set(confirmed):
            raise LearningError("invalid_coverage_inventory")
        if events and coverage.attribution_level != "ACTION":
            raise LearningError("action_attribution_required")
        for event in events:
            if not isinstance(event, SyntheticGoalEvent):
                raise LearningError("invalid_event")
            event_id, customer, action, generation = map(
                _uuid,
                (event.event_id, event.customer_id, event.action_id, event.generation),
            )
            if (
                event.project_id != scope["project_id"]
                or event.product_id != scope["product_id"]
                or event.goal_revision != scope["goal_revision"]
                or event.event_type != scope["goal_event"]
                or action not in confirmed
                or action not in covered
                or confirmed[action][0] != generation
            ):
                raise LearningError("event_scope_mismatch")
            when, received = _time(event.occurred_at), _time(event.received_at)
            dispatch = confirmed[action][1]
            if not dispatch <= when < dispatch + delay or not when <= received <= observed:
                raise LearningError("event_outside_attribution_window")
            packed = {
                **_json(asdict(event)),
                "customer_id": customer,
                "event_id": event_id,
                "action_id": action,
                "generation": generation,
            }
            if event_id in unique and unique[event_id] != packed:
                raise LearningError("event_identity_conflict")
            unique[event_id] = packed
            customers.add(customer)
        # No customer IDs or tokens leave this method, including proposal storage.
        evidence_digest = fingerprint(
            {
                "coverage": {**_json(asdict(coverage)), "covered_action_ids": sorted(covered)},
                "events": [unique[key] for key in sorted(unique)],
            }
        )
        count = len(customers) if coverage.attribution_level == "ACTION" else None
        return count, evidence_digest

    def _calculate(self, window, events, coverage, now):
        if not isinstance(window, LearningWindow):
            raise LearningError("window_required")
        now = _time(now)
        scope, start, end, delay, delta, prior, current, guards = self._scope(window, now)
        actions, pending, fees, internal, rows = self._inventory(scope, start, end, now)
        observed, evidence_digest = self._observations(scope, actions, events, coverage, delay, now)
        maturity = end + delay
        complete = bool(
            coverage
            and coverage.complete
            and coverage.attribution_level == "ACTION"
            and coverage.first_goal_event_only
            and _time(coverage.complete_through) >= maturity
            and {_uuid(aid) for aid in coverage.covered_action_ids} == set(actions)
        )
        n = len(actions)
        with localcontext(Context(prec=34, rounding=ROUND_DOWN)):
            expected = None if prior is None else prior * n
        rate = None
        observed_count = None
        if coverage is None or coverage.attribution_level != "ACTION":
            status = "tracking_required"
        elif now < maturity or pending or not complete:
            status = "cohort_incomplete"
        else:
            observed_count = observed
            rate = _rate(observed, n)
            if n < window.min_placements:
                status = "pilot_required"
            elif not observed:
                status = "strategy_review_required"
            elif prior is None or _change_exceeds(rate, prior, delta):
                status = "rate_review_required"
            else:
                status = "rate_stable"
        if not current:
            status = "historical_only"
        # A measured zero is retained for review, never an automatic zero-rate
        # update. Insufficient samples also never produce a proposed rate.
        with localcontext(Context(prec=34, rounding=ROUND_DOWN)):
            difference = (
                observed_count - expected if observed_count is not None and expected is not None else None
            )
        with localcontext(Context(prec=34, rounding=ROUND_UP)):
            fee_per_result = Decimal(fees) / Decimal(observed_count * 1_000_000) if observed_count else None
        result = {
            **scope,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "mature_at": maturity.isoformat(),
            "algorithm": _ALGORITHM,
            "synthetic": True,
            "status": status,
            "current_scope": current,
            "coverage_complete": complete,
            "pending_publications": pending,
            "confirmed_placements": n,
            "observed_unique_customers": observed_count,
            "partial_observed_unique_customers": observed if observed_count is None else None,
            "prior_customers_per_action": prior,
            "baseline_scope": "PROJECT_PLAN",
            "expected_customers_at_actual_volume": expected,
            "actual_customers_per_action": rate,
            "actual_minus_expected": difference,
            "placement_fee_micros": fees,
            "publication_internal_cost_micros": internal,
            "placement_fee_per_result_usd": fee_per_result,
            "proposed_customers_per_action": rate if status == "rate_review_required" else None,
            "min_placements": window.min_placements,
            "min_new_placements": window.min_new_placements,
            "min_absolute_rate_change": delta,
            "attribution_days": window.attribution_days,
            "source_revision": _uuid(coverage.source_revision) if coverage else None,
            "source_reviewer_id": _uuid(coverage.reviewer_id) if coverage else None,
            "source_observed_at": _time(coverage.observed_at).isoformat() if coverage else None,
            "source_complete_through": _time(coverage.complete_through).isoformat() if coverage else None,
            "attribution_level": coverage.attribution_level if coverage else None,
            "source_trust": "SYNTHETIC_FIXTURE_ONLY",
            "version_provenance": "PINNED_SYNTHETIC_RESERVATION",
            "versioned_publication_operations": len({
                key for ns, key, _, _ in rows if ns == VERSION_PROVENANCE
            }),
            "observation_digest": evidence_digest,
            "execution_authorized": False,
            "planning_evidence_approved": False,
        }
        # Include the precise inventory and receipt evidence, but not identifier
        # lists or sensitive evidence in the returned aggregate.
        result = _json(result)
        result["preview_digest"] = fingerprint(
            {
                "report": result,
                "inventory": fingerprint({"rows": rows}),
            }
        )
        return result, guards + rows

    def preview(self, window, *, events=(), coverage=None, now):
        """Read-only aggregate, including incompleteness and historical scope."""
        first, _ = self._calculate(window, events, coverage, now)
        second, _ = self._calculate(window, events, coverage, now)
        if first != second:
            raise LearningError("learning_snapshot_changed")
        return deepcopy(first)

    def record_proposal(
        self,
        window,
        *,
        events=(),
        coverage=None,
        now,
        reviewer_id,
        expected_revision,
        expected_preview_digest,
    ):
        """Save an immutable, explicitly reviewed *proposal*, not an approved rate.

        Disjoint successive cohorts and minimum fresh sample size prevent replay
        from opening repeated proposals. This synthetic circuit deliberately has
        no method writing P2 planning evidence or activating a strategy.
        """
        reviewer = _uuid(reviewer_id)
        revision = _count(expected_revision)
        report, guards = self._calculate(window, events, coverage, now)
        if report["preview_digest"] != expected_preview_digest:
            raise LearningError("learning_snapshot_changed")
        if report["status"] not in {"rate_review_required", "strategy_review_required"}:
            raise LearningError("learning_review_not_supported")
        # Same project/product/goal/segment/mechanism across versions.
        # No new strategy/plan revision can reset the evidence window.
        family = fingerprint(
            {
                key: report[key]
                for key in (
                    "project_id",
                    "product_id",
                    "product_revision",
                    "goal_revision",
                    "segment_id",
                    "segment_revision",
                    "mechanism",
                )
            }
        )
        head = self._get(LEARNING_HEADS, family)
        current_revision = (head or {}).get("revision", 0)
        if head and head["preview_digest"] == expected_preview_digest:
            previous = self._get(LEARNING_VERSIONS, f"{family}:{current_revision}")
            if previous and previous["reviewer_id"] == reviewer and revision == current_revision - 1:
                return previous
            raise LearningError("proposal_replay_conflict")
        if current_revision != revision:
            raise LearningError("learning_revision_conflict")
        if head and _time(report["start"]) < _time(head["end"]):
            raise LearningError("cohort_overlap")
        if report["confirmed_placements"] < report["min_new_placements"]:
            raise LearningError("insufficient_new_observations")
        next_head = {
            "revision": revision + 1,
            "project_id": report["project_id"],
            "product_id": report["product_id"],
            "end": report["end"],
            "preview_digest": report["preview_digest"],
        }
        proposal = {
            **report,
            "revision": revision + 1,
            "family": family,
            "reviewer_id": reviewer,
            "reviewed_at": _time(now).isoformat(),
            "approval_state": "PROPOSED_ONLY",
        }
        # Re-read the aggregate immediately before CAS. Guards protect all
        # selected immutable plan, scope, P7 receipt and profile tag records.
        # Production observation adapters will require a closed inventory
        # watermark atomically tied to source ingestion, not this fixture.
        if self.preview(window, events=events, coverage=coverage, now=now) != report:
            raise LearningError("learning_snapshot_changed")
        if not self.store.replace_snapshots(
            [
                *guards,
                (LEARNING_HEADS, family, head, next_head),
                (LEARNING_VERSIONS, f"{family}:{revision + 1}", None, proposal),
            ]
        ):
            raise LearningError("learning_revision_conflict")
        return deepcopy(proposal)
