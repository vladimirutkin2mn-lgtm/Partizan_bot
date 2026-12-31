"""Opt-in multilingual discovery on the live engine with a local, read-only transport."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.community_first_telegram_adapter import (
    TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE,
    TELEGRAM_NATIVE_REPLENISH_NAMESPACE,
    CommunityFirstTelegramDiscoveryAdapter,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.search import OpenAIWebSearchProvider
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_research import (
    TelegramCommunitySnapshot,
    TelegramFloodWaitError,
    TelegramResearchConnector,
    TelegramSurfaceKind,
)
from app.telegram_search_rotation import has_ukrainian_signal, saved_language_coverage, text_language

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
RU = "Это сообщение для участников нашего сообщества о встрече в субботу"
EN = "Where can we find the schedule for this weekend?"
UK = "У нас сьогодні буде зустріч для всіх учасників групи"


def example(*codes):
    product = SimpleNamespace(
        id=uuid4(), name="Promoted asset: FemDom", language="Russian", market="any",
        known_audience=["Старая аудитория"], problem_or_desire="Старые данные на русском",
        telegram_search_languages=list(codes),
    )
    icps = [
        SimpleNamespace(id=uuid4(), title=title, pain="", trigger="", alternatives=[])
        for title in ("Срочная замена: недоступен прежний канал", "Желающие обсуждать BDSM")
    ]
    return MemoryRuntimeStateStore(), product, icps


class Native:
    def __init__(self):
        self.queries = []
        self.error = None

    async def discover_public(self, query, handles, **_):
        assert not handles
        self.queries.append(query)
        if self.error:
            raise self.error
        return []


def adapter(store, native, **kwargs):
    return CommunityFirstTelegramDiscoveryAdapter(
        research_connector=TelegramResearchConnector(native), store=store, **kwargs
    )


def observed(peer, text, *, check=NOW, published=NOW, now_id=8):
    return SimpleNamespace(metadata={
        "telegram_entity_id": peer, "source_checked_at": check.isoformat(),
        "native_research_status": "VERIFIED", "publisher_target_eligible": True,
        "community_fit_pass": True, "access_state": "PUBLIC",
        "recent_context": [{"message_id": now_id, "text": text, "published_at": published.isoformat()}],
    })


@pytest.mark.parametrize(("sample", "expected"), [
    (EN, "en"), (RU, "ru"), (RU + " " + EN, None), ("English", None),
    (UK, "uk"), ("У нас завтра буде дуже багато гостей", "uk"),
    ("Де можна побачити програму на цей тиждень?", "uk"),
    ("Кто будет в Киеве на следующей неделе?", "ru"),
    ("Наш клуб завтра в парке на закате", None),
    (RU + " " + UK, None), ("Привіт", None), ("Вы видели этот пост о Києві?", None),
    ("https://t.me/here_is_a_long_english_handle @the_handle #what", None),
    ("Dove sono le informazioni per questa settimana?", None),
    ("Please", None), ("English only", None),
])
def test_language_is_a_text_signal_and_can_be_unknown(sample, expected):
    assert text_language(sample) == expected


@pytest.mark.parametrize(("sample", "expected"), [
    ("Дякую всім!", True), ("Що це?", True), ("Привіт світ!", True),
    ("Дякую, дякую!", False), ("Дякую...", False), ("Спасибо всем!", False),
    ("Что це?", False), ("Как в Києві?", False), ("#Дякую @всім!", False),
])
def test_short_ukrainian_signal_needs_distinct_markers_without_opposite_evidence(sample, expected):
    assert text_language(sample) is None
    assert has_ukrainian_signal(sample) is expected


def test_counts_unique_recent_peers_not_the_query_language():
    mixed = observed(44, EN)
    mixed.metadata["recent_context"].extend(observed(44, RU, now_id=9).metadata["recent_context"])
    rows = [
        observed(1, EN), observed(1, EN), observed(2, RU), observed(3, RU, check=NOW-timedelta(hours=1)),
        observed(4, EN, published=NOW-timedelta(days=15)), observed(5, "OK"), mixed,
        observed(6, RU), observed(6, EN), observed(7, RU, check=NOW+timedelta(hours=1)),
    ]
    assert saved_language_coverage(("ru", "en"), rows, now=NOW) == {"ru": 2, "en": 1}


def test_unusable_groups_and_other_languages_cannot_hide_english_gap():
    def group(peer, text=EN, **fields):
        row = observed(peer, text)
        row.metadata.update({
            "surface_kind": "GROUP", "group_evidence_version": 1,
            "member_count": 35, "last_activity_at": NOW.isoformat(),
            "audience_decision": "CONFIRMED", **fields,
        })
        return row

    groups = [
        group(1), group(1), group(2, UK), group(3, member_count=5),
        group(4, source_checked_at=(NOW - timedelta(minutes=31)).isoformat(), recent_context=[
            {"message_id": 7, "text": EN, "published_at": (NOW - timedelta(hours=1)).isoformat()},
        ]),
        group(5, publisher_target_eligible=False), group(6, access_state="JOIN_REQUIRED"),
        group(7, native_research_status="UNKNOWN"), group(8, community_fit_pass=False),
        group(9, "ok"), group(10, RU),
    ]
    assert saved_language_coverage(("ru", "en"), groups, now=NOW) == {"ru": 1, "en": 1}


@pytest.mark.asyncio
async def test_languages_rotate_by_product_across_restarts_and_share_limits():
    store, product, icps = example("ru", "en")
    native = Native()
    for day in range(6):
        now = NOW + timedelta(days=day)
        for duplicate in (False, True):
            queue = TelegramDiscoveryStageQueue(store, product.id)
            await adapter(store, native).replenish_native(
                product, icps, confirmed_count=0, now=now, queue=queue,
            )
            stage = next(row for row in queue.snapshot()["stages"] if row["stage"] == "native")
            if duplicate:
                assert stage["status"] == "DEFERRED_COOLDOWN" and stage["query_language"] is None
            else:
                assert stage["query_language"] == ("ru", "en")[day % 2]
    assert len(set(native.queries)) == len(native.queries) == 6
    assert native.queries[:2] == ["FemDom чат", "FemDom chat"]
    assert all(not re.search("[а-яё]", topic, re.I) for topic in native.queries[1::2])
    assert all(len(topic) <= 96 for topic in native.queries)
    assert not store.list_namespace("customer_telegram_connection")


@pytest.mark.asyncio
async def test_registered_russian_coverage_does_not_hide_english_gap():
    store, product, icps = example("ru", "en")
    native = Native()
    for day, coverage in enumerate([{"ru": 4, "en": 0}, {"ru": 4, "en": 2}, {"ru": 3, "en": 3}]):
        queue = TelegramDiscoveryStageQueue(store, product.id)
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=sum(coverage.values()), language_coverage=coverage,
            now=NOW+timedelta(days=day), queue=queue,
        )
        stage = next(row for row in queue.snapshot()["stages"] if row["stage"] == "native")
        assert stage["language_coverage"] == coverage
        assert stage["query_language"] == ("en" if day < 2 else None)
    assert stage["reason"] == "VERIFIED_REGISTRY_COVERAGE"
    assert len(native.queries) == 2
    assert not any(re.search("[а-яё]", q, re.I) for q in native.queries)


@pytest.mark.asyncio
async def test_checked_language_gap_shares_six_hour_clock_across_workers_and_midnight():
    store, product, icps = example("ru", "en")
    native = Native()
    turns = []
    for hours in (0, 5, 6, 12, 12, 15, 18, 23, 24):
        now = NOW + timedelta(hours=hours)
        queue = TelegramDiscoveryStageQueue(store, product.id, now=now)
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=2, language_coverage={"ru": 2, "en": 0}, now=now, queue=queue,
        )
        stage = queue.snapshot()["stages"][1]
        if stage["query"]:
            turns.append((hours, stage["query_language"]))
        else:
            assert stage["status"] == "DEFERRED_COOLDOWN"
            assert stage["next_attempt_at"] == (NOW + timedelta(hours=turns[-1][0] + 6)).isoformat()
    assert turns == [(0, "en"), (6, "en"), (12, "ru"), (18, "en"), (24, "en")]
    assert len(native.queries) == len(set(native.queries)) == 5
    assert len(store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)) == 5


@pytest.mark.asyncio
async def test_english_shortfall_rotates_past_ambiguous_chat_titles():
    store, product, icps = example("ru", "en")
    product.name = "IrisLab"
    icps[1].title = "Клуб DIY"
    native = Native()
    for hour in range(0, 37, 6):
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=1, language_coverage={"ru": 1, "en": 0},
            now=NOW + timedelta(hours=hour),
        )
    assert native.queries == [
        "IrisLab chat", "IrisLab DIY chat", "IrisLab чат", "IrisLab English",
        "IrisLab DIY English", "IrisLab Клуб DIY чат", "IrisLab discussion",
    ]
    assert len(store.list_namespace(TELEGRAM_NATIVE_REPLENISH_NAMESPACE)) == 1
    for query in (native.queries[3], native.queries[6]):
        assert CommunityFirstTelegramDiscoveryAdapter._semantic_terms(query) == {"irislab"}


@pytest.mark.asyncio
async def test_extra_slot_needs_current_gap_and_same_scope_and_is_not_for_background_prospecting():
    store, product, icps = example("ru", "en")
    native = Native()
    gap = {"ru": 3, "en": 0}
    await adapter(store, native).replenish_native(
        product, icps, confirmed_count=3, language_coverage=gap, now=NOW,
    )
    later = NOW + timedelta(hours=12)
    for coverage in (None, {"ru": 3}, {"ru": 3, "en": False}, {"ru": 3, "en": 3}):
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=None, language_coverage=coverage, now=later,
        )
    await adapter(store, native).replenish_native(
        product, icps, confirmed_count=None, language_coverage=gap, prospect_only=True, now=later,
    )
    product.telegram_search_languages = ["en"]
    await adapter(store, native).replenish_native(
        product, icps, confirmed_count=0, language_coverage={"en": 0}, now=later,
    )
    assert native.queries == ["FemDom chat"]
    product.telegram_search_languages = ["ru", "en"]
    await adapter(store, native, adaptive_hints=["практики согласия"]).replenish_native(
        product, icps, confirmed_count=None, language_coverage=gap, allow_topic_fallback=True, now=later,
    )
    assert native.queries == ["FemDom chat", "FemDom BDSM chat"]


@pytest.mark.asyncio
async def test_gap_cannot_bypass_a_failed_query_or_weekly_history():
    store, product, icps = example("en")
    native = Native()
    native.error = TelegramFloodWaitError(3600)

    async def attempt(hour):
        now = NOW + timedelta(hours=hour)
        queue = TelegramDiscoveryStageQueue(store, product.id, now=now)
        await adapter(store, native).replenish_native(
            product, icps[:1], confirmed_count=0, language_coverage={"en": 0}, now=now, queue=queue,
        )
        return queue.snapshot()["stages"][1]

    assert (await attempt(0))["status"] == "DEFERRED_RATE_LIMIT"
    native.error = None
    assert (await attempt(12))["next_attempt_at"] == (NOW + timedelta(days=1)).isoformat()
    for hour in (24, 36, 48, 60, 72, 84):
        assert (await attempt(hour))["status"] == "NO_FIT"
    assert (await attempt(96))["reason"] == "NATIVE_QUERY_HISTORY"
    assert len(native.queries) == 7 and len(set(native.queries)) == 6
    assert (await attempt(24 + 7 * 24))["query"] == native.queries[1]


@pytest.mark.asyncio
async def test_competing_reservation_across_utc_day_boundary_leaves_no_orphan_claim(monkeypatch):
    store, product, icps = example("en")
    native = Native()
    reserve = store.replace_snapshots
    midnight = NOW.replace(hour=0) + timedelta(days=1)

    def concurrent_search(changes):
        # A worker with a different UTC day key wins between the read and the reservation.
        earlier = midnight - timedelta(seconds=1)
        winner = {"last_attempt_at": earlier.isoformat(), "last_status": "STARTED"}
        store.put(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id), winner)
        return reserve(changes)

    monkeypatch.setattr(store, "replace_snapshots", concurrent_search)
    queue = TelegramDiscoveryStageQueue(store, product.id, now=midnight)
    await adapter(store, native).replenish_native(
        product, icps, confirmed_count=0, language_coverage={"en": 0}, now=midnight, queue=queue,
    )
    assert queue.snapshot()["stages"][1]["reason"] == "NATIVE_DAY_CLAIMED"
    assert not store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)
    assert not native.queries


@pytest.mark.asyncio
async def test_late_result_cannot_rewind_next_worker_clock_or_query_history():
    store, product, icps = example("en")
    params = {"confirmed_count": 0, "language_coverage": {"en": 0}}
    newer = Native()

    class SlowNative(Native):
        async def discover_public(self, query, handles, **kwargs):
            await super().discover_public(query, handles, **kwargs)
            for hour in (12, 24):
                await adapter(store, newer).replenish_native(
                    product, icps, now=NOW+timedelta(hours=hour), **params,
                )
            return []

    await adapter(store, SlowNative()).replenish_native(product, icps, now=NOW, **params)
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_attempt_at"] == (NOW+timedelta(days=1)).isoformat()
    assert [state["last_query"]] == newer.queries
    assert len(state["recent_queries"]) == 2


@pytest.mark.asyncio
async def test_english_only_with_supplemental_search_and_no_stale_settings():
    store, product, icps = example("en")
    native = Native()
    ad = adapter(store, native)
    web = ad.build_requests(product, icps[0])
    assert [q.query_language for q in web] == ["en"] * 3
    assert [q.discovery_query.query for q in web] == [
        f'site:t.me "FemDom" {term} English -inurl:joinchat -inurl:%2B'
        for term in ("chat", "Telegram channel", "community")
    ]
    await ad.replenish_native(product, icps, confirmed_count=None, prospect_only=True, now=NOW)
    assert native.queries == ["FemDom chat"]
    store.put("product_intake", str(product.id), {
        "product": {**vars(product), "telegram_search_languages": ["ru"]},
    })
    with pytest.raises(ValueError, match="PRODUCT_CHANGED"):
        await ad.replenish_native(product, icps, confirmed_count=0, now=NOW+timedelta(days=1))
    assert len(native.queries) == 1


@pytest.mark.asyncio
async def test_incompatible_hint_does_not_cross_languages_or_claim_a_query():
    store, product, icps = example("en")
    native = Native()
    ad = adapter(store, native, adaptive_hints=["книжный клуб"])
    await ad.replenish_native(product, icps, confirmed_count=None, now=NOW)
    assert native.queries == []
    await adapter(store, native).replenish_native(product, icps, confirmed_count=0, now=NOW)
    assert native.queries == ["FemDom chat"]


@pytest.mark.asyncio
async def test_switching_language_cannot_bypass_rate_limit():
    store, product, icps = example("ru")
    native = Native()
    native.error = TelegramFloodWaitError(3600)
    await adapter(store, native).replenish_native(product, icps, confirmed_count=0, now=NOW)
    product.telegram_search_languages = ["en"]
    for hours in [0.1, 4]:
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=0, now=NOW+timedelta(hours=hours),
        )
    assert native.queries == ["FemDom чат"]
    saved = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert saved["last_status"] == "RETRYABLE_FAILED"


class SpyWeb(OpenAIWebSearchProvider):
    def __init__(self):
        self.queries = []

    async def search(self, discovery_query, limit=5):
        self.queries.append(discovery_query.query)
        return []


@pytest.mark.asyncio
async def test_paired_web_fallback_is_bounded_scoped_and_disabled_during_pause(monkeypatch):
    store, product, icps = example("ru", "en")
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_paid_discovery_enabled=True, telegram_paid_discovery_monthly_budget_usd="1",
            telegram_paid_discovery_query_reservation_usd="0.1",
        ),
    )
    native, web = Native(), SpyWeb()
    engine = CommunityFirstAudienceIntelligenceEngine(web, store=store, telegram_only=True)
    engine._all_adapters = [adapter(store, native)]
    for state in ["PAUSED", "ACTIVE", "ACTIVE"]:
        store.put("growth_mandate", str(product.id), {"status": state, "allowed_platforms": ["TELEGRAM"]})
        await engine.discover(product, icps)
        if state == "PAUSED":
            assert native.queries == web.queries == []
    assert len(native.queries) == len(web.queries) == 1
    assert native.queries == ["FemDom чат"]
    assert web.queries == ['site:t.me "FemDom" чат русский -inurl:joinchat -inurl:%2B']
    assert engine._native_no_fit_confirmed(product, icps)
    product.telegram_search_languages = ["en"]
    assert not engine._native_no_fit_confirmed(product, icps)


@pytest.mark.parametrize("codes", [(), ("ru", "en")])
@pytest.mark.asyncio
async def test_bad_phrases_never_claim_the_shared_slot_or_reach_web_search(codes):
    store, product, icps = example(*codes)
    icps[0].title = "Ценовые переключатели"
    icps[1].title = "Ценовые переключатели: клуб на улице"
    native = Native()
    noisy = [
        icps[0].title, icps[1].title, "Тестовый клуб Ленинская Слобода",
        "Тестовый клуб, ул. Садовая 19к2", "Mystery Club 16 Main Street",
        "https://example.com", "price switchers", "target audience", "Telegram group",
    ]
    ad = adapter(store, native, adaptive_hints=noisy)
    for icp in icps:
        assert [r.topic for r in ad.build_requests(product, icp)] == (
            ["FemDom чат", "FemDom chat", "FemDom канал"] if codes
            else ["FemDom чат", "FemDom канал", "FemDom сообщество"]
        )
    await ad.replenish_native(product, icps, confirmed_count=None, now=NOW)
    assert native.queries == []
    assert not store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    await adapter(store, native, adaptive_hints=[*noisy, "практики согласия"]).replenish_native(
        product, icps, confirmed_count=None, now=NOW,
    )
    assert native.queries == ["FemDom практики согласия сообщество"]
    saved = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert saved["last_query_kind"] == "RELATED_TOPIC"
    assert saved["last_query_language"] == "ru"
    assert saved["last_query_hypothesis"] == "практики согласия"
    await adapter(store, native).replenish_native(product, icps, confirmed_count=0, now=NOW)
    assert len(native.queries) == 1


@pytest.mark.asyncio
async def test_no_writable_target_can_fall_back_to_clean_topic_without_resetting_history():
    store, product, icps = example()
    native = Native()
    ad = adapter(store, native, adaptive_hints=["Ценовые переключатели"])
    for hour in (0, 2, 24):
        await ad.replenish_native(
            product, icps, confirmed_count=None, allow_topic_fallback=True, now=NOW+timedelta(hours=hour),
        )
    assert native.queries == ["FemDom чат", "FemDom BDSM чат"]
    saved = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert saved["last_query_kind"] == "TOPIC"
    assert saved["last_query_hypothesis"] is None
    assert product.telegram_search_languages == []


@pytest.mark.asyncio
async def test_no_address_or_hint_can_substitute_for_missing_topic():
    store, product, icps = example()
    product.name = "Promoted asset: Клуб Садовая 19к2"
    native = Native()
    ad = adapter(store, native, adaptive_hints=["группа читателей"])
    await ad.replenish_native(product, icps[:1], confirmed_count=None, now=NOW, allow_topic_fallback=True)
    assert native.queries == []
    assert ad.build_requests(product, icps[0]) == []
    assert not store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))


@pytest.mark.asyncio
async def test_generic_discovery_methods_do_not_spend_the_next_search_slot():
    store, product, icps = example("ru", "en")
    native = Native()
    hints = ["Рекомендации других подписчиков", "Ручной поиск каналов", "Word of mouth", "Subscriber reviews"]
    ad = adapter(store, native, adaptive_hints=hints)
    await ad.replenish_native(product, icps, confirmed_count=None, now=NOW)
    assert not native.queries
    await ad.replenish_native(product, icps, confirmed_count=None, now=NOW, allow_topic_fallback=True)
    assert native.queries == ["FemDom чат"]
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_query_kind"] == "TOPIC"
    assert state["last_query_hypothesis"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("language,method,suffix", [
    ("ru", "Переход на тематические сайты", "канал"),
    ("en", "Browsing related forums", "channel"),
])
async def test_channel_shortage_replaces_a_navigation_hint_before_claiming_a_slot(language, method, suffix):
    store, product, icps = example(language)
    native = Native()
    search = adapter(store, native, adaptive_hints=[method])
    await search.replenish_native(
        product, icps, confirmed_count=None, surface_gaps=("CHANNEL",), now=NOW, allow_topic_fallback=True,
    )
    assert native.queries == [f"FemDom {suffix}"]
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_query_kind"] == "TOPIC" and state["last_query_hypothesis"] is None
    assert len(store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("language,subject,suffix", [
    ("ru", "Ландшафтный дизайн", "канал"),
    ("en", "Urban gardeners", "channel"),
])
async def test_native_alone_can_stage_a_title_without_the_brand_after_branded_searches(
    language, subject, suffix,
):
    store, product, icps = example(language)
    product.name = "GreenStudio"
    segment = icps[0]
    segment.title = subject

    class Titles(Native):
        async def discover_public(self, query, handles, **kwargs):
            await super().discover_public(query, handles, **kwargs)
            if query != subject:
                return []
            return [TelegramCommunitySnapshot(
                entity_id=729, username="fixture_garden", title=subject,
                kind=TelegramSurfaceKind.CHANNEL, url="https://t.me/fixture_garden",
                source_checked_at=NOW,
            )]

    native = Titles()
    staged = []
    for day in range(7):
        staged.extend(await adapter(store, native).replenish_native(
            product, [segment], confirmed_count=None, surface_gaps=("CHANNEL",),
            now=NOW + timedelta(days=day), prospect_only=True,
        ))
        if staged:
            break
    assert native.queries[0] == f"GreenStudio {subject} {suffix}"
    assert native.queries[-1] == subject and len(set(native.queries)) == len(native.queries)
    [lead] = staged
    assert lead.metadata["audience_decision"] == "UNKNOWN"
    assert lead.metadata["actionability"] == "RESEARCH_ONLY"
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_explicit_surface"] is None and state["last_query_hypothesis"] is None
    web = adapter(store, native).build_requests(product, segment)
    assert len(web) == 3 and all(q.topic.startswith("GreenStudio ") for q in web)


def test_native_short_titles_never_salvage_separate_fields_or_truncated_words():
    store, product, icps = example("en")
    search = adapter(store, Native())
    product.name = "GreenStudio"
    segment = icps[0]
    product.problem_or_desire = segment.pain = "Urban gardening"
    for title in ("Private credentials", "Садоводы", "Target audience", "Browsing related forums"):
        segment.title = title
        plans = search._native_query_plan(product, [segment], [], language="en")
        assert plans and all(query.startswith("GreenStudio ") for _, query, _ in plans.values())
    product.name = "Environmental Management Association"
    segment.title = "Greenhouse engineering apprentices"
    plans = search._native_query_plan(product, [segment], [], language="en")
    assert plans and all(query.startswith(product.name) for _, query, _ in plans.values())


@pytest.mark.asyncio
async def test_bilingual_short_topic_is_only_sent_once_in_seven_days_across_workers():
    store, product, icps = example("ru", "en")
    native = Native()
    for hour in range(0, 7 * 24, 6):
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=6, language_coverage={"ru": 3, "en": 3},
            surface_gaps=("CHANNEL",), now=NOW + timedelta(hours=hour),
        )
    assert native.queries.count("BDSM") == 1
    assert len(native.queries) == len(set(native.queries))


@pytest.mark.asyncio
async def test_russian_hints_leave_the_english_search_turn_available_on_writable_deficit():
    store, product, icps = example("ru", "en")
    native = Native()
    await adapter(store, native).replenish_native(product, icps, confirmed_count=0, now=NOW)
    hints = ["практики согласия"]
    for day in (1, 2):
        await adapter(store, native, adaptive_hints=hints).replenish_native(
            product, icps, confirmed_count=None, now=NOW+timedelta(days=day), allow_topic_fallback=True,
        )
        state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
        assert state["last_query_language"] == ("en" if day == 1 else "ru")
        assert state["last_query_hypothesis"] == (None if day == 1 else hints[0])
    assert native.queries[:2] == ["FemDom чат", "FemDom chat"]
    assert len(native.queries) == 3


@pytest.mark.asyncio
async def test_telegram_rotates_in_short_native_title_after_localized_queries_without_web_changes():
    store, product, icps = example("ru", "en")

    class Titles(Native):
        async def discover_public(self, query, handles, **kwargs):
            await super().discover_public(query, handles, **kwargs)
            if query != "FemDom":
                return []
            return [TelegramCommunitySnapshot(
                entity_id=752, username="fixture_readers", title="FemDom reading room",
                kind=TelegramSurfaceKind.GROUP, url="https://t.me/fixture_readers",
                source_checked_at=NOW+timedelta(days=2),
            )]

    native = Titles()
    staged = []
    for day in range(7):
        staged.extend(await adapter(store, native).replenish_native(
            product, icps[:1], confirmed_count=None, now=NOW+timedelta(days=day), prospect_only=True,
        ))
    [lead] = staged
    assert lead.metadata["telegram_entity_id"] == 752
    assert lead.metadata["actionability"] == "RESEARCH_ONLY"
    assert lead.metadata["audience_decision"] == "UNKNOWN"
    assert native.queries[:3] == ["FemDom чат", "FemDom chat", "FemDom"]
    assert len(native.queries) == len(set(native.queries)) == 7
    web = adapter(store, native).build_requests(product, icps[0])
    assert [q.topic for q in web] == ["FemDom чат", "FemDom chat", "FemDom канал"]
    assert all(q.discovery_query.query.startswith("site:t.me ") for q in web)


@pytest.mark.asyncio
async def test_default_to_bilingual_preserves_last_russian_attempt_and_english_gap():
    store, product, icps = example()
    product.language = ""
    native = Native()
    store.put(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id), {
        "last_attempt_at": NOW.isoformat(), "last_query_language": "ru",
        "last_query_hypothesis": "Рекомендации других подписчиков", "last_status": "NO_FIT_MATCH",
    })
    product.telegram_search_languages = ["ru", "en"]
    for minutes in (1439, 1440, 1441):
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=6, language_coverage={"ru": 6, "en": 0},
            now=NOW + timedelta(minutes=minutes),
        )
        assert native.queries == ([] if minutes < 1440 else ["FemDom chat"])
    saved = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert saved["last_query_language"] == "en" and saved["last_query_hypothesis"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["CHANNEL", "GROUP"])
async def test_missing_format_with_complete_languages_gets_four_shared_searches(surface):
    store, product, icps = example("ru", "en")
    native = Native()
    start = NOW.replace(hour=0)
    other = "GROUP" if surface == "CHANNEL" else "CHANNEL"

    async def attempt(when, missing):
        queue = TelegramDiscoveryStageQueue(store, product.id, now=when)
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=6, language_coverage={"ru": 3, "en": 3},
            surface_gaps=missing, now=when, queue=queue,
        )
        return queue.snapshot()["stages"][1]

    for hour in (0, 6, 12, 18):
        when = start + timedelta(hours=hour)
        result = await attempt(when, (surface,))
        assert result["query_language"] == ("ru" if hour % 12 == 0 else "en")
        due = when + timedelta(hours=6)
        for early in (when, due - timedelta(seconds=1)):
            assert (await attempt(early, (other,)))["next_attempt_at"] == due.isoformat()
    assert native.queries[:2] == (
        ["FemDom канал", "FemDom channel"] if surface == "CHANNEL" else ["FemDom чат", "FemDom chat"]
    )
    assert len(native.queries) == len(set(native.queries)) == 4
    claims = TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE
    keys = [f"{product.id}:{start.date()}{suffix}" for suffix in ("", ":second", ":third", ":fourth")]
    assert all(store.get(claims, key) for key in keys)
    tomorrow = start + timedelta(days=1)
    assert (await attempt(tomorrow, ()))["status"] == "SKIPPED_SUFFICIENT"
    assert (await attempt(tomorrow, (other,)))["query"]
    assert len(native.queries) == 5
    assert (await attempt(start + timedelta(days=3), (other,)))["query"]
    assert all(store.get(claims, key) is None for key in keys)


@pytest.mark.asyncio
async def test_format_shortage_keeps_unknown_language_coverage_and_background_at_24h():
    store, product, icps = example("ru", "en")
    native = Native()
    source = adapter(store, native)
    full = {"ru": 3, "en": 3}
    for coverage, background, surfaces in (
        (full, False, ("CHANNEL",)), ({"ru": 3}, False, ("GROUP",)),
        (None, False, ("CHANNEL",)), (full, True, ("CHANNEL",)), (full, False, ("INVALID",)),
    ):
        await source.replenish_native(
            product, icps, confirmed_count=None, language_coverage=coverage,
            now=NOW if not native.queries else NOW + timedelta(hours=18),
            surface_gaps=surfaces, prospect_only=background,
        )
    assert native.queries == ["FemDom канал"]


@pytest.mark.asyncio
async def test_channel_search_uses_other_selected_language_before_unrelated_chat_or_repeat():
    store, product, icps = example("ru", "en")
    native = Native()
    for hour in range(0, 72, 6):
        await adapter(store, native).replenish_native(
            product, icps[:1], confirmed_count=3, language_coverage={"ru": 0, "en": 3},
            now=NOW + timedelta(hours=hour), surface_gaps=("CHANNEL",),
        )
    assert native.queries[0] == "FemDom канал" and "FemDom channel" in native.queries
    assert all(q.split()[-1] not in {"chat", "чат", "discussion"} for q in native.queries)
    assert len(set(native.queries)) == len(native.queries) < 12


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [("CHANNEL",), ("GROUP",), ("CHANNEL", "GROUP")])
async def test_three_days_of_scheduled_and_extra_passes_share_one_search_clock(missing):
    store, product, icps = example("ru", "en")
    native = Native()
    count = 0 if len(missing) == 2 else 3
    for turn in range(12):
        for minutes in (0, 6, 60):
            await adapter(store, native).replenish_native(
                product, icps, confirmed_count=count * 2, language_coverage={"ru": count, "en": count},
                surface_gaps=missing, now=NOW + timedelta(hours=turn * 6, minutes=minutes),
            )
        assert len(native.queries) == len(set(native.queries)) == turn + 1
    if missing == ("CHANNEL",):
        assert native.queries[:4] == [
            "FemDom канал", "FemDom channel", "FemDom BDSM канал", "FemDom BDSM channel",
        ]
        assert not any(q.endswith((" чат", " chat", " discussion")) for q in native.queries)


@pytest.mark.asyncio
async def test_tied_format_and_language_rotation_cover_all_pairs_before_neutral_terms():
    store, product, icps = example("ru", "en")
    native = Native()
    for hour in (0, 6, 12, 18):
        await adapter(store, native).replenish_native(
            product, icps, confirmed_count=6, language_coverage={"ru": 3, "en": 3},
            surface_gaps=("CHANNEL", "GROUP"), now=NOW + timedelta(hours=hour),
        )
    assert [q.split()[-1] for q in native.queries] == ["канал", "chat", "channel", "чат"]


@pytest.mark.asyncio
async def test_surface_priority_respects_measured_language_gap_and_alternates_if_both_missing():
    store, product, icps = example("ru", "en")
    native = Native()
    source = adapter(store, native)
    for hour in (0, 6):
        await source.replenish_native(
            product, icps[:1], confirmed_count=4, language_coverage={"ru": 4, "en": 0},
            surface_gaps=("CHANNEL", "GROUP"), now=NOW + timedelta(hours=hour),
        )
    assert native.queries == ["FemDom channel", "FemDom chat"]


@pytest.mark.asyncio
async def test_adaptive_hint_keeps_its_actual_phrase_and_attribution_with_channel_priority():
    store, product, icps = example("en")
    native = Native()
    source = adapter(store, native, adaptive_hints=["reading club"])
    await source.replenish_native(
        product, icps[:1], confirmed_count=None, language_coverage={"en": 5},
        surface_gaps=("CHANNEL",), now=NOW, allow_topic_fallback=True,
    )
    assert native.queries == ["FemDom reading club channel"]
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_query_hypothesis"] == "reading club"


@pytest.mark.parametrize("prospect", [True, False])
async def test_missing_format_is_forwarded_only_to_capable_native_transport(prospect):
    seen = []

    class RankedNative:
        supports_surface_priority = True

        async def discover_public(self, query, handles, *, search_surface, **options):
            seen.append((search_surface, options["result_limit"]))
            return []

    store, product, icps = example("ru", "en")
    await adapter(store, RankedNative()).replenish_native(
        product, icps, confirmed_count=6, language_coverage={"ru": 3, "en": 3},
        surface_gaps=("CHANNEL",), now=NOW, prospect_only=prospect,
    )
    assert seen == [("CHANNEL", 5)]
