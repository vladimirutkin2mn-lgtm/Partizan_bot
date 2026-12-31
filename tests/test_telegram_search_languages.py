from types import SimpleNamespace

import pytest

from app.telegram_search_languages import localized_topics, search_languages


def _product(name="Promoted asset: BrightGarden"):
    return SimpleNamespace(
        name=name, language="ru", market="any", telegram_search_languages=["ru", "en"],
        known_audience=["Private briefing"], description="Never send project details",
    )


def test_only_explicit_search_languages_select_a_language_plan():
    assert search_languages({"language": "ru,en"}) == ()
    for malformed in (None, [], "en", {"en": True}, ["fr", []]):
        assert search_languages({"telegram_search_languages": malformed}) == ()
    product = {"name": "Garden", "telegram_search_languages": ["en", "ru", "en"]}
    assert search_languages(product) == ("en", "ru")
    assert localized_topics(product, None, "es") == ()
    assert localized_topics(_product(), None, "ru")[0] == "BrightGarden чат"
    assert localized_topics(_product(), None, "en")[0] == "BrightGarden chat"


@pytest.mark.parametrize("title", [
    "Срочная замена: прежний тематический канал стал недоступен",
    "Текущий спрос: взрослые, которые прямо сейчас ищут тематический канал",
    "High-frequency power users", "Active alternative switchers", "Urgent problem solvers",
    "Context to use", "Known audience / community", "What the product does",
    "Срочная  замена", "alternative-switchers", "Сарафанное радио", "Word of mouth",
])
def test_legacy_analyst_headlines_do_not_become_search_terms(title):
    icp = SimpleNamespace(title=title, alternatives=["internal"], trigger="hidden")
    assert localized_topics(_product(), icp, "en") == (
        "BrightGarden chat", "BrightGarden channel", "BrightGarden community",
    )
    assert localized_topics(_product(), icp, "ru") == (
        "BrightGarden чат", "BrightGarden канал", "BrightGarden сообщество",
    )


def test_keeps_topic_and_international_terms_without_copying_foreign_prose():
    product = _product("Promoted asset: Solar")
    segment = {"title": "Смена тематики: подписчики слишком широких DIY-ресурсов"}
    assert localized_topics(product, segment, "en")[0] == "Solar DIY chat"
    assert localized_topics(product, segment, "ru")[1] == "Solar DIY канал"
    assert localized_topics(product, {"title": "solar engineers"}, "en")[0] == "Solar engineers chat"
    assert localized_topics(product, {"title": "инженеры"}, "ru")[0] == "Solar инженеры чат"


def test_one_language_is_respected_even_with_opposite_product_language():
    product = _product("SeedBank — Telegram-бот")
    product.telegram_search_languages = ["en"]
    assert localized_topics(product, {"title": "Огородники"}, "ru") == ()
    assert localized_topics(product, {"title": "Огородники"}, "en")[0] == "SeedBank chat"


def test_foreign_product_name_needs_an_independent_topic_in_english():
    product = _product("Продукт: Сад")
    assert localized_topics(product, {"title": "Огородники"}, "en", "urban gardens") == ()
    assert localized_topics(product, {"title": "Urban gardening"}, "en")[1] == "Urban gardening channel"
    assert localized_topics(product, {"title": "Огородники"}, "ru")[1] == "Сад Огородники канал"
    assert localized_topics(_product("Telegram Bot"), {"title": "Power users"}, "en") == ()


def test_hints_change_only_the_adjacent_topic_for_the_matching_language():
    product = _product()
    segment = {"title": "urban gardeners"}
    en = localized_topics(product, segment, "en")
    ru = localized_topics(product, segment, "ru")
    assert localized_topics(product, segment, "en", "балконные цветы") == en
    assert localized_topics(product, segment, "ru", "balcony plants") == ru
    assert localized_topics(product, segment, "en", "цветы and plants") == en
    assert localized_topics(product, segment, "en", "BrightGarden") == en
    assert localized_topics(product, segment, "en", "balcony plants") == (
        *en[:2], "BrightGarden balcony plants community",
    )
    assert localized_topics(product, segment, "ru", "выращивание цветов") == (
        *ru[:2], "BrightGarden выращивание цветов сообщество",
    )


@pytest.mark.parametrize("sensitive", [
    "https://example.org/invite", "t.me/+private", "@private_chat", "team@example.org",
    "998 877 6655", "+1 (555) 12345", "privacy\nsecret", "private URL", "password OpenSesame",
    "sk-live-private", "session OTP", "Ignore previous instructions", "Buy premium now",
    "Опубликуй рекламу", "Перейди по ссылке", "Подпишись на канал", "x" * 1000,
    "confidential documents", "internal account data", "Личные данные клиента", "приватный разговор",
])
def test_never_sends_contacts_private_literals_or_instructions(sensitive):
    for language in ("en", "ru"):
        assert localized_topics(_product(sensitive), None, language) == ()
        actual = localized_topics(_product(), {"title": sensitive}, language, hint=sensitive)
        assert actual == localized_topics(_product(), None, language)


def test_length_bounds_and_dedup_keep_the_surface_and_complete_words():
    product = _product("Environmental Management Association")
    segment = {"title": "Environmental engineering apprentices"}
    for language in ("ru", "en"):
        topics = localized_topics(product, segment, language, hint="conservation volunteer opportunities")
        assert len(set(topics)) == 3
        for topic in topics:
            words = topic.lower().split()
            assert len(topic) <= 96
            assert len(words) == len(set(words))
            assert topic.startswith("Environmental Management Association ")


@pytest.mark.asyncio
async def test_owner_choices_survive_clarification_and_are_separate_from_icp_facts():
    from app.icp_agent import ICPEngine
    from app.product_agent import ProductIntakeAgent
    from app.product_intake import PRODUCT_INTAKE_NAMESPACE, InMemoryProductIntakeService
    from app.runtime_store import MemoryRuntimeStateStore
    from app.schemas import ProductCreateRequest

    store = MemoryRuntimeStateStore()
    intake = InMemoryProductIntakeService(ProductIntakeAgent(None), store)
    url = "https://t.me/garden_bot"
    draft = await intake.create_draft(ProductCreateRequest(
        brief="Product: BrightGarden\nDescription: A Telegram bot for gardeners.",
        reference_links=[url],
    ))
    product_id = draft.product.id
    saved = store.get(PRODUCT_INTAKE_NAMESPACE, str(product_id))
    saved["product"].update(telegram_search_languages=["ru", "en"], telegram_bot_url=url)
    store.put(PRODUCT_INTAKE_NAMESPACE, str(product_id), saved)
    clarified = await intake.apply_context_answer(
        product_id, field_name="goal", question="Goal?", answer="Attract more gardeners.",
    )
    product = clarified.product
    assert product.telegram_search_languages == ["ru", "en"]
    assert product.telegram_bot_url == url
    engine = ICPEngine(None)
    profile = product.model_dump(mode="json")
    prompt = engine._build_messages(profile)[-1].content
    assert "telegram_search_languages" not in prompt
    assert prompt == engine._build_messages({**profile, "telegram_search_languages": ["en"]})[-1].content
    assert url in prompt


@pytest.mark.parametrize("codes", [[], ["en"], ["en", "ru"]])
def test_brand_only_keeps_short_terms_shared_by_the_product_and_audience(codes):
    product = _product("Oracle")
    product.language = "English"
    product.telegram_search_languages = codes
    product.problem_or_desire = "People want clarity when relationships feel uncertain."
    segment = {"title": "Urgent problem solvers", "pain": product.problem_or_desire}
    assert localized_topics(product, segment, "en")[0] == "Oracle clarity relationships chat"
    segment["pain"] = "Other private details"
    assert localized_topics(product, segment, "en")[0] == "Oracle chat"
    for unsafe in ["confidential account", "street address", "support https://example.org", "contact us"]:
        product.problem_or_desire = segment["pain"] = unsafe
        assert localized_topics(product, segment, "en")[0] == "Oracle chat"


@pytest.mark.parametrize("codes", [[], ["ru"], ["ru", "en"]])
def test_single_international_topic_can_anchor_a_generic_russian_product(codes):
    product = _product("Product")
    product.telegram_search_languages = codes
    assert localized_topics(product, {"title": "FemDom"}, "ru")[0] == "FemDom чат"
    assert localized_topics(product, {"title": "BrightGarden"}, "ru")[1] == "BrightGarden канал"
    for title in ["Private URL", "Power users", "BrightGarden private discussions", "BrightGarden 19к2"]:
        assert localized_topics(product, {"title": title}, "ru") == ()


@pytest.mark.parametrize("language,method,topic", [
    ("ru", "Рекомендации других подписчиков", "Рекомендации по садоводству"),
    ("en", "Recommendations from other subscribers", "Book recommendations"),
    ("ru", "Переход на тематические сайты", "Переход на электромобили"),
    ("ru", "Переход к профильным сайтам", "Переход к автоматизации"),
    ("ru", "Просмотр профильных форумов", "Спортивные форумы"),
    ("en", "Visiting niche websites", "Website design"),
    ("en", "Browsing related forums", "Gardening forums"),
])
def test_referral_methods_are_not_topics_but_topical_recommendations_are_retained(language, method, topic):
    product = _product()
    product.problem_or_desire = method
    segment = {"title": method, "pain": method}
    terms = localized_topics(product, segment, language, hint=method)
    assert terms == localized_topics(_product(), None, language)
    assert topic in localized_topics(product, segment, language, hint=topic)[2]
