from types import SimpleNamespace
from uuid import uuid4

from app.discovery_relevance_learning import DiscoveryRelevanceLearningService
from app.distribution_schemas import DistributionOpportunitySeed
from app.distribution_types import DistributionPlatform, OpportunityKind
from app.runtime_store import MemoryRuntimeStateStore


def _product():
    return SimpleNamespace(
        id=uuid4(),
        name="LedgerFlow",
        problem_or_desire="automate bookkeeping for small businesses",
        value_proposition="simpler accounting and tax workflows",
        known_audience=["small business owners", "bookkeepers"],
    )


def _icp():
    return SimpleNamespace(
        title="Small business owners doing their own accounting",
        description="Founders who want simpler bookkeeping",
        pain="manual bookkeeping and tax mistakes",
        trigger="tax deadline or growing transaction volume",
        desired_outcome="reliable accounting with less manual work",
        alternatives=["accountant", "spreadsheet bookkeeping"],
    )


def _seed(key: str, title: str, signals: dict) -> DistributionOpportunitySeed:
    return DistributionOpportunitySeed(
        icp_id=uuid4(),
        platform=DistributionPlatform.TELEGRAM,
        kind=OpportunityKind.CHANNEL,
        canonical_key=key,
        title=title,
        url=f"https://t.me/{key.replace(':', '_')}",
        relevance_score=60,
        rationale="test",
        metadata={"research_signals": signals},
    )


def _strong_signals() -> dict:
    return {
        "fit_ratio": 0.4,
        "pain_ratio": 0.35,
        "trigger_ratio": 0.2,
        "alternative_ratio": 0.0,
        "demand_intent_hits": 1,
        "commercial_intent_hits": 0,
        "independent_evidence_count": 2,
        "confidence": "MEDIUM",
        "matched_terms": ["accounting", "bookkeeping", "tax"],
    }


def _weak_signals() -> dict:
    return {
        "fit_ratio": 0.1,
        "pain_ratio": 0.0,
        "trigger_ratio": 0.0,
        "alternative_ratio": 0.0,
        "demand_intent_hits": 0,
        "commercial_intent_hits": 0,
        "independent_evidence_count": 1,
        "confidence": "LOW",
        "matched_terms": ["owners"],
    }


def test_multi_signal_relevance_passes_and_is_annotated() -> None:
    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()

    accepted, rejected = service.filter_and_learn(
        product=product,
        icps=[_icp()],
        opportunities=[
            _seed(
                "telegram:small_business_accounting",
                "Small business accounting help",
                _strong_signals(),
            )
        ],
    )

    assert rejected == []
    assert len(accepted) == 1
    assert accepted[0].metadata["relevance_guard"]["status"] == "PASS"
    assert accepted[0].metadata["relevance_guard"]["reason"] == "MULTI_SIGNAL_RELEVANCE"


def test_one_weak_observation_does_not_permanently_hide_a_later_strong_match() -> None:
    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()
    key = "telegram:possibly_relevant_channel"

    accepted, rejected = service.filter_and_learn(
        product=product,
        icps=[_icp()],
        opportunities=[_seed(key, "Possibly relevant channel", _weak_signals())],
    )

    assert accepted == []
    assert rejected[0]["reason"] == "INSUFFICIENT_SEMANTIC_EVIDENCE"

    accepted_again, rejected_again = service.filter_and_learn(
        product=product,
        icps=[_icp()],
        opportunities=[
            _seed(key, "Small business accounting community", _strong_signals())
        ],
    )

    assert len(accepted_again) == 1
    assert rejected_again == []


def test_repeated_irrelevant_community_is_remembered_and_blocks_later_noise() -> None:
    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()
    key = "telegram:random_crypto_channel"

    for _ in range(2):
        accepted, rejected = service.filter_and_learn(
            product=product,
            icps=[_icp()],
            opportunities=[_seed(key, "Random crypto news", _weak_signals())],
        )
        assert accepted == []
        assert rejected[0]["reason"] == "INSUFFICIENT_SEMANTIC_EVIDENCE"

    accepted_again, rejected_again = service.filter_and_learn(
        product=product,
        icps=[_icp()],
        opportunities=[_seed(key, "Random crypto news", _strong_signals())],
    )

    assert accepted_again == []
    assert rejected_again[0]["reason"] == "NEGATIVE_COMMUNITY_MEMORY"


def test_candidate_that_matches_one_icp_is_not_learned_away_by_another_icp() -> None:
    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()
    key = "telegram:mixed_fit_community"

    accepted, rejected = service.filter_and_learn(
        product=product,
        icps=[_icp()],
        opportunities=[
            _seed(key, "Mixed community", _weak_signals()),
            _seed(key, "Small business accounting community", _strong_signals()),
        ],
    )

    assert len(accepted) == 1
    assert len(rejected) == 1

    accepted_again, rejected_again = service.filter_and_learn(
        product=product,
        icps=[_icp()],
        opportunities=[
            _seed(key, "Small business accounting community", _strong_signals())
        ],
    )

    assert len(accepted_again) == 1
    assert rejected_again == []


def test_repeated_irrelevant_theme_becomes_negative_signal_for_new_communities() -> None:
    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()
    icp = _icp()

    accepted, rejected = service.filter_and_learn(
        product=product,
        icps=[icp],
        opportunities=[
            _seed(
                "telegram:crypto_one",
                "Crypto Airdrop Signals",
                _weak_signals(),
            ),
            _seed(
                "telegram:crypto_two",
                "Crypto Airdrop Trading",
                _weak_signals(),
            ),
        ],
    )

    assert accepted == []
    assert len(rejected) == 2
    snapshot = service.snapshot(product.id)
    assert {"crypto", "airdrop"}.issubset(snapshot["negative_terms"])

    accepted_next, rejected_next = service.filter_and_learn(
        product=product,
        icps=[icp],
        opportunities=[
            _seed(
                "telegram:crypto_three",
                "Crypto Airdrop Community",
                _strong_signals(),
            )
        ],
    )

    assert accepted_next == []
    assert rejected_next[0]["reason"] == "NEGATIVE_THEME_MEMORY"


def test_negative_theme_memory_removes_bad_adaptive_hints_before_search() -> None:
    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()
    icp = _icp()

    service.filter_and_learn(
        product=product,
        icps=[icp],
        opportunities=[
            _seed("telegram:crypto_one", "Crypto Airdrop Signals", _weak_signals()),
            _seed("telegram:crypto_two", "Crypto Airdrop Trading", _weak_signals()),
        ],
    )

    filtered = service.filter_hints(
        product.id,
        [
            "crypto founders looking for tools",
            "tax deadline accounting questions",
            "airdrop growth community",
            "crypto airdrop growth community",
            "tax deadline accounting questions",
        ],
    )

    assert filtered == [
        "crypto founders looking for tools", "tax deadline accounting questions", "airdrop growth community",
    ]


def test_one_repeated_peer_cannot_teach_a_negative_theme():
    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()
    icp = _icp()
    hint = "Москва бухгалтеры малого бизнеса"
    old = _seed("telegram:100:community", "Москва Афиша скидок", _weak_signals())
    for _ in range(2):
        service.filter_and_learn(product=product, icps=[icp], opportunities=[old])
    assert not service.snapshot(product.id)["negative_terms"]
    assert service.filter_hints(product.id, [hint]) == [hint]

    other = _seed("telegram:101:community", "Москва Афиша событий", _weak_signals())
    service.filter_and_learn(product=product, icps=[icp], opportunities=[other])
    assert {"москва", "афиша"} <= service.snapshot(product.id)["negative_terms"]
    assert service.filter_hints(product.id, [hint, "Москва афиша концерты"]) == [hint]


def test_confirmed_telegram_fit_supersedes_stale_memory_without_relearning_it():
    from app.discovery_relevance_learning import DISCOVERY_NEGATIVE_LEARNING_NAMESPACE

    store = MemoryRuntimeStateStore()
    service = DiscoveryRelevanceLearningService(store)
    product = _product()
    seed = _seed("telegram:123:community", "Random crypto", _weak_signals())
    for _ in range(2):
        service.filter_and_learn(product=product, icps=[_icp()], opportunities=[seed])
    before = store.get(DISCOVERY_NEGATIVE_LEARNING_NAMESPACE, str(product.id))["blocked_keys"]
    _, rejected = service.filter_and_learn(product=product, icps=[_icp()], opportunities=[seed])
    assert rejected[0]["reason"] == "NEGATIVE_COMMUNITY_MEMORY"
    assert store.get(DISCOVERY_NEGATIVE_LEARNING_NAMESPACE, str(product.id))["blocked_keys"] == before

    seed.metadata.update(
        audience_decision="CONFIRMED", community_fit_pass=True, native_research_status="VERIFIED",
        research_signals=_strong_signals(),
    )
    accepted, rejected = service.filter(product=product, opportunities=[seed])
    assert len(accepted) == 1 and not rejected
    for changes in ({"publisher_target_eligible": False}, {"audience_decision": "REJECTED"},
                    {"native_research_status": "UNVERIFIED"}, {"community_fit_pass": False}):
        guarded = seed.model_copy(update={"metadata": {**seed.metadata, **changes}})
        accepted, rejected = service.filter(product=product, opportunities=[guarded])
        assert not accepted and rejected[0]["reason"] == "NEGATIVE_COMMUNITY_MEMORY"
