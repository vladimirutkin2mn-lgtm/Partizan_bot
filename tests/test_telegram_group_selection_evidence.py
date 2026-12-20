from types import SimpleNamespace

import pytest

from app.telegram_target_selection import SelectionTrace, TelegramTargetSelection, selection_row


def test_group_reviews_remain_distinct_from_executable_target_count():
    trace = SelectionTrace()
    access = SimpleNamespace(status="READY")
    for group, mode, decision in (
        ("first_group", "GROUP_REPLY", "GROUP_DRAFT_AVAILABLE"),
        ("second_group", "STANDALONE_POST", "GROUP_DRAFT_PENDING"),
    ):
        for reason in ("SENDER_UNAVAILABLE", decision):
            row = selection_row(mode, f"https://t.me/{group}", access, reason=reason)
            trace.include(("group", group), row)
    assert trace.eligible_count == 0
    trace.include(("channel", "one"), selection_row(
        "CHANNEL_COMMENT", "https://t.me/public_channel/1", access, reason="ELIGIBLE",
    ))
    assert trace.eligible_count == 1
    snapshot = trace.snapshot()
    assert snapshot.total == 3
    assert {row.reason: row.duplicates for row in snapshot.targets} == {
        "ELIGIBLE": 0, "GROUP_DRAFT_PENDING": 1, "GROUP_DRAFT_AVAILABLE": 1,
    }
    saved = snapshot.model_dump(mode="json")
    assert TelegramTargetSelection.from_saved(saved, 1) == snapshot
    assert TelegramTargetSelection.from_saved(saved, 2) is None


@pytest.mark.parametrize("reason", ["GROUP_DRAFT_AVAILABLE", "GROUP_DRAFT_PENDING"])
@pytest.mark.parametrize(("mode", "access"), [
    ("CHANNEL_COMMENT", "READY"), ("GROUP_REPLY", "NOT_CHECKED"), ("STANDALONE_POST", "NO_WRITE_ACCESS"),
])
def test_group_preview_evidence_requires_checked_group(reason, mode, access):
    row = {"handle": "public_chat", "reason": reason, "access": access, "mode": mode}
    saved = {"total": 1, "partial": False, "targets": [row]}
    assert TelegramTargetSelection.from_saved(saved, 0) is None
