"""The optional human-examples layer extends v18.6 for one product only."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.action_drafting import DistributionActionComposer
from app.config import get_settings
from app.distribution_types import DistributionActionType as Action
from app.telegram_writer_examples import writer_examples
from app.telegram_writer_v18 import writer_prompt
from tests.test_telegram_writer_v18 import Recorder, case

EXAMPLES = Path(__file__).resolve().parents[1] / "ops/femdom/telegram_writer_examples_v1.json"
PRODUCT_ID = UUID(json.loads(EXAMPLES.read_text(encoding="utf-8"))["product_id"])
EMOJI_OR_PERIOD_AT_END = re.compile(r"(?:[\U0001F300-\U0001FAFF☀-➿]|(?<!\.)\.)$")


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "telegram_writer_examples_path", str(EXAMPLES))


async def _system_prompt(product_id) -> str:
    play, opportunity, target = case(Action.COMMENT, "The most recent public contribution.")
    product = SimpleNamespace(id=product_id, model_dump=lambda mode: {"name": "Example product"})
    provider = Recorder()
    await DistributionActionComposer(provider=provider).compose(
        product=product, play=play, opportunity=opportunity, target=target, policy=None
    )
    [[system, _user]] = provider.calls
    return system.content


async def test_examples_extend_frozen_prompt_for_their_product_only(enabled):
    frozen = writer_prompt(Action.COMMENT, persisted_voice=False)
    with_examples = await _system_prompt(PRODUCT_ID)
    assert with_examples.startswith(frozen + "\n\nExamples version: human_examples_v1\n")
    assert "✅ 17-е в календаре особенно привлекает\n" in with_examples
    assert "❌ " in with_examples
    assert await _system_prompt(uuid4()) == frozen


async def test_unset_path_keeps_plain_v18(enabled, monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_writer_examples_path", "")
    assert writer_examples(PRODUCT_ID) is None
    assert await _system_prompt(PRODUCT_ID) == writer_prompt(Action.COMMENT, persisted_voice=False)


def test_examples_file_keeps_the_reviewed_counts_without_closing_emoji_or_period():
    examples = json.loads(EXAMPLES.read_text(encoding="utf-8"))["examples"]
    accepted = [text for example in examples for text in example["accepted"]]
    rejected = [item["text"] for example in examples for item in example["rejected"]]
    assert (len(accepted), len(rejected)) == (23, 7)
    assert not [text for text in accepted + rejected if EMOJI_OR_PERIOD_AT_END.search(text)]
