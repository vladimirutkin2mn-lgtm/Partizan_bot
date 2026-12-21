from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.audience_intelligence_service import AUDIENCE_OPPORTUNITY_NAMESPACE, audience_intelligence_service
from app.customer_account import customer_account_service
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_service import (
    DISTRIBUTION_ACTION_NAMESPACE,
    DISTRIBUTION_EXPERIMENT_NAMESPACE,
    distribution_execution_service,
)
from app.distribution_play_service import DISTRIBUTION_PLAY_NAMESPACE, distribution_play_service
from app.growth_balance import growth_balance_service
from app.icp_service import icp_service
from app.main import app
from app.product_intake import product_intake_service
from app.product_revisions import product_revision
from app.provider_secret_store import PROVIDER_SECRET_NAMESPACE
from app.runtime_store import get_runtime_store
from app.telegram_client_publishing import (
    CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    CustomerTelegramClientPublishError,
    TelegramChannelInviteSnapshot,
    TelegramClientIdentity,
    TelegramClientPublishTransportError,
    TelegramLoginCompleteResult,
    TelegramLoginStartResult,
    TelegramPublishRequest,
    TelegramPublishResult,
    customer_telegram_client_publish_service,
)
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry
from app.telegram_native_attribution import telegram_native_attribution_service
from app.telegram_profile_conversion_pack import (
    telegram_profile_conversion_pack_service,
)

APPROVED_TARGET = "https://t.me/relationship_group"
APPROVED_CONTENT = "A useful relationship reflection for the group."


class FakeTelegramClientTransport:
    def __init__(self) -> None:
        self.begin_calls: list[str] = []
        self.complete_calls: list[dict] = []
        self.publish_calls: list[dict] = []
        self.invite_create_calls: list[dict] = []
        self.invite_read_calls: list[dict] = []
        self.invite_usage = 0
        self.invite_requested = 0
        self.require_password = False
        self.publish_error: TelegramClientPublishTransportError | None = None

    async def begin_login(self, phone_number: str) -> TelegramLoginStartResult:
        self.begin_calls.append(phone_number)
        return TelegramLoginStartResult(
            session="temporary-secret-session",
            phone_code_hash="secret-code-hash",
        )

    async def complete_login(
        self,
        *,
        session: str,
        phone_number: str,
        phone_code_hash: str,
        code: str,
        password: str | None,
    ) -> TelegramLoginCompleteResult:
        self.complete_calls.append(
            {
                "session": session,
                "phone_number": phone_number,
                "phone_code_hash": phone_code_hash,
                "code": code,
                "password": password,
            }
        )
        if self.require_password and password is None:
            return TelegramLoginCompleteResult(
                session="temporary-secret-session-after-code",
                password_required=True,
            )
        return TelegramLoginCompleteResult(
            session="authorised-customer-session-secret",
            identity=TelegramClientIdentity(
                user_id=777001,
                username="founder_account",
                display_name="Founder Account",
            ),
        )

    async def create_channel_invite(
        self,
        *,
        session: str,
        channel_username: str,
        title: str,
    ) -> TelegramChannelInviteSnapshot:
        self.invite_create_calls.append(
            {
                "session": session,
                "channel_username": channel_username,
                "title": title,
            }
        )
        return TelegramChannelInviteSnapshot(
            link="https://t.me/+nativeExperimentInvite",
            usage=self.invite_usage,
            requested=self.invite_requested,
            revoked=False,
        )

    async def channel_invite(
        self,
        *,
        session: str,
        channel_username: str,
        link: str,
    ) -> TelegramChannelInviteSnapshot:
        self.invite_read_calls.append(
            {
                "session": session,
                "channel_username": channel_username,
                "link": link,
            }
        )
        return TelegramChannelInviteSnapshot(
            link=link,
            usage=self.invite_usage,
            requested=self.invite_requested,
            revoked=False,
        )

    async def publish(
        self,
        *,
        session: str,
        target,
        action_type,
        text: str,
    ) -> TelegramPublishResult:
        self.publish_calls.append(
            {
                "session": session,
                "target": target,
                "action_type": action_type,
                "text": text,
            }
        )
        if self.publish_error is not None:
            raise self.publish_error
        return TelegramPublishResult(
            peer_id=123456,
            message_id=88,
            published_at=datetime(2026, 9, 8, 16, 0, tzinfo=UTC),
            executed_url="https://t.me/relationship_group/88",
        )


@pytest.fixture(autouse=True)
def reset_state():
    settings = customer_telegram_client_publish_service._settings
    previous = {
        "provider": settings.telegram_client_publish_provider,
        "public_ready": settings.telegram_client_publish_public_ready,
        "api_id": settings.telegram_client_publish_api_id,
        "api_hash": settings.telegram_client_publish_api_hash,
        "encryption_key": settings.provider_secret_encryption_key,
        "research_ready": settings.telegram_research_public_ready,
    }
    previous_transport = customer_telegram_client_publish_service._transport

    settings.telegram_client_publish_provider = "unavailable"
    settings.telegram_client_publish_public_ready = False
    settings.telegram_client_publish_api_id = None
    settings.telegram_client_publish_api_hash = None
    settings.provider_secret_encryption_key = None
    settings.telegram_research_public_ready = False

    customer_account_service.reset()
    customer_funnel_service.reset()
    growth_balance_service.reset()
    product_intake_service.reset()
    icp_service.reset()
    audience_intelligence_service.reset()
    distribution_play_service.reset()
    distribution_control_plane_service.reset()
    distribution_execution_service.reset()
    customer_telegram_client_publish_service.reset()
    telegram_profile_conversion_pack_service.reset()
    telegram_native_attribution_service.reset()
    get_runtime_store().clear_namespace(PROVIDER_SECRET_NAMESPACE)
    try:
        yield
    finally:
        customer_telegram_client_publish_service._transport = previous_transport
        settings.telegram_client_publish_provider = previous["provider"]
        settings.telegram_client_publish_public_ready = previous["public_ready"]
        settings.telegram_client_publish_api_id = previous["api_id"]
        settings.telegram_client_publish_api_hash = previous["api_hash"]
        settings.provider_secret_encryption_key = previous["encryption_key"]
        settings.telegram_research_public_ready = previous["research_ready"]


def _enable_client_publish(transport: FakeTelegramClientTransport) -> None:
    settings = customer_telegram_client_publish_service._settings
    settings.telegram_client_publish_provider = "telethon"
    settings.telegram_client_publish_public_ready = True
    settings.telegram_client_publish_api_id = 12345
    settings.telegram_client_publish_api_hash = SecretStr("app-api-hash-secret")
    settings.provider_secret_encryption_key = SecretStr(Fernet.generate_key().decode("ascii"))
    customer_telegram_client_publish_service._transport = transport


def _registered_client(email="telegram-client-owned@example.com") -> tuple[TestClient, object]:
    client = TestClient(app)
    preview = customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief="AI bookkeeping assistant for US freelancers with a monthly subscription.",
            website_url="https://example.com",
            market="United States",
            goal="Get paying customers",
            budget_usd=1000,
        )
    )
    response = client.post(
        "/customer/account/register",
        json={
            "email": email,
            "password": "correct-horse-42",
            "project_id": str(preview.project_id),
            "customer_token": preview.customer_token,
        },
    )
    assert response.status_code == 200
    return client, preview


def _connect(client: TestClient, project_id) -> None:
    started = client.post(
        f"/customer/workspace/{project_id}/telegram/connection/start",
        json={"phone_number": "+15551234567"},
    )
    assert started.status_code == 200
    challenge_id = started.json()["challenge_id"]
    confirmed = client.post(
        f"/customer/workspace/{project_id}/telegram/connection/confirm",
        json={"challenge_id": challenge_id, "code": "12345"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "ACTIVE"


def _save_group_evidence(product_id, opportunity_id):
    store = get_runtime_store()
    checked = datetime.now(UTC).isoformat()
    product = store.get("product_intake", product_id)["product"]
    evidence = {
        "native_research_status": "VERIFIED", "surface_kind": "GROUP",
        "handle": "relationship_group", "telegram_entity_id": 123456,
        "group_evidence_version": 1, "member_count": 80, "source_checked_at": checked,
        "community_fit_pass": True, "product_revision_id": product_revision(product),
        "recent_context": [{
            "message_id": 34, "text": "How can we improve communication in our relationship?",
            "published_at": checked,
        }],
    }
    row = store.get(AUDIENCE_OPPORTUNITY_NAMESPACE, opportunity_id)
    row["metadata"].update(evidence)
    store.put(AUDIENCE_OPPORTUNITY_NAMESPACE, opportunity_id, row)
    TelegramCommunityRegistry(store).upsert(
        product_id=product_id, canonical_key="telegram:123456:community", kind="GROUP",
        title="Relationship group", url=APPROVED_TARGET, metadata=evidence,
    )


def _product_and_action(*, approve: bool = True) -> tuple[str, str]:
    client = TestClient(app)
    response = client.post(
        "/v1/products",
        json={
            "brief": (
                "Product: Oracle\n"
                "Description: AI entertainment product with personalized relationship readings.\n"
                "Problem: People want clarity when relationships feel uncertain.\n"
                "Value proposition: Personalized readings available on demand.\n"
                "Market: US\n"
                "Language: English\n"
                "Budget: 200\n"
                "Goal: Acquire 100 paid users"
            )
        },
    )
    product_id = response.json()["product"]["id"]
    assert client.post(f"/v1/products/{product_id}/confirm").status_code == 200
    assert client.post(f"/v1/products/{product_id}/icps/generate").status_code == 200
    assert client.post(f"/v1/products/{product_id}/distribution/discover").status_code == 200

    identity = client.post(
        "/v1/distribution-identities",
        json={
            "platform": "TELEGRAM",
            "theme": "Relationship advice",
            "language": "English",
            "public_positioning": "Founder account",
            "profile_config": {},
            "allowed_opportunity_kinds": ["GROUP"],
            "allowed_actions": ["STANDALONE_POST"],
        },
    )
    assert identity.status_code == 201
    slot = client.post(
        f"/v1/products/{product_id}/campaign-slots",
        json={
            "distribution_identity_id": identity.json()["id"],
            "status": "ACTIVE",
            "attribution_route": "https://partizan.example/relationships",
        },
    )
    assert slot.status_code == 201
    plays = client.post(f"/v1/products/{product_id}/distribution-plays/generate")
    assert plays.status_code == 200
    play = next(
        item
        for item in plays.json()["plays"]
        if item["tactic_id"] == "telegram_group_post" and item["status"] == "READY"
    )
    prepared = client.post(
        f"/v1/products/{product_id}/distribution-plays/{play['id']}/actions/prepare",
        json={
            "destination_url": "https://example.com/oracle",
            "target_url": APPROVED_TARGET,
            "content_text": APPROVED_CONTENT,
        },
    )
    assert prepared.status_code == 200
    action_id = prepared.json()["action"]["id"]
    _save_group_evidence(product_id, prepared.json()["action"]["opportunity_id"])
    if approve:
        assert client.post(f"/v1/distribution-actions/{action_id}/approve").status_code == 200
    return product_id, action_id


def _bind_project_to_product(project_id, product_id: str) -> None:
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
    assert project is not None
    project["product_id"] = product_id
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), project)


def _select_client_owned(client: TestClient, project_id) -> None:
    response = client.put(
        f"/customer/workspace/{project_id}/channels",
        json={"channels": [{"platform": "TELEGRAM", "publisher_mode": "CLIENT_OWNED"}]},
    )
    assert response.status_code == 200


def _confirmed_publish_payload() -> dict:
    return {
        "confirm_publish": True,
        "expected_target_url": APPROVED_TARGET,
        "expected_content_text": APPROVED_CONTENT,
    }


def _cadence_publish_setup(*, channel_comment=False):
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)
    target = APPROVED_TARGET
    if channel_comment:
        target = "https://t.me/relationship_channel/501"
        store = get_runtime_store()
        action = store.get(DISTRIBUTION_ACTION_NAMESPACE, action_id)
        action.update(action_type="COMMENT", target_url=target)
        store.put(DISTRIBUTION_ACTION_NAMESPACE, action_id, action)
    return transport, client, preview.project_id, UUID(action_id), target


def _update_saved_group(project_id, **changes):
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
    row = next(
        row for row in TelegramCommunityRegistry(store).list_for_product(project["product_id"])
        if row["url"] == APPROVED_TARGET
    )
    row["native_snapshot"].update(changes)
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row)
    return project


def test_small_group_blocks_already_approved_message_before_any_attempt():
    transport, client, project_id, action_id, _ = _cadence_publish_setup()
    _update_saved_group(project_id, member_count=5)
    response = client.post(
        f"/customer/workspace/{project_id}/telegram/actions/{action_id}/publish",
        json=_confirmed_publish_payload(),
    )
    assert response.status_code == 409
    assert "suitability" in response.json()["detail"]
    assert not transport.publish_calls
    assert customer_telegram_client_publish_service.get_receipt(action_id) is None
    assert distribution_execution_service.get_action(action_id).status.value == "APPROVED"


@pytest.mark.asyncio
async def test_internal_group_reply_rechecks_activity_before_sending():
    transport, _, project_id, action_id, target = _cadence_publish_setup()
    store = get_runtime_store()
    action = store.get(DISTRIBUTION_ACTION_NAMESPACE, str(action_id))
    action.update(action_type="REPLY", target_url=f"{target}/34")
    store.put(DISTRIBUTION_ACTION_NAMESPACE, str(action_id), action)
    project = _update_saved_group(project_id, recent_context=[{
        "message_id": 34, "text": "An old conversation", "published_at": "2023-02-01T10:00:00+00:00",
    }])
    with pytest.raises(CustomerTelegramClientPublishError, match="suitability"):
        await customer_telegram_client_publish_service.publish_internal(
            project_id, project, action_id, TelegramPublishRequest(),
        )
    assert not transport.publish_calls
    assert customer_telegram_client_publish_service.get_receipt(action_id) is None


def _seed_cadence_receipt(
    *, account_id: int, age: timedelta, channel: str | None = None, post_id: int | None = None,
) -> None:
    action_id = uuid4()
    published_at = (datetime.now(UTC) - age).isoformat()
    get_runtime_store().put(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, str(action_id), {
        "action_id": str(action_id),
        "outcome": "EXECUTED",
        "message": "A confirmed send for another project.",
        "created_at": published_at,
        "published_at": published_at,
        "metadata": {
            "telegram_user_id": account_id,
            "project_id": str(uuid4()),
            "action_type": "COMMENT" if channel else "STANDALONE_POST",
            "target_username": channel or "different_group",
            "comment_to_message_id": post_id,
        },
    })


@pytest.mark.parametrize(("other_account", "expected_status"), [(777001, 409), (777002, 200)])
def test_account_spacing_uses_receipts_from_another_project(other_account: int, expected_status: int):
    transport, client, project_id, action_id, _ = _cadence_publish_setup()
    _seed_cadence_receipt(account_id=other_account, age=timedelta(minutes=30))
    published = client.post(
        f"/customer/workspace/{project_id}/telegram/actions/{action_id}/publish",
        json=_confirmed_publish_payload(),
    )
    assert published.status_code == expected_status, published.text
    if expected_status == 409:
        assert "Wait 90 minutes" in published.json()["detail"]
        assert customer_telegram_client_publish_service.get_receipt(action_id) is None
        assert not transport.publish_calls
    else:
        assert published.json()["outcome"] == "EXECUTED"
        assert len(transport.publish_calls) == 1


def test_channel_spacing_applies_before_account_interval_and_normalizes_username():
    transport, client, project_id, action_id, target = _cadence_publish_setup(channel_comment=True)
    _seed_cadence_receipt(
        account_id=777001, age=timedelta(minutes=30), channel="RELATIONSHIP_CHANNEL", post_id=450,
    )
    published = client.post(
        f"/customer/workspace/{project_id}/telegram/actions/{action_id}/publish",
        json={**_confirmed_publish_payload(), "expected_target_url": target},
    )
    assert published.status_code == 409, published.text
    assert "Wait 24 hours" in published.json()["detail"]
    assert customer_telegram_client_publish_service.get_receipt(action_id) is None
    assert not transport.publish_calls


@pytest.mark.parametrize(
    ("error_code", "expected_message"),
    [("CHANNEL_POST_GAP", "Skip at least two posts"), ("CHANNEL_POST_GAP_CHECK_FAILED", "try again later")],
)
def test_channel_gap_uses_previous_post_and_keeps_reviewed_draft_for_later(
    error_code: str, expected_message: str,
):
    transport, client, project_id, action_id, target = _cadence_publish_setup(channel_comment=True)
    _seed_cadence_receipt(
        account_id=777001, age=timedelta(hours=25), channel="relationship_channel", post_id=450,
    )
    transport.publish_error = TelegramClientPublishTransportError(error_code)
    published = client.post(
        f"/customer/workspace/{project_id}/telegram/actions/{action_id}/publish",
        json={**_confirmed_publish_payload(), "expected_target_url": target},
    )
    assert published.status_code == 409, published.text
    assert expected_message in published.json()["detail"]
    assert transport.publish_calls[0]["target"].previous_channel_post_id == 450
    assert customer_telegram_client_publish_service.get_receipt(action_id) is None
    draft = distribution_execution_service.get_action(action_id)
    assert draft.status.value == "APPROVED"
    assert str(draft.target_url) == target
    assert draft.content_text == APPROVED_CONTENT


def test_client_owned_telegram_connection_is_fail_closed_by_default() -> None:
    client, preview = _registered_client()
    response = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/connection/start",
        json={"phone_number": "+15551234567"},
    )
    assert response.status_code == 409
    assert "unavailable" in response.json()["detail"].lower()


def test_login_session_and_phone_are_encrypted_and_never_returned_to_browser() -> None:
    transport = FakeTelegramClientTransport()
    transport.require_password = True
    _enable_client_publish(transport)
    client, preview = _registered_client()

    started = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/connection/start",
        json={"phone_number": "+15551234567"},
    )
    assert started.status_code == 200
    assert "+15551234567" not in started.text
    assert "temporary-secret-session" not in started.text
    assert "secret-code-hash" not in started.text

    persisted_secrets = get_runtime_store().list_namespace(PROVIDER_SECRET_NAMESPACE)
    assert persisted_secrets
    persisted_text = str(persisted_secrets)
    for secret in ("+15551234567", "temporary-secret-session", "secret-code-hash"):
        assert secret not in persisted_text

    challenge_id = started.json()["challenge_id"]
    password_step = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/connection/confirm",
        json={"challenge_id": challenge_id, "code": "12345"},
    )
    assert password_step.status_code == 200
    assert password_step.json()["status"] == "PASSWORD_REQUIRED"
    assert "12345" not in password_step.text
    assert "temporary-secret-session-after-code" not in password_step.text

    connected = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/connection/confirm",
        json={
            "challenge_id": challenge_id,
            "code": "12345",
            "password": "two-factor-secret",
        },
    )
    assert connected.status_code == 200
    assert connected.json()["status"] == "ACTIVE"
    assert connected.json()["telegram_user_id"] == 777001
    for secret in (
        "authorised-customer-session-secret",
        "app-api-hash-secret",
        "two-factor-secret",
    ):
        assert secret not in connected.text

    safe_status = client.get(f"/customer/workspace/{preview.project_id}/telegram/connection")
    assert safe_status.status_code == 200
    assert safe_status.json()["username"] == "founder_account"
    assert "session" not in safe_status.text.lower()

    channel = next(
        item
        for item in client.get(f"/customer/workspace/{preview.project_id}/channels").json()
        if item["platform"] == "TELEGRAM"
    )
    assert channel["connected"] is True


def test_research_readiness_alone_still_cannot_enable_client_owned_publish() -> None:
    settings = customer_telegram_client_publish_service._settings
    settings.telegram_research_public_ready = True
    client, preview = _registered_client()

    channels = client.get(f"/customer/workspace/{preview.project_id}/channels")
    assert channels.status_code == 200
    telegram = next(item for item in channels.json() if item["platform"] == "TELEGRAM")
    modes = {item["mode"]: item for item in telegram["publisher_modes"]}
    assert modes["CLIENT_OWNED"]["available"] is False
    assert telegram["connected"] is False


def test_customer_community_action_feed_is_project_scoped_and_secret_safe() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)

    response = client.get(f"/customer/workspace/{preview.project_id}/community-actions")
    assert response.status_code == 200
    items = response.json()
    assert len(items) == 1
    assert items[0]["action_id"] == action_id
    assert items[0]["platform"] == "TELEGRAM"
    assert items[0]["action_status"] == "APPROVED"
    assert items[0]["target_url"] == APPROVED_TARGET
    assert items[0]["content_text"] == APPROVED_CONTENT
    assert items[0]["replies"] == 0
    assert items[0]["removals"] == 0
    for forbidden in (
        "authorised-customer-session-secret",
        "app-api-hash-secret",
        "secret_reference",
        "operational_metadata",
    ):
        assert forbidden not in response.text


def test_customer_publish_requires_explicit_confirmation() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)

    response = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish",
        json={},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Explicit publish confirmation is required"
    assert transport.publish_calls == []


@pytest.mark.parametrize("approved", [False, True])
def test_saved_text_survives_replaced_plan_without_becoming_publishable(monkeypatch, approved):
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action(approve=approved)
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)
    original = distribution_execution_service.get_action(UUID(action_id)).model_dump(mode="json")
    # A discovery rebuild can replace the play collection while preserving actions.
    store = get_runtime_store()
    distribution_play_service.get(UUID(product_id))
    store.delete(DISTRIBUTION_PLAY_NAMESPACE, product_id)

    def no_writes(*_args, **_kwargs):
        raise AssertionError("history reads must not rewrite saved actions or create new drafts")

    with monkeypatch.context() as read_only:
        read_only.setattr(store, "put", no_writes)
        response = client.get(f"/customer/workspace/{preview.project_id}/community-actions")
    assert response.status_code == 200, response.text
    [item] = response.json()
    assert item["action_id"] == action_id
    assert item["content_text"] == APPROVED_CONTENT
    assert item["target_url"] == APPROVED_TARGET
    assert item["prepared_at"] == original["prepared_at"]
    assert item["action_status"] == original["status"]
    assert item["saved_from_previous_plan"] is True
    assert item["review_queue_eligible"] is False
    assert item["review_publish_allowed"] is False
    assert "previous plan" in item["review_publish_blocker"]
    assert item["execution_fee_usd"] is None
    assert item["replies"] is None
    assert item["removals"] is None
    assert "operational_metadata" not in response.text
    assert TestClient(app).get(
        f"/customer/workspace/{preview.project_id}/community-actions"
    ).status_code == 401

    # A caller cannot bypass the read-only history state with a crafted POST.
    sent = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish",
        json={**_confirmed_publish_payload(), "confirm_approval": True},
    )
    assert sent.status_code == 409, sent.text
    assert "previous plan" in sent.json()["detail"]
    assert transport.publish_calls == []
    assert distribution_execution_service.get_action(UUID(action_id)).model_dump(
        mode="json"
    ) == original


def test_replaced_plan_history_does_not_include_another_products_actions():
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    product_id, action_id = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    other_product, other_action = _product_and_action(approve=False)
    assert other_product != product_id
    distribution_play_service.reset()

    response = client.get(f"/customer/workspace/{preview.project_id}/community-actions")

    assert response.status_code == 200, response.text
    assert {item["action_id"] for item in response.json()} == {action_id}
    assert other_action not in response.text


def test_new_worker_plan_can_be_reviewed_and_published_after_api_read_an_older_plan():
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, old_action = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)
    history_url = f"/customer/workspace/{preview.project_id}/community-actions"
    assert client.get(history_url).json()[0]["action_id"] == old_action
    old_play_id = distribution_execution_service.get_experiment(
        distribution_execution_service.get_action(UUID(old_action)).experiment_id
    ).distribution_play_id
    previous = distribution_play_service.get(UUID(product_id))
    new_play = distribution_play_service.find(UUID(product_id), old_play_id).model_copy(
        update={"id": uuid4()}
    )
    replacement = previous.model_copy(update={
        "plays": [new_play], "play_count": 1, "ready_count": 1, "blocked_count": 0,
    })
    # Simulate another process replacing plans without clearing this API's memory.
    get_runtime_store().put(
        DISTRIBUTION_PLAY_NAMESPACE, product_id, replacement.model_dump(mode="json")
    )
    created = client.post(
        f"/v1/products/{product_id}/distribution-plays/{new_play.id}/actions/prepare",
        json={"destination_url": "https://example.com/oracle",
              "target_url": APPROVED_TARGET, "content_text": APPROVED_CONTENT,
              "context_text": "A current community discussion about relationships.",
              "disclosure_included": True, "ai_disclosure_included": True,
              "community_policy_constraints_confirmed": True},
    )
    assert created.status_code == 200, created.text
    new_action = created.json()["action"]["id"]
    feed = {row["action_id"]: row for row in client.get(history_url).json()}
    assert feed[old_action]["review_publish_allowed"] is False
    assert feed[new_action]["review_publish_allowed"] is True
    result = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{new_action}/publish",
        json={**_confirmed_publish_payload(), "confirm_approval": True},
    )
    assert result.status_code == 200, result.text
    assert result.json()["outcome"] == "EXECUTED"
    assert len(transport.publish_calls) == 1


def test_history_observes_worker_state_changes_and_removals_after_prior_api_read():
    client, preview = _registered_client()
    product_id, action_id = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    path = f"/customer/workspace/{preview.project_id}/community-actions"
    assert client.get(path).json()[0]["action_status"] == "PREPARED"
    store = get_runtime_store()
    action = distribution_execution_service.get_action(UUID(action_id))
    experiment = distribution_execution_service.get_experiment(action.experiment_id)
    store.put(DISTRIBUTION_ACTION_NAMESPACE, action_id,
              {**action.model_dump(mode="json"), "status": "SKIPPED"})
    store.put(DISTRIBUTION_EXPERIMENT_NAMESPACE, str(experiment.id),
              {**experiment.model_dump(mode="json"), "status": "CANCELLED"})
    [item] = client.get(path).json()
    assert item["action_status"] == "SKIPPED"
    assert item["experiment_status"] == "CANCELLED"
    assert item["content_text"] == APPROVED_CONTENT
    store.delete(DISTRIBUTION_EXPERIMENT_NAMESPACE, str(experiment.id))
    assert client.get(path).json() == []
    with pytest.raises(KeyError):
        distribution_execution_service.get_experiment(experiment.id)
    store.delete(DISTRIBUTION_ACTION_NAMESPACE, action_id)
    with pytest.raises(KeyError):
        distribution_execution_service.get_action(action.id)


@pytest.mark.parametrize("action_type", ["COMMENT", "REPLY"])
def test_pending_telegram_review_resolves_only_the_draft_sender(action_type):
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)
    store = get_runtime_store()
    project_id = str(preview.project_id)
    base = f"/customer/workspace/{project_id}"
    target = "https://t.me/fixture_telegram_channel/123"
    action = store.get(DISTRIBUTION_ACTION_NAMESPACE, action_id)
    action.update(action_type=action_type, target_url=target)
    store.put(DISTRIBUTION_ACTION_NAMESPACE, action_id, action)
    identity_id = action["distribution_identity_id"]
    identity = store.get("distribution_identity", identity_id)
    connection = store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, project_id)
    profile = {
        "customer_project_id": project_id,
        "publisher_mode": "CLIENT_OWNED",
        "telegram_user_id": connection["telegram_user_id"],
    }
    store.put("distribution_identity", identity_id, {**identity, "profile_config": profile})

    def review():
        response = client.get(f"{base}/community-actions")
        assert response.status_code == 200
        [draft] = response.json()
        assert draft["review_queue_eligible"]
        assert draft["review_access_checked_at"] is None
        assert draft["review_access_status"] is None
        return draft

    draft = review()
    assert draft["review_publish_allowed"]
    assert draft["review_sender_label"] == "@founder_account"
    assert draft["review_sender_account_id"] == connection["telegram_user_id"]
    store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, project_id, {**connection, "username": None})
    assert review()["review_sender_label"] == connection["display_name"]

    for update, expected_code in (
        ({"status": "DISCONNECTED"}, "TELEGRAM_ACCOUNT_REQUIRED"),
        ({"project_id": str(uuid4())}, "TELEGRAM_ACCOUNT_REQUIRED"),
        ({"username": None, "display_name": ""}, "TELEGRAM_ACCOUNT_UNVERIFIED"),
        ({"telegram_user_id": 777002, "username": "other_account"}, "TELEGRAM_ACCOUNT_CHANGED"),
    ):
        store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, project_id, {**connection, **update})
        blocked = review()
        assert not blocked["review_publish_allowed"]
        assert blocked["review_blocker_code"] == expected_code
        assert blocked["review_sender_label"] is None
        assert blocked["review_sender_account_id"] is None

    # Even confirming the newly connected sender cannot reassign the old text.
    assert client.post(f"{base}/telegram/actions/{action_id}/publish", json={
        "expected_content_text": APPROVED_CONTENT, "expected_target_url": target,
        "confirm_publish": True, "confirm_approval": True, "expected_telegram_user_id": 777002,
    }).status_code == 409
    # Missing account provenance cannot be repaired by displaying the new login.
    store.put("distribution_identity", identity_id, {
        **identity, "profile_config": {**profile, "telegram_user_id": None},
    })
    assert review()["review_blocker_code"] == "TELEGRAM_ACCOUNT_UNVERIFIED"
    store.put("distribution_identity", identity_id, identity)
    store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, project_id, {
        **connection, "connected_at": datetime.now(UTC).isoformat(),
    })
    assert review()["review_blocker_code"] == "TELEGRAM_ACCOUNT_UNVERIFIED"
    assert store.get(DISTRIBUTION_ACTION_NAMESPACE, action_id) == action
    assert transport.publish_calls == []


def test_customer_publish_rejects_stale_review_snapshot() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)

    response = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish",
        json={
            "confirm_publish": True,
            "expected_target_url": APPROVED_TARGET,
            "expected_content_text": "Different reviewed content",
        },
    )
    assert response.status_code == 409
    assert "refresh and review" in response.json()["detail"]
    assert transport.publish_calls == []


def test_publish_requires_explicit_action_approval() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)

    response = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish",
        json=_confirmed_publish_payload(),
    )
    assert response.status_code == 409
    assert "Explicit approval" in response.json()["detail"]
    assert transport.publish_calls == []


def test_reviewed_draft_publishes_once_without_resuming_automation() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)
    store = get_runtime_store()
    before = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    original = distribution_execution_service.get_action(UUID(action_id))
    feed = client.get(f"/customer/workspace/{preview.project_id}/community-actions").json()
    assert feed[0]["review_publish_allowed"] is True
    assert original.prepared_at is not None
    assert feed[0]["prepared_at"] == original.model_dump(mode="json")["prepared_at"]
    legacy = original.model_dump()
    legacy.pop("prepared_at")
    assert type(original).model_validate(legacy).prepared_at is None
    assert original.status.value == "PREPARED"  # A GET never approves.
    payload = {**_confirmed_publish_payload(), "confirm_approval": True}
    path = f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish"
    first = client.post(path, json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["outcome"] == "EXECUTED"
    _update_saved_group(preview.project_id, member_count=5)
    assert client.post(path, json=payload).json()["outcome"] == "EXECUTED"
    assert len(transport.publish_calls) == 1
    assert store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id)) == before
    after = distribution_execution_service.get_action(UUID(action_id))
    assert after.content_text == original.content_text
    assert after.prepared_at == original.prepared_at
    assert all(
        after.operational_metadata.get(key) == value for key, value in original.operational_metadata.items()
    )

    from app.autonomy_overview import autonomy_overview_service
    from app.customer_autopilot import customer_autopilot_service

    ongoing = autonomy_overview_service.get(UUID(product_id)).running_experiments
    assert ongoing, "The measurement experiment can remain running after delivery"
    public = customer_autopilot_service._experiment(ongoing[0]).model_dump()
    assert public["status"] == "RUNNING"
    assert public["action_status"] == "EXECUTED"


@pytest.mark.parametrize(
    "failure",
    [
        "no_send_confirmation",
        "stale_text",
        "stale_target",
        "manual_mode",
        "disconnected",
        "operator_bound",
        "policy_denied",
        "other_project",
    ],
)
def test_reviewed_draft_rejects_before_approval_or_send(failure, monkeypatch) -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)
    payload = {**_confirmed_publish_payload(), "confirm_approval": True}
    if failure == "no_send_confirmation":
        payload["confirm_publish"] = False
    elif failure == "stale_text":
        payload["expected_content_text"] += " changed"
    elif failure == "stale_target":
        payload["expected_target_url"] += "/999"
    elif failure == "manual_mode":
        client.put(
            f"/customer/workspace/{preview.project_id}/channels",
            json={"channels": [{"platform": "TELEGRAM", "publisher_mode": "MANUAL"}]},
        )
    elif failure == "disconnected":
        assert (
            client.delete(f"/customer/workspace/{preview.project_id}/telegram/connection").status_code == 200
        )
    elif failure == "operator_bound":
        action = distribution_execution_service.get_action(UUID(action_id))
        locked = action.model_copy(
            update={
                "operational_metadata": {
                    **action.operational_metadata,
                    "customer_execution_request_id": str(UUID(int=123)),
                }
            }
        )
        distribution_execution_service._actions[locked.id] = locked
        distribution_execution_service._persist_action(locked)
    elif failure == "policy_denied":

        def deny(_action_id, **_expected):
            raise ValueError("Current community policy blocks approval")

        monkeypatch.setattr(distribution_execution_service, "approve", deny)
    elif failure == "other_project":
        _bind_project_to_product(preview.project_id, str(UUID(int=456)))
    response = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish", json=payload
    )
    assert response.status_code == 409, response.text
    assert distribution_execution_service.get_action(UUID(action_id)).status.value == "PREPARED"
    assert transport.publish_calls == []


def test_approved_client_owned_publish_records_remote_receipt_without_session_secret() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)

    published = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish",
        json=_confirmed_publish_payload(),
    )
    assert published.status_code == 200
    payload = published.json()
    assert payload["outcome"] == "EXECUTED"
    assert payload["external_reference"] == "telegram-client:123456:88"
    assert payload["executed_url"] == "https://t.me/relationship_group/88"
    assert payload["metadata"]["remote_message_id"] == 88
    assert "authorised-customer-session-secret" not in published.text
    assert "app-api-hash-secret" not in published.text
    assert transport.publish_calls[0]["session"] == "authorised-customer-session-secret"

    action = distribution_execution_service.get_action(UUID(action_id))
    assert action.status.value == "EXECUTED"


def test_customer_can_provision_native_channel_attribution_before_profile_review() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)

    created = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/profile-packs",
        json={
            "action_id": action_id,
            "name": "Oracle profile",
            "display_name": "Founder | Oracle",
            "bio": "Oracle ↓\nhttps://t.me/oracle_demo",
            "cta_type": "TELEGRAM_PUBLIC_LINK",
            "cta_value": "https://t.me/oracle_demo",
        },
    )
    assert created.status_code == 201
    pack_id = created.json()["id"]
    original_fingerprint = created.json()["fingerprint"]

    provisioned = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/profile-packs/"
        f"{pack_id}/native-attribution/provision"
    )

    assert provisioned.status_code == 200
    attribution = provisioned.json()
    assert attribution["status"] == "READY"
    assert attribution["channel_username"] == "oracle_demo"
    assert attribution["native_url"] == "https://t.me/+nativeExperimentInvite"
    assert transport.invite_create_calls[0]["session"] == "authorised-customer-session-secret"

    refreshed = client.get(f"/customer/workspace/{preview.project_id}/telegram/profile-packs/{pack_id}")
    assert refreshed.status_code == 200
    profile_pack = refreshed.json()
    assert profile_pack["status"] == "DRAFT"
    assert profile_pack["cta_type"] == "TELEGRAM_CHANNEL_INVITE"
    assert profile_pack["cta_value"] == "https://t.me/+nativeExperimentInvite"
    assert "https://t.me/+nativeExperimentInvite" in profile_pack["bio"]
    assert profile_pack["fingerprint"] != original_fingerprint


def test_customer_publish_waits_for_bound_profile_pack_to_be_applied() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)

    created = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/profile-packs",
        json={
            "action_id": action_id,
            "name": "Oracle profile",
            "display_name": "Founder | Oracle",
            "bio": "Oracle ↓\nhttps://t.me/oracle_demo",
            "cta_type": "TELEGRAM_PUBLIC_LINK",
            "cta_value": "https://t.me/oracle_demo",
        },
    )
    assert created.status_code == 201
    assert created.json()["status"] == "DRAFT"

    response = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish",
        json=_confirmed_publish_payload(),
    )

    assert response.status_code == 409
    assert "profile pack" in response.json()["detail"].lower()
    assert transport.publish_calls == []


def test_provider_restriction_is_recorded_and_action_stays_approved() -> None:
    transport = FakeTelegramClientTransport()
    transport.publish_error = TelegramClientPublishTransportError(
        "WRITE_FORBIDDEN",
        restriction_signal="WRITE_RESTRICTED",
    )
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)

    response = client.post(
        f"/customer/workspace/{preview.project_id}/telegram/actions/{action_id}/publish",
        json=_confirmed_publish_payload(),
    )
    assert response.status_code == 200
    assert response.json()["outcome"] == "FAILED"
    assert response.json()["metadata"]["error_code"] == "WRITE_FORBIDDEN"
    assert response.json()["metadata"]["restriction_signal"] == "WRITE_RESTRICTED"
    assert distribution_execution_service.get_action(UUID(action_id)).status.value == "APPROVED"


def test_duplicate_and_frequency_guards_are_fail_closed() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    service = customer_telegram_client_publish_service

    service._record_publish(preview.project_id, "same-fingerprint")
    with pytest.raises(CustomerTelegramClientPublishError, match="Duplicate"):
        service._enforce_publish_guard(preview.project_id, "same-fingerprint")
    with pytest.raises(CustomerTelegramClientPublishError, match="one confirmed publish per minute"):
        service._enforce_publish_guard(preview.project_id, "different-fingerprint")


def test_disconnect_deletes_authorised_session_reference() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)

    connection_record = get_runtime_store().get(
        CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
        str(preview.project_id),
    )
    assert connection_record is not None
    reference = str(connection_record["secret_reference"])

    disconnected = client.delete(f"/customer/workspace/{preview.project_id}/telegram/connection")
    assert disconnected.status_code == 200
    assert disconnected.json()["status"] == "DISCONNECTED"
    assert get_runtime_store().get(PROVIDER_SECRET_NAMESPACE, reference) is None


def test_previous_plan_history_reads_the_settled_execution_fee_without_writes(monkeypatch):
    client, preview = _registered_client()
    product_id, action_id = _product_and_action()
    _bind_project_to_product(preview.project_id, product_id)
    store = get_runtime_store()
    action = distribution_execution_service.get_action(UUID(action_id))
    store.put("customer_growth_balance_service_charges", "scoped-test-charge", {
        "project_id": str(preview.project_id), "charge_key": f"telegram-execution:{action_id}",
        "category": "TELEGRAM_EXECUTION_FEE", "amount_micros": 1000,
        "created_at": "2026-01-01T00:00:00+00:00",
        "metadata": {"action_id": action_id, "experiment_id": str(action.experiment_id),
                     "platform": "TELEGRAM"},
    })
    store.delete(DISTRIBUTION_PLAY_NAMESPACE, product_id)

    def no_writes(*args, **kwargs):
        raise AssertionError("History must not change charges, actions or permissions")

    with monkeypatch.context() as read_only:
        read_only.setattr(store, "put", no_writes)
        response = client.get(f"/customer/workspace/{preview.project_id}/community-actions")
    assert response.status_code == 200, response.text
    [saved] = response.json()
    assert saved["execution_fee_usd"] == 0.001
    assert saved["review_publish_allowed"] is False


def test_review_only_group_draft_stays_with_its_project_and_can_be_closed_after_refresh():
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    owner, project = _registered_client()
    sibling, other = _registered_client("second-project@example.com")
    product_id, action_id = _product_and_action(approve=False)
    for member in (project, other):
        _bind_project_to_product(member.project_id, product_id)
    _connect(owner, project.project_id)
    _select_client_owned(owner, project.project_id)
    store = get_runtime_store()
    revision = distribution_play_service.get(UUID(product_id)).product_revision_id
    for member in (project, other):
        record = store.get(CUSTOMER_PROJECT_NAMESPACE, str(member.project_id))
        store.put(CUSTOMER_PROJECT_NAMESPACE, str(member.project_id), {
            **record, "research_state": "READY", "research_product_revision_id": revision,
        })
    action = store.get(DISTRIBUTION_ACTION_NAMESPACE, action_id)
    action["operational_metadata"].update(
        telegram_group_review_only=True, customer_project_id=str(project.project_id),
    )
    store.put(DISTRIBUTION_ACTION_NAMESPACE, action_id, action)
    base = f"/customer/workspace/{project.project_id}"
    foreign = f"/customer/workspace/{other.project_id}"
    publish = {**_confirmed_publish_payload(), "confirm_approval": True}
    edit = {"expected_content_text": APPROVED_CONTENT, "expected_target_url": APPROVED_TARGET,
            "edited_text": "The owner's edited group message"}
    foreign_observation = sibling.get(f"{foreign}/telegram/actions/{action_id}/observation")
    assert foreign_observation.status_code == 409 and "does not belong" in foreign_observation.text
    pack = sibling.post(f"{foreign}/telegram/profile-packs", json={
        "action_id": action_id, "name": "Profile", "bio": "Read https://t.me/example",
        "cta_type": "TELEGRAM_PUBLIC_LINK", "cta_value": "https://t.me/example",
    })
    assert pack.status_code == 409
    for endpoint in ("execute", "mark-executed"):
        denial = owner.post(f"/v1/distribution-actions/{action_id}/{endpoint}", json={})
        assert denial.status_code == 409

    for replaced_play in (False, True):
        if replaced_play:
            store.delete(DISTRIBUTION_PLAY_NAMESPACE, product_id)
        [draft] = owner.get(f"{base}/community-actions").json()
        assert draft["review_only"] and draft["review_queue_eligible"] and draft["review_edit_allowed"]
        assert not draft["review_publish_allowed"] and not draft["saved_from_previous_plan"]
        assert "eligible to post in groups" in draft["review_publish_blocker"]
        assert draft["content_text"] == APPROVED_CONTENT
        assert sibling.get(f"{foreign}/community-actions").json() == []
        own_overview = owner.get(base)
        other_overview = sibling.get(foreign)
        assert own_overview.status_code == other_overview.status_code == 200
        assert action["experiment_id"] in str(own_overview.json()["autopilot"]["waiting_experiments"])
        assert action["experiment_id"] not in other_overview.text
        assert sibling.patch(f"{foreign}/telegram/actions/{action_id}/draft", json=edit).status_code == 409
        denied = sibling.post(f"{foreign}/telegram/actions/{action_id}/publish", json=publish)
        assert denied.status_code == 404
        assert owner.post(f"{base}/telegram/actions/{action_id}/publish", json=publish).status_code == 409
        denial = owner.post(f"/v1/distribution-actions/{action_id}/approve")
        assert denial.status_code == 409 and "eligible to post in groups" in denial.text
        assert not transport.publish_calls

    url = f"{base}/telegram/actions/{action_id}/draft"
    assert owner.patch(url, json=edit).status_code == 200
    skip = {**edit, "expected_content_text": edit["edited_text"], "edited_text": None}
    response = owner.patch(url, json=skip)
    assert response.json() == {"status": "SKIPPED"}
    [closed] = owner.get(f"{base}/community-actions").json()
    assert not closed["review_queue_eligible"]
    assert closed["content_text"] == edit["edited_text"]
    assert transport.publish_calls == []


def test_workspace_draft_edit_and_skip_are_separate_from_publishing() -> None:
    transport = FakeTelegramClientTransport()
    _enable_client_publish(transport)
    client, preview = _registered_client()
    _connect(client, preview.project_id)
    product_id, action_id = _product_and_action(approve=False)
    _bind_project_to_product(preview.project_id, product_id)
    _select_client_owned(client, preview.project_id)
    base = f"/customer/workspace/{preview.project_id}"
    url = f"{base}/telegram/actions/{action_id}/draft"
    original = client.get(f"{base}/community-actions").json()[0]
    assert original["saved_from_previous_plan"] is False
    assert original["review_queue_eligible"] and original["review_edit_allowed"]
    assert original["context_text"] is None  # The fixture has no saved original post.
    store = get_runtime_store()
    before = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    update = {
        "expected_target_url": APPROVED_TARGET,
        "expected_content_text": APPROVED_CONTENT,
        "edited_text": "An edited contribution for this discussion.",
    }
    assert client.patch(url, json=update).json() == {"status": "PREPARED"}
    assert client.patch(url, json=update).status_code == 409
    draft = client.get(f"{base}/community-actions").json()[0]
    assert draft["content_text"] == update["edited_text"]
    publish_url = f"{base}/telegram/actions/{action_id}/publish"
    assert client.post(publish_url, json={
        **_confirmed_publish_payload(), "confirm_approval": True,
    }).status_code == 409
    assert client.post(publish_url, json={
        **_confirmed_publish_payload(), "confirm_approval": True,
        "expected_content_text": draft["content_text"],
        "expected_telegram_user_id": 987654321,
    }).status_code == 409
    assert client.patch(url, json={
        **update, "edited_text": None, "expected_content_text": draft["content_text"],
    }).json() == {"status": "SKIPPED"}
    skipped = client.get(f"{base}/community-actions").json()[0]
    assert not skipped["review_queue_eligible"] and not skipped["review_edit_allowed"]
    assert skipped["content_text"] == draft["content_text"]
    assert transport.publish_calls == []
    assert store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id)) == before
