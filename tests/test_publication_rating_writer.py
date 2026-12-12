import json
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from app.action_drafting import (
    DistributionActionComposer,
    DistributionActionDraftingService,
    SelectedActionTarget,
)
from app.config import get_settings
from app.distribution_control_plane_service import InMemoryDistributionControlPlaneService
from app.distribution_play_schemas import DistributionPlayStatus
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.publication_ratings import RatingInput, publication_rating
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_writer_v18 import writer_prompt
from tests.test_action_drafting_memory import _opportunity, _play
from tests.test_telegram_writer_v18 import Recorder, case
from tests.test_voice_profiles import draft as voice_draft
from tests.test_voice_profiles import initial, product_data, setup


def _rating():
    return {
        "action_id": str(uuid4()),
        "content_version": "ab" * 32,
        "revision": str(uuid4()),
        "verdict": "down",
        "text": "An editorial example from a previous discussion.",
        "comment": "This opening sounds like an announcement.",
        "suggested_text": "Start with the detail from the post.",
    }


def _reference(rating):
    return {key: rating[key] for key in ("action_id", "content_version", "revision")}


def _save_rating(store, project_id, product_id, platform):
    owner_id, experiment_id = uuid4(), uuid4()
    rating = _rating()
    action_id = UUID(rating["action_id"])
    store.put("customer_acquisition_projects", str(project_id), {
        "id": str(project_id), "product_id": str(product_id), "customer_account_id": str(owner_id),
    })
    store.put("distribution_experiment", str(experiment_id), {
        "id": str(experiment_id), "product_id": str(product_id), "action_id": str(action_id),
    })
    store.put("distribution_action", str(action_id), {
        "id": str(action_id), "experiment_id": str(experiment_id), "platform": platform,
        "action_type": "COMMENT", "status": "EXECUTED", "executed_at": datetime.now(UTC).isoformat(),
        "content_text": rating["text"],
    })
    published = publication_rating(project_id, product_id, owner_id, action_id)
    rating["content_version"] = published.content_version
    saved = publication_rating(project_id, product_id, owner_id, action_id, RatingInput(
        verdict=rating["verdict"], comment=rating["comment"], suggested_text=rating["suggested_text"],
        content_version=published.content_version, expected_revision=None,
    ))
    rating["revision"] = str(saved.rating.revision)
    return rating


@pytest.mark.parametrize("variants", [False, True])
async def test_next_telegram_preparation_uses_owner_feedback_in_user_context_only(monkeypatch, variants):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "telegram_writer_examples_path", "")
    project_id, product_id = uuid4(), uuid4()
    store = MemoryRuntimeStateStore()
    monkeypatch.setattr("app.publication_ratings.get_runtime_store", lambda: store)
    rating = _save_rating(store, project_id, product_id, "TELEGRAM")
    play, opportunity, _ = case(DistributionActionType.COMMENT, "An open invitation to a new local event.")
    play.platform = DistributionPlatform.TELEGRAM
    play.status = DistributionPlayStatus.READY
    play.opportunity_id = uuid4()
    play.community_policy_required = False
    play.identity_required = True
    store.put("distribution_identity", str(play.selected_identity_id), {
        "id": str(play.selected_identity_id), "platform": "TELEGRAM", "status": "ACTIVE",
        "theme": "Community events", "language": "English", "public_positioning": "Community profile",
    })
    slot_id = str(uuid4())
    store.put("campaign_slot", slot_id, {
        "id": slot_id, "product_id": str(product_id),
        "distribution_identity_id": str(play.selected_identity_id),
        "platform": "TELEGRAM", "status": "ACTIVE",
    })
    monkeypatch.setattr(
        "app.distribution_execution_service.distribution_control_plane_service",
        InMemoryDistributionControlPlaneService(store),
    )
    monkeypatch.setattr(
        "app.action_drafting.audience_intelligence_service.find_opportunity", lambda _: opportunity
    )
    prepare = Mock()
    monkeypatch.setattr("app.action_drafting.distribution_execution_service.prepare", prepare)
    provider = Recorder()
    service = DistributionActionDraftingService(composer=DistributionActionComposer(provider=provider))
    operation = service.auto_prepare_variants if variants else service.auto_prepare
    product = SimpleNamespace(id=product_id, model_dump=lambda mode: {"name": "Example product"})
    await operation(product=product, play=play, project_id=project_id if variants else None)

    [[system, user]] = provider.calls
    assert system.content == writer_prompt(DistributionActionType.COMMENT, persisted_voice=False)
    assert json.loads(user.content)["owner_publication_feedback"]["examples"] == [rating]
    assert prepare.call_args.kwargs["publication_rating_references"] == [_reference(rating)]


async def test_cached_draft_reuses_rating_revision_and_edited_rating_starts_new_request(monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", True)
    store = MemoryRuntimeStateStore()
    project_id, product_id = setup(store)
    profiles, _, _, version = await initial(store, project_id, product_id)
    rating = _rating()
    monkeypatch.setattr("app.action_drafting.rating_examples", lambda *_: [rating])
    play, opportunity, target = case(DistributionActionType.COMMENT, "A discussion about the local event.")
    product = SimpleNamespace(id=product_id, model_dump=lambda mode: product_data())
    provider = Recorder()
    composer = DistributionActionComposer(provider=provider, voice_profiles=profiles)
    kwargs = dict(
        product=product, play=play, opportunity=opportunity, target=target, policy=None,
        project_id=project_id, voice_version_id=version.id,
    )
    for _ in range(2):
        draft = await composer.compose(**kwargs)
        assert draft.preparation_provenance()["publication_rating_references"] == [_reference(rating)]
    assert len(provider.calls) == 1
    rating.update(revision=str(uuid4()), comment="The revised opening fits the conversation.")
    revised = await composer.compose(**kwargs)
    assert len(provider.calls) == 2
    assert revised.preparation_provenance()["publication_rating_references"] == [_reference(rating)]


def _legacy_writer_case(platform, store):
    if platform == "INSTAGRAM":
        target = SelectedActionTarget(
            url="https://www.instagram.com/reel/ABC123/", context_text="A new community event.", source="test"
        )
        play, opportunity = _play(), _opportunity()
    else:
        play, opportunity, target = case(DistributionActionType.COMMENT, "A new community event.")
    product = SimpleNamespace(id=UUID(int=7), model_dump=lambda mode: {"name": "Fixture product"})
    # A stable saved voice makes the historical request bytes reproducible.
    version = SimpleNamespace(
        id=UUID(int=8), content_hash="c" * 64, schema_version="v1", profile=voice_draft()
    )
    profiles = SimpleNamespace(_store=store, active=lambda **_: version)
    return dict(product=product, play=play, opportunity=opportunity, target=target, policy=None), profiles


# SHA-256 of both request messages generated by the pre-rating composer for these fixed inputs.
_HISTORICAL_PROMPTS = {
    ("INSTAGRAM", False): (
        "8e9ad01d180155af284f517d0cebffd555889409843ac64930647deb66e1b3ab",
        "a5a1a834a9522fb58c905b734f8ed56c63846904834d99bd54929f5f0519999b",
    ),
    ("TELEGRAM", False): (
        "d75f3fa0e15372463813c5131983ca8c99ed4595e106d174f5460951fe8710b3",
        "8d6ee7ad7838b6bb65222c234df02ac64d4ba50b0db57dcfcb7b240d902fb919",
    ),
    ("TELEGRAM", True): (
        "5507c5b235eb5e098313e222d981f10c31b9e3ecd5086345487bfbfcbcae5ddd",
        "8ba2961e32b5b453d9e71624fbe0d680d911524b63481203f97b9788972cd595",
    ),
}


@pytest.mark.parametrize(("platform", "persisted_voice"), list(_HISTORICAL_PROMPTS))
async def test_legacy_and_generic_writers_use_only_the_selected_owners_ratings(
    monkeypatch, platform, persisted_voice,
):
    store = MemoryRuntimeStateStore()
    monkeypatch.setattr("app.publication_ratings.get_runtime_store", lambda: store)
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", False)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", persisted_voice)
    kwargs, profiles = _legacy_writer_case(platform, store)
    project_id, product_id = uuid4(), kwargs["product"].id
    foreign = _save_rating(store, uuid4(), product_id, platform)
    provider = Recorder()
    composer = DistributionActionComposer(provider=provider, voice_profiles=profiles)

    before = await composer.compose(**kwargs, project_id=project_id)
    [[original_system, original_user]] = provider.calls
    assert tuple(sha256(message.content.encode()).hexdigest() for message in provider.calls[0]) == (
        _HISTORICAL_PROMPTS[platform, persisted_voice]
    )
    assert "publication_rating_references" not in before.preparation_provenance()

    own = _save_rating(store, project_id, product_id, platform)
    after = await composer.compose(**kwargs, project_id=project_id)
    system, user = provider.calls[1]
    assert system.content == original_system.content
    context = json.loads(user.content)
    assert context.pop("owner_publication_feedback")["examples"] == [own]
    assert foreign["revision"] not in user.content
    if platform == "INSTAGRAM":
        assert context == {"draft_context": original_user.content}
    else:
        assert context == json.loads(original_user.content)
    assert after.preparation_provenance()["publication_rating_references"] == [_reference(own)]
