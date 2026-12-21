"""Only bounded, customer-safe reasons from the current search may reach the review UI."""

import json
from types import SimpleNamespace

import pytest
from test_telegram_draft_ranking import QUESTION
from test_telegram_draft_ranking import mixed as mixed
from test_telegram_group_conversation import HANDLE, NEXT_STATEMENT, STATEMENT, _old_preview, _refresh

from app.config import get_settings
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


def _read(row):
    return TelegramTargetSelection.from_saved({"total": 1, "partial": False, "targets": [row]}, 0)


@pytest.mark.parametrize("text,mode,reason", [
    (QUESTION, "GROUP_REPLY", "REPLY_QUESTION"),
    ("Please help me choose a venue for our next meeting", "GROUP_REPLY", "REPLY_REQUEST"),
    (NEXT_STATEMENT, "STANDALONE_POST", "NO_CUE"),
])
def test_search_records_format_and_replacement_reason(mixed, monkeypatch, text, mode, reason):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    old, _ = _old_preview(mixed, previous=STATEMENT)
    row, _ = _refresh(mixed, monkeypatch, text, adaptive=True)
    assert row["mode"] == mode
    assert row["format_reason"] == reason
    assert row["latest_message_id"] == 42
    assert row["draft_reason"] == "REPLACE"
    assert row["reason"] == "GROUP_DRAFT_AVAILABLE"
    assert _read(row).model_dump(mode="json")["targets"] == [row]
    assert text not in json.dumps(row, ensure_ascii=False)
    assert mixed.store.get("distribution_action", old)["status"] == "PREPARED"
    assert mixed.composer.await_count == 1


@pytest.mark.parametrize("days,text,reason", [(0, QUESTION, "RECENT"), (17, STATEMENT, "UNCHANGED")])
def test_kept_preview_explained_without_new_draft(mixed, monkeypatch, days, text, reason):
    _old_preview(mixed, days=days, previous=STATEMENT)
    row, _ = _refresh(mixed, monkeypatch, text)
    assert row["reason"] == "GROUP_DRAFT_PENDING"
    assert row["draft_reason"] == reason
    assert _read(row)
    assert mixed.composer.await_count == 1


def test_failed_reply_access_never_offers_a_draft(mixed, monkeypatch):
    row, _ = _refresh(mixed, monkeypatch, QUESTION, access="NO_WRITE_ACCESS")
    assert row["reason"] == "NO_WRITE_ACCESS" and "draft_reason" not in row
    assert row["format_reason"] == "REPLY_QUESTION"
    assert _read(row)


def test_unsuitable_message_is_a_verified_standalone_hold(mixed, monkeypatch):
    _old_preview(mixed, days=20, previous=STATEMENT)
    row, _ = _refresh(mixed, monkeypatch, "Приглашаем всех https://example.org", adaptive=True)
    assert row["draft_reason"] == "UNSUITABLE_CONTEXT"
    assert _read(row).model_dump(mode="json")["targets"] == [row]
    assert _read({**row, "reason": "PROCESSED"}) is None
    assert _read({**row, "mode": "GROUP_REPLY", "format_reason": "REPLY_REQUEST"}) is None


@pytest.mark.parametrize("invalid", [
    {"handle": None}, {"handle": "joinchat"}, {"mode": "CHANNEL_COMMENT"},
    {"format_reason": "REPLY_REQUEST"}, {"format_reason": "NO_CONTEXT"},
    {"latest_message_id": True}, {"latest_message_id": 10**15}, {"latest_message_id": 0},
    {"latest_message_id": "42"}, {"draft_reason": "NEW"}, {"draft_reason": "REPLACE"},
    {"reason": "GROUP_DRAFT_AVAILABLE"}, {"reason": "NOT_IN_PLAN"}, {"access": "NO_WRITE_ACCESS"},
    {"format_reason": "untrusted copy"}, {"draft_reason": "free text"}, {"member_text": "not allowed"},
])
def test_selection_rejects_inconsistent_or_unbounded_evidence_and_keeps_legacy_rows(invalid):
    legacy = {"handle": HANDLE, "mode": "STANDALONE_POST", "access": "READY",
              "reason": "GROUP_DRAFT_PENDING", "duplicates": 0}
    assert _read(legacy).model_dump(mode="json")["targets"] == [legacy]
    new = {**legacy, "format_reason": "NO_CUE", "draft_reason": "RECENT", "latest_message_id": 42}
    assert _read(new)
    assert _read({**new, **invalid}) is None


@pytest.mark.parametrize("adaptive", [True, False])
@pytest.mark.parametrize("previous", [None, STATEMENT])
def test_duplicate_segment_with_no_message_cannot_hide_the_selected_excerpt(
    mixed, monkeypatch, adaptive, previous,
):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    if previous:
        _old_preview(mixed, previous=previous)
    row, _ = _refresh(mixed, monkeypatch, NEXT_STATEMENT, adaptive=adaptive, duplicate=True)
    assert row["reason"] == "GROUP_DRAFT_AVAILABLE"
    assert row["draft_reason"] == ("REPLACE" if previous else "NEW")
    assert row["format_reason"] == "NO_CUE" and row["latest_message_id"] == 42
    assert _read(row)
    assert mixed.sweep().waiting_approval_count == 1
    assert mixed.composer.await_args.kwargs["target"].group_register_excerpt == NEXT_STATEMENT
    assert sum(not draft["review_archived"] for draft in mixed.queue()) == 1
