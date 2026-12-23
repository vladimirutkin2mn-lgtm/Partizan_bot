"""Realistic web citation offsets with an in-memory provider."""

from types import SimpleNamespace

import pytest

from app.search import DiscoveryQuery, OpenAIWebSearchProvider, SourceClass, TelegramPreviewQuery
from app.telegram_preview_evidence import evaluate_hit

_QUERY = TelegramPreviewQuery(SourceClass.COMMUNITY, 'site:t.me "garden" chat English', "en", "chat")
_URL = "https://t.me/s/gardenclub/123?utm_source=openai"
_OTHER = "https://t.me/greenhouse/45"
_EN = "Gardeners discuss growing flowers here."
_RU = "Обсуждаем выращивание цветов."


def _citation(url):
    return f"[t.me]({url})"


def _response(text, *urls):
    annotations = []
    for url in urls:
        label = _citation(url)
        index = text.index(label)
        annotations.append({
            "url": url, "title": "Gardeners", "start_index": index, "end_index": index + len(label),
        })
    content = SimpleNamespace(text=text, annotations=annotations)
    return SimpleNamespace(output_text=text, output=[SimpleNamespace(content=[content])])


def _provider():
    return object.__new__(OpenAIWebSearchProvider)


async def test_realistic_bilingual_excerpts_survive_citation_offsets_and_tracking_without_new_calls():
    provider = _provider()
    prompts = []

    async def create(prompt):
        prompts.append(prompt)
        return _response(f"{_EN} ({_citation(_URL)})\n{_RU} ({_citation(_OTHER)})", _URL, _OTHER)

    provider._create_response = create
    en, ru = await provider.search(_QUERY, limit=2)
    assert (en.snippet, ru.snippet) == (_EN, _RU)
    clean, details = evaluate_hit(en, set(), ("en",))
    assert clean.url == _URL.split("?")[0] and details.language == "en" and details.tracking_removed
    assert evaluate_hit(ru, set(), ("ru",))[1].reason == "accepted"
    assert evaluate_hit(ru, set(), ("en",))[1].reason == "language_mismatch"
    assert len(prompts) == 1 and "original language" in prompts[0]

    # Scheduled discovery uses the ordinary query even when it mentions t.me.
    normal, _ = await provider.search(DiscoveryQuery(_QUERY.source_class, _QUERY.query), limit=2)
    assert "original language" not in prompts[1]
    assert _EN not in normal.snippet


@pytest.mark.parametrize("text", [
    f"{_EN}\n({_citation(_URL)})",
    f"{_EN} ({_citation(_URL)}) ({_citation(_OTHER)})",
    f"{_EN} ({_citation(_OTHER)}) ({_citation(_URL)})",
    f"{_EN} {_OTHER}. ({_citation(_URL)})",
    f"{_EN} https://t.me/+example. ({_citation(_URL)})",
])
def test_rejects_ambiguous_or_unbound_excerpts(text):
    urls = [_URL, _OTHER] if _citation(_OTHER) in text else [_URL]
    hits = _provider()._extract_hits(_response(text, *urls), _QUERY)
    assert hits
    assert all(evaluate_hit(hit, set(), ("ru", "en"))[0] is None for hit in hits)
    assert all(_EN not in hit.snippet for hit in hits)


def test_trailing_citation_uses_only_immediately_preceding_sentence():
    text = f"Unrelated introduction. {_RU} ({_citation(_URL)})"
    [hit] = _provider()._extract_hits(_response(text, _URL), _QUERY)
    assert hit.snippet == _RU


@pytest.mark.parametrize("case", ["missing", "outside", "overlaps_lines", "wrong_content"])
def test_invalid_offsets_never_take_evidence_from_another_line_or_part(case):
    response = _response(f"{_EN}\n{_RU} ({_citation(_URL)})", _URL)
    content = response.output[0].content[0]
    annotation = content.annotations[0]
    if case == "missing":
        del annotation["start_index"]
    if case == "outside":
        annotation["end_index"] += 1000
    if case == "overlaps_lines":
        annotation["start_index"] = 1
    if case == "wrong_content":
        content.text = ""
    [hit] = _provider()._extract_hits(response, _QUERY)
    assert hit.metadata["evidence_binding"] == "TITLE_ONLY"
    assert evaluate_hit(hit, set(), ("en", "ru"))[0] is None


def test_inline_annotation_covering_the_excerpt_never_borrows_a_previous_sentence():
    text = f"{_EN} {_RU}"
    content = SimpleNamespace(text=text, annotations=[{
        "url": _URL, "title": "Gardeners", "start_index": text.index(_RU), "end_index": len(text),
    }])
    response = SimpleNamespace(output=[SimpleNamespace(content=[content])])
    [hit] = _provider()._extract_hits(response, _QUERY)
    assert hit.snippet == _RU
    assert evaluate_hit(hit, set(), ("en",))[1].reason == "language_mismatch"


def test_url_only_offsets_inside_markdown_bind_the_same_excerpt():
    text = f"{_RU} ({_citation(_URL)})"
    response = _response(text, _URL)
    response.output[0].content[0].annotations[0].update(
        start_index=text.index(_URL), end_index=text.index(_URL) + len(_URL),
    )
    [hit] = _provider()._extract_hits(response, _QUERY)
    assert hit.snippet == _RU
    assert evaluate_hit(hit, set(), ("ru",))[1].reason == "accepted"
