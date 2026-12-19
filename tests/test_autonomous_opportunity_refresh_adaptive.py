from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.autonomous_opportunity_refresh import (
    DISTRIBUTION_LEARNING_NAMESPACE,
    AutonomousOpportunityRefreshService,
)
from app.autonomy_schemas import GrowthMandateStatus, GrowthMandateView
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE
from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult


class AdaptiveAudienceService:
    def __init__(self) -> None:
        self.discover_calls = 0
        self.adaptive_calls: list[list[str]] = []
        self.opportunities: dict[str, object] = {}
        self.live = lambda: []
        self.native_attempted = False
        self.pending_native_hint = None

    def snapshot(self, product_id, hint=None):
        items = [
            DistributionOpportunityView(
                id=uuid4(), icp_id=uuid4(), platform="TELEGRAM", kind="CHANNEL",
                canonical_key=item.url, title=item.url, metadata={
                    "audience_decision": "CONFIRMED", "native_research_status": "VERIFIED",
                    "action_target_mode": "CHANNEL_COMMENT", "action_target_url": item.url,
                    "action_target_specific": True, "surface_capabilities": {"comment": "AVAILABLE"},
                },
            )
            for item in self.live()
        ]
        return AudienceDistributionMapView(
            product_id=product_id, top_icp_count=1, opportunity_count=len(items), opportunities=items,
            diagnostics={"telegram_discovery": {"native_hypothesis_attempted": hint}},
        )

    async def discover(self, product, icps):
        self.discover_calls += 1
        return self.snapshot(product.id, self.pending_native_hint)

    async def discover_with_hints(
        self,
        product,
        icps,
        *,
        telegram_hints,
        merge_existing=True,
    ):
        self.adaptive_calls.append(list(telegram_hints))
        return self.snapshot(product.id, telegram_hints[0] if self.native_attempted else None)

    def find_opportunity(self, opportunity_id):
        key = str(opportunity_id)
        if key not in self.opportunities:
            raise KeyError(key)
        return self.opportunities[key]


def _mandate(product_id) -> GrowthMandateView:
    now = datetime.now(UTC)
    return GrowthMandateView(
        id=uuid4(),
        product_id=product_id,
        version=1,
        status=GrowthMandateStatus.ACTIVE,
        total_budget_cap=100,
        target_max_cac=10,
        max_autonomous_spend_per_experiment=0,
        max_autonomous_spend_per_day=0,
        max_concurrent_running_experiments=1,
        allowed_platforms=[DistributionPlatform.TELEGRAM],
        allowed_actions=[DistributionActionType.COMMENT],
        autonomous_prepare=True,
        autonomous_approve=True,
        autonomous_paid_activation=False,
        approval_threshold=0,
        created_at=now,
        updated_at=now,
    )


def _icps(product_id):
    return SimpleNamespace(
        product_id=product_id,
        icps=[
            SimpleNamespace(
                title="People exploring a niche",
                description="People who want trusted guidance and peer experience",
                pain="hard to know where to start safely",
                desired_outcome="find a useful and welcoming community",
                trigger="ready to ask questions",
                alternatives=["peer education", "topic meetups", "expert advice"],
            )
        ],
    )


def _product(product_id):
    return SimpleNamespace(
        id=product_id,
        name="Example",
        problem_or_desire="help people find trusted guidance",
        value_proposition="useful guidance from relevant communities",
        known_audience=["first-time users", "curious learners"],
    )


@pytest.fixture
def adaptive_refresh(monkeypatch):
    store = MemoryRuntimeStateStore()
    product_id = uuid4()
    project_id = uuid4()
    mandate = _mandate(product_id)
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(product_id),
        mandate.model_dump(mode="json"),
    )
    store.put(
        CUSTOMER_PROJECT_NAMESPACE,
        str(project_id),
        {"id": str(project_id), "product_id": str(product_id)},
    )
    audience = AdaptiveAudienceService()
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)

    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.product_intake_service.get_product",
        lambda _: _product(product_id),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.icp_service.get",
        lambda _: _icps(product_id),
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_control_plane_service.list_identities",
        lambda: [],
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_control_plane_service.list_policies",
        lambda: [],
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_control_plane_service.list_campaign_slots",
        lambda: [],
    )
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_play_service.generate",
        lambda *args, **kwargs: SimpleNamespace(play_count=8, ready_count=5),
    )

    audience.identity_id = uuid4()
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_play_service.plan",
        lambda product, distribution, **kwargs: [
            SimpleNamespace(status="READY", action_type=DistributionActionType.COMMENT,
                            opportunity_id=item.id, selected_identity_id=audience.identity_id)
            for item in distribution.opportunities
        ],
    )
    store.put("customer_telegram_connection", str(project_id), {"status": "ACTIVE", "telegram_user_id": 41})
    return service, audience, project_id, product_id


@pytest.mark.asyncio
@pytest.mark.parametrize("vanished", [False, True])
async def test_refresh_counts_current_ready_separately_from_all_observed(
    monkeypatch, adaptive_refresh, vanished,
):
    service, audience, _, _ = adaptive_refresh
    audience.prospect_telegram = AsyncMock()
    targets = ("alpha", "bravo", "charlie", "delta", "echoo", "foxtrot")
    calls = []

    def live(_project):
        round_number = len(audience.adaptive_calls)
        start = 2 * round_number if vanished else 0
        return [SimpleNamespace(status="ACTIVE", freshness="FRESH", platform="TELEGRAM", kind="COMMENT",
                                url=f"https://t.me/{name}/1") for name in targets[start:2 + 2 * round_number]]

    async def inspect(_project, url, mode):
        calls.append(url)
        return TelegramOpportunityPreflightResult(status="NO_DISCUSSION" if "bravo" in url else "READY")

    monkeypatch.setattr("app.autonomous_opportunity_refresh.customer_live_opportunity_service.list_for_project",
                        live)
    monkeypatch.setattr(service, "_preflight_target", inspect)

    audience.live = lambda: live(None)
    result = await service.run_once(interval_seconds=21600, prospect_telegram=True)

    assert result[0]["status"] == "REFRESHED"
    assert result[0]["telegram_preflight_ready"] == 5
    assert result[0]["adaptive_discovery_rounds"] == 3
    expected_stop = "ROUND_BUDGET_EXHAUSTED" if vanished else "TARGET_READY_REACHED"
    assert result[0]["adaptive_stop_reason"] == expected_stop
    assert result[0]["telegram_preflight_current_ready"] == (2 if vanished else 5)
    assert len(set(calls)) == len(calls) == 6
    assert result[0]["adaptive_hypothesis_count"] == 0  # No native query was issued by the test source.
    assert result[0]["adaptive_proposed_hypothesis_count"] > 0
    assert audience.discover_calls == 1
    assert len(audience.adaptive_calls) == 2
    assert audience.adaptive_calls[0] != audience.adaptive_calls[1]
    audience.prospect_telegram.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scheduled,forced,scoped,failure,expected_calls",
    [(True, False, False, False, 1), (True, False, False, True, 1),
     (False, False, False, False, 0), (True, True, False, False, 0), (True, False, True, False, 0)],
)
async def test_initial_ready_pool_stays_available_after_optional_prospecting(
    monkeypatch, adaptive_refresh, scheduled, forced, scoped, failure, expected_calls,
):
    service, audience, _, product_id = adaptive_refresh
    channels = ("alpha", "bravo", "charlie", "delta", "echoo")
    targets = [SimpleNamespace(status="ACTIVE", freshness="FRESH", platform="TELEGRAM", kind="COMMENT",
                               url=f"https://t.me/{name}/1") for name in channels]
    monkeypatch.setattr("app.autonomous_opportunity_refresh.customer_live_opportunity_service.list_for_project",
                        lambda _: targets)
    monkeypatch.setattr(service, "_preflight_target", AsyncMock(
        return_value=TelegramOpportunityPreflightResult(status="READY"),
    ))
    audience.live = lambda: targets
    audience.pending_native_hint = "peer education"
    error = RuntimeError("prospect unavailable") if failure else None
    audience.prospect_telegram = AsyncMock(side_effect=error)

    result, = await service.run_once(
        product_id=product_id if scoped else None, force=forced, prospect_telegram=scheduled,
    )

    assert result["status"] == "REFRESHED" and result["play_count"] == 8
    assert result["telegram_preflight_current_ready"] == result["telegram_preflight_ready"] == 5
    assert result["adaptive_stop_reason"] == "TARGET_READY_REACHED"
    assert result["adaptive_discovery_rounds"] == 1
    assert result["adaptive_hypothesis_count"] == 1
    assert result["adaptive_proposed_hypothesis_count"] == 0
    assert not audience.adaptive_calls and audience.prospect_telegram.await_count == expected_calls


@pytest.mark.asyncio
async def test_processed_posts_cannot_fill_five_draftable_slots(monkeypatch, adaptive_refresh):
    service, audience, _, product_id = adaptive_refresh
    store = service._store
    channels = ("alpha", "bravo", "charlie", "delta", "echoo")
    targets = [SimpleNamespace(status="ACTIVE", freshness="FRESH", platform="TELEGRAM", kind="COMMENT",
                               url=f"https://t.me/{name}/1") for name in channels]
    for i, item in enumerate(targets):
        action_id, experiment_id = str(uuid4()), str(uuid4())
        store.put("distribution_experiment", experiment_id,
                  {"id": experiment_id, "product_id": str(product_id), "action_id": action_id})
        store.put("distribution_action", action_id, {
            "id": action_id, "platform": "TELEGRAM", "action_type": "COMMENT",
            "status": "PREPARED" if i % 2 else "EXECUTED", "target_url": item.url,
            "distribution_identity_id": str(audience.identity_id),
        })
    audience.live = lambda: targets
    audience.native_attempted = True
    monkeypatch.setattr("app.autonomous_opportunity_refresh.customer_live_opportunity_service.list_for_project",
                        lambda _: targets)
    monkeypatch.setattr(service, "_preflight_target", AsyncMock(
        return_value=TelegramOpportunityPreflightResult(status="READY"),
    ))

    result, = await service.run_once(interval_seconds=21600, prospect_telegram=True)

    assert result["telegram_preflight_current_ready"] == 5
    assert result["telegram_draftable_target_count"] == 0
    assert result["adaptive_stop_reason"] == "ROUND_BUDGET_EXHAUSTED"
    assert result["adaptive_hypothesis_count"] == 2 < result["adaptive_proposed_hypothesis_count"]


@pytest.mark.asyncio
async def test_completed_refresh_preserves_actual_search_before_cooldown_and_only_linked_drafts(
    monkeypatch, adaptive_refresh,
):
    from app.autonomous_opportunity_refresh import AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE
    from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
    from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue

    service, audience, project_id, product_id = adaptive_refresh
    store = service._store
    play = SimpleNamespace(
        id=uuid4(), product_id=product_id, platform="TELEGRAM", action_type="COMMENT",
    )
    saved_snapshot = audience.snapshot
    targets = [SimpleNamespace(status="ACTIVE", freshness="FRESH", platform="TELEGRAM", kind="COMMENT",
                               url="https://t.me/example/7")]
    audience.live = lambda: targets
    monkeypatch.setattr("app.autonomous_opportunity_refresh.customer_live_opportunity_service.list_for_project",
                        lambda _: targets)
    monkeypatch.setattr(service, "_preflight_target", AsyncMock(
        return_value=TelegramOpportunityPreflightResult(status="READY"),
    ))
    monkeypatch.setattr("app.autonomous_opportunity_refresh.distribution_play_service.generate",
                        lambda *a, **kw: SimpleNamespace(play_count=1, ready_count=1, plays=[play]))

    def snapshot(product, hint=None):
        # Neither a different product nor a supplemental pass belongs in the main result.
        TelegramDiscoveryStageQueue(store, uuid4()).start()
        TelegramDiscoveryStageQueue(store, product, supplemental=True).start()
        queue = TelegramDiscoveryStageQueue(store, product)
        queue.mark("registry", "COMPLETED", reason="PEER_INSPECTION_COMPLETED")
        if audience.adaptive_calls:
            queue.mark("native", "DEFERRED_COOLDOWN", reason="NATIVE_QUERY_ALREADY_ATTEMPTED")
        else:
            queue.mark("native", "NO_FIT", reason="NO_FIT_MATCH", query="book clubs",
                       source="TELETHON_NATIVE",
                       inspection={"inspected_count": 3, "unseen_count": 2, "inspection_partial": False})
        queue.mark("catalog", "SKIPPED_DISABLED", reason="DISABLED")
        queue.mark("paid", "NOT_APPLICABLE", reason="NOT_APPLICABLE")
        return saved_snapshot(product, hint)

    monkeypatch.setattr(audience, "snapshot", snapshot)
    result, = await service.run_once()
    assert result["status"] == "REFRESHED"
    discovery = CustomerTelegramDiscoveryService(store)
    view = discovery.for_project(project_id)
    assert view.stages[1].status == "DEFERRED_COOLDOWN"
    search = view.latest_search
    assert len(search.rounds) == 3
    native = search.rounds[0].stages[1]
    assert native.search_query == "book clubs"
    assert (native.inspected_count, native.unseen_count, native.inspection_partial) == (3, 2, False)
    assert search.rounds[1].stages[1].inspected_count is None
    assert search.draftable_targets == 1
    assert search.drafts_prepared is None

    def prepare(original_play, owner=product_id):
        action_id = str(uuid4())
        store.put("distribution_experiment", str(uuid4()), {
            "product_id": str(owner), "distribution_play_id": str(play.id), "action_id": action_id,
        })
        store.put("distribution_action_basis", action_id, {
            "product_id": str(owner), "action_id": action_id, "prepared_at": datetime.now(UTC).isoformat(),
            "approach": {"play_id": str(original_play)},
        })

    prepare(uuid4())  # An old action rebound to this plan is not a new draft.
    prepare(play.id, owner=uuid4())
    assert discovery.for_project(project_id).latest_search.drafts_prepared is None
    prepare(play.id)
    saved = store.get(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id))
    # An independent source check cannot orphan the previous completed search.
    TelegramDiscoveryStageQueue(store, product_id).start()
    payload = discovery.for_project(project_id)
    assert payload.latest_search.drafts_prepared == 1
    assert payload.latest_search.rounds == search.rounds
    assert str(play.id) not in payload.model_dump_json()
    assert all(key not in payload.model_dump_json() for key in saved["telegram_round_ids"])
    # A later scheduled refresh may consist entirely of cooldowns. A retained
    # query survives independently, never as a candidate of that new search.
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id),
              {**saved, "telegram_round_ids": saved["telegram_round_ids"][1:]})
    later = discovery.for_project(project_id)
    assert later.last_telegram_query.stages == [native]
    assert all(not item.stages[1].search_query for item in later.latest_search.rounds)
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id),
              {**saved, "telegram_preflight_project_id": str(uuid4())})
    scoped = discovery.for_project(project_id)
    assert scoped.last_telegram_query is None
    foreign = scoped.latest_search
    assert not foreign.rounds and foreign.draftable_targets is None and foreign.drafts_prepared is None


def test_positive_growth_learning_becomes_next_discovery_hypothesis() -> None:
    store = MemoryRuntimeStateStore()
    product_id = uuid4()
    opportunity_id = uuid4()
    audience = AdaptiveAudienceService()
    audience.opportunities[str(opportunity_id)] = SimpleNamespace(
        title="Trusted peer education",
        metadata={
            "research_signals": {
                "matched_terms": ["education", "beginners", "questions"],
            },
            "recent_context": [
                {"matched_terms": ["consent", "boundaries", "advice"]},
            ],
        },
    )
    store.put(
        DISTRIBUTION_LEARNING_NAMESPACE,
        str(uuid4()),
        {
            "product_id": str(product_id),
            "platform": "TELEGRAM",
            "opportunity_id": str(opportunity_id),
            "action": "SCALE",
            "paid_users": 3,
            "replies": 4,
            "removals": 0,
            "created_at": datetime.now(UTC).isoformat(),
        },
    )
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)

    hints = service._learning_hints(product_id)

    joined = " | ".join(hints).lower()
    assert "education beginners questions" in joined
    assert "consent boundaries advice" in joined
    assert "trusted peer education" not in joined


@pytest.mark.parametrize("scope,expected", [("same", 0), ("other_account", 5), ("other_project", 5)])
def test_draftable_count_reserves_pending_group_reviews_across_regenerated_ids(
    monkeypatch, adaptive_refresh, scope, expected,
):
    service, audience, project_id, product_id = adaptive_refresh
    store = service._store
    review_project = str(uuid4() if scope == "other_project" else project_id)
    review_account = 99 if scope == "other_account" else 41
    identity = SimpleNamespace(
        id=audience.identity_id,
        profile_config={"customer_project_id": str(project_id), "telegram_user_id": 41},
    )
    current, ready = [], {}
    for i, handle in enumerate(("alpha", "bravo", "charlie", "delta", "echoo")):
        approved = i % 2 == 1
        url = f"https://t.me/{handle}"
        old_id, exp_id, action_id = (str(uuid4()) for _ in range(3))
        store.put("distribution_experiment", exp_id, {
            "id": exp_id, "action_id": action_id, "product_id": str(product_id),
            "opportunity_id": old_id, "status": "APPROVED" if approved else "DRAFT",
        })
        store.put("distribution_action", action_id, {
            "id": action_id, "experiment_id": exp_id, "opportunity_id": old_id, "platform": "TELEGRAM",
            "action_type": "STANDALONE_POST", "status": "APPROVED" if approved else "PREPARED",
            "distribution_identity_id": None,
            "target_url": f"https://telegram.me/{handle.upper()}/",
            "operational_metadata": {
                "telegram_group_review_only": not approved, "customer_project_id": review_project,
                "telegram_group_review_previous_play": str(uuid4()) if approved else None,
                "telegram_draft_account_id": review_account,
            },
        })
        current.append(DistributionOpportunityView(
            id=uuid4(), icp_id=uuid4(), platform="TELEGRAM", kind="GROUP", canonical_key=url, title=handle,
            url=url, metadata={
                "audience_decision": "CONFIRMED", "native_research_status": "VERIFIED",
                "action_target_mode": "STANDALONE_POST", "action_target_url": url,
            },
        ))
        key = service._preflight_key(url, "STANDALONE_POST")
        ready[key] = TelegramOpportunityPreflightResult(status="READY")

    distribution = AudienceDistributionMapView(
        product_id=product_id, top_icp_count=1, opportunity_count=5, opportunities=current,
    )
    standalone = DistributionActionType.STANDALONE_POST
    mandate = _mandate(product_id).model_copy(update={"allowed_actions": [standalone]})
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_play_service.plan",
        lambda product, distribution, **inputs: [
            SimpleNamespace(status="READY", action_type=standalone, opportunity_id=opportunity.id,
                            selected_identity_id=identity.id)
            for opportunity in distribution.opportunities
        ],
    )
    assert service._draftable_count(
        _product(product_id), mandate, distribution, SimpleNamespace(current=ready),
        {"identities": [identity]},
    ) == expected


@pytest.mark.parametrize(("action", "paid"), [("CONTINUE", None), ("SCALE", 5), ("STOP", None)])
def test_placement_decisions_alone_do_not_bias_discovery(action, paid):
    store = MemoryRuntimeStateStore()
    product_id, opportunity_id = uuid4(), str(uuid4())
    audience = AdaptiveAudienceService()
    audience.opportunities[opportunity_id] = SimpleNamespace(
        title="Independent discussion",
        metadata={"research_signals": {"matched_terms": ["urban", "gardening"]}},
    )
    row = {
        "product_id": str(product_id), "platform": "TELEGRAM", "opportunity_id": opportunity_id,
        "action_type": "COMMENT", "action": action, "paid_users": paid,
    }
    store.put(DISTRIBUTION_LEARNING_NAMESPACE, "prior", row)
    service = AutonomousOpportunityRefreshService(store=store, audience_service=audience)
    assert service._learning_hints(product_id) == []
    store.put(DISTRIBUTION_LEARNING_NAMESPACE, "reply", dict(row, action="CONTINUE", replies=1))
    assert service._learning_hints(product_id) == ["urban gardening"]
    store.put(DISTRIBUTION_LEARNING_NAMESPACE, "removed", dict(row, removals=1))
    assert service._learning_hints(product_id) == []
