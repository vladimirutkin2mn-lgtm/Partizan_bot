import json
from dataclasses import asdict
from shutil import copytree

import pytest

from app.conversion_scenarios import TELEGRAM_PROFILE_INTEREST
from app.distribution_types import DistributionActionType as Action
from app.telegram_writer_v18 import writer_prompt, writer_version
from tools.validate_telegram_benchmark import DATASET, validate


def test_original_human_feedback_and_quality_evidence_are_complete():
    result = validate()
    assert result["posts"] == 10
    assert result["variants"] == 30


def test_corrupted_human_review_is_detected(tmp_path):
    dataset = tmp_path / "dataset"
    copytree(DATASET, dataset)
    path = dataset / "user_review.json"
    review = json.loads(path.read_text())
    review["variants"][0]["approved_text"] = "A changed human rating must never pass silently."
    path.write_text(json.dumps(review))
    with pytest.raises(ValueError, match="Frozen evidence changed: user_review.json"):
        validate(dataset)


@pytest.mark.parametrize("action", [Action.COMMENT, Action.REPLY, Action.STANDALONE_POST])
@pytest.mark.parametrize("persisted_voice", [False, True])
def test_selected_writer_matches_frozen_v18_6(action, persisted_voice):
    snapshot = json.loads((DATASET / "prompts/v18_6.json").read_text())
    expected = snapshot["surfaces"][action.value]
    voice_path = "persisted_voice" if persisted_voice else "adaptive_voice"
    assert writer_version(action) == expected["version"]
    assert writer_prompt(action, persisted_voice=persisted_voice) == expected[voice_path]
    assert asdict(TELEGRAM_PROFILE_INTEREST) == snapshot["conversion_brief"]
