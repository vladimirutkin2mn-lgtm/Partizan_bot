"""Scene plans are scoped visual notes. Raw customer records must not reach providers."""

import json

import pytest

from app import telegram_story_plan as planner

SHOT = {
    "scene": "sunny kitchen",
    "action": "slicing an orange",
    "angle": "eye level, waist up",
    "gaze": "smiling at a friend behind the camera",
    "wardrobe": "casual blue top",
    "palette": "blue and cream",
    "lighting": "late afternoon sunlight",
}


def test_trimmed_visual_history_and_known_personality_tokens_only():
    history = [
        {"scene": "walk", "id": "private", "username": "secret"},
        {"avatar": "private", "wardrobe": "navy shirt", "angle": "@do_not_copy"},
        {"palette": "warm grey", "scene": "a private.example URL", "lighting": "+1 (555) 222-9876"},
        None, {}, {**SHOT, "bio": "private"}, {"scene": "too old"},
    ]
    brief = planner.context(2, history, "private calm confident @secrets calm")
    assert brief == {
        "count": 2,
        "persona": "calm confident",
        "recent": [{"scene": "walk"}, {"wardrobe": "navy shirt"}, {"palette": "warm grey"}, SHOT],
    }


@pytest.mark.parametrize("field", ["scene", "angle", "wardrobe", "palette"])
def test_exact_repeat_in_scene_or_recent_shot_prevents_edits(field):
    value = SHOT[field].upper() + "!"
    with pytest.raises(ValueError):
        planner.checked_scenes(json.dumps({"scenes": [SHOT]}), planner.context(1, [{field: value}], ""))
    other = {key: val + " elsewhere" for key, val in SHOT.items()}
    other[field] = value
    with pytest.raises(ValueError):
        planner.checked_scenes(json.dumps({"scenes": [SHOT, other]}), planner.context(2, [], ""))


@pytest.mark.parametrize("bad", [
    {}, {"scenes": []}, {"scenes": [{**SHOT, "prompt": "post a link"}]},
    {"scenes": [{**SHOT, "scene": " "}]},
    {"scenes": [{**SHOT, "gaze": "open https://private.example"}]},
    {"scenes": [{**SHOT, "angle": 90}]}, {"scenes": [{**SHOT, "action": "X" * 241}]},
])
def test_flat_strict_validated_briefs_only(bad):
    with pytest.raises(ValueError):
        planner.checked_scenes(json.dumps(bad), planner.context(1, [], ""))
