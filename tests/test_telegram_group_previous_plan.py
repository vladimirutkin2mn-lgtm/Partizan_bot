"""Exercise group draft reservations left behind by a replaced distribution plan."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import test_telegram_draft_ranking as ranking
import test_telegram_group_review_end_to_end as project
from test_telegram_draft_ranking import QUESTION
from test_telegram_draft_ranking import mixed as mixed
from test_telegram_group_conversation import GROUP_URL, NEXT_STATEMENT, STATEMENT, _refresh

from app.config import get_settings
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_service import distribution_execution_service
from app.telegram_client_publishing import customer_telegram_client_publish_service
from app.telegram_sender_formats import REVIEWED_SCOPE, reviewed_eligibility

NEW_QUESTION = "Как выбрать время для первой встречи?"
EDITED = "Я бы выбрала знакомство в небольшом кругу."


@pytest.fixture(autouse=True)
def unique_sender(monkeypatch):
    # The store outlives each test. One active account cannot belong to two owners.
    account = uuid4().int >> 80
    monkeypatch.setattr(project, "ACCOUNT_ID", account)
    monkeypatch.setattr(ranking, "ACCOUNT_ID", account)


def _bound_draft(m, monkeypatch, text, *, hours=44):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(customer_telegram_client_publish_service, "readiness_blocker", lambda: None)
    monkeypatch.setattr(customer_telegram_client_publish_service, "is_connected", lambda _: True)
    sender = m.identity.model_copy(update={
        "profile_config": {**m.identity.profile_config, "rollout_scope": REVIEWED_SCOPE},
        "eligibility": reviewed_eligibility(),
    })
    distribution_control_plane_service._persist_identity(sender)
    row, _ = _refresh(m, monkeypatch, text, number=40, expected_draftable=1)
    assert row["reason"] == "ELIGIBLE"
    first = m.sweep()
    assert first.waiting_approval_count == 1, first
    [draft] = m.queue()
    assert not draft["review_only"] and draft["review_queue_eligible"], draft
    key = draft["action_id"]
    old = m.store.get("distribution_action", key)
    assert old["status"] == "PREPARED" and old["distribution_identity_id"] == str(sender.id)
    assert old["campaign_slot_id"]
    if not hours:
        return old
    # Normal sender-bound drafts in d8c592cf did not have preview context markers.
    for name in (
        "telegram_group_message_id", "telegram_group_message_hash", "telegram_group_excerpt_hash",
        "telegram_reply_context_hash", "telegram_draft_entity_id",
    ):
        old["operational_metadata"].pop(name, None)
    if old["action_type"] == "STANDALONE_POST":
        old["operational_metadata"].pop("telegram_draft_account_id", None)
    # Move the original observation, draft and immutable preparation record together.
    prepared = datetime.now(UTC) - timedelta(hours=hours)
    old["prepared_at"] = prepared.isoformat().replace("+00:00", "Z")
    m.store.put("distribution_action", key, old)
    basis = m.store.get("distribution_action_basis", key)
    basis["prepared_at"] = prepared.isoformat()
    m.store.put("distribution_action_basis", key, basis)
    source = m.store.get("audience_distribution_opportunity", old["opportunity_id"])
    checked = (prepared - timedelta(minutes=1)).isoformat()
    source["metadata"]["source_checked_at"] = checked
    source["metadata"]["research_last_native_checked_at"] = checked
    source["metadata"]["publisher_participation_preflight"]["checked_at"] = checked
    source["metadata"]["recent_context"][0]["published_at"] = (prepared - timedelta(minutes=3)).isoformat()
    m.store.put("audience_distribution_opportunity", old["opportunity_id"], source)
    return old


@pytest.mark.parametrize("before,after", [
    pytest.param(QUESTION, NEXT_STATEMENT, id="reply-to-group"),
    pytest.param(STATEMENT, QUESTION, id="group-to-reply"),
    pytest.param(QUESTION, NEW_QUESTION, id="reply-to-new-reply"),
    pytest.param(STATEMENT, NEXT_STATEMENT, id="group-to-group"),
])
def test_previous_plan_bound_group_draft_can_be_replaced_once(mixed, monkeypatch, before, after):
    m = mixed
    old = _bound_draft(m, monkeypatch, before)
    assert old["action_type"] == ("REPLY" if before == QUESTION else "STANDALONE_POST")
    row, _ = _refresh(m, monkeypatch, after, number=43)
    assert row["access"] == "READY" and row["latest_message_id"] == 43
    [previous] = m.queue()
    assert previous["action_id"] == old["id"] and previous["action_status"] == "PREPARED"
    if not (before == STATEMENT and after == NEXT_STATEMENT):
        assert previous["saved_from_previous_plan"] and not previous["review_publish_allowed"]
    assert m.sweep().waiting_approval_count == 1, row
    archive, current = sorted(m.queue(), key=lambda draft: not draft["saved_from_previous_plan"])
    assert archive["action_id"] == old["id"] and archive["content_text"] == old["content_text"]
    assert archive["saved_from_previous_plan"] and not archive["review_publish_allowed"]
    assert current["action_type"] == ("STANDALONE_POST" if after == NEXT_STATEMENT else "REPLY")
    assert current["target_url"] == (GROUP_URL if after == NEXT_STATEMENT else f"{GROUP_URL}/43")
    assert current["action_status"] == "PREPARED" and current["review_queue_eligible"]
    assert current["review_publish_allowed"]
    # The next search may assign new play and opportunity IDs to the exact same message.
    latest = m.store.get("audience_distribution_map", str(m.product.id))["opportunities"][0]
    published = latest["metadata"]["recent_context"][0]["published_at"]
    _refresh(m, monkeypatch, after, number=43, published_at=published)
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 2
    [visible] = [draft for draft in m.queue() if draft["review_queue_eligible"]]
    assert visible["action_id"] == current["action_id"] and visible["review_publish_allowed"]


@pytest.mark.parametrize("before,after,number", [
    pytest.param(QUESTION, QUESTION, 40, id="same-reply"),
    pytest.param(STATEMENT, NEXT_STATEMENT, 43, id="group-new-message"),
])
def test_same_target_returns_to_review_without_generation(mixed, monkeypatch, before, after, number):
    m = mixed
    old = _bound_draft(m, monkeypatch, before, hours=0 if number == 40 else 2)
    prior = m.store.get("audience_distribution_opportunity", old["opportunity_id"])
    published = prior["metadata"]["recent_context"][0]["published_at"] if number == 40 else None
    _refresh(m, monkeypatch, after, number=number, published_at=published)
    m.sweep()
    [current] = m.queue()
    assert current["action_id"] == old["id"] and current["content_text"] == old["content_text"]
    assert current["target_url"] == old["target_url"] and current["action_status"] == "PREPARED"
    assert current["review_queue_eligible"] and current["review_publish_allowed"]
    assert current["review_restored"] and not current["saved_from_previous_plan"]
    assert m.composer.await_count == 1


@pytest.mark.parametrize("case", ["reply-edited", "reconnected", "closed-group"])
def test_matching_public_url_alone_never_restores_a_bound_group_draft(mixed, monkeypatch, case):
    m = mixed
    reply = case == "reply-edited"
    old = _bound_draft(m, monkeypatch, QUESTION if reply else STATEMENT, hours=0 if reply else 2)
    prior = m.store.get("audience_distribution_opportunity", old["opportunity_id"])
    if case == "reconnected":
        connection = m.store.get("customer_telegram_connection", str(m.project))
        connection["connected_at"] = (datetime.now(UTC) - timedelta(minutes=4)).isoformat()
        m.store.put("customer_telegram_connection", str(m.project), connection)
    _refresh(
        m, monkeypatch, NEW_QUESTION if reply else NEXT_STATEMENT, number=40 if reply else 43,
        published_at=prior["metadata"]["recent_context"][0]["published_at"] if reply else None,
        group_access="NO_WRITE_ACCESS" if case == "closed-group" else "READY",
    )
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 1
    [previous] = m.queue()
    assert previous["action_id"] == old["id"] and not previous["review_publish_allowed"]


@pytest.mark.parametrize("case", [
    "recent", "edited", "approved", "changed-peer", "no-access", "writer-failed", "concurrent-edit",
])
def test_ineligible_or_failed_group_replacement_preserves_original(mixed, monkeypatch, case):
    m = mixed
    old = _bound_draft(m, monkeypatch, QUESTION, hours=2 if case == "recent" else 44)
    key = old["id"]

    def edit():
        distribution_execution_service.update_customer_telegram_draft(
            UUID(key), expected_target_url=old["target_url"], expected_content_text=old["content_text"],
            edited_text=EDITED,
        )

    if case == "edited":
        edit()
    if case == "approved":
        distribution_execution_service.approve(UUID(key))
    if case == "changed-peer":
        m.group.metadata["telegram_entity_id"] += 1
    original = m.store.get("distribution_action", key)
    _refresh(m, monkeypatch, NEXT_STATEMENT, number=43,
             group_access="NO_WRITE_ACCESS" if case == "no-access" else "READY")
    if case == "writer-failed":
        m.composer.side_effect = ValueError("Synthetic writer failure")
    if case == "concurrent-edit":
        replace = m.store.replace_snapshots

        def edit_before_save(changes):
            if any(ns == "distribution_action" and action == key for ns, action, _, _ in changes):
                edit()
            return replace(changes)

        monkeypatch.setattr(m.store, "replace_snapshots", edit_before_save)
    assert not m.sweep().waiting_approval_count
    assert m.composer.await_count == (2 if case in {"writer-failed", "concurrent-edit"} else 1)
    if case == "concurrent-edit":
        original["content_text"] = EDITED
    assert m.store.get("distribution_action", key) == original
    [previous] = m.queue()
    assert previous["action_id"] == key and previous["action_status"] == original["status"]
    assert previous["content_text"] == original["content_text"]
    assert not previous["review_publish_allowed"]


@pytest.mark.parametrize("protection", [
    "receipt", "delivery", "missing-native-fields", "slot-changed", "ambiguous", "basis-changed",
])
def test_protected_previous_plan_is_not_restored_or_replaced(mixed, monkeypatch, protection):
    from app.telegram_message_cadence import CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE

    m = mixed
    old = _bound_draft(m, monkeypatch, STATEMENT)
    key = old["id"]
    if protection == "receipt":
        m.store.put(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, key, {"status": "UNKNOWN"})
    if protection == "delivery":
        old["operational_metadata"]["customer_execution_request_id"] = str(uuid4())
        m.store.put("distribution_action", key, old)
    if protection == "missing-native-fields":
        source = m.store.get("audience_distribution_opportunity", old["opportunity_id"])
        source.pop("icp_id")
        m.store.put("audience_distribution_opportunity", old["opportunity_id"], source)
    if protection == "slot-changed":
        old["campaign_slot_id"] = str(uuid4())
        m.store.put("distribution_action", key, old)
    if protection == "ambiguous":
        exp = m.store.get("distribution_experiment", old["experiment_id"])
        other = {**old, "id": str(uuid4()), "experiment_id": str(uuid4()), "action_type": "REPLY",
                 "target_url": f"{GROUP_URL}/11", "status": "APPROVED"}
        m.store.put("distribution_action", other["id"], other)
        m.store.put("distribution_experiment", other["experiment_id"], {
            **exp, "id": other["experiment_id"], "status": "APPROVED", "action_id": other["id"],
        })
    if protection == "basis-changed":
        basis = m.store.get("distribution_action_basis", key)
        m.store.put("distribution_action_basis", key, {**basis, "target_fingerprint": "mismatch"})
    _refresh(m, monkeypatch, NEXT_STATEMENT, number=43)
    assert m.store.get("distribution_action", key) == old
    assert not m.sweep().waiting_approval_count
    assert m.composer.await_count == 1


def test_restored_standalone_skip_releases_group_without_reusing_original_action_id(mixed, monkeypatch):
    m = mixed
    old = _bound_draft(m, monkeypatch, STATEMENT, hours=2)
    row, _ = _refresh(m, monkeypatch, NEXT_STATEMENT, number=43)
    assert row["draft_reason"] == "RECENT"
    [current] = m.queue()
    assert current["review_publish_allowed"] and current["review_queue_eligible"]
    distribution_execution_service.update_customer_telegram_draft(
        UUID(old["id"]), expected_target_url=old["target_url"],
        expected_content_text=old["content_text"], edited_text=None,
    )
    _refresh(m, monkeypatch, "Сегодня вечером будет встреча для новичков.", number=44, expected_draftable=1)
    assert m.sweep().waiting_approval_count == 1
    [new] = [item for item in m.queue() if item["review_queue_eligible"]]
    assert new["action_id"] != old["id"] and new["action_type"] == "STANDALONE_POST"
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 2


def test_restored_group_draft_cannot_follow_changed_assignment(mixed, monkeypatch):
    m = mixed
    old = _bound_draft(m, monkeypatch, STATEMENT, hours=2)
    _refresh(m, monkeypatch, NEXT_STATEMENT, number=43)
    [current] = m.queue()
    assert current["review_publish_allowed"]
    slot = m.store.get("campaign_slot", old["campaign_slot_id"])
    m.store.put("campaign_slot", slot["id"], {**slot, "status": "COMPLETED"})
    replacement = {**slot, "id": str(uuid4())}
    m.store.put("campaign_slot", replacement["id"], replacement)
    [current] = m.queue()
    assert not current["review_publish_allowed"]
    assert not m.sweep().waiting_approval_count and m.composer.await_count == 1


def test_review_can_replace_an_old_standalone_even_if_old_language_blocks_restoration(mixed, monkeypatch):
    from app import telegram_previous_group_drafts

    m = mixed
    old = _bound_draft(m, monkeypatch, STATEMENT)
    monkeypatch.setattr(telegram_previous_group_drafts, "action_language_allowed", lambda *_: False)
    _refresh(m, monkeypatch, NEXT_STATEMENT, number=43)
    [prior] = m.queue()
    assert prior["saved_from_previous_plan"] and not prior["review_publish_allowed"]
    assert m.sweep().waiting_approval_count == 1
    [fresh] = [draft for draft in m.queue() if draft["review_queue_eligible"]]
    assert fresh["action_id"] != old["id"] and fresh["action_type"] == "STANDALONE_POST"
    assert fresh["review_publish_allowed"] and m.composer.await_count == 2
