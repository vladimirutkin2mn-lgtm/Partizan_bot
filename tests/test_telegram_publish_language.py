"""Language restrictions also apply to previously prepared or approved Telegram messages."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app import customer_telegram_comment_publish_reviewed as reviewed
from app import execution_adapters, telegram_client_publishing_impl
from app.distribution_execution_schemas import DistributionActionEditRequest, DistributionExperimentView
from app.distribution_execution_service import InMemoryDistributionExecutionService
from app.distribution_schemas import DistributionActionView
from app.managed_telegram_execution import (
    ManagedTelegramActionPreviewRequest,
    ManagedTelegramExecutionError,
    ManagedTelegramExecutionService,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_client_publishing import (
    CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
    CustomerTelegramClientPublishError,
    CustomerTelegramClientPublishService,
    TelegramPublishRequest,
)
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_publication_language import (
    PUBLICATION_LANGUAGE_NOTICE,
    action_language_blocker,
    comment_language_evidence,
    text_matches_languages,
)

UK = "Люблю вечори, коли друзі збираються разом і розповідають смішні історії."
RU = "Я бы выбрала вечер в субботу, чтобы не спешить после работы."
EN = "I would prefer Saturday, so we can all get together without rushing after work."
QUESTION = "Когда нам лучше всего встретиться на этой неделе, в пятницу или в субботу?"


def _saved(kind="COMMENT", *, approved=False, text=UK, languages=("ru", "en")):
    store = MemoryRuntimeStateStore()
    service = InMemoryDistributionExecutionService(store)
    product_id = uuid4()
    url = "https://t.me/fixture_language"
    if kind != "STANDALONE_POST":
        url += "/10"
    action = DistributionActionView(
        id=uuid4(),
        opportunity_id=uuid4(),
        experiment_id=uuid4(),
        distribution_identity_id=uuid4(),
        platform="TELEGRAM",
        action_type=kind,
        status="APPROVED" if approved else "PREPARED",
        automation_level="ASSISTED",
        attribution_level="CAMPAIGN",
        target_url=url,
        content_text=text,
        content_payload={"context_text": QUESTION},
        operational_metadata={"telegram_target_entity_id": 12345},
    )
    experiment = DistributionExperimentView(
        id=action.experiment_id,
        product_id=product_id,
        distribution_play_id=uuid4(),
        opportunity_id=action.opportunity_id,
        action_id=action.id,
        status="APPROVED" if approved else "DRAFT",
        attribution_level="CAMPAIGN",
        tracking_url="https://example.test",
        referral_token="synthetic",
    )
    store.put("product_intake", str(product_id), {"product": {"telegram_search_languages": list(languages)}})
    store.put("distribution_action", str(action.id), action.model_dump(mode="json"))
    store.put("distribution_experiment", str(experiment.id), experiment.model_dump(mode="json"))
    store.put(
        "audience_distribution_opportunity",
        str(action.opportunity_id),
        {
            "id": str(action.opportunity_id),
            "kind": "CHANNEL" if kind == "COMMENT" else "GROUP",
            "platform": "TELEGRAM",
            "url": "https://t.me/fixture_language",
            "metadata": {
                "action_target_url": url,
                "native_research_status": "VERIFIED",
                "handle": "fixture_language",
                "telegram_entity_id": 12345,
                "recent_context": [
                    {
                        "url": url,
                        "message_id": 10,
                        "text": QUESTION,
                        "published_at": datetime.now(UTC).isoformat(),
                    }
                ],
            },
        },
    )
    if kind == "STANDALONE_POST":
        now = datetime.now(UTC).isoformat()
        TelegramCommunityRegistry(store).upsert(
            product_id=product_id, canonical_key="telegram:12345:community",
            title="Test group", url=url, kind="GROUP",
            metadata={
                "handle": "fixture_language", "telegram_entity_id": 12345, "community_fit_pass": True,
                "native_research_status": "VERIFIED", "audience_decision": "CONFIRMED",
                "source_checked_at": now, "registry_confirmed": True, "surface_kind": "GROUP",
                "recent_context": [{"text": QUESTION, "message_id": 10, "published_at": now}],
            },
        )
    return store, service, action, experiment


@pytest.mark.parametrize("kind", ["COMMENT", "REPLY", "STANDALONE_POST"])
def test_saved_draft_can_be_corrected_but_wrong_language_cannot_be_approved_or_saved(kind):
    _, service, action, _ = _saved(kind)
    with pytest.raises(ValueError, match=PUBLICATION_LANGUAGE_NOTICE):
        service.approve(action.id)
    for wrong in (UK, EN):
        with pytest.raises(ValueError, match=PUBLICATION_LANGUAGE_NOTICE):
            service.edit(action.id, DistributionActionEditRequest(content_text=wrong))
        with pytest.raises(ValueError, match=PUBLICATION_LANGUAGE_NOTICE):
            service.update_customer_telegram_draft(
                action.id,
                expected_target_url=str(action.target_url),
                expected_content_text=UK,
                edited_text=wrong,
            )
        assert service.get_action(action.id) == action
    corrected = service.update_customer_telegram_draft(
        action.id,
        expected_target_url=str(action.target_url),
        expected_content_text=UK,
        edited_text=RU,
    )
    assert corrected.content_text == RU


def test_verified_comment_language_survives_a_new_post_but_not_a_source_or_peer_change():
    store, _, action, experiment = _saved(text=RU)
    key = "audience_distribution_opportunity", str(action.opportunity_id)
    opportunity = store.get(*key)
    native = opportunity["metadata"]
    evidence = comment_language_evidence(native, action.target_url, 12345)
    assert evidence == {"url": str(action.target_url), "peer": 12345, "language": "ru"}
    action.operational_metadata["telegram_comment_language"] = evidence
    native["recent_context"] = [{"url": "https://t.me/fixture_language/11", "text": EN}]
    store.put(*key, opportunity)
    assert action_language_blocker(store, experiment.product_id, action) is None
    other = action.model_copy(update={"target_url": "https://t.me/fixture_language/12"})
    unknown = "TELEGRAM_LANGUAGE_UNVERIFIED"
    assert action_language_blocker(store, experiment.product_id, other) == unknown
    native["telegram_entity_id"] = 6789
    store.put(*key, opportunity)
    assert action_language_blocker(store, experiment.product_id, action) == unknown
    native["telegram_entity_id"] = 12345
    native["recent_context"] = [{"url": str(action.target_url), "text": UK}]
    store.put(*key, opportunity)
    assert action_language_blocker(store, experiment.product_id, action) == unknown


@pytest.mark.parametrize("text", ["Я теж так думаю", "Так, я згодна", "Так, я згоден", "Gracias por venir"])
def test_script_is_not_proof_of_a_supported_language(text):
    assert not text_matches_languages(text, ("ru", "en"))


def test_foreign_venue_name_and_detector_failure(monkeypatch):
    assert text_matches_languages("Кто идёт на Blue Moon?", ("ru",))
    offline = Mock(side_effect=OSError())
    monkeypatch.setattr("app.telegram_publication_language.detect", offline)
    assert not text_matches_languages(RU, ("ru", "en"))
    offline.assert_called_once_with(RU, model="lite", k=1)


def test_rejected_group_draft_can_still_be_skipped():
    _, service, action, _ = _saved("STANDALONE_POST")
    skipped = service.update_customer_telegram_draft(
        action.id,
        expected_target_url=str(action.target_url),
        expected_content_text=UK,
        edited_text=None,
    )
    assert skipped.status == "SKIPPED"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["COMMENT", "REPLY", "STANDALONE_POST"])
@pytest.mark.parametrize("manual", [True, False])
async def test_previous_approval_cannot_bypass_current_language_restrictions(monkeypatch, kind, manual):
    store, execution, action, experiment = _saved(kind, approved=True, languages=())
    project_id = uuid4()
    project = {
        "product_id": str(experiment.product_id),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    }
    store.put(
        CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
        str(project_id),
        {
            "status": "ACTIVE",
            "telegram_user_id": 42,
            "secret_reference": "test",
        },
    )
    transport = AsyncMock()
    publisher = CustomerTelegramClientPublishService(store=store, transport=transport, secret_store=Mock())
    monkeypatch.setattr(publisher, "readiness_blocker", lambda: None)
    monkeypatch.setattr(telegram_client_publishing_impl, "distribution_execution_service", execution)
    monkeypatch.setattr(
        telegram_client_publishing_impl.customer_funnel_service,
        "get_project_payload",
        lambda *_: project,
    )
    store.put(
        "product_intake", str(experiment.product_id), {"product": {"telegram_search_languages": ["ru", "en"]}}
    )
    with pytest.raises(CustomerTelegramClientPublishError, match=PUBLICATION_LANGUAGE_NOTICE):
        if manual:
            await publisher.publish(project_id, "fixture", action.id, TelegramPublishRequest())
        else:
            await publisher.publish_internal(
                project_id, project, action.id, TelegramPublishRequest(retry=True)
            )
    transport.publish.assert_not_awaited()
    assert publisher.get_receipt(action.id) is None


def test_managed_telegram_rechecks_language_before_preview():
    store, execution, action, experiment = _saved(approved=True)
    managed = Mock()
    managed.get_assignment.return_value = SimpleNamespace(
        status="RESERVED",
        platform="TELEGRAM",
        product_id=experiment.product_id,
        action_type=action.action_type,
        distribution_identity_id=action.distribution_identity_id,
        opportunity_id=action.opportunity_id,
    )
    service = ManagedTelegramExecutionService(
        store=store, execution_service=execution, managed_service=managed
    )
    with pytest.raises(ManagedTelegramExecutionError, match=PUBLICATION_LANGUAGE_NOTICE):
        service.preview(uuid4(), ManagedTelegramActionPreviewRequest(action_id=action.id))


def test_telegram_bot_blocks_the_same_saved_text_before_using_credentials(monkeypatch):
    store, execution, action, _ = _saved("STANDALONE_POST", approved=True)
    monkeypatch.setattr(execution_adapters, "get_runtime_store", lambda: store)
    monkeypatch.setattr(execution_adapters, "distribution_execution_service", execution)
    identity = SimpleNamespace(
        profile_config={
            "bot_token_env": "TEST_TOKEN",
            "allowed_execution_targets": ["@fixture_language"],
        }
    )
    monkeypatch.setattr(
        execution_adapters.distribution_control_plane_service, "get_identity", lambda _: identity
    )
    client, resolver = Mock(), Mock()
    adapter = execution_adapters.TelegramBotExecutionAdapter(client=client, secret_resolver=resolver)
    assert adapter.execute(action).message == PUBLICATION_LANGUAGE_NOTICE
    client.send_message.assert_not_called()
    resolver.resolve.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_reviewed_comment_checks_current_language_before_network(monkeypatch):
    store, _, _, experiment = _saved(languages=("en",))
    args = SimpleNamespace(
        confirm=reviewed.CONFIRMATION, project_id=uuid4(), expected_product_id=experiment.product_id,
        review_config=None,
    )
    monkeypatch.setattr(reviewed, "get_runtime_store", lambda: store)
    project = {"channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"}}
    monkeypatch.setattr(reviewed, "_validate_target", lambda _: (project, None))
    monkeypatch.setattr(reviewed, "_load_config", lambda _: {"content_text": RU})
    check = AsyncMock()
    monkeypatch.setattr(reviewed, "_verify_target_post", check)
    with pytest.raises(ValueError, match=PUBLICATION_LANGUAGE_NOTICE):
        await reviewed.run(args)
    check.assert_not_awaited()
