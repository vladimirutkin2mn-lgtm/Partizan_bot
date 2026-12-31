"""One proposal per reservation. Keep the weighted rotation independent of real I/O."""

from collections import Counter
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from app.telegram_searxng_client import SearxngClient
from app.telegram_searxng_queries import choose_query

GAPS = ("CHANNEL", "GROUP")
LANGUAGES = ("ru", "en")
BOOKS = SimpleNamespace(name="Books", description="private notes", problem_or_desire="Unsuitable")
TITLES = [{"title": title} for title in ("Клуб книг", "Readers", "Сказки", "Novel readers")]


def _rotation(count, *, product=BOOKS, segments=TITLES, languages=LANGUAGES, gaps=GAPS):
    progress = {}
    for _ in range(count):
        plan = choose_query(product, segments, languages=languages, gaps=gaps, state=progress)
        assert plan is not None
        yield plan
        progress = plan.progress


def test_twenty_attempts_follow_the_five_weights_without_starving_a_language():
    plans = list(_rotation(40))
    # Even a cycle that starts partway through the rotation has the same mix.
    for index in range(21):
        cycle = plans[index:index + 20]
        assert Counter(plan.kind for plan in cycle) == {
            "CHANNEL": 5, "GROUP": 4, "POSTS": 5, "RELATED": 4, "WEB": 2,
        }
        assert len({(plan.language, plan.query) for plan in cycle}) == 20
        assert len({(plan.language, plan.kind) for plan in cycle}) == 10
    assert [plan.language for plan in plans] == list(LANGUAGES) * 20
    assert [plan.query for plan in plans[:5]] == [
        'site:t.me "Books" канал', 'site:t.me "Books" chat', 'site:t.me/s/ "Клуб книг"',
        'site:t.me "Readers" discussion', '"Books" "наш телеграм"',
    ]
    for kind in ("RELATED", "WEB"):
        for language in LANGUAGES:
            assert {p.surface for p in plans if p.kind == kind and p.language == language} == set(GAPS)


def test_rich_saved_audience_can_supply_a_hundred_distinct_queries_without_generation():
    subjects = (
        "Фантастика", "Детективы", "Проза", "История", "Биографии", "Мемуары",
        "Романы", "Сказки", "Легенды", "Поэзия", "Путешествия", "Философия",
    )
    segments = [{"title": subject} for subject in subjects]
    plans = list(_rotation(100, segments=segments, languages=("ru",)))
    assert len({plan.query for plan in plans}) == 100


@pytest.mark.parametrize(("gap", "kinds"), [
    ("CHANNEL", {"CHANNEL", "POSTS", "RELATED", "WEB"}),
    ("GROUP", {"GROUP", "RELATED", "WEB"}),
])
@pytest.mark.parametrize("languages", [LANGUAGES, ("ru",), ("en",)])
def test_only_the_needed_surface_and_selected_languages_are_proposed(gap, kinds, languages):
    plans = list(_rotation(40, gaps=(gap,), languages=languages))
    assert {p.surface for p in plans} == {gap}
    assert {p.kind for p in plans} == kinds
    assert {(p.kind, p.language) for p in plans} == {(k, lang) for k in kinds for lang in languages}
    if gap == "GROUP":
        assert all("site:t.me/s/" not in p.query for p in plans)


def test_only_sanitized_short_titles_are_sent_and_only_numeric_progress_is_persisted():
    product = SimpleNamespace(name="https://unrelated.example", problem_or_desire="Repeated", name_alt="Data")
    unsafe = [
        "https://unrelated.example", "private title", "Foo @example", "system prompt", "!bang",
        "contact owner", "internal details", "secret phrase", "someone@example.org", "Book Street",
    ]
    segments = [{"title": title, "pain": "Repeated"} for title in [*unsafe, "Клуб книг"]]
    plans = list(_rotation(20, product=product, segments=segments, languages=("en", "ru")))
    for plan in plans:
        assert plan.language == "ru" and '"Клуб книг"' in plan.query
        assert "Repeated" not in plan.query and not any(word in plan.query for word in unsafe)
        assert len(plan.progress) <= 11 and all(type(value) is int for value in plan.progress.values())
        assert "Клуб" not in str(plan.progress)
    assert choose_query(product, segments, languages=("en",), gaps=GAPS, state={}) is None
    assert choose_query(product, segments[:-1], languages=LANGUAGES, gaps=GAPS, state={}) is None
    assert choose_query(product, segments, languages=(), gaps=GAPS, state={}) is None
    assert choose_query(product, segments, languages=LANGUAGES, gaps=(), state={}) is None


def test_same_state_returns_the_same_plan_and_cannot_inject_queries():
    state = {"step": -3, "ru_CHANNEL": "bad", "untrusted": "another query"}

    def plan():
        return choose_query(BOOKS, TITLES, languages=LANGUAGES, gaps=GAPS, state=state)

    first = plan()
    assert first == plan() and state["step"] == -3
    assert first.progress == {"step": 1, "ru_CHANNEL": 1}
    assert first.query == 'site:t.me "Books" канал'


async def test_all_variants_pass_the_single_engine_transport_filter():
    calls = []

    def send(request):
        calls.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"results": [], "unresponsive_engines": []})

    client = SearxngClient(httpx.MockTransport(send))
    plans = list(_rotation(60, segments=[]))
    for plan in plans:
        await client.search(query=plan.query, language=plan.language, engine="duckduckgo")
    assert len(calls) == len(plans)
    for plan, call in zip(plans, calls, strict=True):
        assert call == {
            "q": [plan.query], "engines": ["duckduckgo"], "pageno": ["1"], "language": [plan.language],
            "format": ["json"],
        }


@pytest.mark.parametrize(("lang", "gap", "suffix"), [
    ("ru", "CHANNEL", "мероприятия"), ("en", "CHANNEL", "events"),
    ("ru", "GROUP", "чат"), ("en", "GROUP", "group"),
])
async def test_event_and_group_queries_use_existing_web_turns_and_return_public_references(lang, gap, suffix):
    from app.telegram_searxng_queries import permitted_phrases

    plans = list(_rotation(48, segments=[], languages=(lang,), gaps=(gap,)))
    web = [p for p in plans if p.kind == "WEB"]
    query = f'"Books" "t.me" "{suffix}"'
    assert query in {p.query for p in web}
    assert web[0].query != query and web[1].query == query
    assert query in permitted_phrases(BOOKS, [], lang, "WEB", gap)
    assert query not in permitted_phrases(BOOKS, [], lang, "WEB", "GROUP" if gap == "CHANNEL" else "CHANNEL")
    requests = []

    def send(request):
        requests.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"results": [
            {"url": "https://events.example/schedule", "content": "Meet https://t.me/Book_Events"},
            {"url": "https://events.example/redirect", "content": "https://t.me/+invite"},
        ], "unresponsive_engines": []})

    client = SearxngClient(httpx.MockTransport(send))
    assert await client.search(query=query, language=lang, engine="bing") == ("book_events",)
    with pytest.raises(ValueError):
        await client.search(query=query + ' "extra"', language=lang, engine="bing")
    with pytest.raises(ValueError):
        await client.google_comparison(query, lang)
    assert len(requests) == 1 and requests[0]["q"] == [query]
