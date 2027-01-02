"""Offline project quota contract: actual publications and live draft reservations."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from app.project_profile_assignments import CLAIMS
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_draft_capacity import TelegramDraftCapacityError, telegram_draft_capacity
from app.telegram_processed_targets import POOL_DRAFTS

NOW = datetime(2027, 1, 2, 10, tzinfo=UTC)
PROJECT = "customer_acquisition_projects"
AUTH = "customer_telegram_automation_authorization"
GUARD = "customer_telegram_publish_guard"
RECEIPTS = "customer_telegram_publish_receipt"


def seed(store, *, limit=2):
    project, product = str(uuid4()), str(uuid4())
    store.put(PROJECT, project, {"id": project, "product_id": product})
    store.put(AUTH, project, {"project_id": project, "max_publishes_per_day": limit})
    return project, product


@pytest.fixture
def setup():
    store = MemoryRuntimeStateStore()
    project, product = seed(store)
    return store, project, product


def action(store, product, project, *, status="PREPARED", exp_status="DRAFT", age=0,
           mode="COMMENT", identity=None, current=True, now=NOW, **metadata):
    action_id, exp_id, opp_id, play_id = (str(uuid4()) for _ in range(4))
    identity = identity or str(uuid4())
    handle = f"community_{action_id[:8]}"
    url = f"https://t.me/{handle}"
    if mode != "STANDALONE_POST":
        url += "/1"
    raw = {
        "id": action_id, "experiment_id": exp_id, "opportunity_id": opp_id,
        "status": status, "platform": "TELEGRAM", "action_type": mode,
        "target_url": url, "prepared_at": (now - timedelta(hours=age)).isoformat(),
        "content_text": "Example prepared text", "distribution_identity_id": identity,
        "operational_metadata": {"customer_project_id": project, **metadata},
    }
    exp = {
        "id": exp_id, "action_id": action_id, "product_id": product, "opportunity_id": opp_id,
        "distribution_play_id": play_id, "status": exp_status,
    }
    store.put("distribution_action", action_id, raw)
    store.put("distribution_experiment", exp_id, exp)
    generation = store.get("distribution_play_generation", product) or {
        "product_id": product, "plays": [],
    }
    if current:
        generation["plays"] = [*generation["plays"], {
            "id": play_id, "platform": "TELEGRAM", "action_type": mode,
            "status": "READY", "opportunity_id": opp_id, "selected_identity_id": identity,
        }]
    store.put("distribution_play_generation", product, generation)
    return raw


def receipt(store, raw, outcome, *, age=0, now=NOW, **detail):
    stamp = (now - timedelta(hours=age)).isoformat()
    store.put(RECEIPTS, raw["id"], {
        "action_id": raw["id"], "outcome": outcome, "created_at": stamp,
        "published_at": stamp if outcome == "EXECUTED" else None,
        "metadata": detail,
    })


def checked(setup, *, reason=None, **options):
    store, project, product = setup
    if reason is None:
        with telegram_draft_capacity(store, product, project, now=NOW, **options):
            pass
    else:
        with pytest.raises(TelegramDraftCapacityError) as exc, telegram_draft_capacity(
            store, product, project, now=NOW, **options
        ):
            pytest.fail("Writer must not run")
        assert exc.value.reason == reason


@pytest.mark.parametrize("ready", [0, 1, 2])
def test_project_shared_limit_not_per_author(setup, ready):
    store, project, product = setup
    for _ in range(ready):
        action(store, product, project)
    checked(setup, reason="FULL" if ready == 2 else None)


def test_one_sent_and_one_pending_prevents_generation(setup):
    store, project, product = setup
    sent = action(store, product, project, status="EXECUTED", exp_status="FINISHED")
    receipt(store, sent, "EXECUTED")
    checked(setup)
    action(store, product, project, status="APPROVED", exp_status="APPROVED")
    checked(setup, reason="FULL")


def test_two_sent_without_guard_prevents_generation(setup):
    store, project, product = setup
    for _ in range(2):
        receipt(store, action(store, product, project, status="EXECUTED", exp_status="FINISHED"), "EXECUTED")
    checked(setup, reason="FULL")


def test_guard_and_matching_receipt_count_once_disjoint_count_twice(setup):
    store, project, product = setup
    sent = action(store, product, project, status="EXECUTED", exp_status="FINISHED")
    handle = sent["target_url"].split("/")[3]
    receipt(store, sent, "EXECUTED", target_username=handle, reply_to_message_id=1)
    text = sent["content_text"].casefold()
    matching = sha256(f"{handle}:1:{text}".encode()).hexdigest()
    row = {"published_at": NOW.isoformat(), "fingerprint": matching}
    store.put(GUARD, project, {"project_id": project, "history": [row]})
    checked(setup)
    store.put(GUARD, project, {"project_id": project, "history": [{**row, "fingerprint": "other"}]})
    checked(setup, reason="FULL")
    store.put(GUARD, project, {"project_id": project, "history": [{"published_at": NOW.isoformat()}]})
    checked(setup, reason="FULL")  # no fingerprint cannot establish overlap


def test_rolling_window_ignores_old_completed_receipt(setup):
    store, project, product = setup
    sent = action(store, product, project, status="EXECUTED", exp_status="FINISHED")
    receipt(store, sent, "EXECUTED", age=25)
    action(store, product, project)
    checked(setup)


@pytest.mark.parametrize("failure", ["PAID_MESSAGE_REQUIRED", "TARGET_GONE", "COMMENT_TARGET_REQUIRED"])
def test_known_non_delivery_frees_slot(setup, failure):
    store, project, product = setup
    failed = action(store, product, project)
    receipt(store, failed, "FAILED", error_code=failure)
    action(store, product, project)
    checked(setup)


def test_unknown_send_reserves_one_slot_and_no_duplicate_for_claim(setup):
    store, project, product = setup
    pending = action(store, product, project)
    receipt(store, pending, "IN_PROGRESS", age=72)
    store.put(CLAIMS, "same", {
        "project_id": project, "action_id": pending["id"], "status": "UNKNOWN",
    })
    checked(setup)
    action(store, product, project)
    checked(setup, reason="FULL")


def test_ambiguous_failure_reserves_rolling_slot(setup):
    store, project, product = setup
    pending = action(store, product, project)
    receipt(store, pending, "FAILED", error_code="PUBLISH_FAILED")
    action(store, product, project)
    checked(setup, reason="FULL")
    receipt(store, pending, "FAILED", age=25, error_code="PUBLISH_FAILED")
    checked(setup)


def test_old_plan_and_owner_skipped_do_not_fill_capacity(setup):
    store, project, product = setup
    action(store, product, project, current=False)
    action(store, product, project, status="SKIPPED", exp_status="CANCELLED")
    action(store, product, project, telegram_group_review_archived=True)
    action(store, product, project, mode="STANDALONE_POST", current=False, age=17 * 24,
           telegram_group_review_only=True)
    action(store, product, project)
    checked(setup)


@pytest.mark.parametrize("preview_status", ["READY", "RESERVED", "UNKNOWN"])
def test_pool_preview_shares_same_capacity(setup, preview_status):
    store, project, product = setup
    pool_id = str(uuid4())
    store.put(POOL_DRAFTS, pool_id, {
        "id": pool_id, "project_id": project, "product_id": product,
        "status": preview_status, "created_at": NOW.isoformat(),
    })
    checked(setup)
    action(store, product, project)
    checked(setup, reason="FULL")


def test_fresh_review_preview_and_replacement_reserve_one(setup):
    store, project, product = setup
    predecessor = action(store, product, project, mode="STANDALONE_POST", current=False,
                         telegram_group_review_only=True)
    action(store, product, project)
    checked(setup, reason="FULL")
    checked(setup, replace_action_id=predecessor["id"])
    receipt(store, predecessor, "IN_PROGRESS")
    checked(setup, reason="FULL", replace_action_id=predecessor["id"])


def test_scoped_paid_preflight_or_changed_sender_frees_slot(setup):
    store, project, product = setup
    account = 111
    store.put("customer_telegram_connection", project, {
        "project_id": project, "status": "ACTIVE", "telegram_user_id": account,
    })
    paid = action(store, product, project, telegram_draft_account_id=str(account))
    handle = paid["target_url"].split("/")[3]
    store.put("telegram_publisher_access", f"{project}:{handle}", {
        "publisher_account_key": TelegramCommunityRestrictionMemory.account_key_from_user_id(account),
        "checked_at": NOW.isoformat(), "status": "PRECHECK_FAILED", "reason": "PAID_MESSAGE_REQUIRED",
    })
    action(store, product, project, telegram_draft_account_id="222")
    action(store, product, project, telegram_draft_account_id=str(account))
    checked(setup)
    # Uncertain failure does not release a paid-for draft slot.
    row = store.get("telegram_publisher_access", f"{project}:{handle}")
    store.put("telegram_publisher_access", f"{project}:{handle}", {**row, "reason": "TIMEOUT"})
    checked(setup, reason="FULL")


@pytest.mark.parametrize("limit", [True, 0, -1, 11, "2"])
def test_invalid_limit_fails_closed(setup, limit):
    store, project, _ = setup
    store.put(AUTH, project, {"project_id": project, "max_publishes_per_day": limit})
    checked(setup, reason="UNKNOWN")


def test_missing_project_action_fails_closed(setup):
    store, project, product = setup
    action_id, exp_id = str(uuid4()), str(uuid4())
    store.put("distribution_experiment", exp_id, {
        "id": exp_id, "action_id": action_id, "product_id": product, "status": "DRAFT",
    })
    checked(setup, reason="UNKNOWN")


def test_default_limit_and_isolation(setup):
    store, project, product = setup
    second_project, second_product = seed(store)
    store.delete(AUTH, project)
    action(store, second_product, second_project)
    checked(setup)
    action(store, product, project)
    checked(setup, reason="FULL")
    with telegram_draft_capacity(store, product, None, now=NOW):
        pass  # operator research with no customer project keeps its existing behavior


def test_two_workers_share_lock_and_failure_releases_it(setup):
    store, project, product = setup
    with pytest.raises(RuntimeError, match="writer failed"), telegram_draft_capacity(
        store, product, project, now=NOW
    ):
        checked(setup, reason="BUSY")
        raise RuntimeError("writer failed")
    checked(setup)
    with telegram_draft_capacity(store, product, project, now=NOW):
        action(store, product, project)
    checked(setup)


def test_two_workers_on_distinct_projects_do_not_share_lock(setup):
    store, project, product = setup
    second_project, second_product = seed(store)
    with telegram_draft_capacity(store, product, project, now=NOW):
        with telegram_draft_capacity(store, second_product, second_project, now=NOW):
            pass


def test_group_unrecognized_failure_is_still_unknown(setup):
    store, project, product = setup
    pending = action(store, product, project, mode="STANDALONE_POST")
    receipt(store, pending, "FAILED", error_code="OTHER_PROVIDER_FAILURE")
    action(store, product, project)
    checked(setup, reason="FULL")
    receipt(store, pending, "FAILED", error_code="PAID_MESSAGE_REQUIRED")
    checked(setup)


def test_read_only_snapshot_and_writer_share_exact_reservations(setup):
    from app.telegram_draft_capacity import telegram_draft_capacity_snapshot

    store, project, product = setup
    sent = action(store, product, project, status="EXECUTED", exp_status="FINISHED")
    receipt(store, sent, "EXECUTED")
    handle = sent["target_url"].split("/")[3]
    fingerprint = sha256(f"{handle}:1:{sent['content_text'].casefold()}".encode()).hexdigest()
    store.put(GUARD, project, {"project_id": project, "history": [
        {"published_at": NOW.isoformat(), "fingerprint": fingerprint},
    ]})
    pending = action(store, product, project, mode="STANDALONE_POST", current=False,
                     telegram_group_review_only=True)
    receipt(store, pending, "IN_PROGRESS")
    store.put(CLAIMS, "same", {
        "project_id": project, "action_id": pending["id"], "status": "UNKNOWN",
    })
    before = deepcopy(store._payloads)
    snapshot = telegram_draft_capacity_snapshot(store, product, project, now=NOW)
    assert (snapshot.limit, snapshot.confirmed_24h, snapshot.reserved_24h, snapshot.remaining) == (2, 1, 1, 0)
    assert (snapshot.unresolved, snapshot.drafts_24h) == (1, 0)
    assert store._payloads == before
    checked(setup, reason="FULL")


def test_malformed_rows_are_unknown_in_snapshot_and_writer(setup):
    from app.telegram_draft_capacity import telegram_draft_capacity_snapshot

    store, project, product = setup
    store.put("distribution_experiment", str(uuid4()), {
        "id": str(uuid4()), "action_id": str(uuid4()), "product_id": product, "status": "DRAFT",
    })
    with pytest.raises(TelegramDraftCapacityError) as exc:
        telegram_draft_capacity_snapshot(store, product, project, now=NOW)
    assert exc.value.reason == "UNKNOWN"
    checked(setup, reason="UNKNOWN")
