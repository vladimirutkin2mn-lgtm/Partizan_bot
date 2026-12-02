"""Independent Telegram opportunities progress without touching human drafts."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.autonomous_growth as growth
import app.distribution_growth_manager_service as manager_module
from app.autonomous_paid_growth import AutonomousPaidGrowthSweepService
from app.autonomy_schemas import AutonomyDecision, AutonomyEvaluationView, GrowthMandateUpsertRequest
from app.autonomy_service import GrowthMandateService
from app.distribution_execution_schemas import (
    DistributionExecutionPlanView,
    DistributionExperimentStatus,
    DistributionExperimentView,
)
from app.distribution_execution_service import InMemoryDistributionExecutionService
from app.distribution_play_schemas import DistributionPlayView
from app.distribution_schemas import DistributionActionView
from app.distribution_types import (
    AttributionLevel,
    AutomationLevel,
    DistributionActionStatus,
    DistributionActionType,
    DistributionPlatform,
)
from app.runtime_store import MemoryRuntimeStateStore


def play(product_id, opportunity_id=None, *, platform="TELEGRAM", action="COMMENT", priority=50):
    return DistributionPlayView(
        id=uuid4(),
        product_id=product_id,
        icp_id=uuid4(),
        opportunity_id=opportunity_id or uuid4(),
        platform=platform,
        opportunity_kind="CHANNEL" if platform == "TELEGRAM" else "CONTENT_CLUSTER",
        opportunity_title="Synthetic community",
        tactic_id="synthetic",
        tactic_class="COMMUNITY",
        action_type=action,
        automation_level="ASSISTED",
        attribution_level="ACTION",
        identity_required=False,
        status="READY",
        hypothesis="An independent community can be reviewed safely",
        execution_steps=["Prepare a draft", "Wait for approval"],
        success_metric="Verified publication",
        estimated_cost_min=0,
        estimated_cost_max=0,
        effort_hours=0.1,
        time_to_signal_days=1,
        priority_score=priority,
    )


def seed_plan(store, candidate, *, status="DRAFT"):
    action_id, experiment_id = uuid4(), uuid4()
    action = DistributionActionView(
        id=action_id,
        experiment_id=experiment_id,
        opportunity_id=candidate.opportunity_id,
        platform=candidate.platform,
        action_type=candidate.action_type,
        status={
            "DRAFT": "PREPARED",
            "APPROVED": "APPROVED",
            "RUNNING": "EXECUTED",
            "CANCELLED": "SKIPPED",
            "FINISHED": "EXECUTED",
        }[status],
        automation_level=AutomationLevel.ASSISTED,
        attribution_level=AttributionLevel.ACTION,
        target_url="https://t.me/synthetic/123",
        content_text="Saved human preview text",
        operational_metadata={"operator_confirmation_required": True, "customer_exact_content_locked": True},
    )
    experiment = DistributionExperimentView(
        id=experiment_id,
        product_id=candidate.product_id,
        distribution_play_id=candidate.id,
        opportunity_id=candidate.opportunity_id,
        action_id=action_id,
        status=status,
        attribution_level=AttributionLevel.ACTION,
        tracking_url="https://example.test/track",
        referral_token="synthetic",
    )
    store.put("distribution_action", str(action_id), action.model_dump(mode="json"))
    store.put("distribution_experiment", str(experiment_id), experiment.model_dump(mode="json"))
    return DistributionExecutionPlanView(action=action, experiment=experiment)


@pytest.fixture
def env(monkeypatch):
    store = MemoryRuntimeStateStore()
    execution = InMemoryDistributionExecutionService(store=store)
    monkeypatch.setattr(growth, "distribution_execution_service", execution)
    monkeypatch.setattr(manager_module, "distribution_execution_service", execution)
    product_id = uuid4()
    mandates = GrowthMandateService(store)
    mandates.upsert(
        product_id,
        GrowthMandateUpsertRequest(
            total_budget_cap=10,
            max_autonomous_spend_per_experiment=0.001,
            max_autonomous_spend_per_day=10,
            allowed_platforms=[DistributionPlatform.TELEGRAM],
            allowed_actions=[DistributionActionType.COMMENT, DistributionActionType.STANDALONE_POST],
            autonomous_prepare=True,
            autonomous_approve=False,
            autonomous_paid_activation=False,
        ),
    )
    old = play(product_id)
    old_plan = seed_plan(store, old)
    fresh = play(product_id)
    plays = [old, fresh]
    product = SimpleNamespace(id=product_id, budget=None, max_cac=None)
    product_reader = SimpleNamespace(get_product=lambda pid: product)
    play_reader = SimpleNamespace(get=lambda pid: SimpleNamespace(plays=plays))
    monkeypatch.setattr(growth, "product_intake_service", product_reader)
    monkeypatch.setattr(manager_module, "product_intake_service", product_reader)
    monkeypatch.setattr(manager_module, "distribution_play_service", play_reader)
    monkeypatch.setattr(
        manager_module,
        "distribution_analytics_service",
        SimpleNamespace(product_analytics=lambda pid: SimpleNamespace(total_spend=0, experiments=[])),
    )
    monkeypatch.setattr(
        manager_module,
        "growth_planning_engine",
        SimpleNamespace(
            assess=lambda *a, **k: SimpleNamespace(feasible=True, adjustment=0, rationale=["Synthetic"])
        ),
    )
    manager = manager_module.InMemoryDistributionGrowthManagerService(store)
    monkeypatch.setattr(manager, "_learning_adjustment", lambda *a: (0, "No historical learning"))
    monkeypatch.setattr(manager, "_research_signals", lambda *a: {})
    monkeypatch.setattr(growth, "distribution_growth_manager_service", manager)
    prepared = []

    class Drafting:
        async def auto_prepare(self, *, product, play):
            prepared.append(play.id)
            return seed_plan(store, play)

    class Mandates:
        def evaluate(self, pid, request):
            return AutonomyEvaluationView(
                decision=AutonomyDecision.REQUIRE_APPROVAL
                if request.requires_approval
                else AutonomyDecision.ALLOW,
                reasons=["Human approval is required"],
                mandate_id=mandates.get(pid).id,
                mandate_version=mandates.get(pid).version,
            )

        def get(self, pid):
            return mandates.get(pid)

    class NoPublishing:
        def execute(self, *a, **k):
            pytest.fail("No action is authorized for automatic publication in this fixture")

    service = growth.AutonomousGrowthSweepService(
        store=store,
        mandate_service=Mandates(),
        drafting_service=Drafting(),
        telegram_execution_service=NoPublishing(),
        adapter_service=NoPublishing(),
    )
    return SimpleNamespace(
        store=store,
        execution=execution,
        product_id=product_id,
        old=old,
        old_plan=old_plan,
        fresh=fresh,
        plays=plays,
        manager=manager,
        service=service,
        prepared=prepared,
        mandates=mandates,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("old_status", ["DRAFT", "APPROVED"])
@pytest.mark.parametrize("new_type", ["COMMENT", "STANDALONE_POST"])
async def test_another_telegram_opportunity_prepares_once_and_waits_for_its_own_approval(
    env, old_status, new_type
):
    env.fresh = env.fresh.model_copy(update={"action_type": DistributionActionType(new_type)})
    env.plays[1] = env.fresh
    if old_status == "APPROVED":
        env.old_plan = seed_plan(env.store, env.old, status=old_status)
    initial_count = len(env.execution.list_experiments(env.product_id))
    old_records = deepcopy(env.store._payloads)
    before = deepcopy(env.old_plan.model_dump(mode="json"))
    result = await env.service.run_once(product_id=env.product_id)
    assert result.waiting_approval_count == 1
    assert result.executed_count == 0
    assert env.prepared == [env.fresh.id]
    for key, payload in old_records.items():
        assert env.store._payloads[key] == payload
    assert env.execution.get_plan(env.old_plan.action.id).model_dump(mode="json") == before
    new = env.execution.get_plan(result.decisions[0].action_id)
    assert new.action.status == DistributionActionStatus.PREPARED
    assert new.experiment.status == DistributionExperimentStatus.DRAFT
    second = await env.service.run_once(product_id=env.product_id)
    assert second.executed_count == 0
    assert second.decisions[0].outcome == growth.AutonomousGrowthOutcome.SKIPPED
    assert env.prepared == [env.fresh.id]
    assert len(env.execution.list_experiments(env.product_id)) == initial_count + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["DRAFT", "APPROVED"])
async def test_regenerated_play_cannot_bypass_reserved_opportunity(env, status):
    # Refresh changes play IDs. Pending review and running work still own the opportunity.
    env.plays[:] = [play(env.product_id, env.old.opportunity_id)]
    row = env.store.get("distribution_experiment", str(env.old_plan.experiment.id))
    row["status"] = status
    env.store.put("distribution_experiment", str(env.old_plan.experiment.id), row)
    assert env.service._pending_opportunity_ids(env.product_id) == {env.old.opportunity_id}
    result = await env.service.run_once(product_id=env.product_id)
    assert result.decisions[0].outcome == growth.AutonomousGrowthOutcome.SKIPPED
    assert env.prepared == []
    assert (
        env.manager.portfolio(
            env.product_id, excluded_telegram_opportunity_ids={env.old.opportunity_id}
        ).items
        == []
    )


@pytest.mark.asyncio
async def test_pending_human_work_still_blocks_other_channels(env):
    env.plays[:] = [play(env.product_id, platform="TIKTOK", action="ORGANIC_VIDEO")]
    mandate = env.mandates.get(env.product_id).model_copy(
        update={
            "allowed_platforms": [DistributionPlatform.TIKTOK],
            "allowed_actions": [DistributionActionType.ORGANIC_VIDEO],
        }
    )
    result = await env.service._run_product(uuid4(), mandate)
    assert result[0].outcome == growth.AutonomousGrowthOutcome.SKIPPED
    assert "requires resolution" in result[0].reasons[0]
    assert env.prepared == []


@pytest.mark.asyncio
async def test_paid_worker_fallback_reaches_independent_telegram_without_paid_preparation(env):
    # This subclass is in the production worker inheritance chain.
    service = AutonomousPaidGrowthSweepService(
        store=env.store,
        mandate_service=env.service._mandate_service,
        drafting_service=env.service._drafting_service,
        telegram_execution_service=env.service._telegram_execution_service,
    )
    result = await service.run_once(product_id=env.product_id)
    assert result.waiting_approval_count == 1
    assert env.prepared == [env.fresh.id]


@pytest.mark.asyncio
async def test_paused_product_does_not_reach_drafting(env):
    from app.autonomy_schemas import GrowthMandateStatus

    env.mandates.set_status(env.product_id, GrowthMandateStatus.PAUSED)
    result = await env.service.run_once(product_id=env.product_id)
    assert result.product_count == 0
    assert env.prepared == []


def test_exclusions_precede_portfolio_limit_and_old_drafts_do_not_starve_free_candidate(env):
    reserved = [play(env.product_id, priority=100) for _ in range(12)]
    for candidate in reserved:
        seed_plan(env.store, candidate)
    free = play(env.product_id, priority=1)
    env.plays[:] = reserved + [free]
    items = env.manager.portfolio(
        env.product_id,
        max_items=12,
        excluded_play_ids=env.service._pending_play_ids(env.product_id),
        excluded_telegram_opportunity_ids=env.service._pending_opportunity_ids(env.product_id),
    ).items
    assert [item.play.id for item in items] == [free.id]


def test_foreign_product_pending_experiments_do_not_reserve_our_opportunity(env):
    foreign = play(uuid4(), env.fresh.opportunity_id)
    seed_plan(env.store, foreign)
    assert env.fresh.opportunity_id not in env.service._pending_opportunity_ids(env.product_id)


@pytest.mark.parametrize("status", ["CANCELLED", "FINISHED"])
def test_terminal_experiments_no_longer_reserve_opportunities(env, status):
    row = env.store.get("distribution_experiment", str(env.old_plan.experiment.id))
    row["status"] = status
    env.store.put("distribution_experiment", str(env.old_plan.experiment.id), row)
    assert env.old.opportunity_id not in env.service._pending_opportunity_ids(env.product_id)


def test_running_original_play_stays_reserved_without_blocking_other_platform_opportunities(env):
    row = env.store.get("distribution_experiment", str(env.old_plan.experiment.id))
    row["status"] = "RUNNING"
    env.store.put("distribution_experiment", str(env.old_plan.experiment.id), row)
    assert env.old.id in env.service._pending_play_ids(env.product_id)
    assert env.old.opportunity_id not in env.service._pending_opportunity_ids(env.product_id)
    assert not env.service._pending_human_resolution(env.product_id)


def test_portfolio_defaults_do_not_exclude_human_preview_opportunities(env):
    # The customer can still see/review the original option. Exclusion is a
    # worker request, not a global UI/planner change.
    items = env.manager.portfolio(env.product_id).items
    assert {item.play.id for item in items} == {env.old.id, env.fresh.id}


@pytest.mark.asyncio
async def test_customer_telegram_policy_wins_over_legacy_automatic_or_mixed_mandate(env, monkeypatch):
    customer = uuid4()
    env.store.put("customer_acquisition_projects", str(customer), {
        "id": str(customer), "product_id": str(env.product_id),
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    # Simulate an old/mixed mandate which still delegates global approval.
    env.mandates.upsert(env.product_id, GrowthMandateUpsertRequest(
        total_budget_cap=10, max_autonomous_spend_per_experiment=.001,
        max_autonomous_spend_per_day=10, allowed_platforms=[DistributionPlatform.TELEGRAM],
        allowed_actions=[DistributionActionType.COMMENT], autonomous_prepare=True,
        autonomous_approve=True, autonomous_paid_activation=False,
    ))
    def allow(pid, request):
        return AutonomyEvaluationView(
            decision=AutonomyDecision.ALLOW, reasons=["Legacy automatic delegation"],
            mandate_id=env.mandates.get(pid).id, mandate_version=env.mandates.get(pid).version,
        )
    env.service._mandate_service = SimpleNamespace(evaluate=allow, get=env.mandates.get)
    monkeypatch.setattr(env.execution, "approve", lambda *a: pytest.fail("Human approval required"))
    result = await env.service.run_once(product_id=env.product_id)
    assert result.waiting_approval_count == 1
    assert result.executed_count == 0
    assert "Manual approval" in result.decisions[0].reasons[0]
    assert env.execution.get_action(result.decisions[0].action_id).status == DistributionActionStatus.PREPARED


def _set_status(env, experiment_status, action_status):
    for namespace, key, status in (
        ("distribution_experiment", env.old_plan.experiment.id, experiment_status),
        ("distribution_action", env.old_plan.action.id, action_status),
    ):
        row = env.store.get(namespace, str(key))
        row["status"] = status
        env.store.put(namespace, str(key), row)


@pytest.mark.asyncio
async def test_closing_a_stale_approved_action_lets_the_next_sweep_prepare_its_opportunity(env):
    regenerated = play(env.product_id, env.old.opportunity_id)
    env.plays[:] = [regenerated]
    _set_status(env, "APPROVED", "APPROVED")
    held = await env.service.run_once(product_id=env.product_id)
    assert "requires resolution" in held.decisions[0].reasons[0]

    env.execution.skip(env.old_plan.action.id, reason="Closed by the owner")
    result = await env.service.run_once(product_id=env.product_id)
    assert result.waiting_approval_count == 1
    assert env.prepared == [regenerated.id]


@pytest.mark.asyncio
async def test_skip_reason_names_blocked_plays_instead_of_an_unrelated_pending_action(env, monkeypatch):
    from app.distribution_play_schemas import DistributionPlayStatus

    blocked = play(env.product_id).model_copy(update={
        "status": DistributionPlayStatus.BLOCKED,
        "blockers": ["Telegram comment surface is not verified AVAILABLE"],
    })
    env.plays[:] = [blocked]
    monkeypatch.setattr(
        growth, "distribution_play_service", SimpleNamespace(get=lambda pid: SimpleNamespace(plays=env.plays))
    )
    result = await env.service.run_once(product_id=env.product_id)
    [decision] = result.decisions
    assert decision.outcome == growth.AutonomousGrowthOutcome.SKIPPED
    assert "requires resolution" not in decision.reasons[0]
    assert "Telegram comment surface is not verified AVAILABLE (1)" in decision.reasons[0]
    assert env.prepared == []
