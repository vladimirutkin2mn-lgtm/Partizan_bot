"""Independent Telegram opportunities progress without touching human drafts."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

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
from app.distribution_play_schemas import DistributionPlayStatus, DistributionPlayView
from app.distribution_policy import DISTRIBUTION_IDENTITY_REQUIRED
from app.distribution_schemas import DistributionActionView, DistributionOpportunityView
from app.distribution_types import (
    AttributionLevel,
    AutomationLevel,
    DistributionActionStatus,
    DistributionActionType,
    DistributionPlatform,
    OpportunityKind,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_client_publishing import TelegramPublishCadenceError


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


def seed_plan(
    store, candidate, *, status="DRAFT", target_url="https://t.me/synthetic/123",
    prepared_at=None, metadata=None,
):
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
        distribution_identity_id=candidate.selected_identity_id,
        target_url=target_url,
        content_text="Saved human preview text",
        prepared_at=prepared_at,
        operational_metadata=metadata or {
            "operator_confirmation_required": True, "customer_exact_content_locked": True,
        },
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
def sweep(monkeypatch):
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
    opportunities = {}
    monkeypatch.setattr(
        manager_module.audience_intelligence_service, "find_opportunity", opportunities.__getitem__,
    )
    monkeypatch.setattr(growth, "distribution_growth_manager_service", manager)
    prepared = []

    class Drafting:
        async def auto_prepare(self, *, product, play):
            prepared.append(play.id)
            opportunity = opportunities.get(play.opportunity_id)
            if opportunity:
                return seed_plan(store, play, target_url=opportunity.metadata["action_target_url"])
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
        fresh=fresh,
        plays=plays,
        manager=manager,
        service=service,
        prepared=prepared,
        opportunities=opportunities,
        mandates=mandates,
    )


@pytest.fixture
def env(sweep):
    sweep.old_plan = seed_plan(sweep.store, sweep.old)
    return sweep


@pytest.mark.asyncio
@pytest.mark.parametrize("groups_blocked", [True, False], ids=["comment_only", "groups_now_eligible"])
async def test_two_pending_group_previews_allow_one_fresh_comment_across_rediscovery(
    sweep, monkeypatch, groups_blocked,
):
    import app.action_drafting as drafting
    from app.customer_execution_boundary import (
        TELEGRAM_GROUP_REVIEW_NOTICE,
        require_customer_bound_mutation_scope,
    )
    from app.telegram_autonomous_membership_recovery import TelegramAutonomousMembershipRecovery
    from app.telegram_client_governance import CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE
    from app.telegram_publisher_access import TelegramPublisherAccessGate

    store, product_id = sweep.store, sweep.product_id
    project, identity = str(uuid4()), uuid4()
    store.put("customer_acquisition_projects", project, {
        "id": project, "product_id": str(product_id), "telegram_review_policy": "REQUIRE_APPROVAL",
        "channel_preferences": {"TELEGRAM": "AUTO"}, "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, project, {
        "status": "ENABLED", "allow_community_joins": False,
    })
    store.put("distribution_identity", str(identity), {
        "profile_config": {"customer_project_id": project, "telegram_user_id": 42},
    })
    join = AsyncMock(side_effect=AssertionError("Telegram membership changes are disabled"))
    monkeypatch.setattr(TelegramAutonomousMembershipRecovery, "_join_and_recheck", join)

    # Both group previews predate the current discovery and have no publishing identity.
    old = []
    group_urls = ["https://t.me/old_group_one", "https://t.me/old_group_two"]
    for entity_id, url in enumerate(group_urls, start=101):
        original = play(product_id, action="STANDALONE_POST")
        old.append(seed_plan(
            store, original, target_url=url, prepared_at=datetime.now(UTC) - timedelta(days=17),
            metadata={
                "operator_confirmation_required": True, "telegram_group_review_only": True,
                "customer_project_id": project, "telegram_draft_account_id": "42",
                "telegram_draft_entity_id": entity_id, "publisher_mode": "CLIENT_OWNED",
            },
        ))

    post_url = "https://t.me/fresh_channel/42"

    def rediscover():
        # Rebuild every ID, with both reserved groups ranked ahead of the fresh post.
        sweep.plays.clear()
        sweep.opportunities.clear()
        for url in [*group_urls, "https://t.me/fresh_channel"]:
            group = url in group_urls
            blocked = group and groups_blocked
            action = "STANDALONE_POST" if group else "COMMENT"
            candidate = play(product_id, action=action, priority=98 if group else 50).model_copy(update={
                "opportunity_kind": OpportunityKind.GROUP if group else OpportunityKind.CHANNEL,
                "identity_required": group, "selected_identity_id": None if blocked else identity,
                "status": DistributionPlayStatus.BLOCKED if blocked else DistributionPlayStatus.READY,
                "blockers": [DISTRIBUTION_IDENTITY_REQUIRED] if blocked else [],
            })
            sweep.plays.append(candidate)
            sweep.opportunities[candidate.opportunity_id] = DistributionOpportunityView(
                id=candidate.opportunity_id, icp_id=candidate.icp_id, kind=candidate.opportunity_kind,
                platform="TELEGRAM", url=url, canonical_key=url, title=candidate.opportunity_title,
                rationale="Observed discussion", metadata={
                    "native_research_status": "VERIFIED", "action_target_specific": not group,
                    "action_target_mode": "STANDALONE_POST" if group else "CHANNEL_COMMENT",
                    "action_target_url": url if group else post_url,
                    "community_fit_pass": True, "surface_capabilities": {action.lower(): "AVAILABLE"},
                    "publisher_participation_preflight": {"status": "READY"},
                    "recent_context": [] if group else [
                        {"url": post_url, "message_id": 42, "text": "A question about the product"},
                    ],
                },
            )
        store.put("audience_distribution_map", str(product_id), {
            "product_id": str(product_id), "opportunity_count": 3, "top_icp_count": 3,
            "opportunities": [opp.model_dump(mode="json") for opp in sweep.opportunities.values()],
        })
        blocked_count = len(group_urls) if groups_blocked else 0
        store.put("distribution_play_generation", str(product_id), {
            "product_id": str(product_id), "play_count": 3,
            "ready_count": 3 - blocked_count, "blocked_count": blocked_count,
            "plays": [candidate.model_dump(mode="json") for candidate in sweep.plays],
        })
        return sweep.plays[-1]

    product = growth.product_intake_service.get_product(product_id)
    product.reference_links = ["https://example.test/"]
    product.model_dump = lambda **_: {"name": "Demo"}
    monkeypatch.setattr(drafting, "distribution_execution_service", sweep.execution)
    ready = SimpleNamespace(status="READY")
    preflight = SimpleNamespace(
        check_community=AsyncMock(return_value=ready), check_target=AsyncMock(return_value=ready),
    )
    compose = AsyncMock(return_value=drafting.DistributionContentDraft(
        context_text="A question about the product", content_text="A relevant reply", rationale="On topic",
    ))
    writer = drafting.DistributionActionDraftingService(
        publisher_access_gate=TelegramPublisherAccessGate(store, preflight),
        composer=SimpleNamespace(compose=compose),
    )
    monkeypatch.setattr(sweep.service, "_drafting_service", writer)

    fresh = rediscover()
    first = await sweep.service.run_once(product_id=product_id)
    assert first.waiting_approval_count == 1
    [decision] = first.decisions
    assert decision.play_id == fresh.id
    new = sweep.execution.get_plan(decision.action_id)
    assert new.action.action_type == DistributionActionType.COMMENT
    assert str(new.action.target_url) == post_url
    assert new.action.status == DistributionActionStatus.PREPARED
    assert new.experiment.status == DistributionExperimentStatus.DRAFT

    rediscover()
    second = await sweep.service.run_once(product_id=product_id)
    assert [d.outcome for d in second.decisions] == [growth.AutonomousGrowthOutcome.SKIPPED]
    assert first.executed_count == second.executed_count == 0
    join.assert_not_called()
    preflight.check_target.assert_awaited_once_with(
        UUID(project), post_url, "CHANNEL_COMMENT", require_latest=True,
    )
    compose.assert_awaited_once()
    assert len(store.list_namespace("distribution_action")) == 3
    assert len(sweep.execution.list_experiments(product_id)) == 3
    assert sweep.execution.get_plan(new.action.id) == new
    for saved in old:
        current = sweep.execution.get_plan(saved.action.id)
        assert current == saved
        with pytest.raises(ValueError) as blocked:
            require_customer_bound_mutation_scope(current.action, "approval")
        assert str(blocked.value) == TELEGRAM_GROUP_REVIEW_NOTICE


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


@pytest.mark.asyncio
async def test_two_sweeps_reach_thirteenth_post_and_reserve_it_across_rediscovery(env):
    identity = uuid4()
    account = {"selected_identity_id": identity}
    old = [play(env.product_id, priority=98).model_copy(update=account) for _ in range(12)]
    fresh = play(env.product_id, priority=5).model_copy(update=account)
    env.plays[:] = old + [fresh]
    for msg_id, candidate in enumerate(env.plays, start=1):
        target_url = f"https://t.me/channel{msg_id:02}/70"
        env.opportunities[candidate.opportunity_id] = SimpleNamespace(
            url=f"https://t.me/channel{msg_id:02}", metadata={
                "native_research_status": "VERIFIED", "action_target_specific": True,
                "action_target_url": target_url, "action_target_mode": "CHANNEL_COMMENT",
                "recent_context": [{"url": target_url, "message_id": 70, "text": "Product question"}],
            },
        )
        # Finished plays belong to the previous discovery generation. On the 13th
        # post a different publishing account already commented.
        prior = play(env.product_id).model_copy(update={
            "selected_identity_id": identity if candidate != fresh else uuid4(),
        })
        seed_plan(env.store, prior, status="FINISHED", target_url=f"https://telegram.me/Channel{msg_id:02}/70")
    # This account already commented on a different post in the same channel.
    seed_plan(env.store, fresh, status="FINISHED", target_url="https://t.me/channel13/69")

    preview = env.manager.portfolio(env.product_id, max_items=12)
    assert {item.play.id for item in preview.items} == {item.id for item in old}
    first = await env.service.run_once(product_id=env.product_id)
    assert first.waiting_approval_count == 1
    assert env.prepared == [fresh.id]

    regenerated = play(env.product_id, priority=5).model_copy(update=account)
    env.plays[-1] = regenerated
    env.opportunities[regenerated.opportunity_id] = env.opportunities[fresh.opportunity_id]
    second = await env.service.run_once(product_id=env.product_id)
    assert second.decisions[0].outcome == growth.AutonomousGrowthOutcome.SKIPPED
    assert env.prepared == [fresh.id]


def test_standalone_portfolio_only_reserves_the_same_accounts_unresolved_group_message(env):
    identity = uuid4()
    env.plays.clear()
    for group, status, actor in (
        ("pending_group", "APPROVED", identity),
        ("finished_group", "FINISHED", identity),
        ("other_account_group", "APPROVED", uuid4()),
    ):
        candidate = play(env.product_id, action="STANDALONE_POST").model_copy(
            update={"selected_identity_id": identity},
        )
        env.plays.append(candidate)
        env.opportunities[candidate.opportunity_id] = SimpleNamespace(
            metadata={"action_target_url": f"https://t.me/{group}"},
        )
        prior = play(env.product_id, action="STANDALONE_POST").model_copy(
            update={"selected_identity_id": actor},
        )
        seed_plan(env.store, prior, status=status, target_url=f"https://telegram.me/{group.upper()}")
    items = env.manager.portfolio(env.product_id, exclude_processed_telegram_targets=True).items
    assert {item.play.id for item in items} == {env.plays[1].id, env.plays[2].id}


@pytest.mark.asyncio
async def test_worker_skips_renamed_post_but_can_draft_when_the_old_handle_belongs_to_a_new_peer(env):
    identity = uuid4()
    prior = env.old.model_copy(update={"selected_identity_id": identity})
    record = seed_plan(env.store, prior, status="CANCELLED", target_url="https://t.me/oldchannel/321")
    saved = record.action.model_dump(mode="json")
    saved["operational_metadata"].update(customer_skipped_target=True, telegram_target_entity_id=54)
    env.store.put("distribution_action", str(record.action.id), saved)

    renamed, replacement = [
        play(env.product_id).model_copy(update={"selected_identity_id": identity}) for _ in range(2)
    ]
    env.plays[:] = [renamed, replacement]
    for candidate, alias, peer in [(renamed, "newchannel", 54), (replacement, "oldchannel", 855)]:
        env.opportunities[candidate.opportunity_id] = SimpleNamespace(
            url=f"https://t.me/{alias}", metadata={
                "native_research_status": "VERIFIED", "telegram_entity_id": peer,
                "action_target_url": f"https://t.me/{alias}/321", "action_target_specific": True,
            },
        )
    results = await env.service.run_once(product_id=env.product_id)
    assert results.waiting_approval_count == 1
    assert env.prepared == [replacement.id]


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


@pytest.mark.asyncio
async def test_cadence_blocks_one_candidate_before_drafting_and_keeps_searching(env, monkeypatch):
    blocked = play(env.product_id, priority=100)
    env.plays.append(blocked)
    prepare = env.service._drafting_service.auto_prepare

    async def apply_cadence(*, product, play):
        if play.id == blocked.id:
            raise TelegramPublishCadenceError("Wait before adding another comment in this channel")
        return await prepare(product=product, play=play)

    monkeypatch.setattr(env.service._drafting_service, "auto_prepare", apply_cadence)
    result = await env.service.run_once(product_id=env.product_id)
    assert result.blocked_count == 1
    assert result.waiting_approval_count == 1
    assert result.error_count == 0
    assert result.decisions[0].play_id == blocked.id
    assert result.decisions[0].action_id is None
    assert env.prepared == [env.fresh.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("review_group", [False, True], ids=["channel", "review_group"])
@pytest.mark.parametrize("mismatch", ["target", "draft"])
async def test_manual_review_can_try_next_channel_only_before_writer_call(
    env, monkeypatch, review_group, mismatch,
):
    from test_telegram_writer_language import RU, RU_DRAFT, UK, UK_DRAFT, _request

    env.store.put("customer_acquisition_projects", str(uuid4()), {
        "product_id": str(env.product_id), "telegram_review_policy": "REQUIRE_APPROVAL",
    })
    first = play(env.product_id, action="STANDALONE_POST" if review_group else "COMMENT")
    if review_group:
        first = first.model_copy(update={
            "status": DistributionPlayStatus.BLOCKED, "opportunity_kind": OpportunityKind.GROUP,
        })
        monkeypatch.setattr(growth, "group_review_candidate", lambda *args: object())
    items = [SimpleNamespace(play=candidate) for candidate in (first, env.fresh)]
    monkeypatch.setattr(env.manager, "portfolio", lambda *args, **kwargs: SimpleNamespace(items=items))
    compose, writer, _ = _request(
        monkeypatch, first.action_type, [UK if mismatch == "target" else RU], UK_DRAFT,
    )
    fallback, next_writer, _ = _request(monkeypatch, env.fresh.action_type, [RU], RU_DRAFT)
    prepare = env.service._drafting_service.auto_prepare

    async def draft(*, product, play, scope=None):
        await (compose() if play.id == first.id else fallback())
        return await prepare(product=product, play=play)

    monkeypatch.setattr(env.service._drafting_service, "auto_prepare", draft)
    monkeypatch.setattr(env.service._drafting_service, "prepare_telegram_group_review", draft, raising=False)
    result = await env.service.run_once(product_id=env.product_id)
    assert result.decisions[0].play_id == first.id
    assert result.decisions[0].reasons == [f"TELEGRAM_{mismatch.upper()}_LANGUAGE_MISMATCH"]
    assert result.executed_count == 0
    if mismatch == "target":
        assert [d.outcome for d in result.decisions] == ["BLOCKED", "WAITING_APPROVAL"]
        assert not writer.calls and len(next_writer.calls) == 1
        assert env.prepared == [env.fresh.id]
    else:
        assert [d.outcome for d in result.decisions] == ["ERROR"]
        assert len(writer.calls) == 1 and not next_writer.calls
        assert not env.prepared
        # A later sweep can skip that exact rejected request without a second bill for it.
        retried = await env.service.run_once(product_id=env.product_id)
        assert [d.outcome for d in retried.decisions] == ["BLOCKED", "WAITING_APPROVAL"]
        assert len(writer.calls) == len(next_writer.calls) == 1
        assert env.prepared == [env.fresh.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["none", "manual_review", "executed"])
async def test_send_cadence_only_releases_the_unchanged_automatic_draft(env, monkeypatch, race):
    project_id = uuid4()
    project = {
        "id": str(project_id),
        "product_id": str(env.product_id),
        "telegram_review_policy": "AUTOMATIC",
    }
    env.store.put("customer_acquisition_projects", str(project_id), project)
    old_snapshot = env.old_plan.model_dump()

    def allow(pid, _request):
        mandate = env.mandates.get(pid)
        return AutonomyEvaluationView(
            decision=AutonomyDecision.ALLOW, reasons=[],
            mandate_id=mandate.id, mandate_version=mandate.version,
        )

    def approve(action_id):
        plan = env.execution.get_plan(action_id)
        return env.execution._set_approved(plan.action, plan.experiment)

    async def reject_at_send(*, product_id, action_id, retry):
        if race == "manual_review":
            env.store.put("customer_acquisition_projects", str(project_id), {
                **project, "telegram_review_policy": "REQUIRE_APPROVAL",
            })
        if race == "executed":
            action = env.execution.get_action(action_id)
            resolved = action.model_copy(update={"status": DistributionActionStatus.EXECUTED})
            env.store.put("distribution_action", str(action_id), resolved.model_dump(mode="json"))
        raise TelegramPublishCadenceError("Wait before adding another comment in this channel")

    env.service._mandate_service = SimpleNamespace(evaluate=allow, get=env.mandates.get)
    env.service._telegram_execution_service = SimpleNamespace(execute=reject_at_send)
    monkeypatch.setattr(env.execution, "approve", approve)

    result = await env.service.run_once(product_id=env.product_id)
    assert result.blocked_count == 1
    assert result.error_count == 0
    assert result.executed_count == 0
    assert result.decisions[0].reasons == ["Wait before adding another comment in this channel"]
    plan = env.execution.get_plan(result.decisions[0].action_id)
    assert plan.action.status == {
        "none": DistributionActionStatus.SKIPPED,
        "manual_review": DistributionActionStatus.APPROVED,
        "executed": DistributionActionStatus.EXECUTED,
    }[race]
    assert plan.experiment.status == (
        DistributionExperimentStatus.CANCELLED if race == "none" else DistributionExperimentStatus.APPROVED
    )
    assert env.execution.get_plan(env.old_plan.action.id).model_dump() == old_snapshot


@pytest.mark.parametrize("kind", ["COMMENT", "REPLY", "STANDALONE_POST"])
def test_consumed_targets_distinguish_owner_skip_from_temporary_send_block(kind):
    from pydantic import HttpUrl

    from app.telegram_processed_targets import processed_telegram_target_keys, telegram_target_key

    store = MemoryRuntimeStateStore()
    product, identity = uuid4(), uuid4()
    executor = InMemoryDistributionExecutionService(store)
    candidate = play(product, action=kind)
    plan = seed_plan(store, candidate)
    target = "https://t.me/synthetic" if kind == "STANDALONE_POST" else "https://t.me/synthetic/123"
    action = plan.action.model_copy(update={
        "distribution_identity_id": identity, "operational_metadata": {}, "target_url": HttpUrl(target),
    })
    store.put("distribution_action", str(action.id), action.model_dump(mode="json"))
    key = telegram_target_key(kind, action.target_url)
    alias = str(action.target_url).replace("t.me/synthetic", "telegram.me/Synthetic")
    assert telegram_target_key(kind, alias) == key
    assert processed_telegram_target_keys(store, product, identity_id=identity) == {key}
    assert processed_telegram_target_keys(store, product, identity_id=uuid4()) == set()

    executor.update_customer_telegram_draft(
        action.id, expected_target_url=str(action.target_url), expected_content_text=action.content_text,
        edited_text=None,
    )
    remaining = processed_telegram_target_keys(store, product, identity_id=identity)
    assert remaining == (set() if kind == "STANDALONE_POST" else {key})

    other = seed_plan(store, play(product, action=kind))
    other_url = "https://t.me/elsewhere" if kind == "STANDALONE_POST" else "https://t.me/elsewhere/5"
    before = other.action.model_copy(update={
        "distribution_identity_id": identity, "operational_metadata": {}, "target_url": HttpUrl(other_url),
    })
    store.put("distribution_action", str(before.id), before.model_dump(mode="json"))
    executor.skip(before.id)
    assert telegram_target_key(kind, before.target_url) not in processed_telegram_target_keys(store, product)


@pytest.mark.parametrize("kind", ["COMMENT", "REPLY", "STANDALONE_POST"])
def test_concurrent_cached_auto_prepares_save_only_one_action_and_experiment(monkeypatch, kind):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    import app.action_drafting as drafting

    store = MemoryRuntimeStateStore()
    executor = InMemoryDistributionExecutionService(store)
    monkeypatch.setattr(drafting, "distribution_execution_service", executor)
    product = SimpleNamespace(
        id=uuid4(), reference_links=["https://example.test/"], model_dump=lambda **_: {"name": "Demo"},
    )
    identity = uuid4()

    def next_play():
        return play(product.id, action=kind).model_copy(update={"selected_identity_id": identity})

    url = "https://t.me/example_group" if kind == "STANDALONE_POST" else "https://t.me/example_group/22"
    opp = SimpleNamespace(url=url, metadata={}, rationale="Observed discussion")
    monkeypatch.setattr(drafting.audience_intelligence_service, "find_opportunity", lambda _: opp)
    service = drafting.DistributionActionDraftingService(publisher_access_gate=SimpleNamespace(store=store))

    async def cached_draft(**_):
        target = drafting.SelectedActionTarget(url, "Synthetic context", "native")
        draft = drafting.DistributionContentDraft(
            context_text="Synthetic context", content_text="Same cached text", rationale="On topic",
        )
        return target, draft

    monkeypatch.setattr(service, "_draft_single", cached_draft)
    committed = store.insert_snapshots
    ready = Barrier(2)

    def synchronized_insert(rows):
        ready.wait(timeout=10)
        return committed(rows)

    monkeypatch.setattr(store, "insert_snapshots", synchronized_insert)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            pool.submit(asyncio.run, service.auto_prepare(product=product, play=next_play()))
            for _ in range(2)
        ]
    successes = [r.result() for r in results if r.exception() is None]
    failures = [r.exception() for r in results if r.exception() is not None]
    assert len(successes) == len(failures) == 1
    assert isinstance(failures[0], ValueError) and "prepared concurrently" in str(failures[0])
    for namespace in ("distribution_action", "distribution_experiment", "distribution_action_basis"):
        assert len(store.list_namespace(namespace)) == 1
    assert successes[0].action.id == successes[0].experiment.action_id

    # A later eligible attempt retains the previous action intact.
    monkeypatch.setattr(store, "insert_snapshots", committed)
    executor.skip(successes[0].action.id)
    retried = asyncio.run(service.auto_prepare(product=product, play=next_play()))
    assert retried.action.id != successes[0].action.id
    assert executor.get_plan(successes[0].action.id).action.status == "SKIPPED"


@pytest.mark.asyncio
async def test_unreadable_posts_do_not_fill_the_portfolio_or_repeat_access_checks(sweep, monkeypatch):
    import app.action_drafting as drafting
    from app.customer_telegram_activity import CustomerTelegramActivityService
    from app.telegram_publisher_access import TelegramPublisherAccessGate

    store, product_id = sweep.store, sweep.product_id
    project_id, identity = uuid4(), uuid4()
    project = {
        "id": str(project_id), "product_id": str(product_id), "telegram_review_policy": "REQUIRE_APPROVAL",
        "channel_preferences": {"TELEGRAM": "AUTO"}, "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    }
    store.put("customer_acquisition_projects", str(project_id), project)
    store.put("customer_telegram_automation_authorization", str(project_id), {
        "status": "ENABLED", "allow_community_joins": False, "max_publishes_per_day": 2,
    })
    store.put("distribution_identity", str(identity), {
        "profile_config": {"customer_project_id": str(project_id), "telegram_user_id": 42},
    })
    sweep.plays.clear()
    product = growth.product_intake_service.get_product(product_id)
    product.reference_links = ["https://example.test/"]
    product.model_dump = lambda **_: {"name": "Demo"}
    monkeypatch.setattr(drafting, "distribution_execution_service", sweep.execution)
    ready = SimpleNamespace(status="READY")
    preflight = SimpleNamespace(
        check_community=AsyncMock(return_value=ready), check_target=AsyncMock(return_value=ready),
    )
    compose = AsyncMock(return_value=drafting.DistributionContentDraft(
        context_text="A question about the product", content_text="A relevant reply", rationale="On topic",
    ))
    writer = drafting.DistributionActionDraftingService(
        publisher_access_gate=TelegramPublisherAccessGate(store, preflight),
        composer=SimpleNamespace(compose=compose),
    )
    monkeypatch.setattr(sweep.service, "_drafting_service", writer)
    route = AsyncMock(wraps=growth.route_pool_draft)
    monkeypatch.setattr(growth, "route_pool_draft", route)

    def add_channel(priority, text):
        candidate = play(product_id, priority=priority).model_copy(update={"selected_identity_id": identity})
        sweep.plays.append(candidate)
        url = f"https://t.me/sample_channel_{len(sweep.plays)}"
        opp = DistributionOpportunityView(
            id=candidate.opportunity_id, icp_id=candidate.icp_id, kind="CHANNEL", platform="TELEGRAM",
            url=url, canonical_key=url, title="Example", rationale="Observed discussion", metadata={
                "native_research_status": "VERIFIED", "action_target_specific": True,
                "action_target_mode": "CHANNEL_COMMENT", "action_target_url": url + "/42",
                "community_fit_pass": True, "surface_capabilities": {"comment": "AVAILABLE"},
                "publisher_participation_preflight": {"status": "READY"},
                "recent_context": [
                    {"url": url + "/41", "message_id": 41, "text": "Older useful message"},
                    {"url": url + "/42", "message_id": 42, "text": text},
                ],
            },
        )
        sweep.opportunities[candidate.opportunity_id] = opp
        return opp

    empty = [add_channel(99, "   ") for _ in range(growth.AUTONOMOUS_PORTFOLIO_LIMIT)]
    for _ in range(2):
        result = await sweep.service.run_once(product_id=product_id)
        assert [d.outcome for d in result.decisions] == ["SKIPPED"]
        assert not (result.executed_count or result.error_count or result.failed_count)
        execution = CustomerTelegramActivityService(store).for_project(
            project_id, project, product_id, {}, None, now=datetime.now(UTC),
        ).execution
        assert (execution.state, execution.reason_code) == ("NOT_SENT", "NO_READABLE_CONTEXT")
        assert "no usable text or photo" in execution.message
    route.assert_not_awaited()
    preflight.check_community.assert_not_awaited()
    preflight.check_target.assert_not_awaited()
    compose.assert_not_awaited()
    assert not store.list_namespace("distribution_action")

    good = add_channel(60, "A question about the product")
    add_channel(50, "A different question about the product")
    single = sweep.manager.portfolio(product_id, max_items=1, include_telegram_review_drafts=True)
    assert [item.play.opportunity_id for item in single.items] == [good.id]
    assert "skipped_unreadable_telegram" not in single.model_dump()
    # Operator portfolios without the manual policy retain their previous behavior.
    assert sweep.manager.portfolio(product_id, max_items=1).items[0].play.priority_score == 99
    decision = (await sweep.service.run_once(product_id=product_id)).decisions
    assert [d.outcome for d in decision] == ["WAITING_APPROVAL"]
    assert str(sweep.execution.get_plan(decision[0].action_id).action.target_url) == good.metadata[
        "action_target_url"
    ]
    route.assert_awaited_once()
    preflight.check_target.assert_awaited_once_with(
        project_id, good.metadata["action_target_url"], "CHANNEL_COMMENT", require_latest=True,
    )
    compose.assert_awaited_once()
    assert len(store.list_namespace("distribution_action")) == 1

    # The exclusion belongs to the snapshot, never to the channel or sender.
    changed = empty[0]
    target = f"{changed.url}/43"
    changed.metadata["recent_context"].append({
        "message_id": 43, "url": target, "text": "A question about the product",
    })
    changed.metadata["action_target_url"] = target
    second = await sweep.service.run_once(product_id=product_id)
    assert [d.outcome for d in second.decisions] == ["WAITING_APPROVAL"]
    assert str(sweep.execution.get_plan(second.decisions[0].action_id).action.target_url) == target
    assert compose.await_count == 2 and preflight.check_target.await_count == 2
    assert len(store.list_namespace("distribution_action")) == 2


@pytest.mark.parametrize(("action", "media", "enabled", "expected"), [
    ("COMMENT", "MessageMediaPhoto", True, False),
    ("COMMENT", "MessageMediaPhoto", False, True),
    ("REPLY", "MessageMediaDocument", True, True),
    ("STANDALONE_POST", None, False, False),
])
def test_only_confirmed_unreadable_reply_targets_are_excluded(monkeypatch, action, media, enabled, expected):
    import app.action_drafting as drafting

    monkeypatch.setattr(drafting, "telegram_v18_enabled", lambda: enabled)
    candidate = play(uuid4(), action=action)
    url = "https://t.me/sample_telegram/42"
    meta = {
        "native_research_status": "VERIFIED", "action_target_specific": True,
        "action_target_mode": "CHANNEL_COMMENT" if action == "COMMENT" else "GROUP_REPLY",
        "action_target_url": url,
        "recent_context": [{"message_id": 42, "url": url, "text": "", "media_kind": media}],
    }
    check = drafting.ActionTargetSelector().unreadable_telegram_target
    assert check(candidate, meta) is expected
    assert not check(candidate, {**meta, "native_research_status": "UNKNOWN"})
    assert not check(candidate, {**meta, "action_target_url": url + "0"})
    assert not check(candidate, {**meta, "recent_context": []})
    latest = meta["recent_context"][0]
    assert check(candidate, {**meta, "recent_context": [{**latest, "message_id": None}]}) is expected
    for conflicting in (
        {**latest, "text": "A second version of this message"},
        {**latest, "message_id": "unknown", "url": "https://t.me/sample_telegram/43"},
        {**latest, "message_id": 41, "url": "https://t.me/another_chat/41"},
        None,
    ):
        assert not check(candidate, {**meta, "recent_context": [latest, conflicting]})
    assert not check(candidate, {**meta, "recent_context": [{**latest, "message_id": 42.2}]})
    meta["recent_context"][0]["message_id"] = 43
    assert not check(candidate, meta)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["changed", "mixed", "unknown"])
async def test_late_context_change_can_yield_only_a_manual_telegram_turn(sweep, monkeypatch, case):
    from app.action_drafting import ActionTargetSelector
    from app.telegram_message_precheck import NO_TELEGRAM_CONTEXT

    sweep.store.put("customer_acquisition_projects", str(uuid4()), {
        "product_id": str(sweep.product_id), "telegram_review_policy": "REQUIRE_APPROVAL",
    })
    first = play(sweep.product_id, priority=99)
    second = (play(sweep.product_id, platform="TIKTOK", action="ORGANIC_VIDEO")
              if case == "mixed" else sweep.fresh)
    sweep.plays[:] = [first, second]
    mandate = sweep.mandates.get(sweep.product_id)
    if case == "mixed":
        mandate = mandate.model_copy(update={
            "allowed_platforms": [DistributionPlatform.TELEGRAM, DistributionPlatform.TIKTOK],
            "allowed_actions": [DistributionActionType.COMMENT, DistributionActionType.ORGANIC_VIDEO],
        })
    url = "https://t.me/sample_telegram/42"
    opportunity = SimpleNamespace(platform="TELEGRAM", metadata={
        "native_research_status": "VERIFIED", "action_target_specific": True,
        "action_target_mode": "CHANNEL_COMMENT", "action_target_url": url,
        "recent_context": [{"message_id": 42, "url": url, "text": "A readable question before ranking"}],
    })
    sweep.opportunities[first.opportunity_id] = opportunity
    prepare = sweep.service._drafting_service.auto_prepare

    async def change_after_ranking(*, product, play):
        if play.id == first.id:
            if case == "unknown":
                # Matching text alone cannot establish that no generation was attempted.
                raise ValueError(NO_TELEGRAM_CONTEXT)
            opportunity.metadata["recent_context"][0]["text"] = ""
            ActionTargetSelector().select(play, opportunity)
        return await prepare(product=product, play=play)

    monkeypatch.setattr(sweep.service._drafting_service, "auto_prepare", change_after_ranking)
    result = await sweep.service._run_product(uuid4(), mandate)
    assert [d.outcome for d in result] == {
        "mixed": ["SKIPPED"], "changed": ["SKIPPED", "WAITING_APPROVAL"], "unknown": ["ERROR"],
    }[case]
    assert sweep.prepared == ([second.id] if case == "changed" else [])


@pytest.mark.asyncio
async def test_customer_manual_sweeps_share_pre_llm_capacity_and_replace_known_rejection(sweep, monkeypatch):
    """Consecutive sweeps use the same cap across senders, without a guessed headroom."""
    import app.action_drafting as drafting
    from app.telegram_publisher_access import TelegramPublisherAccessGate

    store, product_id = sweep.store, sweep.product_id
    project_id = uuid4()
    project = {
        "id": str(project_id), "product_id": str(product_id),
        "telegram_review_policy": "REQUIRE_APPROVAL",
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    }
    store.put("customer_acquisition_projects", str(project_id), project)
    store.put("customer_telegram_automation_authorization", str(project_id), {
        "project_id": str(project_id), "status": "ENABLED",
        "max_publishes_per_day": 2, "allow_community_joins": False,
    })
    identities = (uuid4(), uuid4())
    for identity, telegram_user in zip(identities, (42, 43), strict=True):
        store.put("distribution_identity", str(identity), {
            "id": str(identity), "status": "ACTIVE", "platform": "TELEGRAM",
            "profile_config": {"customer_project_id": str(project_id), "telegram_user_id": telegram_user},
        })

    product = growth.product_intake_service.get_product(product_id)
    product.reference_links = ["https://example.test/"]
    product.model_dump = lambda **_: {"name": "Demo"}
    monkeypatch.setattr(drafting, "distribution_execution_service", sweep.execution)
    ready = SimpleNamespace(status="READY")
    preflight = SimpleNamespace(
        check_community=AsyncMock(return_value=ready), check_target=AsyncMock(return_value=ready),
    )
    compose = AsyncMock(return_value=drafting.DistributionContentDraft(
        context_text="A question about the product", content_text="A relevant reply", rationale="On topic",
    ))
    writer = drafting.DistributionActionDraftingService(
        publisher_access_gate=TelegramPublisherAccessGate(store, preflight),
        composer=SimpleNamespace(compose=compose),
    )
    monkeypatch.setattr(sweep.service, "_drafting_service", writer)

    sweep.plays.clear()
    for n in range(3):
        candidate = play(product_id, priority=80 - n * 10).model_copy(
            update={"selected_identity_id": identities[n % 2]},
        )
        url = f"https://t.me/synthetic_capacity_{n}"
        post = url + "/42"
        sweep.plays.append(candidate)
        sweep.opportunities[candidate.opportunity_id] = DistributionOpportunityView(
            id=candidate.opportunity_id, icp_id=candidate.icp_id, kind="CHANNEL",
            platform="TELEGRAM", url=url, canonical_key=url, title="Example",
            rationale="Observed discussion", metadata={
                "native_research_status": "VERIFIED", "action_target_specific": True,
                "action_target_mode": "CHANNEL_COMMENT", "action_target_url": post,
                "community_fit_pass": True, "surface_capabilities": {"comment": "AVAILABLE"},
                "publisher_participation_preflight": {"status": "READY"},
                "recent_context": [{
                    "url": post, "message_id": 42, "text": "A question about the product",
                    "published_at": datetime.now(UTC).isoformat(),
                }],
            },
        )
    # Production persists the current plan before each sweep; this must not be
    # replaced with a mock capacity verdict in the regression.
    store.put("audience_distribution_map", str(product_id), {
        "product_id": str(product_id), "opportunity_count": 3, "top_icp_count": 3,
        "opportunities": [op.model_dump(mode="json") for op in sweep.opportunities.values()],
    })
    store.put("distribution_play_generation", str(product_id), {
        "product_id": str(product_id), "play_count": 3, "ready_count": 3, "blocked_count": 0,
        "plays": [candidate.model_dump(mode="json") for candidate in sweep.plays],
    })

    first = await sweep.service.run_once(product_id=product_id)
    second = await sweep.service.run_once(product_id=product_id)
    assert first.waiting_approval_count == second.waiting_approval_count == 1
    assert first.executed_count == second.executed_count == 0
    assert compose.await_count == 2
    plans = [sweep.execution.get_plan(run.decisions[0].action_id) for run in (first, second)]
    assert {p.action.distribution_identity_id for p in plans} == set(identities)
    assert all(p.action.status == DistributionActionStatus.PREPARED for p in plans)

    full = await sweep.service.run_once(product_id=product_id)
    assert compose.await_count == 2, "A full project must not call the text composer again"
    assert full.waiting_approval_count == 0
    assert full.executed_count == 0
    assert len(store.list_namespace("distribution_action")) == 2
    assert all(sweep.execution.get_plan(p.action.id) == p for p in plans)

    # The explicit live variants endpoint goes through the same slot check,
    # even when a second identity or an explicit project ID is provided.
    from app.telegram_draft_capacity import TelegramDraftCapacityError

    with pytest.raises(TelegramDraftCapacityError):
        await writer.auto_prepare_variants(
            product=product, play=sweep.plays[2], project_id=project_id,
        )
    assert compose.await_count == 2

    # An explicit known rejection frees one project slot, not one account slot.
    sweep.execution.update_customer_telegram_draft(
        plans[0].action.id,
        expected_target_url=str(plans[0].action.target_url),
        expected_content_text=plans[0].action.content_text,
        edited_text=None,
    )
    replacement = await sweep.service.run_once(product_id=product_id)
    assert replacement.waiting_approval_count == 1 and replacement.executed_count == 0
    assert compose.await_count == 3
    assert str(sweep.execution.get_plan(replacement.decisions[0].action_id).action.target_url) == (
        sweep.opportunities[sweep.plays[2].opportunity_id].metadata["action_target_url"]
    )
    assert sweep.execution.get_plan(plans[0].action.id).action.status == DistributionActionStatus.SKIPPED
    assert sweep.execution.get_plan(plans[1].action.id) == plans[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,may_replace", [("FULL", True), ("UNKNOWN", False), ("BUSY", False)])
async def test_capacity_refusal_allows_only_verified_replacement_when_full(
    env, monkeypatch, reason, may_replace,
):
    """Routing regression: a full quota is different from an uncertain or busy gate."""
    from app.telegram_draft_capacity import TelegramDraftCapacityError

    project = uuid4()
    env.store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(env.product_id),
        "telegram_review_policy": "REQUIRE_APPROVAL",
    })
    new_target = env.fresh
    unrelated = play(env.product_id)
    replacement = play(env.product_id, env.old.opportunity_id, action="STANDALONE_POST")
    # Existing replacement verification owns the predecessor; isolate this
    # sweep-control test from its independently tested storage logic.
    monkeypatch.setattr(
        growth, "ready_group_replacements", lambda *args: {replacement.opportunity_id: replacement.id},
    )
    scope = object()
    monkeypatch.setattr(growth, "group_review_candidate", lambda *args: scope)
    monkeypatch.setattr(
        env.manager, "portfolio", lambda *args, **kwargs: SimpleNamespace(
            items=[SimpleNamespace(play=p) for p in (new_target, unrelated, replacement)],
        ),
    )
    refuse = AsyncMock(side_effect=TelegramDraftCapacityError(reason))
    prepare = AsyncMock(side_effect=lambda **kwargs: seed_plan(env.store, replacement))
    monkeypatch.setattr(env.service._drafting_service, "auto_prepare", refuse)
    monkeypatch.setattr(
        env.service._drafting_service, "prepare_telegram_group_review", prepare, raising=False,
    )

    result = await env.service.run_once(product_id=env.product_id)

    # No attempt at an unrelated new draft once the project-wide gate refused.
    refuse.assert_awaited_once()
    assert refuse.await_args.kwargs["play"].id == new_target.id
    assert result.decisions[0].play_id == new_target.id
    assert result.decisions[0].outcome == "SKIPPED"
    assert "TELEGRAM_DRAFT_CAPACITY" in result.decisions[0].reasons
    assert result.executed_count == result.error_count == 0
    if may_replace:
        prepare.assert_awaited_once()
        assert prepare.await_args.kwargs["play"].id == replacement.id
        assert prepare.await_args.kwargs["scope"] is scope
        assert [d.outcome for d in result.decisions] == ["SKIPPED", "WAITING_APPROVAL"]
    else:
        prepare.assert_not_awaited()
        assert [d.outcome for d in result.decisions] == ["SKIPPED"]
