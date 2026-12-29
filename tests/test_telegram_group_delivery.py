"""Customer approval, delivery evidence and intentional release of a group reservation."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import test_customer_telegram_client_publishing as fixture
from telethon.tl.types import Channel
from test_customer_telegram_client_publishing import reset_state as reset_state

from app.distribution_play_service import DISTRIBUTION_PLAY_NAMESPACE
from app.distribution_types import DistributionActionType
from app.runtime_store import get_runtime_store
from app.telegram_client_publishing import (
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    TelegramClientPublishTransportError,
    TelegramPublishTarget,
    TelethonClientPublishTransport,
)


@pytest.fixture
def case():
    transport, client, project, action, target = fixture._cadence_publish_setup()
    base = f"/customer/workspace/{project}"
    url = f"{base}/telegram/actions/{action}"
    store = get_runtime_store()
    product = store.get(fixture.CUSTOMER_PROJECT_NAMESPACE, str(project))["product_id"]
    close = {"expected_target_url": target, "expected_content_text": fixture.APPROVED_CONTENT,
             "edited_text": None, "close_without_sending": True}
    return SimpleNamespace(
        publish=lambda: client.post(f"{url}/publish", json=fixture._confirmed_publish_payload()),
        close=lambda **overrides: client.patch(f"{url}/draft", json={**close, **overrides}),
        row=lambda: client.get(f"{base}/community-actions").json()[0],
        old_plan=lambda: store.delete(DISTRIBUTION_PLAY_NAMESPACE, product),
        transport=transport, store=store, project=project, key=str(action),
    )


def test_confirm_during_spacing_is_visible_before_approval_and_never_sends(case):
    fixture._seed_cadence_receipt(account_id=777001, age=timedelta(minutes=10))
    row = case.row()
    assert row["delivery_status"] == "COOLDOWN" and not row["review_publish_allowed"]
    retry = datetime.fromisoformat(row["delivery_retry_at"])
    assert timedelta(minutes=78) < retry - datetime.now(UTC) <= timedelta(minutes=80)
    assert case.publish().status_code == 409
    assert not case.transport.publish_calls
    assert case.store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, case.key) is None
    case.old_plan()
    saved = case.row()
    assert saved["saved_from_previous_plan"] and saved["delivery_checked_at"]
    assert saved["delivery_status"] == "COOLDOWN"


def test_orphaned_approval_can_be_closed_without_resending_or_deleting_history(case):
    case.old_plan()
    before = case.row()
    assert before["action_status"] == "APPROVED" and before["delivery_status"] == "NOT_SENT"
    assert before["review_close_allowed"] and not before["review_publish_allowed"]
    for change in ({"expected_content_text": "changed"}, {"expected_target_url": "https://t.me/other"},
                   {"close_without_sending": False}, {"edited_text": "new message"}):
        assert case.close(**change).status_code == 409
    assert case.close().status_code == 200
    after = case.row()
    assert after["action_status"] == "SKIPPED" and after["experiment_status"] == "CANCELLED"
    assert after["content_text"] == before["content_text"] and not after["review_close_allowed"]
    assert case.close().status_code == 409 and case.publish().status_code == 409
    assert not case.transport.publish_calls


@pytest.mark.parametrize("error", ["PUBLISH_FAILED", "WRITE_FORBIDDEN", "PAID_MESSAGE_REQUIRED"])
def test_failed_or_uncertain_result_kept_after_plan_change(case, error):
    failure = TelegramClientPublishTransportError(error)
    if error == "PAID_MESSAGE_REQUIRED":
        failure.required_stars = 200
    case.transport.publish_error = failure
    assert case.publish().status_code == 200
    case.old_plan()
    saved = case.row()
    ambiguous = error == "PUBLISH_FAILED"
    assert saved["delivery_status"] == ("DELIVERY_UNKNOWN" if ambiguous else error)
    assert saved["delivery_checked_at"] and not saved["review_publish_allowed"]
    assert saved["review_close_allowed"] is not ambiguous
    if error == "PAID_MESSAGE_REQUIRED":
        assert saved["delivery_stars"] == 200
    assert case.close().status_code == (409 if ambiguous else 200)
    assert len(case.transport.publish_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("price", [None, 200])
async def test_real_transport_checks_current_sender_price_before_sending(monkeypatch, price):
    transport = TelethonClientPublishTransport()
    entity = MagicMock(spec=Channel)
    entity.id, entity.megagroup = 77, True
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
        get_entity=AsyncMock(return_value=entity), send_message=AsyncMock(),
    )
    monkeypatch.setattr(transport, "_client", lambda _: client)
    check = AsyncMock(return_value=price)
    monkeypatch.setattr("app.telegram_paid_messages.group_message_price", check)
    with pytest.raises(TelegramClientPublishTransportError) as caught:
        await transport.publish(
            session="fixture", target=TelegramPublishTarget("group_fixture", None),
            action_type=DistributionActionType.STANDALONE_POST, text="Hello",
        )
    assert caught.value.code == ("PAID_MESSAGE_REQUIRED" if price else "MESSAGE_PRICE_UNKNOWN")
    assert caught.value.required_stars == price
    check.assert_awaited_once_with(client, entity)
    client.send_message.assert_not_awaited()


def test_spacing_rejects_before_approval_then_expires_without_claiming_approval():
    transport = fixture.FakeTelegramClientTransport()
    fixture._enable_client_publish(transport)
    client, preview = fixture._registered_client()
    project = preview.project_id
    fixture._connect(client, project)
    product, action = fixture._product_and_action(approve=False)
    fixture._bind_project_to_product(project, product)
    fixture._select_client_owned(client, project)
    fixture._seed_cadence_receipt(account_id=777001, age=timedelta(minutes=10))
    base = f"/customer/workspace/{project}"
    url = f"{base}/telegram/actions/{action}/publish"
    response = client.post(url, json={**fixture._confirmed_publish_payload(), "confirm_approval": True})
    assert response.status_code == 409 and "90 minutes" in response.text
    [row] = client.get(f"{base}/community-actions").json()
    assert row["action_status"] == "PREPARED" and row["delivery_status"] == "COOLDOWN"
    assert not row["review_close_allowed"] and not transport.publish_calls
    store = get_runtime_store()
    [prior] = store.list_namespace(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE)
    prior["published_at"] = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    store.put(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, prior["action_id"], prior)
    [ready] = client.get(f"{base}/community-actions").json()
    assert ready["action_status"] == "PREPARED" and ready["delivery_status"] is None
    assert ready["review_publish_allowed"] and not ready["review_close_allowed"]


def test_confirmed_receipt_wins_over_stale_approval_without_writing_or_retrying(case):
    assert case.publish().json()["outcome"] == "EXECUTED"
    action = case.store.get("distribution_action", case.key)
    action.update(status="APPROVED", executed_at=None)
    case.store.put("distribution_action", case.key, action)
    row = case.row()
    assert row["action_status"] == row["execution_outcome"] == "EXECUTED"
    assert not any(row[k] for k in (
        "review_queue_eligible", "review_close_allowed", "review_publish_allowed", "review_edit_allowed",
    ))
    assert case.store.get("distribution_action", case.key) == action
    assert case.close().status_code == 409
    assert len(case.transport.publish_calls) == 1


def test_close_and_publish_do_not_race_or_close_in_progress(case):
    from app.database_advisory_lock import runtime_advisory_lock
    from app.telegram_group_delivery import GROUP_LOCK

    with runtime_advisory_lock(case.store, GROUP_LOCK, str(case.project)) as acquired:
        assert acquired and case.close().status_code == 409
        assert case.publish().status_code == 409
    case.store.put(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, case.key, {
        "action_id": case.key, "outcome": "IN_PROGRESS", "message": "Checking",
        "created_at": datetime.now(UTC).isoformat(), "metadata": {"telegram_user_id": 777001},
    })
    case.old_plan()
    assert case.row()["delivery_status"] == "DELIVERY_UNKNOWN"
    assert case.close().status_code == case.publish().status_code == 409
    assert not case.transport.publish_calls


def test_price_change_at_dispatch_maps_only_explicit_payment_denial():
    from telethon.errors import RPCError

    refusal = TelethonClientPublishTransport()._safe_error(
        RPCError(None, "ALLOW_PAYMENT_REQUIRED_200", 403), "PUBLISH_FAILED",
    )
    assert refusal.code == "PAID_MESSAGE_REQUIRED" and refusal.required_stars == 200
