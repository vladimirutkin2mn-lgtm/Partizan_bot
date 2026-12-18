"""P9a tests using actual synthetic P2/P5/P6/P7 rows, no real event source."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from test_project_profile_allocation import CANDIDATES, END, NOW, SETTINGS, _pool_account
from test_project_profile_execution import Adapter
from test_project_profile_lifecycle import activate, seed
from test_project_profile_p8_acceptance import _bind, _reviewed_scope

from app.account_pool_store import ACCOUNT_NAMESPACE
from app.account_pool_telegram import parse_telegram_applications
from app.autonomy_schemas import GrowthMandateUpsertRequest
from app.autonomy_service import GrowthMandateService
from app.config import get_settings
from app.growth_balance import GROWTH_BALANCE_TOPUP_NAMESPACE
from app.project_growth_learning import (
    LEARNING_HEADS,
    LEARNING_VERSIONS,
    LearningError,
    LearningWindow,
    ProjectGrowthLearning,
    SyntheticCoverage,
    SyntheticGoalEvent,
)
from app.project_growth_snapshot import PLANNING_EVIDENCE_NAMESPACE
from app.project_profile_assignments import ProfileAssignments
from app.project_profile_execution import ActionIntent, ExecutionPolicy, ProfileExecution, SyntheticReceipt
from app.project_profile_lifecycle import ProfileLifecycle
from app.runtime_store import DatabaseRuntimeStateStore, MemoryRuntimeStateStore

AS_OF = END + timedelta(days=2)


def _scenario(monkeypatch, *, last="PROVEN_NO_EFFECT"):
    store = MemoryRuntimeStateStore()
    accounts = tuple(store.get(ACCOUNT_NAMESPACE, _pool_account(store, native)[0]) for native in (51, 52))
    monkeypatch.setattr(get_settings(), "partizan_telegram_execution_fee_usd", 2.0)
    ctx, version, _, decision = _reviewed_scope(store, accounts, SETTINGS)
    assignments = ProfileAssignments(
        store, parse_telegram_applications(SETTINGS.account_pool_telegram_applications)
    )
    lifecycle = ProfileLifecycle(assignments)
    bindings = {}
    for account in accounts:
        binding = _bind(assignments, ctx, version, account)
        seed(lifecycle, binding)
        bindings[account["id"]] = activate(lifecycle, binding)
    store.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        str(uuid4()),
        {
            "project_id": ctx.project_id,
            "state": "PAID",
            "amount_cents": 600,
        },
    )
    GrowthMandateService(store).upsert(
        UUID(ctx.product_id),
        GrowthMandateUpsertRequest(
            total_budget_cap=6,
            max_autonomous_spend_per_experiment=2,
            max_autonomous_spend_per_day=6,
            allowed_platforms=["TELEGRAM"],
            allowed_actions=["COMMENT", "REPLY"],
            autonomous_prepare=True,
        ),
    )
    service = ProfileExecution(assignments)
    service.configure(
        ExecutionPolicy(
            project_id=ctx.project_id,
            product_id=ctx.product_id,
            plan_revision=1,
            reviewer_id=str(uuid4()),
            valid_until=END,
            max_internal_micros=10000,
            max_daily_internal_micros=10000,
            min_margin_micros=0,
            max_test_loss_micros=3000,
            cost_caps={"PUBLISH": 200},
        ),
        now=NOW,
    )
    intents = []
    for slot in sorted(decision["slots"], key=lambda s: s["at"]):
        b = bindings[slot["account_id"]]
        i = ActionIntent(
            b.project_id,
            b.id,
            b.generation,
            b.revision,
            str(uuid4()),
            "PUBLISH",
            "MANUAL",
            "Fixture",
            next(c for c in CANDIDATES if c.key == slot["candidate_key"]),
            datetime.fromisoformat(slot["at"]),
        )
        intents.append(i)
    for index, i in enumerate(intents):
        service.approve(i, reviewer_id=uuid4(), now=NOW, valid_until=END)
        service.reserve(i.project_id, i.action_id, content=i.content, now=NOW)
        adapter = Adapter(last if index == len(intents) - 1 else "CONFIRMED", 100)
        service.dispatch(i.project_id, i.action_id, content=i.content, adapter=adapter, now=i.slot_at)
        assert adapter.calls == 1
    window = LearningWindow(
        ctx.project_id,
        ctx.product_id,
        ctx.plan_revision,
        version.strategy_id,
        version.revision,
        NOW,
        END,
        2,
        2,
        2,
        "0.1",
    )
    return store, service, ctx, window, intents


def _coverage(intents, **changes):
    return SyntheticCoverage(
        **{
            **dict(
                source_revision=str(uuid4()),
                reviewer_id=str(uuid4()),
                observed_at=AS_OF,
                complete_through=AS_OF,
                complete=True,
                attribution_level="ACTION",
                first_goal_event_only=True,
                covered_action_ids=tuple(i.action_id for i in intents),
            ),
            **changes,
        }
    )


def _event(ctx, i, *, customer=None, **changes):
    return SyntheticGoalEvent(
        **{
            **dict(
                event_id=str(uuid4()),
                customer_id=customer or str(uuid4()),
                project_id=ctx.project_id,
                product_id=ctx.product_id,
                goal_revision=ctx.goal_revision,
                event_type=ctx.goal_event,
                action_id=i.action_id,
                generation=i.generation,
                occurred_at=i.slot_at + timedelta(hours=4),
                received_at=i.slot_at + timedelta(hours=5),
            ),
            **changes,
        }
    )


def test_mature_unique_cohort_on_exact_action_denominator_proposes_rate_not_evidence(monkeypatch):
    store, _, ctx, window, intents = _scenario(monkeypatch)
    learning = ProjectGrowthLearning(store)
    coverage = _coverage(intents[:2])
    first = _event(ctx, intents[0])
    same_customer_other_action = _event(ctx, intents[1], customer=first.customer_id)
    other_customer = _event(ctx, intents[1])
    events = (first, first, same_customer_other_action, other_customer)
    before = deepcopy(store._payloads)
    report = learning.preview(window, coverage=coverage, events=events, now=AS_OF)
    assert report == learning.preview(window, coverage=coverage, events=events[::-1], now=AS_OF)
    assert store._payloads == before
    assert report["status"] == "rate_review_required"
    assert report["confirmed_placements"] == report["observed_unique_customers"] == 2
    assert report["prior_customers_per_action"] == "0.5"
    assert report["expected_customers_at_actual_volume"] == "1.0"
    assert report["actual_customers_per_action"] == report["proposed_customers_per_action"] == "1"
    assert report["actual_minus_expected"] == "1.0"
    assert report["placement_fee_micros"] == 4_000_000
    assert report["publication_internal_cost_micros"] == 300  # Proven-no-effect work still cost money.
    assert report["placement_fee_per_result_usd"] == "2"
    reviewer = uuid4()
    args = dict(
        coverage=coverage,
        events=events,
        now=AS_OF,
        reviewer_id=reviewer,
        expected_revision=0,
        expected_preview_digest=report["preview_digest"],
    )
    proposal = learning.record_proposal(window, **args)
    assert learning.record_proposal(window, **args) == proposal
    assert proposal["approval_state"] == "PROPOSED_ONLY" and proposal["revision"] == 1
    assert not proposal["execution_authorized"] and not proposal["planning_evidence_approved"]
    assert all(str(e.customer_id) not in repr(proposal) and e.event_id not in repr(proposal) for e in events)
    assert (
        store.get(PLANNING_EVIDENCE_NAMESPACE, ctx.project_id)
        == before[(PLANNING_EVIDENCE_NAMESPACE, ctx.project_id)]
    )
    assert {key[0] for key in set(store._payloads) - set(before)} == {LEARNING_HEADS, LEARNING_VERSIONS}
    assert all(store._payloads[k] == v for k, v in before.items())
    # No duplicate proposal by assigning a new source revision or replaying the same cohort.
    repeated_coverage = replace(coverage, source_revision=str(uuid4()))
    repeated = learning.preview(window, coverage=repeated_coverage, events=events, now=AS_OF)
    with pytest.raises(LearningError, match="cohort_overlap"):
        learning.record_proposal(
            window,
            **{
                **args,
                "coverage": repeated_coverage,
                "expected_revision": 1,
                "expected_preview_digest": repeated["preview_digest"],
            },
        )


def test_zero_is_review_only_and_not_interchangeable_with_missing_or_immature(monkeypatch):
    store, _, ctx, window, intents = _scenario(monkeypatch)
    learning = ProjectGrowthLearning(store)
    assert learning.preview(window, now=AS_OF)["status"] == "tracking_required"
    coverage = _coverage(intents[:2])
    missing = learning.preview(window, coverage=replace(coverage, complete=False), now=AS_OF)
    assert missing["status"] == "cohort_incomplete" and missing["observed_unique_customers"] is None
    early = END + timedelta(days=1)
    immature = learning.preview(
        window, coverage=replace(coverage, observed_at=early, complete_through=early), now=early
    )
    assert immature["status"] == "cohort_incomplete" and immature["actual_customers_per_action"] is None
    profile = learning.preview(window, coverage=replace(coverage, attribution_level="PROFILE"), now=AS_OF)
    assert profile["status"] == "tracking_required" and profile["actual_customers_per_action"] is None
    insufficient = learning.preview(replace(window, min_placements=3), coverage=coverage, now=AS_OF)
    assert (
        insufficient["status"] == "pilot_required" and insufficient["proposed_customers_per_action"] is None
    )
    zero = learning.preview(window, coverage=coverage, now=AS_OF)
    assert zero["status"] == "strategy_review_required"
    assert zero["observed_unique_customers"] == 0 and zero["actual_customers_per_action"] == "0"
    assert zero["proposed_customers_per_action"] is None and zero["placement_fee_per_result_usd"] is None
    stable = learning.preview(window, coverage=coverage, events=(_event(ctx, intents[0]),), now=AS_OF)
    assert stable["status"] == "rate_stable" and stable["proposed_customers_per_action"] is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("project_id", str(uuid4())),
        ("product_id", str(uuid4())),
        ("goal_revision", "wrong-goal"),
        ("event_type", "PAID"),
        ("generation", str(uuid4())),
        ("action_id", str(uuid4())),
    ],
)
def test_foreign_or_wrong_goal_event_never_enters_cohort(monkeypatch, field, value):
    store, _, ctx, window, intents = _scenario(monkeypatch)
    event = replace(_event(ctx, intents[0]), **{field: value})
    before = deepcopy(store._payloads)
    with pytest.raises(LearningError, match="event_scope_mismatch"):
        ProjectGrowthLearning(store).preview(
            window, coverage=_coverage(intents[:2]), events=(event,), now=AS_OF
        )
    assert store._payloads == before


def test_event_conflicts_and_attribution_window_and_incomplete_inventory(monkeypatch):
    store, _, ctx, window, intents = _scenario(monkeypatch)
    service = ProjectGrowthLearning(store)
    event = _event(ctx, intents[0])
    coverage = _coverage(intents[:2])
    with pytest.raises(LearningError, match="event_identity_conflict"):
        service.preview(
            window, coverage=coverage, events=(event, replace(event, customer_id=str(uuid4()))), now=AS_OF
        )
    with pytest.raises(LearningError, match="event_outside_attribution_window"):
        service.preview(
            window,
            coverage=coverage,
            events=(replace(event, occurred_at=AS_OF, received_at=AS_OF),),
            now=AS_OF,
        )
    with pytest.raises(LearningError, match="invalid_coverage_inventory"):
        service.preview(window, coverage=_coverage(intents), now=AS_OF)
    incomplete = service.preview(window, coverage=_coverage(intents[:1]), events=(event,), now=AS_OF)
    assert incomplete["status"] == "cohort_incomplete"


def test_unknown_receipt_cannot_be_treated_as_failed_or_zero_until_late_reconciliation(monkeypatch):
    store, execution, ctx, window, intents = _scenario(monkeypatch, last="UNKNOWN")
    service = ProjectGrowthLearning(store)
    coverage = _coverage(intents[:2])
    old = service.preview(window, coverage=coverage, events=(_event(ctx, intents[0]),), now=AS_OF)
    assert old["status"] == "cohort_incomplete" and old["pending_publications"] == 1
    i = intents[-1]
    receipt = SyntheticReceipt(str(uuid4()), i.project_id, i.action_id, i.generation, "CONFIRMED", 100)
    execution.reconcile(receipt, now=AS_OF, reviewer_id=uuid4())
    assert execution.reconcile(receipt, now=AS_OF)["status"] == "CONFIRMED"
    report = service.preview(window, coverage=_coverage(intents), now=AS_OF)
    assert report["pending_publications"] == 0 and report["confirmed_placements"] == 3
    assert report["status"] == "strategy_review_required" and report["placement_fee_micros"] == 6_000_000


def test_goal_change_historical_report_only_and_stale_preview_rejected(monkeypatch):
    store, _, ctx, window, intents = _scenario(monkeypatch)
    service = ProjectGrowthLearning(store)
    coverage = _coverage(intents[:2])
    events = (_event(ctx, intents[0]), _event(ctx, intents[1]))
    preview = service.preview(window, coverage=coverage, events=events, now=AS_OF)
    current_goal = store.get("customer_results_connection", ctx.product_id)
    store.put("customer_results_connection", ctx.product_id, {**current_goal, "revision": uuid4().hex})
    report = service.preview(window, coverage=coverage, events=events, now=AS_OF)
    assert report["status"] == "historical_only" and report["observed_unique_customers"] == 2
    assert report["proposed_customers_per_action"] is None
    with pytest.raises(LearningError, match="learning_snapshot_changed"):
        service.record_proposal(
            window,
            coverage=coverage,
            events=events,
            now=AS_OF,
            reviewer_id=uuid4(),
            expected_revision=0,
            expected_preview_digest=preview["preview_digest"],
        )
    assert not store.list_namespace(LEARNING_VERSIONS)


def test_production_store_rejected_without_database_connection():
    with pytest.raises(LearningError, match="isolated_synthetic_store_required"):
        ProjectGrowthLearning(DatabaseRuntimeStateStore())


def test_disjoint_cohorts_preserve_immutable_versions_and_require_fresh_sample(monkeypatch):
    store, _, ctx, window, intents = _scenario(monkeypatch, last="CONFIRMED")
    learning = ProjectGrowthLearning(store)
    boundary = NOW + timedelta(minutes=7)
    early = tuple(i for i in intents if i.slot_at < boundary)
    late = tuple(i for i in intents if i.slot_at >= boundary)
    assert early and late
    w1 = replace(window, end=boundary, min_placements=1, min_new_placements=1)
    w2 = replace(window, start=boundary, min_placements=1, min_new_placements=1)
    reviewer = uuid4()

    def prepare(w, actions, revision):
        coverage = _coverage(actions)
        events = tuple(_event(ctx, i) for i in actions)
        report = learning.preview(w, coverage=coverage, events=events, now=AS_OF)
        assert report["status"] == "rate_review_required"
        return dict(
            coverage=coverage,
            events=events,
            now=AS_OF,
            reviewer_id=reviewer,
            expected_revision=revision,
            expected_preview_digest=report["preview_digest"],
        )

    first = learning.record_proposal(w1, **prepare(w1, early, 0))
    insufficient = replace(w2, min_new_placements=len(late) + 1)
    with pytest.raises(LearningError, match="insufficient_new_observations"):
        learning.record_proposal(insufficient, **prepare(insufficient, late, 1))
    args = prepare(w2, late, 0)
    with pytest.raises(LearningError, match="learning_revision_conflict"):
        learning.record_proposal(w2, **args)
    second = learning.record_proposal(w2, **{**args, "expected_revision": 1})
    assert second["family"] == first["family"] and second["revision"] == 2
    assert store.get(LEARNING_VERSIONS, f"{first['family']}:1") == first
    assert store.get(LEARNING_HEADS, first["family"])["revision"] == 2


def test_rotated_source_key_blocks_proposal_from_prior_goal_scope(monkeypatch):
    store, _, ctx, window, intents = _scenario(monkeypatch)
    learning = ProjectGrowthLearning(store)
    current = store.get("distribution_event_ingestion_key", ctx.product_id)
    store.put(
        "distribution_event_ingestion_key",
        ctx.product_id,
        {**current, "created_at": (NOW + timedelta(minutes=1)).isoformat()},
    )
    report = learning.preview(window, coverage=_coverage(intents[:2]), now=AS_OF)
    assert report["status"] == "historical_only"
    assert report["proposed_customers_per_action"] is None
