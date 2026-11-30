from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.customer_execution_fees import settled_telegram_fees
from app.customer_placement_explanation import placement_explanation
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 11, 30, tzinfo=UTC)


@pytest.mark.parametrize("invalid", [None, "project", "action", "experiment", "category", "time", "amount"])
def test_settled_fee_preserves_subcent_cost_without_a_retained_play(invalid):
    store, project, action, experiment = MemoryRuntimeStateStore(), uuid4(), uuid4(), uuid4()
    row = dict(
        project_id=str(project),
        charge_key=f"telegram-execution:{action}",
        amount_micros=1000,
        category="TELEGRAM_EXECUTION_FEE",
        created_at=NOW.isoformat(),
        metadata=dict(action_id=str(action), experiment_id=str(experiment), platform="TELEGRAM"),
    )
    if invalid == "project":
        row["project_id"] = str(uuid4())
    if invalid in {"action", "experiment"}:
        row["metadata"][invalid + "_id"] = str(uuid4())
    if invalid == "category":
        row["category"] = "UNRELATED"
    if invalid == "time":
        row["created_at"] = (NOW + timedelta(days=1)).isoformat()
    if invalid == "amount":
        row["amount_micros"] = -1
    store.put("customer_growth_balance_service_charges", "test", row)
    assert settled_telegram_fees(store, project, NOW).get((str(action), str(experiment))) == (
        0.001 if invalid is None else None
    )


def test_public_placement_explanation_uses_only_the_captured_decision():
    technical = "TELEGRAM observed audience evidence: confidence=LOW; fit=0.00"
    frozen = dict(placement_reason=technical)
    assert "not retained" in placement_explanation(frozen)
    assert "fit=" not in placement_explanation(frozen)
    assert frozen["placement_reason"] == technical
    frozen["placement_evidence"] = {"audience_decision": "CONFIRMED"}
    assert "was confirmed" in placement_explanation(frozen)
    frozen["placement_evidence"] = {"audience_decision": "REJECTED"}
    assert "rejected" in placement_explanation(frozen)
    assert placement_explanation({"placement_reason": "Members discuss the saved use case."}) == (
        "Members discuss the saved use case."
    )


def test_placement_decision_is_frozen_at_preparation_instead_of_rebuilt_from_current_state():
    from types import SimpleNamespace

    from app.action_preparation_basis import record_action_basis

    store = MemoryRuntimeStateStore()
    product = SimpleNamespace(
        id=uuid4(), model_dump=lambda **kwargs: {"name": "Example", "description": "Saved"}
    )
    action = SimpleNamespace(
        id=uuid4(), prepared_at=NOW, content_text="Saved text", target_url="https://t.me/example/1"
    )
    opportunity = SimpleNamespace(
        rationale="TELEGRAM observed audience evidence: fit=0.00", metadata={"audience_decision": "CONFIRMED"}
    )
    play = SimpleNamespace(
        id=uuid4(),
        tactic_class=SimpleNamespace(value="COMMUNITY"),
        hypothesis="Saved approach",
        execution_steps=[],
        success_metric="Recorded interest",
    )
    record_action_basis(store, product, play, opportunity, action)
    before = store.get("distribution_action_basis", str(action.id))
    opportunity.metadata["audience_decision"] = "REJECTED"
    record_action_basis(store, product, play, opportunity, action)
    after = store.get("distribution_action_basis", str(action.id))
    assert after == before
    assert "was confirmed" in placement_explanation(after)
