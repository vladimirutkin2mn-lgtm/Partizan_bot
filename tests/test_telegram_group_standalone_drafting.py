"""A group message needs community context, not the last stranger's post."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.action_drafting as drafting
import app.distribution_execution_service as execution
from app.action_drafting import (
    ActionTargetSelector,
    DistributionActionDraftingService,
    DistributionContentDraft,
)
from app.distribution_play_schemas import DistributionPlayView
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_draft_capacity import TelegramDraftCapacityError
from app.telegram_group_draft_history import TelegramGroupReviewChanged
from app.telegram_group_draft_scope import TelegramGroupDraftScope


def _opportunity(*, confirmed=True, mode="STANDALONE_POST"):
    return SimpleNamespace(
        title="A group to discuss FemDom",
        url="https://t.me/example_group",
        platform=DistributionPlatform.TELEGRAM,
        metadata={
            "native_research_status": "VERIFIED",
            "community_fit_pass": confirmed,
            "about": "Обсуждение событий и знакомства в нашем сообществе",
            "action_target_mode": mode,
            "action_target_url": "https://t.me/example_group",
            "surface_capabilities": {"standalone_post": "AVAILABLE"},
            "recent_context": [{
                "message_id": 123,
                "text": "Личное сообщение последнего участника, не повод отвечать",
                "url": "https://t.me/example_group/123",
            }],
        },
    )


def test_telegram_group_standalone_context_is_not_latest_member_message():
    selected = ActionTargetSelector().select(
        SimpleNamespace(action_type=DistributionActionType.STANDALONE_POST),
        _opportunity(),
    )
    assert selected.url == "https://t.me/example_group"
    assert selected.source == "telegram_native.group_description"
    assert "Обсуждение событий" in selected.context_text
    assert "Личное сообщение" not in selected.context_text
    assert "example_group/123" not in selected.context_text


@pytest.mark.parametrize(
    ("confirmed", "mode"),
    [(False, "STANDALONE_POST"), (True, "GROUP_REPLY")],
)
def test_no_group_standalone_without_verified_audience_or_mode(confirmed, mode):
    with pytest.raises(ValueError, match="verified audience"):
        ActionTargetSelector().select(
            SimpleNamespace(action_type=DistributionActionType.STANDALONE_POST),
            _opportunity(confirmed=confirmed, mode=mode),
        )


def test_no_standalone_from_stale_message_link_as_group_target():
    opportunity = _opportunity()
    opportunity.metadata["action_target_url"] = "https://t.me/example_group/123"
    with pytest.raises(ValueError, match="exact group URL"):
        ActionTargetSelector().select(
            SimpleNamespace(action_type=DistributionActionType.STANDALONE_POST),
            opportunity,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_during_generation", [True, False])
async def test_review_only_draft_rechecks_before_saving_and_returns_its_exact_pending_retry(
    monkeypatch, revoke_during_generation,
):
    store = MemoryRuntimeStateStore()
    saved = execution.InMemoryDistributionExecutionService(store)
    opportunity = _opportunity()
    opportunity.rationale = "This public group discusses the tested product."
    product = SimpleNamespace(
        id=uuid4(), reference_links=["https://example.test/"], model_dump=lambda **_: {"name": "Test"},
    )
    play = DistributionPlayView(
        id=uuid4(), product_id=product.id, opportunity_id=uuid4(), icp_id=uuid4(),
        platform="TELEGRAM", opportunity_kind="GROUP", opportunity_title="Example group",
        tactic_id="telegram_group_post", tactic_class="COMMUNITY", action_type="STANDALONE_POST",
        automation_level="ASSISTED", attribution_level="ACTION", identity_required=True,
        community_policy_required=False, status="BLOCKED",
        blockers=["A Partizan Distribution Identity is required"],
        hypothesis="Prepare a single group message for human review.",
        execution_steps=["Draft", "Review"], success_metric="Manual review",
        estimated_cost_min=0, estimated_cost_max=0, effort_hours=.1, time_to_signal_days=1, priority_score=90,
    )
    scope = TelegramGroupDraftScope(uuid4(), uuid4(), uuid4(), 119, opportunity.url, uuid4(), 1)
    store.put("customer_acquisition_projects", str(scope.project_id), {
        "id": str(scope.project_id), "product_id": str(product.id),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    current_scope = scope
    calls = []

    async def compose(**kwargs):
        nonlocal current_scope
        calls.append(kwargs)
        if revoke_during_generation:
            current_scope = None
        return DistributionContentDraft(
            context_text="The verified group description", content_text="One locally grounded group draft.",
            rationale="Owner review requested.",
        )

    monkeypatch.setattr(drafting, "distribution_execution_service", saved)
    monkeypatch.setattr(execution, "find_group_draft_scope", lambda *args: current_scope)
    monkeypatch.setattr(drafting, "current_group_draft_opportunity", lambda *_: opportunity)
    monkeypatch.setattr(execution, "current_group_draft_opportunity", lambda *_: opportunity)
    service = DistributionActionDraftingService(
        composer=SimpleNamespace(compose=compose), publisher_access_gate=SimpleNamespace(store=store),
    )
    # A review-only group draft must respect the same project limit before
    # composing. The prior publication is real guard evidence, not a mock gate.
    store.put("customer_telegram_publish_guard", str(scope.project_id), {
        "project_id": str(scope.project_id),
        "history": [{"published_at": datetime.now(UTC).isoformat()}],
    })
    with pytest.raises(TelegramDraftCapacityError, match="capacity exhausted"):
        await service.prepare_telegram_group_review(product=product, play=play, scope=scope)
    assert not calls
    store.delete("customer_telegram_publish_guard", str(scope.project_id))
    if revoke_during_generation:
        with pytest.raises(TelegramGroupReviewChanged):
            await service.prepare_telegram_group_review(product=product, play=play, scope=scope)
        assert not store.list_namespace("distribution_action")
        assert not store.list_namespace("distribution_experiment")
        assert not store.list_namespace("distribution_action_basis")
    else:
        plan = await service.prepare_telegram_group_review(product=product, play=play, scope=scope)
        assert await service.prepare_telegram_group_review(product=product, play=play, scope=scope) == plan
        assert plan.action.status == "PREPARED" and plan.experiment.status == "DRAFT"
        assert plan.action.distribution_identity_id is None and plan.action.campaign_slot_id is None
        assert plan.action.operational_metadata["telegram_group_review_only"] is True
        assert store.get("distribution_action_basis", str(plan.action.id))["action_id"] == str(plan.action.id)
        saved.update_customer_telegram_draft(
            plan.action.id, expected_target_url=str(plan.action.target_url),
            expected_content_text=plan.action.content_text, edited_text=None,
        )
        with pytest.raises(TelegramGroupReviewChanged):
            await service.prepare_telegram_group_review(product=product, play=play, scope=scope)
    assert len(calls) == 1
    assert calls[0]["play"].status == "BLOCKED" and calls[0]["project_id"] == scope.project_id
