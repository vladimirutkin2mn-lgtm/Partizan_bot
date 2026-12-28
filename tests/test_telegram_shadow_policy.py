"""Offline examples for the one-step Telegram search policy."""

import pytest

from app.telegram_shadow_policy import decide

COMMENT = ("COMMENT",)
REPLY = ("REPLY",)
BOTH = ("REPLY", "STANDALONE_POST")


def policy(**changes):
    inputs = {
        "tasks": COMMENT, "opportunities": (), "slots": 2, "reserve": 0, "pending": 0,
        "collect": "QUEUED", "verify": "QUEUED", "minutes_left": 60, "lead_minutes": 30,
        "backup": False,
    }
    return decide(**(inputs | changes))


def test_groups_cannot_substitute_for_comments_even_at_full_stock():
    assert policy(tasks=COMMENT * 2, opportunities=(REPLY,) * 3) == {
        "action": "COLLECT", "reason": "GAP", "covered": 0, "target": "COMMENT",
    }


def test_reassign_flexible_group_to_cover_both_specific_tasks():
    tasks = ("ANY", "REPLY", "STANDALONE_POST")
    assert policy(tasks=tasks, opportunities=(BOTH, REPLY), slots=3) == {
        "action": "COLLECT", "reason": "GAP", "covered": 2, "target": "ANY",
    }
    assert policy(tasks=tasks, opportunities=(BOTH, REPLY), slots=2) == {
        "action": "WAIT", "reason": "SLOT_LIMIT", "covered": 2, "target": None,
    }


def test_one_flexible_group_has_one_place_only_and_specific_tasks_win():
    assert policy(tasks=("ANY", "REPLY", "STANDALONE_POST"), opportunities=(BOTH,)) == {
        "action": "COLLECT", "reason": "GAP", "covered": 1, "target": "STANDALONE_POST",
    }


def test_backup_requires_explicit_risk_and_survives_slot_cap():
    options = dict(tasks=("REPLY", "COMMENT"), opportunities=(REPLY, REPLY, REPLY, COMMENT))
    assert policy(**options) == {"action": "WAIT", "reason": "COVERED", "covered": 2, "target": None}
    assert policy(**options, backup=True, reserve=1) == {
        "action": "VERIFY", "reason": "BACKUP", "covered": 2, "target": "COMMENT",
    }


def test_backup_uses_reassignment_and_does_not_count_a_spare_as_another_task():
    assert policy(
        tasks=BOTH, opportunities=(REPLY, BOTH, ("STANDALONE_POST",)), backup=True,
    ) == {"action": "WAIT", "reason": "COVERED", "covered": 2, "target": None}


def test_any_cannot_replace_the_specific_task_at_risk():
    assert policy(tasks=("ANY", "COMMENT"), opportunities=(REPLY, COMMENT), slots=1, backup=True) == {
        "action": "COLLECT", "reason": "BACKUP", "covered": 1, "target": "COMMENT",
    }


@pytest.mark.parametrize(("changes", "reason"), [
    ({"tasks": ()}, "NO_TASKS"),
    ({"slots": 0, "backup": True}, "SLOT_LIMIT"),
    ({"minutes_left": 29}, "TOO_LATE"),
    ({"minutes_left": 0, "lead_minutes": 0}, "TOO_LATE"),
    ({"minutes_left": -1}, "TOO_LATE"),
    ({"pending": 1, "reserve": 2}, "PENDING"),
    ({"pending": 1, "slots": 1, "tasks": COMMENT * 2}, "PENDING"),
    ({"verify": "WAITING", "reserve": 1}, "VERIFY_BLOCKED"),
    ({"verify": "UNKNOWN", "reserve": 1}, "VERIFY_BLOCKED"),
    ({"collect": "UNKNOWN"}, "COLLECT_BLOCKED"),
])
def test_wait_conditions_never_claim_unverified_coverage(changes, reason):
    assert policy(**changes) == {
        "action": "WAIT", "reason": reason, "covered": 0,
        "target": None if reason in {"NO_TASKS", "SLOT_LIMIT"} else "COMMENT",
    }


def test_check_reserve_before_collection_and_accept_exact_deadline():
    assert policy(tasks=COMMENT * 2, pending=1, reserve=3, collect="WAITING", minutes_left=30) == {
        "action": "VERIFY", "reason": "GAP", "covered": 0, "target": "COMMENT",
    }


def test_pending_check_can_supply_one_backup():
    assert policy(opportunities=(COMMENT,), backup=True, pending=1)["reason"] == "PENDING"


@pytest.mark.parametrize("changes", [
    {"tasks": COMMENT * 11}, {"tasks": ("UNKNOWN",)}, {"opportunities": (("ANY",),)},
    {"slots": True}, {"lead_minutes": -1}, {"backup": 1}, {"pending": -1},
])
def test_bad_input_never_produces_a_recommendation(changes):
    with pytest.raises(ValueError):
        policy(**changes)
