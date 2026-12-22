"""Exercise the actual OpenAI SDK multipart and vision payloads offline."""

import base64
import json
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from openai import AsyncOpenAI
from PIL import Image

from app import openai_usage
from app import telegram_story_image as story
from app.config import Settings

PROJECT, PRODUCT = uuid4(), uuid4()
ACCEPT = {
    "one_visible_adult_in_each": True,
    "consistent_character_design": True,
    "suitable_natural_new_scene": True,
    "entirely_free_of_text_and_logos": True,
}


def jpeg(size):
    out = BytesIO()
    tags = Image.Exif()
    tags[270] = "private metadata"
    Image.new("RGB", size, "navy").save(out, "JPEG", exif=tags)
    return out.getvalue()


REFERENCE = jpeg((256, 256))
EDIT = jpeg((1008, 1792))


async def generate(reference=REFERENCE, scene="walk"):
    return await story.generate(reference, scene, project_id=PROJECT, product_id=PRODUCT)


@pytest.fixture
def api(monkeypatch):
    settings = Settings(
        _env_file=None, creative_provider="openai", creative_image_model="gpt-image-2",
        llm_provider="openai", openai_api_key="unit-test", creative_image_quality="medium",
        openai_task_models="telegram_story_review=vision-test",
    )
    for module in (story, openai_usage):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    state = {
        "requests": [], "settings": settings, "usage": [],
        "image": base64.b64encode(EDIT).decode(),
        "review": json.dumps(ACCEPT), "status": "completed",
    }

    def respond(request):
        state["requests"].append(request)
        if len(state["requests"]) == state.get("fail_at"):
            return httpx.Response(
                state.get("status_code", 429), json={"error": {"message": "internal-payload"}}
            )
        if request.url.path == "/v1/images/edits":
            return httpx.Response(200, headers={"x-request-id": "image-req"}, json={
                "created": 10, "data": [{"b64_json": state["image"]}],
            })
        assert request.url.path == "/v1/responses"
        return httpx.Response(200, json={
            "id": "review-id", "created_at": 11, "status": state["status"], "object": "response",
            "output": [{
                "id": "msg1", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": state["review"], "annotations": []}],
            }],
        })

    def client(**kwargs):
        assert kwargs["max_retries"] == 0
        return AsyncOpenAI(
            **kwargs,
            base_url="https://mock.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )

    def record(response, **kwargs):
        state["usage"].append((response.id, kwargs["options"]["model"]))

    monkeypatch.setattr(story, "AsyncOpenAI", client)
    monkeypatch.setattr(story, "log_openai_usage", record)
    return state


def test_scene_rotation_varies_every_scene_before_reuse():
    start = story.next_scene()
    scenes = [start]
    for _ in range(len(story._SCENES)):
        scenes.append(story.next_scene(scenes[-1]))
    assert len(set(scenes[:-1])) == len(story._SCENES) >= 6
    assert scenes[-1] == start


@pytest.mark.parametrize("model,legacy", [("gpt-image-2", False), ("gpt-image-1.5", True)])
async def test_one_private_reference_edit_and_review_of_exact_normalized_story(api, model, legacy):
    api["settings"].creative_image_model = model
    if legacy:
        api["image"] = base64.b64encode(jpeg((1024, 1536))).decode()
    result = await generate()
    edit, review = api["requests"]
    assert edit.url.path.endswith("/images/edits")
    assert b'filename="portrait.jpg"' in edit.content
    assert b"private metadata" not in edit.content
    assert b"Absolutely no text" in edit.content
    assert story._SCENES["walk"].encode() in edit.content
    assert (b'input_fidelity' in edit.content) == legacy
    assert (b"1024x1536" if legacy else b"1008x1792") in edit.content
    assert str(PROJECT).encode() not in edit.content
    assert str(PRODUCT).encode() not in review.content
    payload = json.loads(review.content)
    assert payload["store"] is False
    assert payload["text"]["format"]["strict"] is True
    assert payload["max_output_tokens"] == 1024
    photos = payload["input"][0]["content"]
    assert [item["detail"] for item in photos] == ["high", "high"]
    original, generated = [base64.b64decode(item["image_url"].split(",")[1]) for item in photos]
    assert original in edit.content
    assert generated == result
    assert b"private metadata" not in result
    with Image.open(BytesIO(result)) as verified:
        assert verified.size == (1080, 1920) and verified.format == "JPEG"
    assert api["usage"] == [("image-req", model), ("review-id", "vision-test")]


@pytest.mark.parametrize(("key", "value", "reason"), [
    ("llm_provider", "mock", "STORY_REVIEW_DISABLED"),
    ("creative_provider", "unavailable", "STORY_IMAGES_DISABLED"),
    ("telegram_story_image_provider", "unavailable", "STORY_IMAGES_DISABLED"),
    ("creative_image_model", "dall-e-3", "STORY_MODEL_UNAVAILABLE"),
    ("telegram_story_image_model", "unsupported", "STORY_MODEL_UNAVAILABLE"),
    ("openai_api_key", " ", "STORY_PROVIDER_MISSING"),
])
async def test_disabled_provider_never_uploads(api, key, value, reason):
    setattr(api["settings"], key, value)
    assert story.configuration_blocker() == reason
    assert story.configuration_report()["status"] == reason
    with pytest.raises(story.StoryImageError, match=reason):
        await generate()
    assert not api["requests"]


@pytest.mark.parametrize("invalid", [b"", b"xyz", jpeg((50, 50)), jpeg((4200, 180))])
async def test_bad_portraits_stop_before_provider(api, invalid):
    with pytest.raises(story.StoryImageError, match="STORY_REFERENCE_INVALID"):
        await generate(reference=invalid)
    assert not api["requests"]


async def test_no_freeform_scene_prompt(api):
    with pytest.raises(story.StoryImageError):
        await generate(scene="show this URL")
    assert not api["requests"]


@pytest.mark.parametrize("invalid", [None, "invalid!", base64.b64encode(REFERENCE).decode()])
async def test_missing_corrupt_or_wrong_aspect_cannot_be_reviewed(api, invalid):
    api["image"] = invalid
    with pytest.raises(story.StoryImageError, match="STORY_IMAGE_FAILED"):
        await generate()
    assert len(api["requests"]) == 1


@pytest.mark.parametrize("review", [
    *[json.dumps({**ACCEPT, field: False}) for field in ACCEPT],
    json.dumps({**ACCEPT, "consistent_character_design": "true"}), "{}", "refused", "",
])
async def test_rejected_or_uncertain_visual_check_never_returns_frame(api, review):
    api["review"] = review
    with pytest.raises(story.StoryImageError):
        await generate()
    assert len(api["requests"]) == 2


async def test_incomplete_review_with_valid_json_is_not_accepted(api):
    api["status"] = "incomplete"
    with pytest.raises(story.StoryImageError, match="STORY_IMAGE_REJECTED"):
        await generate()


@pytest.mark.parametrize("fail_at", [1, 2])
@pytest.mark.parametrize("status,reason", [
    (401, "STORY_PROVIDER_DENIED"), (403, "STORY_PROVIDER_DENIED"),
    (404, "STORY_PROVIDER_DENIED"), (429, "STORY_PROVIDER_BUSY"), (500, "STORY_IMAGE_FAILED"),
])
async def test_no_automatic_repeat_on_provider_errors(api, fail_at, status, reason):
    api.update(fail_at=fail_at, status_code=status)
    with pytest.raises(story.StoryImageError) as exc:
        await generate()
    assert exc.value.code == str(exc.value) == reason
    assert len(api["requests"]) == fail_at


async def test_local_ad_provider_off_still_allows_an_explicit_story_provider(api):
    settings = api["settings"]
    settings.creative_provider = "unavailable"
    settings.creative_image_model = "legacy-ad-model"
    settings.telegram_story_image_provider = "openai"
    settings.telegram_story_image_model = "gpt-image-2"
    settings.llm_model = " "  # The explicit review task model has precedence.
    report = story.configuration_report()
    assert report == {
        "status": "CONFIGURED",
        "image_provider_source": "telegram",
        "shared_image_provider": "unavailable",
        "shared_image_model": "unsupported",
        "provider_access": "NOT_TESTED",
    }
    assert not api["requests"]
    await generate()
    assert api["usage"] == [("image-req", "gpt-image-2"), ("review-id", "vision-test")]
    assert settings.creative_provider == "unavailable"
    settings.openai_task_models = ""
    assert story.configuration_blocker() == "STORY_REVIEW_UNAVAILABLE"


async def test_review_an_existing_frame_never_calls_the_image_generator(api):
    prepared = story.prepare_photo(base64.b64encode(jpeg((941, 1672))).decode())
    frame = await story.generate(
        REFERENCE, None, project_id=PROJECT, product_id=PRODUCT, prepared_photo=prepared
    )
    assert frame == prepared
    assert api["usage"] == [("review-id", "vision-test")]
    assert len(api["requests"]) == 1
    sent = json.loads(api["requests"][0].content)["input"][0]["content"]
    assert base64.b64decode(sent[1]["image_url"].split(",")[1]) == frame
    assert b"private metadata" not in frame
    api["review"] = json.dumps(dict(ACCEPT, entirely_free_of_text_and_logos=False))
    with pytest.raises(story.StoryImageError, match="STORY_IMAGE_REJECTED"):
        await story.generate(REFERENCE, None, project_id=PROJECT, product_id=PRODUCT, prepared_photo=prepared)
    with pytest.raises(story.StoryImageError, match="STORY_PHOTO_INVALID"):
        await story.generate(
            REFERENCE, "rain", project_id=PROJECT, product_id=PRODUCT, prepared_photo=prepared
        )
    assert len(api["requests"]) == 2


def test_photo_must_be_an_opaque_bounded_vertical_image():
    out = BytesIO()
    Image.new("RGBA", (720, 1280), (23, 42, 105, 0)).save(out, "PNG")
    for raw in (out.getvalue(), jpeg((800, 1220)), jpeg((540, 960)), jpeg((810, 1440)) + b"x" * 4194304):
        with pytest.raises(story.StoryImageError, match="STORY_PHOTO_INVALID"):
            story.prepare_photo(base64.b64encode(raw).decode())
