from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

import app.autonomous_growth as growth
from app.autonomy_schemas import AutonomyDecision
from app.distribution_play_service import InMemoryDistributionPlayService
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_group_draft_history import TelegramGroupReviewChanged, telegram_group_review_already_handled


def scoped_group(product_id):
    play = SimpleNamespace(
        id=uuid4(), opportunity_id=uuid4(), product_id=product_id, platform=DistributionPlatform.TELEGRAM,
        action_type=DistributionActionType.STANDALONE_POST, status="BLOCKED",
    )
    scope = SimpleNamespace(project_id=uuid4(), identity_id=uuid4(), telegram_user_id=1234,
                            target_url="https://t.me/our_test_group")
    return play, scope


def save_action(store, play, scope, status, *, same_opportunity=False, legacy=False, **metadata):
    action_id, experiment_id = str(uuid4()), str(uuid4())
    store.put("distribution_experiment", experiment_id, {
        "id": experiment_id, "action_id": action_id, "product_id": str(play.product_id),
    })
    store.put("distribution_action", action_id, {
        "id": action_id, "experiment_id": experiment_id, "platform": "TELEGRAM",
        "action_type": "STANDALONE_POST", "status": status, "target_url": "https://telegram.me/OUR_TEST_GROUP/",
        "distribution_identity_id": str(scope.identity_id),
        "opportunity_id": str(play.opportunity_id if same_opportunity else uuid4()),
        "operational_metadata": {} if legacy else {
            "telegram_group_review_only": True, "customer_project_id": str(scope.project_id),
            "telegram_draft_account_id": scope.telegram_user_id, **metadata,
        },
    })


@pytest.mark.parametrize("status,same_opportunity,expected", [
    ("PREPARED", False, True), ("APPROVED", False, True),
    ("SKIPPED", True, True), ("SKIPPED", False, False),
    ("EXECUTED", True, True), ("FAILED", True, True),
])
@pytest.mark.parametrize("legacy", [False, True])
def test_review_dedup_uses_account_group_and_saved_resolution(status, same_opportunity, expected, legacy):
    store = MemoryRuntimeStateStore()
    play, scope = scoped_group(uuid4())
    save_action(store, play, scope, status, same_opportunity=same_opportunity, legacy=legacy)
    assert telegram_group_review_already_handled(store, play, scope) is expected


def test_new_account_or_foreign_project_does_not_consume_group():
    store = MemoryRuntimeStateStore()
    play, scope = scoped_group(uuid4())
    save_action(store, play, scope, "PREPARED", telegram_draft_account_id=scope.telegram_user_id + 1)
    save_action(store, play, scope, "PREPARED", customer_project_id=str(uuid4()))
    assert not telegram_group_review_already_handled(store, play, scope)


@pytest.fixture
def worker(monkeypatch):
    store = MemoryRuntimeStateStore()
    product = SimpleNamespace(id=uuid4())
    mandate = SimpleNamespace(id=uuid4(), product_id=product.id, version=1)
    group, scope = scoped_group(product.id)
    other, _ = scoped_group(product.id)
    plays = [group, other]
    monkeypatch.setattr(InMemoryDistributionPlayService, "get",
                        lambda self, pid: SimpleNamespace(plays=plays))
    monkeypatch.setattr("app.telegram_group_draft_scope.find_group_draft_scope", lambda *args: scope)
    plan = SimpleNamespace(action=SimpleNamespace(id=uuid4()), experiment=SimpleNamespace(id=uuid4()))
    draft = AsyncMock(return_value=plan)
    check = SimpleNamespace(
        mandate_id=mandate.id, mandate_version=mandate.version, decision=AutonomyDecision.ALLOW, reasons=[],
    )
    mandates = SimpleNamespace(evaluate=Mock(return_value=check), get=lambda pid: mandate)
    service = growth.AutonomousGrowthSweepService(
        store=store, mandate_service=mandates,
        drafting_service=SimpleNamespace(prepare_telegram_group_review=draft),
        adapter_service=object(), telegram_execution_service=object(),
    )
    cost_trace = []

    @contextmanager
    def costs(request_store, product_id):
        assert request_store is store and product_id == product.id
        cost_trace.append("begin")
        yield
        cost_trace.append("end")

    monkeypatch.setattr(growth, "scheduled_workspace_llm_cost_context", costs)
    return SimpleNamespace(
        service=service, product=product, mandate=mandate, group=group, other=other,
        scope=scope, draft=draft, check=check, mandates=mandates, costs=cost_trace, plan=plan,
    )


async def run_worker(worker, *, pending=()):
    return await worker.service._prepare_group_for_review(
        uuid4(), worker.mandate, worker.product, set(pending), set(),
    )


@pytest.mark.asyncio
async def test_worker_selects_only_one_unreserved_draft_and_stops_before_execution(worker):
    result = await run_worker(worker, pending=[worker.group.id])
    worker.draft.assert_awaited_once_with(product=worker.product, play=worker.other, scope=worker.scope)
    request = worker.mandates.evaluate.call_args.args[1]
    assert request.requires_prepare and not request.requires_approval and not request.requests_paid_activation
    assert worker.costs == ["begin", "end"]
    assert result.outcome == "WAITING_APPROVAL" and result.evaluation_decision == "REQUIRE_APPROVAL"
    assert result.action_id == worker.plan.action.id and result.experiment_id == worker.plan.experiment.id


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", [
    "changed_version", "denied", "requires_approval", "scope_changed", "error",
])
async def test_worker_records_mandate_races_denials_and_generation_failure(worker, cause):
    expected = "BLOCKED"
    if cause == "changed_version":
        worker.check.mandate_version += 1
    elif cause == "denied":
        worker.check.decision = AutonomyDecision.BLOCK
    elif cause == "requires_approval":
        worker.check.decision = AutonomyDecision.REQUIRE_APPROVAL
    elif cause == "scope_changed":
        worker.draft.side_effect = TelegramGroupReviewChanged()
        expected = "SKIPPED"
    else:
        worker.draft.side_effect = ValueError("Generation failed")
        expected = "ERROR"
    result = await run_worker(worker)
    assert result.outcome == expected and result.action_id is None
    assert worker.draft.await_count == int(cause in {"scope_changed", "error"})
