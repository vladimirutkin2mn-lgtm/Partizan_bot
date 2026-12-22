"""Exercise the actual Telegram composer and cache with a recording provider."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_telegram_writer_v18 import Recorder, case
from test_workspace_pool_allocation import ready as ready
from test_workspace_pool_groups import setup_reviewed_targets
from test_workspace_telegram_pool_routes import env as route_env  # noqa: F401

from app import workspace_pool_allocation, workspace_pool_drafts
from app.action_drafting import ActionTargetSelector, DistributionActionComposer
from app.autonomy_service import GrowthMandateService
from app.config import get_settings
from app.distribution_execution_service import InMemoryDistributionExecutionService
from app.distribution_types import DistributionActionType as Action
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_processed_targets import POOL_DRAFTS
from app.telegram_publication_language import TelegramTargetLanguageError
from app.voice_draft_cache import VOICE_DRAFT_GENERATION_NAMESPACE
from app.workspace_llm_attribution import scheduled_workspace_llm_work

RU = "Где мы можем завтра встретиться и как найти вход в зал?"
EN = "I have just finished the first chapter of the book."
UK = "Хто знає, коли ми будемо зустрічатися і як знайти це місце?"
RU_DRAFT = "Мне нравится, когда мы обсуждаем книги и вместе выбираем следующую."
EN_DRAFT = "We should save that question for the next meeting."
UK_DRAFT = "Мені подобається, коли ми обговорюємо книги й обираємо наступну."


class Writer(Recorder):
    def __init__(self, text):
        super().__init__()
        self.text = text

    async def parse(self, messages, response_model):
        result = await super().parse(messages, response_model)
        return result.model_copy(update={"content_text": self.text})


def _request(monkeypatch, action, messages, answer, languages=("ru", "en")):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", False)
    play, opportunity, _ = case(action, messages[-1])
    now = datetime.now(UTC)
    opportunity.metadata.update(
        source_checked_at=now.isoformat(), surface_kind="CHANNEL" if action == Action.COMMENT else "GROUP",
        handle="example_group", telegram_entity_id=12, group_evidence_version=1, member_count=60,
        recent_context=[
            {"message_id": mid, "url": f"{opportunity.url}/{mid}", "text": message,
             "published_at": (now - timedelta(minutes=14 - mid)).isoformat()}
            for mid, message in enumerate(messages, 13 - len(messages))
        ],
    )
    target = ActionTargetSelector().select(play, opportunity)
    store = MemoryRuntimeStateStore()
    product = SimpleNamespace(id=uuid4(), model_dump=lambda mode: {"name": "Reading club", "language": "ru"})
    if languages:
        store.put("product_intake", str(product.id), {
            "product": {"telegram_search_languages": list(languages)},
        })
    writer = Writer(answer)
    composer = DistributionActionComposer(
        provider=writer, execution_service=InMemoryDistributionExecutionService(store),
    )

    async def generate():
        return await composer.compose(
            product=product, play=play, opportunity=opportunity, target=target, policy=None,
        )

    return generate, writer, store


@pytest.mark.parametrize(("action", "messages"), [
    (Action.COMMENT, [UK]), (Action.REPLY, [RU, RU, UK]), (Action.STANDALONE_POST, [UK]),
    (Action.STANDALONE_POST, [RU, UK]), (Action.COMMENT, ["1234 5678 9012"]),
])
async def test_unsupported_or_unknown_source_never_reserves_a_call(monkeypatch, action, messages):
    generate, writer, store = _request(monkeypatch, action, messages, RU_DRAFT)
    with pytest.raises(ValueError, match="LANGUAGE"):
        await generate()
    assert not writer.calls
    assert not store.list_namespace(VOICE_DRAFT_GENERATION_NAMESPACE)


async def test_group_opener_uses_observed_majority_and_omits_conflicting_example(monkeypatch):
    generate, writer, _ = _request(monkeypatch, Action.STANDALONE_POST, [RU, RU, UK], RU_DRAFT)
    assert (await generate()).content_text == RU_DRAFT
    [messages] = writer.calls
    prompt = json.loads(messages[1].content)
    assert prompt["required_message_language"] == "ru" and "Russian" in prompt["language_instruction"]
    assert not prompt["member_excerpt_for_register_only"] and UK not in messages[1].content


@pytest.mark.parametrize("action", [Action.COMMENT, Action.REPLY, Action.STANDALONE_POST])
@pytest.mark.parametrize("answer", [UK_DRAFT, EN_DRAFT])
async def test_wrong_output_never_becomes_a_draft_or_a_paid_retry(monkeypatch, action, answer):
    generate, writer, store = _request(monkeypatch, action, [RU], answer)
    with pytest.raises(ValueError, match="TELEGRAM_DRAFT_LANGUAGE_MISMATCH"):
        await generate()
    [row] = store.list_namespace(VOICE_DRAFT_GENERATION_NAMESPACE)
    assert row["status"] == "POLICY_REJECTED" and "draft" not in row
    with pytest.raises(RuntimeError, match="ALREADY_RESERVED"):
        await generate()
    assert len(writer.calls) == 1


async def test_cached_text_rechecked_without_a_second_call(monkeypatch):
    generate, writer, store = _request(monkeypatch, Action.REPLY, [RU, RU, EN], EN_DRAFT)
    assert (await generate()).content_text == EN_DRAFT
    assert json.loads(writer.calls[0][1].content)["required_message_language"] == "en"
    [row] = store.list_namespace(VOICE_DRAFT_GENERATION_NAMESPACE)
    row["draft"] = {**row["draft"], "content_text": UK_DRAFT}
    store.put(VOICE_DRAFT_GENERATION_NAMESPACE, row["id"], row)
    with pytest.raises(ValueError, match="TELEGRAM_DRAFT_LANGUAGE_MISMATCH"):
        await generate()
    assert len(writer.calls) == 1


async def test_no_project_selection_keeps_legacy_request(monkeypatch):
    generate, writer, _ = _request(monkeypatch, Action.STANDALONE_POST, [UK], UK_DRAFT, languages=())
    assert (await generate()).content_text == UK_DRAFT
    prompt = json.loads(writer.calls[0][1].content)
    assert "required_message_language" not in prompt and "language_instruction" not in prompt
    assert prompt["member_excerpt_for_register_only"] == UK


@pytest.mark.parametrize("answer", [EN_DRAFT, UK_DRAFT, None])
def test_pool_author_uses_the_same_project_selection(ready, monkeypatch, answer):
    e = ready
    intake = e.store.get("product_intake", str(e.product))
    intake["product"] = {**intake["product"], "telegram_search_languages": ["ru", "en"]}
    e.store.put("product_intake", str(e.product), intake)
    setup_reviewed_targets(e, monkeypatch, EN)
    e.writer = Writer(answer)
    ids = workspace_pool_allocation.priority_ids(e.store, e.product)
    [assigned] = [play for play in e.plays if str(play.id) in ids]

    def prepare():
        with scheduled_workspace_llm_work(True):
            return asyncio.run(workspace_pool_drafts.route_pool_draft(
                e.store, product=e.source, play=assigned,
                mandate=GrowthMandateService(e.store).get(e.product),
            ))

    if answer is None:
        def reject(*args):
            raise TelegramTargetLanguageError("TELEGRAM_TARGET_LANGUAGE_MISMATCH")

        monkeypatch.setattr("app.action_drafting.language_for_target", reject)
        with pytest.raises(TelegramTargetLanguageError):
            prepare()
        assert not e.writer.calls and not e.store.list_namespace(POOL_DRAFTS)
        return
    prepare()
    [messages] = e.writer.calls
    assert json.loads(messages[1].content)["required_message_language"] == "en"
    [draft] = e.store.list_namespace(POOL_DRAFTS)
    if answer == EN_DRAFT:
        assert draft["status"] == "READY" and draft["text"] == EN_DRAFT
    else:
        assert draft["status"] != "READY" and "text" not in draft
