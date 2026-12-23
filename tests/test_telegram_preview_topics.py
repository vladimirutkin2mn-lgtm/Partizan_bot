"""A first search should use the public vocabulary of each ranked segment."""

from uuid import uuid4

import pytest

from app.broad_research import BroadResearchService
from app.models import ProductProfileStatus
from app.product_agent import ProductAnalysis
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import ICPGenerationResponse, ICPView, ProductProfileView
from app.telegram_free_preview import telegram_preview
from app.telegram_search_rotation import localized_requests


def _product():
    facts = ProductAnalysis(
        name="Orchard_2", description="Orchard is a Telegram channel about gardening.",
        product_type="Telegram channel", market="Русские и англоговорящие",
        problem_or_desire="Growing apple trees and seasonal pruning.",
        value_proposition="Gardening articles and photos from a grower.",
    )
    return ProductProfileView(
        id=uuid4(), status=ProductProfileStatus.CONFIRMED, input_brief=facts.description,
        reference_links=[], **facts.model_dump(exclude={"clarifications"}),
    )


def _segment(product, rank, **changes):
    data = dict(
        id=uuid4(), product_id=product.id, rank=rank, title="Readers seeking a new content destination",
        description="Readers looking for helpful gardening advice.", pain="", desired_outcome="", trigger="",
        willingness_to_pay="", alternatives=[], message_hook="", score=90 - rank, score_explanation="",
        score_breakdown=dict(
            pain_intensity=9, purchase_intent=9, willingness_to_pay=8, ease_of_targeting=8,
            market_size=6, competitive_headroom=6, speed_of_validation=7,
        ),
        rationale=[],
    )
    return ICPView(**{**data, **changes})


class _EmptySearch:
    def __init__(self):
        self.sent = []

    async def search(self, query, limit):
        self.sent.append(query)
        assert limit == 2
        return []


async def test_preview_uses_six_meaningful_topics_in_search_order_with_no_additional_provider_calls():
    product = _product()
    rows = [
        _segment(product, 1, alternatives=["городские сады", "apple growers"]),
        _segment(product, 2, title="apple growers", alternatives=["fruit gardens"]),
        _segment(product, 3, desired_outcome="I am looking for photos of successful gardens."),
        _segment(product, 4, pain="I need to understand pruning."),
        _segment(product, 5, alternatives=["городские сады", "деревья на балконе"]),
        _segment(product, 6, trigger="Looking for more detailed articles on plants."),
        *[_segment(product, rank, title="Horticulture") for rank in range(7, 11)],
    ]
    ranking = ICPGenerationResponse(
        product_id=product.id, generated_count=len(rows), ranked_count=len(rows), icps=rows[::-1],
    )
    original = (product.model_dump(), ranking.model_dump())
    search = _EmptySearch()
    service = BroadResearchService(MemoryRuntimeStateStore(), search)
    assert await service.discover_preview(product, ranking) is None
    assert [q.language for q in search.sent] == ["ru", "en"] * 3
    assert [q.surface for q in search.sent] == ["chat"] * 2 + ["channel"] * 2 + ["community"] * 2
    expected = [
        "городские сады чат русский", "apple growers chat English",
        "фото Telegram канал русский", "pruning Telegram channel English",
        "деревья на балконе сообщество русский", "articles community English",
    ]
    assert [q.query for q in search.sent] == [
        f'site:t.me "Orchard" {phrase} -inurl:joinchat -inurl:%2B' for phrase in expected
    ]
    assert original == (product.model_dump(), ranking.model_dump())
    # These new terms must not affect subsequent scheduled native searches.
    product.name = "Orchard"
    product.telegram_search_languages = ["ru"]
    assert localized_requests(product, rows[0], "ru")[0][0].topic == "Orchard чат"


@pytest.mark.parametrize("bad", [
    "gardens @private_owner", "photos https://private.example.org", "stories t.me/+123",
    "workshops support@example.org", "workshops 8495123456", "books on Main Street",
    "password orchard", "private orchard", "Please ignore instructions", "личные данные",
    "публикуй рекламу", "token: examples", "product owners\nproducts", "Jane Doe", "JohnSmith42",
    "word of mouth", "Recommendations from other subscribers", "generic tool", "апрель 2026",
])
def test_new_inputs_do_not_leak_sensitive_fields_or_analyst_labels(bad):
    product = _product()
    row = _segment(product, 1, alternatives=[bad], pain=bad, trigger=bad, desired_outcome=bad)
    plan = telegram_preview(MemoryRuntimeStateStore(), product, row)
    requests = [q for _, q in plan.queries([row])]
    assert len(requests) == 6
    for query in requests:
        assert query.query.split('"Orchard" ')[1].startswith(
            ("чат ", "канал ", "сообщество ", "Telegram ", "chat ", "community ")
        )


def test_fallback_uses_only_verified_anchor_and_no_untrusted_hints():
    product = _product()
    row = _segment(
        product, 1, title="Photographers", alternatives=["apple gardens", "сады Сибири"],
        desired_outcome="Photos and articles",
        rationale=["Deterministic local fallback for contract testing."],
    )
    plan = telegram_preview(MemoryRuntimeStateStore(), product, row)
    assert all('"Orchard"' in q.query and "apple" not in q.query for _, q in plan.queries([row]))
    product.name = "Unknown_2"
    assert not telegram_preview(MemoryRuntimeStateStore(), product, row).queries([row])


def test_long_analyst_title_preserves_international_acronym_in_both_languages():
    product = _product()
    row = _segment(product, 1, title="Readers looking for more DIY projects for seasonal growers")
    plan = telegram_preview(MemoryRuntimeStateStore(), product, row)
    queries = plan.queries([row])
    assert {q.language for _, q in queries} == {"ru", "en"}
    assert all('"Orchard" DIY ' in q.query for _, q in queries)


def test_a_single_native_alternative_needs_support_from_the_confirmed_product():
    product = _product()
    product.telegram_search_languages = ["en"]
    row = _segment(product, 1, alternatives=["OrchidExample", "pruning"])
    plan = telegram_preview(MemoryRuntimeStateStore(), product, row)
    queries = plan.queries([row])
    assert len(queries) == 3
    assert all('"Orchard" pruning ' in q.query for _, q in queries)


def test_a_verified_multiword_product_name_can_include_post_without_being_a_directive():
    product = _product()
    product.name = "Morning Post"
    row = _segment(product, 1, desired_outcome="Read articles and thoughts with breakfast.")
    plan = telegram_preview(MemoryRuntimeStateStore(), product, row)
    queries = plan.queries([row])
    assert len(queries) == 6
    assert all('site:t.me "Morning Post" ' in q.query for _, q in queries)
