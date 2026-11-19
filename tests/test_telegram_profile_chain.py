"""Offline profile preparation → scoped readback → canonical writer handoffs."""

import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from PIL import Image

from app.action_drafting import DistributionActionComposer, SelectedActionTarget
from app.config import get_settings
from app.distribution_types import DistributionActionType as Action
from app.distribution_types import DistributionPlatform
from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_client_publishing import TelegramProfileSnapshot
from app.telegram_profile_context import (
    CONNECTION_NAMESPACE,
    OBSERVATION_NAMESPACE,
    TelegramProfileContextService,
)
from app.telegram_profile_generation import ASSET_NAMESPACE, ProfilePlanText, TelegramProfileGenerationService
from app.telegram_writer_v18 import writer_prompt
from app.voice_profiles import VoiceProfileService


class VoiceProvider:
    async def parse(self, messages, response_model):
        return response_model(
            character_summary="An observant character who uses concrete reactions and understated humour.",
            default_tone="Calm, playful and direct, adapting to the conversation.",
            speech_traits=["Use short sentences.", "Notice a specific detail.", "Allow dry humour."],
            adaptation_rules=["Be concise in informal chat.", "Be matter-of-fact in serious discussions."],
            style_instruction=(
                "Speak with quiet confidence and perceptive humour. React to a specific detail "
                "in the selected post with compact conversational rhythm. Do not invent personal "
                "attendance, relationships or product results. Keep a coherent perspective while "
                "adapting the emotional register to the occasion."
            ),
            derivation_summary="The audience favours curious dialogue with a consistent character.",
            fact_refs=["description", "audience_portraits"],
            examples=[
                {
                    "surface": "CHANNEL_COMMENT",
                    "context": "A dress code announcement",
                    "message": "Похоже, дресс-код уже стал половиной программы.",
                },
                {
                    "surface": "GROUP_REPLY",
                    "context": "A question about timing",
                    "message": "Вот где расписание становится интереснее афиши.",
                },
            ],
        )


class ProfileProvider:
    def __init__(self):
        self.calls = 0
        self.messages = []

    async def parse(self, messages, response_model):
        self.calls += 1
        self.messages = messages
        assert response_model is ProfilePlanText
        return response_model(
            display_name="Диалог",
            bio_text="Персонаж для беседы",
            avatar_prompt="An original abstract conversation emblem with centered composition, no text.",
            story_caption="Беседа с характером",
            story_image_prompt="An atmospheric scene about conversation, central composition, no text.",
        )


class Images:
    def __init__(self, *, fail_story=False):
        self.calls = []
        self.fail_story = fail_story

    async def generate(self, *, prompt, purpose):
        self.calls.append(purpose)
        if purpose == "story" and self.fail_story:
            raise TimeoutError("unknown image outcome")
        buffer = BytesIO()
        Image.new("RGB", (64, 64 if purpose == "avatar" else 112), "blue").save(buffer, format="PNG")
        return buffer.getvalue(), {"provider": "synthetic_fixture"}


@pytest.fixture
async def chain():
    store = MemoryRuntimeStateStore()
    project, product, identity = uuid4(), uuid4(), uuid4()
    data = {
        "id": str(product),
        "status": "CONFIRMED",
        "name": "Dialogue",
        "description": "An AI conversation product with a consistent playful character for adults.",
        "value_proposition": "Conversation with a recognizable character",
        "language": "ru",
    }
    store.put("product_intake", str(product), {"product": data})
    store.put(
        "customer_acquisition_projects",
        str(project),
        {
            "id": str(project),
            "product_id": str(product),
            "understanding_confirmed": True,
        },
    )
    store.put(
        "icp_generation",
        str(product),
        {
            "portrait_version": "audience_portrait_v2",
            "product_revision_id": product_revision(data),
            "icps": [
                {
                    "title": "Dialogue enthusiasts",
                    "description": "Adults interested in playful dialogue",
                    "audience_terms": ["dialogue"],
                    "pain": "PAIN_SENTINEL",
                }
            ],
        },
    )
    voices = VoiceProfileService(store)
    job = voices.reserve_initial(project_id=project, product_id=product, product_data=data)
    voice = await voices.generate_reserved(
        job.id, provider=VoiceProvider(), allow_llm_call=True, activate_initial=True
    )
    store.put(
        CONNECTION_NAMESPACE,
        str(project),
        {
            "status": "ACTIVE",
            "telegram_user_id": 123,
            "connected_at": "2026-11-19T00:00:00+00:00",
            "secret": "SECRET_SENTINEL",
        },
    )
    store.put(
        "distribution_identity",
        str(identity),
        {
            "id": str(identity),
            "platform": "TELEGRAM",
            "status": "ACTIVE",
            "profile_config": {
                "customer_project_id": str(project),
                "publisher_mode": "CLIENT_OWNED",
                "telegram_user_id": 123,
            },
        },
    )
    plans = TelegramProfileGenerationService(store)
    row = plans.reserve(project_id=project, product_id=product, cta_url="https://example.test/p/1")
    return SimpleNamespace(
        store=store,
        project=project,
        product=product,
        identity=identity,
        data=data,
        plans=plans,
        row=row,
        voice=voice,
        voices=voices,
    )


async def prepare(c):
    return await c.plans.generate(
        project_id=c.project,
        product_id=c.product,
        plan_id=c.row["id"],
        provider=ProfileProvider(),
        allow_llm_call=True,
    )


def observe(c, contexts=None, *, bio="Прежнее описание"):
    contexts = contexts or TelegramProfileContextService(c.store)
    contexts.record_readback(
        c.project,
        TelegramProfileSnapshot(display_name="Existing account", about=bio, username="example"),
        connection_fingerprint=contexts.connection_fingerprint(c.project),
        scope_fingerprint=contexts.scope_fingerprint(c.project),
        started_at=contexts.now().isoformat(),
    )
    return contexts


async def test_profile_text_has_current_voice_audience_exact_cta_and_is_idempotent(chain):
    c = chain
    provider = ProfileProvider()
    with pytest.raises(PermissionError):
        await c.plans.generate(
            project_id=c.project, product_id=c.product, plan_id=c.row["id"], provider=provider
        )
    assert provider.calls == 0
    first = await c.plans.generate(
        project_id=c.project,
        product_id=c.product,
        plan_id=c.row["id"],
        provider=provider,
        allow_llm_call=True,
    )
    again = await c.plans.generate(
        project_id=c.project,
        product_id=c.product,
        plan_id=c.row["id"],
        provider=provider,
        allow_llm_call=True,
    )
    assert first == again and provider.calls == 1
    assert first["bio"].endswith("https://example.test/p/1") and len(first["bio"]) <= 70
    payload = json.loads(provider.messages[1].content)
    assert payload["voice_id"] == str(c.voice.id)
    assert payload["product_and_audience"]["audience_portraits"]
    assert "PAIN_SENTINEL" not in json.dumps(payload)
    assert not c.store.list_namespace(ASSET_NAMESPACE)


async def test_two_images_are_prepared_once_and_export_to_existing_services(chain):
    c = chain
    await prepare(c)
    images = Images()
    kwargs = dict(project_id=c.project, product_id=c.product, plan_id=c.row["id"], generator=images)
    with pytest.raises(PermissionError):
        await c.plans.generate_assets(**kwargs)
    first = await c.plans.generate_assets(**kwargs, allow_image_calls=True)
    assert await c.plans.generate_assets(**kwargs, allow_image_calls=True) == first
    assert images.calls == ["avatar", "story"]
    profile, story = c.plans.export_inputs(project_id=c.project, product_id=c.product, plan_id=c.row["id"])
    assert profile.bio.endswith(profile.cta_value) and profile.avatar.content_base64
    assert story.caption == "Беседа с характером" and story.image.content_base64
    assert not c.store.list_namespace("telegram_profile_conversion_pack")
    assert not c.store.list_namespace("telegram_story_publication")


async def test_timeout_does_not_retry_images_or_claim_story_exists(chain):
    c = chain
    await prepare(c)
    images = Images(fail_story=True)
    kwargs = dict(
        project_id=c.project,
        product_id=c.product,
        plan_id=c.row["id"],
        generator=images,
        allow_image_calls=True,
    )
    with pytest.raises(TimeoutError):
        await c.plans.generate_assets(**kwargs)
    with pytest.raises(RuntimeError, match="OUTCOME_REQUIRES_REVIEW"):
        await c.plans.generate_assets(**kwargs)
    assert images.calls == ["avatar", "story"]
    context = TelegramProfileContextService(c.store).writer_context(
        project_id=c.project,
        product_id=c.product,
        review_plan_id=c.row["id"],
    )
    assert context["prepared_for_review"]["images"] == {"avatar": "PREPARED", "story": "NOT_PREPARED"}
    assert context["prepared_for_review"]["status"] == "NOT_APPLIED_NOT_PUBLISHED"


async def test_changed_audience_blocks_old_plan_before_any_model_call(chain):
    c = chain
    audience = c.store.get("icp_generation", str(c.product))
    audience["icps"][0]["title"] = "Different people"
    c.store.put("icp_generation", str(c.product), audience)
    provider = ProfileProvider()
    with pytest.raises(RuntimeError, match="VOICE_SOURCE_CHANGED"):
        await c.plans.generate(
            project_id=c.project,
            product_id=c.product,
            plan_id=c.row["id"],
            provider=provider,
            allow_llm_call=True,
        )
    assert provider.calls == 0


async def test_readback_excludes_credentials_and_requires_fresh_same_account(chain):
    c = chain
    now = datetime(2026, 11, 19, tzinfo=UTC)
    contexts = observe(c, TelegramProfileContextService(c.store, now=lambda: now))
    kwargs = dict(project_id=c.project, product_id=c.product, identity_id=c.identity)
    context = contexts.writer_context(**kwargs)
    assert context["observed"]["stories"]["status"] == "NOT_READ"
    assert "SECRET_SENTINEL" not in json.dumps(context)
    assert "prepared_for_review" not in context
    assert contexts.writer_context(**{**kwargs, "identity_id": uuid4()}) is None
    assert (
        TelegramProfileContextService(c.store, now=lambda: now + timedelta(hours=25)).writer_context(
            **kwargs,
        )
        is None
    )
    connection = c.store.get(CONNECTION_NAMESPACE, str(c.project))
    c.store.put(CONNECTION_NAMESPACE, str(c.project), {**connection, "telegram_user_id": 456})
    assert contexts.writer_context(**kwargs) is None


async def test_existing_publisher_readback_records_context_without_new_telegram_calls(chain, monkeypatch):
    from app.telegram_client_publishing import (
        CustomerTelegramClientPublishService,
        _BaseCustomerTelegramClientPublishService,
    )

    c = chain
    reader = AsyncMock(
        return_value=TelegramProfileSnapshot(about="Read from Telegram", display_name="Reader")
    )
    monkeypatch.setattr(_BaseCustomerTelegramClientPublishService, "profile_internal", reader)
    profile = await CustomerTelegramClientPublishService(store=c.store).profile_internal(c.project)
    assert profile.about == "Read from Telegram" and reader.await_count == 1
    assert c.store.get(OBSERVATION_NAMESPACE, str(c.project))["bio"] == "Read from Telegram"


class Writer:
    def __init__(self, on_call=None):
        self.calls = []
        self.on_call = on_call

    async def parse(self, messages, response_model):
        self.calls.append(messages)
        if self.on_call:
            self.on_call()
        return response_model(
            content_text="Дресс-код уже стал половиной программы.",
            context_text="Community announcement about the dress code.",
            rationale="A specific observation in the established voice.",
            creative_plan={"intent": "Curiosity about the author", "attention_technique": "Dry wit"},
        )


async def compose(c, writer, action, *, review=False):
    mode, tactic = {
        Action.COMMENT: ("CHANNEL_COMMENT", "telegram_channel_comment"),
        Action.REPLY: ("GROUP_REPLY", "telegram_group_reply"),
        Action.STANDALONE_POST: ("STANDALONE_POST", "telegram_group_post"),
    }[action]
    return await DistributionActionComposer(provider=writer, voice_profiles=c.voices).compose(
        product=SimpleNamespace(id=c.product, model_dump=lambda **kwargs: c.data),
        play=SimpleNamespace(action_type=action, tactic_id=tactic, selected_identity_id=c.identity),
        opportunity=SimpleNamespace(
            platform=DistributionPlatform.TELEGRAM,
            title="Community",
            metadata={
                "action_target_mode": mode,
            },
        ),
        target=SelectedActionTarget(
            context_text="Новый дресс-код нашей встречи. Ждём гостей в субботу!",
            source="saved_latest",
            url="https://t.me/example/12",
        ),
        policy=None,
        project_id=c.project,
        profile_review_plan_id=c.row["id"] if review else None,
    )


@pytest.mark.parametrize("action", [Action.COMMENT, Action.REPLY, Action.STANDALONE_POST])
async def test_real_composer_receives_observed_and_prepared_as_separate_facts(chain, monkeypatch, action):
    c = chain
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", True)
    await prepare(c)
    observe(c)
    writer = Writer()
    draft = await compose(c, writer, action, review=True)
    payload = json.loads(writer.calls[0][1].content)
    context = payload["telegram_profile_context"]
    assert context["observed"]["bio"] == "Прежнее описание"
    assert context["prepared_for_review"]["bio"].endswith("https://example.test/p/1")
    assert context["prepared_for_review"]["cta_in_observed_bio"] is False
    assert payload["author_voice"]["style_instruction"] == c.voice.profile.style_instruction
    assert writer.calls[0][0].content == writer_prompt(action, persisted_voice=True)
    assert draft.profile_context_fingerprint == context["fingerprint"] and draft.profile_review_only
    await compose(c, writer, action, review=True)
    assert len(writer.calls) == 1  # Exact request cache includes profile context.
    live_writer = Writer()
    live = await compose(c, live_writer, action)
    live_context = json.loads(live_writer.calls[0][1].content)["telegram_profile_context"]
    assert "prepared_for_review" not in live_context and not live.profile_review_only


async def test_profile_drift_during_writer_call_is_not_committed(chain, monkeypatch):
    c = chain
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", True)
    observe(c)
    writer = Writer(on_call=lambda: observe(c, bio="Changed bio"))
    with pytest.raises(RuntimeError, match="PROFILE_CONTEXT_CHANGED"):
        await compose(c, writer, Action.COMMENT)
    assert len(writer.calls) == 1
    assert all(row["status"] != "SUCCEEDED" for row in c.store.list_namespace("voice_draft_generations"))


async def test_cross_project_plan_access_and_long_cta_are_rejected(chain):
    c = chain
    other = uuid4()
    c.store.put("customer_acquisition_projects", str(other), {"id": str(other), "product_id": str(c.product)})
    with pytest.raises(PermissionError, match="SCOPE_MISMATCH"):
        c.plans.get(project_id=other, product_id=c.product, plan_id=c.row["id"])
    with pytest.raises(ValueError, match="SHORT_HTTPS_CTA"):
        c.plans.reserve(
            project_id=c.project, product_id=c.product, cta_url="https://example.test/" + "a" * 70
        )


async def test_profile_generation_during_audience_change_retains_unknown_outcome(chain):
    c = chain

    class ChangingProvider(ProfileProvider):
        async def parse(self, messages, response_model):
            text = await super().parse(messages, response_model)
            audience = c.store.get("icp_generation", str(c.product))
            audience["icps"][0]["description"] = "A different audience"
            c.store.put("icp_generation", str(c.product), audience)
            return text

    provider = ChangingProvider()
    with pytest.raises(RuntimeError, match="VOICE_SOURCE_CHANGED"):
        await c.plans.generate(
            project_id=c.project,
            product_id=c.product,
            plan_id=c.row["id"],
            provider=provider,
            allow_llm_call=True,
        )
    assert provider.calls == 1
    assert (
        c.plans.get(project_id=c.project, product_id=c.product, plan_id=c.row["id"])["status"]
        == "OUTCOME_UNKNOWN"
    )


async def test_stale_readback_cannot_replace_newer_observation_or_cross_reconnection(chain):
    c = chain
    now = datetime(2026, 11, 19, tzinfo=UTC)
    contexts = observe(c, TelegramProfileContextService(c.store, now=lambda: now), bio="Newer observation")
    kwargs = dict(
        connection_fingerprint=contexts.connection_fingerprint(c.project),
        scope_fingerprint=contexts.scope_fingerprint(c.project),
    )
    contexts.record_readback(
        c.project,
        TelegramProfileSnapshot(about="Older result"),
        started_at=(now - timedelta(minutes=1)).isoformat(),
        **kwargs,
    )
    assert c.store.get(OBSERVATION_NAMESPACE, str(c.project))["bio"] == "Newer observation"
    connection = c.store.get(CONNECTION_NAMESPACE, str(c.project))
    c.store.put(CONNECTION_NAMESPACE, str(c.project), {**connection, "connected_at": "later"})
    contexts.record_readback(
        c.project,
        TelegramProfileSnapshot(about="Wrong account result"),
        started_at=(now + timedelta(minutes=1)).isoformat(),
        **kwargs,
    )
    assert c.store.get(OBSERVATION_NAMESPACE, str(c.project))["bio"] == "Newer observation"


async def test_image_adapter_uses_fixed_sizes_and_preserves_story_composition():
    import base64

    from app.telegram_profile_generation import OpenAITelegramProfileImages

    buffer = BytesIO()
    Image.new("RGB", (64, 96), "blue").save(buffer, format="PNG")
    generate = lambda **kwargs: SimpleNamespace(  # noqa: E731
        data=[SimpleNamespace(b64_json=base64.b64encode(buffer.getvalue()).decode())],
        usage=None,
    )
    calls = []

    def record(**kwargs):
        calls.append(kwargs)
        return generate(**kwargs)

    adapter = OpenAITelegramProfileImages(
        api_key=None,
        model="test-image-model",
        client=SimpleNamespace(images=SimpleNamespace(generate=record)),
    )
    data, meta = await adapter.generate(prompt="Prepared story image", purpose="story")
    with Image.open(BytesIO(data)) as image:
        assert image.size == (1080, 1920)
        assert image.getpixel((540, 960)) == (0, 0, 255)
    assert calls[0]["size"] == "1024x1536" and meta["model"] == "test-image-model"


async def test_ordinary_auto_prepare_persists_profile_provenance(chain, monkeypatch):
    from app.action_drafting import DistributionActionDraftingService
    from app.distribution_play_schemas import DistributionPlayStatus

    c = chain
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", True)
    observe(c)
    target = SelectedActionTarget(
        context_text="Приглашаем обсудить новый дресс-код предстоящей встречи.",
        url="https://t.me/example/12",
        source="saved_latest",
    )
    composer = DistributionActionComposer(provider=Writer(), voice_profiles=c.voices)
    service = DistributionActionDraftingService(
        selector=SimpleNamespace(select=lambda *args: target), composer=composer
    )
    monkeypatch.setattr(service, "_require_unprocessed_telegram_target", lambda *args: None)
    monkeypatch.setattr(
        "app.action_drafting.audience_intelligence_service.find_opportunity",
        lambda *args: SimpleNamespace(platform=DistributionPlatform.TELEGRAM, title="Community", metadata={}),
    )
    captured = {}

    def capture(product, play, payload, **kwargs):
        captured.update(kwargs)
        return "prepared"

    monkeypatch.setattr("app.action_drafting.distribution_execution_service.prepare", capture)
    play = SimpleNamespace(
        platform=DistributionPlatform.TELEGRAM,
        action_type=Action.COMMENT,
        tactic_id="telegram_channel_comment",
        status=DistributionPlayStatus.READY,
        opportunity_id=uuid4(),
        selected_identity_id=c.identity,
        community_policy_required=False,
    )
    assert (
        await service.auto_prepare(
            product=SimpleNamespace(id=c.product, model_dump=lambda **kwargs: c.data),
            play=play,
            project_id=c.project,
        )
        == "prepared"
    )
    expected = TelegramProfileContextService(c.store).writer_context(
        project_id=c.project,
        product_id=c.product,
        identity_id=c.identity,
    )
    assert captured["profile_context_fingerprint"] == expected["fingerprint"]


async def test_review_voice_must_match_plan_and_context_history_survives_bio_change(chain, monkeypatch):
    from app.telegram_profile_context import CONTEXT_HISTORY_NAMESPACE

    c = chain
    await prepare(c)
    contexts = observe(c)
    with pytest.raises(ValueError, match="PROFILE_REVIEW_VOICE_MISMATCH"):
        contexts.writer_context(
            project_id=c.project, product_id=c.product, review_plan_id=c.row["id"], voice_version_id=uuid4()
        )
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", True)
    draft = await compose(c, Writer(), Action.COMMENT, review=True)
    key = f"{c.project}:{c.product}:{draft.profile_context_fingerprint}"
    previous = c.store.get(CONTEXT_HISTORY_NAMESPACE, key)
    observe(c, bio="Updated bio")
    assert c.store.get(CONTEXT_HISTORY_NAMESPACE, key) == previous
    assert previous["context"]["observed"]["bio"] == "Прежнее описание"
