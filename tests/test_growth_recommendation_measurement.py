"""Regression coverage for customer recommendations with incomplete result tracking."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.customer_results_connection as results
import app.distribution_analytics_service as analytics
import app.distribution_growth_manager_service as growth
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.customer_learning_routes import _observed_basis
from app.distribution_analytics_schemas import DistributionAnalyticsEventCreate, DistributionSpendCreate
from app.distribution_event_ingestion import DistributionEventKeyService
from app.distribution_execution_schemas import DistributionExperimentView
from app.distribution_execution_service import InMemoryDistributionExecutionService
from app.distribution_play_schemas import DistributionPlayView
from app.distribution_schemas import DistributionActionView
from app.distribution_types import AttributionLevel
from app.runtime_store import MemoryRuntimeStateStore


def _play(product_id, *, comment):
    return DistributionPlayView(
        id=uuid4(), product_id=product_id, icp_id=uuid4(), opportunity_id=uuid4(),
        platform="TELEGRAM", opportunity_kind="CHANNEL" if comment else "GROUP",
        opportunity_title="Independent opportunity",
        tactic_id="telegram_channel_comment" if comment else "telegram_group_post",
        tactic_class="COMMUNITY", action_type="COMMENT" if comment else "STANDALONE_POST",
        automation_level="ASSISTED", attribution_level="CAMPAIGN",
        identity_required=True, selected_identity_id=uuid4(), status="READY",
        hypothesis="Reach a relevant community", execution_steps=["Prepare", "Review"],
        success_metric="Publication", estimated_cost_min=0, estimated_cost_max=20,
        effort_hours=1, time_to_signal_days=3, priority_score=52 if comment else 50,
    )


@pytest.fixture
def env(monkeypatch):
    store = MemoryRuntimeStateStore()
    product = SimpleNamespace(id=uuid4(), budget=100, max_cac=10)
    project = uuid4()
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), {"id": str(project), "product_id": str(product.id)})
    candidates = [_play(product.id, comment=True), _play(product.id, comment=False)]
    plays = {play.id: play for play in candidates}
    book = SimpleNamespace(
        get=lambda _: SimpleNamespace(plays=candidates),
        find=lambda _, play_id: plays[play_id],
    )
    execution = InMemoryDistributionExecutionService(store)
    measurements = analytics.InMemoryDistributionAnalyticsService(store)
    for module in (growth, analytics, results):
        monkeypatch.setattr(module, "distribution_execution_service", execution)
    for module in (growth, analytics):
        monkeypatch.setattr(module, "distribution_play_service", book)
    monkeypatch.setattr(results, "get_runtime_store", lambda: store)
    monkeypatch.setattr(growth, "product_intake_service", SimpleNamespace(get_product=lambda _: product))
    monkeypatch.setattr(growth, "distribution_analytics_service", measurements)
    monkeypatch.setattr(
        growth, "audience_intelligence_service",
        SimpleNamespace(find_opportunity=lambda _: SimpleNamespace(metadata={})),
    )
    return SimpleNamespace(
        store=store, product=product, project=project, plays=plays, candidates=candidates,
        manager=growth.InMemoryDistributionGrowthManagerService(store), analytics=measurements,
    )


def _history(env, *, status="RUNNING", comment=True, spend=0, same_target=False, level="CAMPAIGN"):
    # Historical and candidate play IDs differ, so excluding active plays cannot mask a rank change.
    prior = _play(env.product.id, comment=comment)
    prior.attribution_level = AttributionLevel(level)
    if same_target:
        prior.opportunity_id = env.candidates[0].opportunity_id
    env.plays[prior.id] = prior
    experiment = DistributionExperimentView(
        id=uuid4(), product_id=env.product.id, distribution_play_id=prior.id,
        opportunity_id=prior.opportunity_id, action_id=uuid4(), status=status,
        attribution_level=prior.attribution_level, tracking_url="https://example.test", referral_token="ref",
    )
    action = DistributionActionView(
        id=experiment.action_id, experiment_id=experiment.id, opportunity_id=prior.opportunity_id,
        platform=prior.platform, action_type=prior.action_type,
        distribution_identity_id=prior.selected_identity_id,
        automation_level=prior.automation_level, attribution_level=prior.attribution_level,
        status={"DRAFT": "PREPARED", "APPROVED": "APPROVED", "CANCELLED": "SKIPPED"}.get(status, "EXECUTED"),
        executed_at=datetime.now(UTC) if status in {"RUNNING", "FINISHED"} else None,
        operational_metadata={"publisher_mode": "CLIENT_OWNED"},
    )
    env.store.put("distribution_action", str(action.id), action.model_dump(mode="json"))
    env.store.put("distribution_experiment", str(experiment.id), experiment.model_dump(mode="json"))
    if spend:
        env.analytics.add_spend(experiment.id, DistributionSpendCreate(amount=spend))
    return experiment


def _ranking(env, limit=2):
    result = env.manager.portfolio(env.product.id, max_items=limit)
    return [(item.play.id, item.portfolio_score) for item in result.items]


@pytest.mark.parametrize("status", ["DRAFT", "APPROVED", "CANCELLED"])
@pytest.mark.parametrize(("comment", "limit"), [(True, 2), (False, 1)])
def test_unpublished_history_cannot_reorder_or_force_a_tactic_into_shortlist(env, status, comment, limit):
    env.product.max_cac = None
    before = _ranking(env, limit)
    assert [entry[0] for entry in before] == [play.id for play in env.candidates[:limit]]
    _history(env, status=status, comment=comment)
    assert _ranking(env, limit) == before


@pytest.mark.parametrize("status", ["RUNNING", "FINISHED"])
@pytest.mark.parametrize("spend", [0, 20])
def test_unmeasured_spend_counts_against_budget_without_becoming_a_conversion_failure(env, status, spend):
    before = _ranking(env)
    experiment = _history(env, status=status, spend=spend)
    decision = env.manager.evaluate(experiment.id)
    assert decision.budget_remaining == 100 - spend
    assert decision.action == "CONTINUE"
    assert decision.recommended_budget_increment == 0
    assert _ranking(env) == before
    assert env.manager.evaluate(experiment.id).duplicate


@pytest.mark.parametrize(("goal", "test", "level"), [
    ("BOT_START", False, "CAMPAIGN"),
    ("PAID", False, "CAMPAIGN"),
    ("PAID", True, "ACTION"),
])
def test_campaign_events_and_test_payments_cannot_rank_telegram_placements(env, goal, test, level):
    results.configure_results(
        env.product.id, results.ResultsSelection(asset_type="bot", event_type=goal),
        "https://t.me/synthetic_bot", project_id=env.project,
    )
    issued = DistributionEventKeyService(env.store).create(env.product.id).created_at
    selection = env.store.get("customer_results_connection", str(env.product.id))
    results.receive_test(env.product.id, issued, results.ResultsConnectionTest(
        event_id=uuid4(), event_type=goal, referral_token="ptz_test_" + selection["revision"],
    ))
    before = _ranking(env)
    experiment = _history(env, spend=20, level=level)
    for i in range(4):
        delivery = results.live_delivery_fields(env.product.id, experiment.action_id, goal, issued)
        env.analytics.ingest_event(
            DistributionAnalyticsEventCreate(
                action_id=experiment.action_id, actor_id=f"person-{i}", event_type=goal,
                properties={"test": True} if test else {},
            ),
            results_delivery=delivery,
        )
    observed = env.analytics.product_analytics(env.product.id).experiments[0]
    assert observed.event_count == 4
    assert (observed.metrics.bot_starts if goal == "BOT_START" else observed.metrics.paid_users) == 4
    decision = env.manager.evaluate(experiment.id)
    assert decision.action == "CONTINUE"
    assert decision.recommended_budget_increment == 0
    assert _ranking(env) == before
    # The operational decision must not present campaign totals as customers won by this post.
    restarted = growth.InMemoryDistributionGrowthManagerService(env.store)
    (entry,) = restarted.learning_memory(env.product.id).entries
    assert entry.observed_cac is None and entry.paid_users is None and entry.revenue is None
    assert _observed_basis(entry) == ["Customer outcomes cannot be attributed to this placement."]


def test_actual_removal_still_stops_and_reduces_exact_opportunity_priority(env):
    experiment = _history(env, same_target=True)
    env.store.put(
        analytics.TELEGRAM_OBSERVATION_NAMESPACE, str(experiment.action_id),
        {"history": [{"state": "REMOVED"}]},
    )
    decision = env.manager.evaluate(experiment.id)
    assert decision.action == "STOP"
    assert decision.recommended_budget_increment == 0
    assert decision.removals == 1
    assert _ranking(env)[0][0] == env.candidates[1].id


@pytest.mark.parametrize("spent_elsewhere", [False, True])
def test_no_measurement_does_not_override_budget_exhaustion(env, spent_elsewhere):
    experiment = _history(env, spend=env.product.budget)
    if spent_elsewhere:
        experiment = _history(env, comment=False)
    decision = env.manager.evaluate(experiment.id)
    assert decision.budget_remaining == 0
    assert decision.action == "STOP"
    assert decision.recommended_budget_increment == 0
    assert _ranking(env) == []


def test_missing_project_link_does_not_imply_telegram_has_payment_tracking(env):
    env.store.delete(CUSTOMER_PROJECT_NAMESPACE, str(env.project))
    before = _ranking(env)
    experiment = _history(env, spend=20)
    assert env.manager.evaluate(experiment.id).action == "CONTINUE"
    assert _ranking(env) == before


def test_restarting_with_legacy_stop_does_not_reuse_unmeasured_decision(env):
    experiment = _history(env, spend=20)
    # Seed the previous release's cached STOP for the same data, then reopen from storage.
    previous = env.manager.evaluate(experiment.id)
    legacy = env.manager._fingerprint(
        env.analytics.experiment_analytics(experiment.id).model_dump(mode="json"),
        env.analytics.product_analytics(env.product.id).model_dump(mode="json"),
        env.product.budget,
        env.product.max_cac,
    )
    env.manager._persist_decision(previous.model_copy(update={"action": "STOP"}), legacy)
    restarted = growth.InMemoryDistributionGrowthManagerService(env.store)
    current = restarted.evaluate(experiment.id)
    assert not current.duplicate
    assert current.action == "CONTINUE"
    assert restarted.evaluate(experiment.id).duplicate
