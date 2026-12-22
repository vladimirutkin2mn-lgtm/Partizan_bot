from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.autonomous_opportunity_refresh import (
    DISTRIBUTION_LEARNING_NAMESPACE,
    AutonomousOpportunityRefreshService,
    _RefreshPreflight,
)
from app.autonomy_schemas import GrowthMandateStatus, GrowthMandateView
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE
from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_target_selection import TelegramTargetSelection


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
    selection = result[0]["telegram_target_selection"]
    assert selection["total"] == 6 and not selection["partial"]
    reasons = {row["handle"]: row["reason"] for row in selection["targets"]}
    assert reasons == {
        name: "NO_DISCUSSION" if name == "bravo" else "NOT_IN_PLAN" if vanished and i < 4 else "ELIGIBLE"
        for i, name in enumerate(targets)
    }
    assert all(row["duplicates"] == 0 for row in selection["targets"])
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
@pytest.mark.parametrize("scheduled,forced,scoped,calls", [
    (True, False, False, 1), (False, False, False, 0), (True, True, False, 0), (True, False, True, 0),
])
async def test_no_new_hypotheses_still_allows_one_scheduled_free_search(
    monkeypatch, adaptive_refresh, scheduled, forced, scoped, calls,
):
    service, audience, _, product_id = adaptive_refresh
    monkeypatch.setattr(service, "_adaptive_discovery_hints", lambda **_: [])
    audience.prospect_telegram = AsyncMock()
    result, = await service.run_once(
        product_id=product_id if scoped else None, force=forced, prospect_telegram=scheduled,
    )
    assert result["status"] == "REFRESHED"
    assert result["adaptive_stop_reason"] == "NO_NEW_HYPOTHESES"
    assert result["telegram_draftable_target_count"] == result["adaptive_hypothesis_count"] == 0
    assert not audience.adaptive_calls and audience.prospect_telegram.await_count == calls


@pytest.mark.asyncio
async def test_generic_alternatives_cannot_displace_fifth_valid_hint(monkeypatch, adaptive_refresh):
    service, audience, _, _ = adaptive_refresh
    audience.native_attempted = True
    hints = ["Рекомендации других подписчиков", "Word of mouth", "Ручной поиск каналов",
             "https://example.com", "книжные встречи"]
    monkeypatch.setattr(service, "_adaptive_discovery_hints", lambda **kw: (
        hints if kw["round_number"] == 2 else []
    ))
    result, = await service.run_once(prospect_telegram=True)
    assert result["status"] == "REFRESHED"
    assert audience.adaptive_calls == [["книжные встречи"]]
    assert result["adaptive_hypothesis_count"] == result["adaptive_proposed_hypothesis_count"] == 1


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
    assert {row["handle"]: row["reason"] for row in result["telegram_target_selection"]["targets"]} == {
        name: "PENDING" if i % 2 else "PROCESSED" for i, name in enumerate(channels)
    }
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
        store.put_if_absent("telegram_community_registry", "example", {
            "product_id": str(product_id), "first_seen_at": datetime.now(UTC).isoformat(),
            "native_snapshot": {"telegram_entity_id": 42, "handle": "example",
                                "native_research_status": "VERIFIED"},
        })
        result = saved_snapshot(product, hint)
        result.opportunities[0].metadata["telegram_entity_id"] = 42
        return result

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
    assert search.new_comment_channels.count == 1
    assert search.new_comment_channels.since == search.started_at
    assert len(result["telegram_channel_window"]["channels"]) == 1
    assert search.target_selection.model_dump() == {
        "draftable_channels": 1, "draftable_groups": 0,
        "total": 1, "partial": False, "targets": [
            {"handle": "example", "mode": "CHANNEL_COMMENT", "access": "READY",
             "reason": "ELIGIBLE", "duplicates": 0},
        ],
    }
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
    counts = {"attempted": 2, "joined_and_ready": 1, "already_ready": 0, "blocked": 1}
    for report in ({**counts, "blocked": 2}, {**counts, "provider": "private"}, counts):
        store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id),
                  {**saved, "telegram_group_membership": report})
        assert discovery.for_project(project_id).latest_search.membership == (
            counts if report == counts else None
        )
    TelegramDiscoveryStageQueue(store, product_id).start()
    payload = discovery.for_project(project_id)
    assert payload.latest_search.drafts_prepared == 1
    assert payload.latest_search.rounds == search.rounds
    assert payload.latest_search.target_selection == search.target_selection
    monkeypatch.setattr(audience, "discover", AsyncMock(side_effect=RuntimeError("private error")))
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id),
              {**saved, "next_attempt_at": datetime.now(UTC).isoformat()})
    failed, = await service.run_once(product_id=product_id)
    assert failed["status"] == "FAILED"
    assert discovery.for_project(project_id).latest_search.target_selection == search.target_selection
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
    assert foreign.target_selection is None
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
    preflight = _RefreshPreflight(current=ready)
    assert service._draftable_count(
        _product(product_id), mandate, distribution, preflight,
        {"identities": [identity]},
    ) == expected
    assert preflight.selection.total == 5
    assert preflight.selection.draftable_channels == 0
    assert preflight.selection.draftable_groups == expected
    mixed = mandate.model_copy(update={"allowed_actions": [standalone, DistributionActionType.COMMENT]})
    assert preflight.surface_gaps(mixed) == (("CHANNEL",) if expected else ("CHANNEL", "GROUP"))
    reason = "PENDING" if scope == "same" else "ELIGIBLE"
    assert {row.reason for row in preflight.selection.targets} == {reason}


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


def test_selection_follows_one_plan_across_duplicate_and_unverified_targets(monkeypatch, adaptive_refresh):
    service, audience, _, product_id = adaptive_refresh
    preflight = _RefreshPreflight()
    mode = "CHANNEL_COMMENT"
    urls = [
        "https://t.me/oldname/47", "https://telegram.me/Example/47", "https://t.me/example/47",
        "https://t.me/denied/47", "https://t.me/unclear/47", "https://t.me/noplan/47",
        "https://t.me/policy/47", "https://t.me/unchecked/47", "https://t.me/+private",
    ]
    audience.live = lambda: [SimpleNamespace(url=url) for url in urls]
    distribution = audience.snapshot(product_id)
    items = distribution.opportunities
    for i, item in enumerate(items):
        if i < 3:
            item.metadata["telegram_entity_id"] = 987654321  # A changed name and multiple audience segments.
        if i == 4:
            item.metadata["audience_decision"] = "UNKNOWN"
        if i == 8:
            item.metadata["action_target_mode"] = "private"
        if i < 7:
            key = service._preflight_key(urls[i], mode)
            preflight.current[key] = TelegramOpportunityPreflightResult(
                status="NO_WRITE_ACCESS" if i == 3 else "READY",
            )

    def play(index, action=DistributionActionType.COMMENT, **extra):
        return SimpleNamespace(
            opportunity_id=items[index].id, action_type=action, selected_identity_id=audience.identity_id,
            status="BLOCKED" if extra else "READY", **extra,
        )

    calls = []

    def plan(product, current, **kwargs):
        calls.append([row.id for row in current.opportunities])
        return [
            play(0, blockers=["private"]), play(1), play(2), play(5, DistributionActionType.PAID_CAMPAIGN),
            play(6, community_policy_required=True, blockers=["private"]),
        ]

    monkeypatch.setattr("app.autonomous_opportunity_refresh.distribution_play_service.plan", plan)
    assert service._draftable_count(
        _product(product_id), _mandate(product_id), distribution, preflight, {"identities": []},
    ) == 1
    assert calls == [[items[i].id for i in (0, 1, 2, 5, 6)]]
    selection = preflight.selection
    assert selection.total == 7
    assert (selection.draftable_channels, selection.draftable_groups) == (1, 0)
    assert preflight.eligible_channel_peers == {987654321}
    assert {row.handle: row.reason for row in selection.targets} == {
        "example": "ELIGIBLE", "denied": "NO_WRITE_ACCESS", "unclear": "AUDIENCE_UNCONFIRMED",
        "noplan": "NOT_IN_PLAN", "policy": "POLICY_BLOCKED", "unchecked": "TARGET_UNVERIFIED",
        None: "TARGET_UNVERIFIED",
    }
    assert selection.targets[0].duplicates == 2
    assert not any(text in selection.model_dump_json() for text in (
        "private", "987654321", str(audience.identity_id), "https://", "oldname",
    ))


def test_selection_uses_only_public_labels_and_explicit_access_statuses(adaptive_refresh):
    service, _, _, product_id = adaptive_refresh
    preflight = _RefreshPreflight()
    for url, status in (
        ("https://t.me/joinchat/private", "JOIN_REQUIRED"),
        ("https://t.me/c/123456/89", "PRECHECK_FAILED"),
        ("https://t.me/groupname/7?start=private", "private"),
        ("https://private@t.me/groupname/8", "NO_DISCUSSION"),
        ("https://t.me/+private", "NO_WRITE_ACCESS"),
    ):
        check = service._preflight_key(url, "GROUP_REPLY")
        preflight.checked[check] = TelegramOpportunityPreflightResult(
            status=status, handle="private", linked_chat_id=123456, post_id=987654, reason="private",
        ), "private"
    assert service._draftable_count(
        _product(product_id), _mandate(product_id), SimpleNamespace(opportunities=[]), preflight, {},
    ) == 0
    selection = preflight.selection
    assert {row.reason for row in selection.targets} == {
        "JOIN_REQUIRED", "PRECHECK_FAILED", "ACCESS_UNVERIFIED", "NO_DISCUSSION", "NO_WRITE_ACCESS",
    }
    assert all(row.handle is None for row in selection.targets)
    assert not any(text in selection.model_dump_json() for text in ("private", "123456", "987654", "https://"))


def test_selection_display_limit_cannot_cap_the_draftable_count(adaptive_refresh):
    service, audience, _, product_id = adaptive_refresh
    urls = [f"https://t.me/example/{i + 1}" for i in range(51)]
    audience.live = lambda: [SimpleNamespace(url=url) for url in urls]
    preflight = _RefreshPreflight(current={
        service._preflight_key(url, "CHANNEL_COMMENT"): TelegramOpportunityPreflightResult(status="READY")
        for url in urls
    })
    count = service._draftable_count(
        _product(product_id), _mandate(product_id), audience.snapshot(product_id),
        preflight, {"identities": []},
    )
    saved = preflight.selection.model_dump(mode="json")
    assert count == saved["total"] == 51 and saved["partial"] and len(saved["targets"]) == 50
    assert saved["draftable_channels"] == 51 and saved["draftable_groups"] == 0
    assert TelegramTargetSelection.from_saved(saved, count) == preflight.selection
    legacy = {key: value for key, value in saved.items() if not key.startswith("draftable_")}
    assert TelegramTargetSelection.from_saved(legacy, count).draftable_groups is None
    for overrides in (
        {"partial": False}, {"total": True}, {"targets": saved["targets"][1:]},
        {"draftable_channels": 52}, {"draftable_groups": None},
        {"draftable_channels": 49, "draftable_groups": 2},
    ):
        assert TelegramTargetSelection.from_saved({**saved, **overrides}, count) is None
    saved["targets"][0]["reason"] = "untrusted diagnostic"
    assert TelegramTargetSelection.from_saved(saved, count) is None


@pytest.mark.parametrize("latest", ["STANDALONE_POST", "GROUP_REPLY"])
def test_superseded_group_check_does_not_create_a_second_conversation(adaptive_refresh, latest):
    service, audience, _, product_id = adaptive_refresh
    preflight = _RefreshPreflight()
    url = "https://t.me/fixture_group"
    current = url if latest == "STANDALONE_POST" else f"{url}/43"
    earlier = "GROUP_REPLY" if latest == "STANDALONE_POST" else "STANDALONE_POST"
    audience.live = lambda: [SimpleNamespace(url=url)]
    distribution = audience.snapshot(product_id)
    [original] = distribution.opportunities
    item = DistributionOpportunityView.model_validate({
        **original.model_dump(), "kind": "GROUP", "url": url,
    })
    distribution.opportunities = [item]
    item.metadata.update(action_target_url=current, action_target_mode=latest)
    preflight.group_evidence[item.id] = ("NO_CUE" if latest == "STANDALONE_POST" else "REPLY_QUESTION", 43)
    for mode, target in (
        (earlier, f"{url}/42" if earlier == "GROUP_REPLY" else url),
        (latest, current), ("GROUP_REPLY", "https://t.me/another_group/8"),
    ):
        key = service._preflight_key(target, mode)
        result = TelegramOpportunityPreflightResult(status="NO_WRITE_ACCESS")
        preflight.checked[key] = result, "checked"
        if mode == latest and target == current:
            preflight.current[key] = result
    assert not service._draftable_count(
        _product(product_id), _mandate(product_id), distribution, preflight, {},
    )
    assert len(preflight.checked) == 3 and preflight.selection.total == 2
    assert {row.handle: row.mode for row in preflight.selection.targets} == {
        "fixture_group": latest, "another_group": "GROUP_REPLY",
    }


async def test_failed_checks_keep_their_own_reason_after_the_native_surface_disappears(
    monkeypatch, adaptive_refresh,
):
    from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService

    service, audience, project_id, _ = adaptive_refresh
    reasons = {
        "alpha": "ChannelPrivateError", "bravo": "FloodWaitError", "charlie": "TARGET_NOT_FOUND",
        "delta": None, "echoo": None,
    }
    audience.live = lambda: [SimpleNamespace(url=f"https://t.me/{name}/1") for name in reasons]
    original = audience.snapshot

    def snapshot(product_id, hint=None):
        view = original(product_id, hint)
        if audience.adaptive_calls:
            for item in view.opportunities:
                item.metadata["surface_capabilities"] = {"comment": "UNAVAILABLE"}
        return view

    async def inspect(_, url, mode):
        reason = reasons[url.split("/")[-2]]
        return TelegramOpportunityPreflightResult(
            status="PRECHECK_FAILED" if reason else "READY", reason=reason,
            action_target_mode=mode, linked_chat_id=12345678,
        )

    monkeypatch.setattr(audience, "snapshot", snapshot)
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.customer_live_opportunity_service.list_for_project", lambda _: [],
    )
    monkeypatch.setattr(service, "_preflight_target", AsyncMock(side_effect=inspect))
    [result] = await service.run_once()
    assert result["status"] == "REFRESHED" and result["adaptive_discovery_rounds"] == 3
    assert service._preflight_target.await_count == 5
    search = CustomerTelegramDiscoveryService(service._store).for_project(project_id).latest_search
    assert (search.access.checked, search.access.ready, search.access.check_failed) == (5, 2, 3)
    saved = result["telegram_target_selection"]
    assert search.target_selection.model_dump(mode="json") == saved
    assert {row.handle: row.access_failure for row in search.target_selection.targets} == {
        "alpha": "COMMUNITY_UNAVAILABLE", "bravo": "TELEGRAM_WAIT", "charlie": "TARGET_NOT_FOUND",
        "delta": None, "echoo": None,
    }
    assert all(key not in str(saved) for key in ("12345678", "ChannelPrivateError", "FloodWaitError"))
    [failed, *rest] = sorted(saved["targets"], key=lambda row: row["handle"])
    assert failed["access"] == "PRECHECK_FAILED"
    for patch in (
        {"access_failure": "private details"}, {"access_failure": {"reason": 1}},
        {"access": "READY"}, {"reason": "PROCESSED"},
    ):
        invalid = {**saved, "targets": [{**failed, **patch}, *rest]}
        assert TelegramTargetSelection.from_saved(invalid, search.draftable_targets) is None


def test_selection_explains_channels_omitted_before_post_check_without_counting_access(adaptive_refresh):
    service, audience, project_id, product_id = adaptive_refresh
    handles = ['nodiscussion', 'unavailable', 'another_channel']
    preflight = _RefreshPreflight(
        publisher=service._publisher_scope(project_id), channel_posts=dict.fromkeys(handles[:2]),
    )
    audience.live = lambda: [SimpleNamespace(url=f'https://t.me/{handle}/47') for handle in handles]
    distribution = audience.snapshot(product_id)
    for i, opportunity in enumerate(distribution.opportunities):
        handle = handles[i]
        opportunity.metadata.update(handle=handle, surface_kind='CHANNEL')
        if i != 1:
            opportunity.url = f'https://t.me/{handle}'
            opportunity.metadata.update(action_target_url=None, action_target_mode=None)
        service._restrictions.observe_preflight(
            project_id,
            TelegramOpportunityPreflightResult(
                'PRECHECK_FAILED' if i == 1 else 'NO_DISCUSSION', handle=handle,
                reason='ChannelPrivateError' if i == 1 else 'PRIVATE_PROVIDER_DETAILS',
            ),
            account_key=service._restrictions.account_key(project_id),
        )
    assert service._draftable_count(
        _product(product_id), _mandate(product_id), distribution, preflight, {'identities': []},
    ) == 0
    assert preflight.current == preflight.checked == {}
    snapshot = preflight.selection.model_dump(mode='json')
    assert TelegramTargetSelection.from_saved(snapshot, 0) == preflight.selection
    assert {row.handle: row.channel_reason for row in preflight.selection.targets} == {
        'nodiscussion': 'NO_DISCUSSION', 'unavailable': 'COMMUNITY_UNAVAILABLE', None: None,
    }
    assert all(row.access == 'NOT_CHECKED' for row in preflight.selection.targets)
    assert 'PRIVATE_' not in str(snapshot) and 'https://' not in str(snapshot)
    for changes in [
        {'channel_reason': 'PRIVATE_PROVIDER_DETAILS'}, {'mode': 'GROUP_REPLY'}, {'reason': 'PLAN_BLOCKED'},
        {'access': 'READY'},
    ]:
        invalid = {**snapshot, 'targets': [{**snapshot['targets'][0], **changes}, *snapshot['targets'][1:]]}
        assert TelegramTargetSelection.from_saved(invalid, 0) is None


@pytest.mark.parametrize(('signal', 'reason'), [
    (None, 'NO_DISCUSSION'),
    ('TARGET_HAS_NO_DISCUSSION', 'POST_NO_DISCUSSION'),
    ('TARGET_DISCUSSION_CHANGED', 'DISCUSSION_CHANGED'),
])
def test_selection_explains_direct_channel_check(adaptive_refresh, signal, reason):
    service, _, _, product_id = adaptive_refresh
    preflight = _RefreshPreflight()
    check = service._preflight_key('https://t.me/channelname/9', 'CHANNEL_COMMENT')
    preflight.checked[check] = TelegramOpportunityPreflightResult(
        status='NO_DISCUSSION', handle='channelname', post_id=9, reason=signal,
    ), 'private'
    assert service._draftable_count(
        _product(product_id), _mandate(product_id), SimpleNamespace(opportunities=[]), preflight, {},
    ) == 0
    snapshot = preflight.selection.model_dump(mode='json')
    assert TelegramTargetSelection.from_saved(snapshot, 0) == preflight.selection
    row, = snapshot['targets']
    assert row['channel_reason'] == reason
    row['channel_reason'] = 'ACCESS_EXPIRED'
    assert TelegramTargetSelection.from_saved(snapshot, 0) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_status", ["PREPARED", "EXECUTED", None])
async def test_five_groups_only_finish_the_search_with_a_free_channel_target(
    monkeypatch, adaptive_refresh, channel_status,
):
    service, audience, _, product_id = adaptive_refresh
    mandate = _mandate(product_id)
    mandate.allowed_actions.append(DistributionActionType.STANDALONE_POST)
    service._store.put(GROWTH_MANDATE_NAMESPACE, str(product_id), mandate.model_dump(mode="json"))
    channel = "https://t.me/newsroom/5"
    audience.live = lambda: [SimpleNamespace(url=channel)] + [
        SimpleNamespace(url=f"https://t.me/group{n}") for n in range(5)
    ]
    if channel_status:
        action_id = str(uuid4())
        service._store.put("distribution_experiment", "test", {
            "product_id": str(product_id), "action_id": action_id,
        })
        service._store.put("distribution_action", action_id, {
            "platform": "TELEGRAM", "status": channel_status, "action_type": "COMMENT",
            "target_url": channel, "distribution_identity_id": str(audience.identity_id),
        })

    async def check(project_id, mandate, distribution, preflight):
        for item in distribution.opportunities:
            url = item.metadata["action_target_url"]
            if url != channel:
                item.kind, item.url = "GROUP", url
                item.metadata["action_target_mode"] = "STANDALONE_POST"
            key = service._preflight_key(url, item.metadata["action_target_mode"])
            preflight.current[key] = TelegramOpportunityPreflightResult(status="READY")
        return distribution

    monkeypatch.setattr(service, "_check_round", check)
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_play_service.plan",
        lambda product, distribution, **kwargs: [
            SimpleNamespace(
                status="READY", action_type=DistributionActionType.COMMENT if item.kind == "CHANNEL"
                else DistributionActionType.STANDALONE_POST,
                opportunity_id=item.id, selected_identity_id=audience.identity_id,
            ) for item in distribution.opportunities
        ],
    )
    result, = await service.run_once()
    assert result["status"] == "REFRESHED"
    selection = result["telegram_target_selection"]
    assert selection["draftable_groups"] == 5
    assert selection["draftable_channels"] == int(channel_status is None)
    assert result["adaptive_discovery_rounds"] == (3 if channel_status else 1)
    assert result["adaptive_stop_reason"] == (
        "ROUND_BUDGET_EXHAUSTED" if channel_status else "TARGET_READY_REACHED"
    )


@pytest.mark.parametrize("mode,expected", [
    ("CHANNEL_COMMENT", 0), ("GROUP_REPLY", 0), ("STANDALONE_POST", 1),
])
def test_ready_access_cannot_cover_a_format_gap_in_the_wrong_language(
    adaptive_refresh, monkeypatch, mode, expected,
):
    service, audience, _, product_id = adaptive_refresh
    project_settings = {"product": {"telegram_search_languages": ["ru", "en"]}}
    service._store.put("product_intake", str(product_id), project_settings)
    action = {
        "CHANNEL_COMMENT": DistributionActionType.COMMENT,
        "GROUP_REPLY": DistributionActionType.REPLY,
        "STANDALONE_POST": DistributionActionType.STANDALONE_POST,
    }[mode]
    mandate = _mandate(product_id).model_copy(update={"allowed_actions": [action]})
    base = "https://t.me/newsroom"
    url = base if mode == "STANDALONE_POST" else f"{base}/3"
    audience.live = lambda: [SimpleNamespace(url=url)]
    distribution = audience.snapshot(product_id)
    item, = distribution.opportunities
    item.kind = "CHANNEL" if mode == "CHANNEL_COMMENT" else "GROUP"
    item.url = base
    now = datetime.now(UTC).isoformat()
    russian = "Где мы будем встречаться и как найти вход в зал?"
    ukrainian = "Хто знає, коли ми будемо зустрічатися і як знайти це місце?"
    item.metadata.update(
        action_target_mode=mode, handle="newsroom", source_checked_at=now,
        recent_context=[
            {"url": f"{base}/{mid}", "message_id": mid, "published_at": now, "text": text}
            for mid, text in enumerate([russian, russian, ukrainian], 1)
        ],
    )
    preflight = _RefreshPreflight(current={
        service._preflight_key(url, mode): TelegramOpportunityPreflightResult(status="READY"),
    })
    monkeypatch.setattr(
        "app.autonomous_opportunity_refresh.distribution_play_service.plan",
        lambda *args, **kwargs: [
            SimpleNamespace(status="READY", action_type=action, opportunity_id=item.id,
                            selected_identity_id=audience.identity_id),
        ],
    )
    assert service._draftable_count(
        _product(product_id), mandate, distribution, preflight, {"identities": []},
    ) == expected
    selection = preflight.selection
    assert selection.draftable_channels == 0 and selection.draftable_groups == expected
    assert preflight.surface_gaps(mandate) == (() if expected else (item.kind,))
    row, = selection.targets
    assert row.access == "READY"
    assert row.reason == ("ELIGIBLE" if expected else "TARGET_LANGUAGE_MISMATCH")
    assert TelegramTargetSelection.from_saved(selection.model_dump(mode="json"), expected) == selection
