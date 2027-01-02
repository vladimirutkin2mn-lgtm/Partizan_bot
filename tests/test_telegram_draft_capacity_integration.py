"""Pool handoff must also respect the shared pre-writer project capacity."""

from datetime import UTC, datetime, timedelta

import pytest
from test_workspace_pool_drafts import case  # noqa: F401

from app import workspace_pool_allocation, workspace_pool_drafts
from app.telegram_draft_capacity import TelegramDraftCapacityError
from app.telegram_processed_targets import POOL_DRAFTS
from app.workspace_llm_attribution import scheduled_workspace_llm_work


async def test_pool_assignment_cannot_spend_a_slot_consumed_after_allocation(case, monkeypatch):  # noqa: F811
    c = case
    # The pool may be handed an earlier assignment when the project has already
    # consumed the rolling quota. Keep the old, otherwise legitimate allocation
    # and add actual publish guard history rather than mocking the new gate.
    monkeypatch.setattr(workspace_pool_allocation, "draft_assignment", lambda *a, **k: c.assignment)
    grant = c.store.get("customer_telegram_automation_authorization", str(c.project))
    now = datetime.now(UTC)
    history = [
        {"published_at": (now - timedelta(hours=1 + idx)).isoformat()}
        for idx in range(grant["max_publishes_per_day"])
    ]
    c.store.put("customer_telegram_publish_guard", str(c.project), {
        "project_id": str(c.project), "history": history,
    })

    # The sweep catches the explicit refusal. Do not silently return None
    # and fall through to legacy drafting.
    with scheduled_workspace_llm_work(True), pytest.raises(TelegramDraftCapacityError):
        await workspace_pool_drafts.route_pool_draft(
            c.store, product=c.product, play=c.play, mandate=c.mandate,
        )

    assert not c.provider.calls, "A stale pool allocation must never reach the paid writer"
    assert not c.store.list_namespace(POOL_DRAFTS)
    assert not c.store.list_namespace("distribution_action")
