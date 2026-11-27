from uuid import uuid4

import pytest

from app.autonomy_schemas import (
    AutonomyEvaluationRequest,
    GrowthMandateStatus,
    GrowthMandateUpsertRequest,
)
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE, GrowthMandateService
from app.runtime_store import MemoryRuntimeStateStore


def _services(monkeypatch):
    store = MemoryRuntimeStateStore()
    api = GrowthMandateService(store)
    worker = GrowthMandateService(store)
    for name in ("_current_total_spend", "_current_daily_spend", "_running_experiment_count"):
        monkeypatch.setattr(worker, name, lambda _: 0)
    monkeypatch.setattr(worker, "_paid_reconciliation_required", lambda _: False)
    product_id = uuid4()
    payload = GrowthMandateUpsertRequest(
        total_budget_cap=10, max_autonomous_spend_per_experiment=1,
        max_autonomous_spend_per_day=10, max_concurrent_running_experiments=2,
        allowed_platforms=["TELEGRAM"], allowed_actions=["COMMENT"],
        autonomous_prepare=True, autonomous_approve=True, autonomous_paid_activation=False,
    )
    api.upsert(product_id, payload)
    request = AutonomyEvaluationRequest(
        platform="TELEGRAM", action_type="COMMENT", proposed_budget=0,
        requires_prepare=True, requires_approval=False, requests_paid_activation=False,
    )
    return store, api, worker, product_id, payload, request


def test_separate_process_resume_is_seen_without_restarting_worker(monkeypatch):
    _, api, worker, product_id, _, request = _services(monkeypatch)
    api.set_status(product_id, GrowthMandateStatus.PAUSED)
    assert worker.evaluate(product_id, request).decision == "BLOCK"
    active = api.set_status(product_id, GrowthMandateStatus.ACTIVE)
    evaluation = worker.evaluate(product_id, request)
    assert evaluation.decision == "ALLOW"
    assert evaluation.mandate_version == active.version


@pytest.mark.parametrize("status", [GrowthMandateStatus.PAUSED, GrowthMandateStatus.REVOKED])
def test_separate_process_withdrawal_is_seen_before_next_permission_check(monkeypatch, status):
    _, api, worker, product_id, _, request = _services(monkeypatch)
    assert worker.evaluate(product_id, request).decision == "ALLOW"
    updated = api.set_status(product_id, status)
    evaluation = worker.evaluate(product_id, request)
    assert evaluation.decision == "BLOCK"
    assert evaluation.mandate_version == updated.version
    assert any(status.value in reason for reason in evaluation.reasons)


def test_separate_process_restriction_and_upsert_preserve_latest_version(monkeypatch):
    _, api, worker, product_id, payload, request = _services(monkeypatch)
    assert worker.evaluate(product_id, request).decision == "ALLOW"
    changed = api.upsert(product_id, payload.model_copy(update={"autonomous_prepare": False}))
    evaluation = worker.evaluate(product_id, request)
    assert evaluation.decision != "ALLOW"
    assert evaluation.mandate_version == changed.version
    changed_again = worker.upsert(product_id, payload)
    assert changed_again.version == changed.version + 1
    assert api.get(product_id).version == changed_again.version


def test_deleted_or_unreadable_authorization_cannot_reuse_previous_allow(monkeypatch):
    store, _, worker, product_id, _, request = _services(monkeypatch)
    assert worker.evaluate(product_id, request).decision == "ALLOW"
    store.delete(GROWTH_MANDATE_NAMESPACE, str(product_id))
    assert worker.evaluate(product_id, request).decision == "BLOCK"
    with pytest.raises(KeyError):
        worker.get(product_id)

    def unavailable(*_):
        raise RuntimeError("shared authorization store unavailable")

    monkeypatch.setattr(store, "get", unavailable)
    with pytest.raises(RuntimeError, match="store unavailable"):
        worker.evaluate(product_id, request)
