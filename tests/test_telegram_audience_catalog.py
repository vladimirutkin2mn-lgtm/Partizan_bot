from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_audience_catalog import TelegramAudienceCatalog
from app.telegram_audience_semantic_fit import AudienceFitJudgment, TelegramAudienceSemanticFit


def native(about="FemDom discussion"):
    return {"native_research_status": "VERIFIED", "about": about}


def audience():
    return {"description": "Adults discussing FemDom", "interests": ["FemDom", "фемдом"],
            "evidence": ["FemDom"], "confidence": 0.9}


def portrait(title="FemDom"):
    return SimpleNamespace(title=title, description=title, audience_terms=[title], pain="", trigger="")


def test_indexed_catalog_search_is_scoped_and_never_scans_namespace():
    store = MemoryRuntimeStateStore()
    catalog = TelegramAudienceCatalog(store)
    catalog.record("product-a", "theme", "FemDom club", native(), audience())
    catalog.record("product-b", "other", "FemDom club", native(), audience())
    store.list_namespace = lambda *_: pytest.fail("Catalog search scanned the entire namespace")
    result = catalog.search("product-a", portrait("фемдом"))
    assert [r["handle"] for r in result] == ["theme"]
    assert result[0]["selection_status"] == "CATALOG_CANDIDATE"
    assert "direct_fit" not in result[0]


def test_native_observation_preserves_description_until_source_changes():
    catalog = TelegramAudienceCatalog(MemoryRuntimeStateStore())
    catalog.record("product", "theme", "Club", native(), audience())
    row = catalog.record("product", "theme", "Club", native())
    assert row["audience"]["interests"] == ["FemDom", "фемдом"]
    changed = catalog.record("product", "theme", "Design club", native("UX design"))
    assert changed["audience"]["interests"] == []
    assert catalog.search("product", portrait("FemDom")) == []


def test_unknown_constraints_and_unsupported_model_evidence_are_preserved_as_unknown():
    catalog = TelegramAudienceCatalog(MemoryRuntimeStateStore())
    row = catalog.record("product", "theme", "Club", native("General discussion"), audience())
    assert row["description_status"] == "OBSERVED_SOURCE_ONLY"
    assert row["audience"]["language"] is None
    assert row["audience"]["geography"] is None
    assert catalog.record("product", "invite", "Invite", {"native_research_status": "UNVERIFIED"}) is None


def test_old_observation_cannot_overwrite_new_description_and_expiry_is_explicit():
    catalog = TelegramAudienceCatalog(MemoryRuntimeStateStore())
    past = datetime.now(UTC) - timedelta(days=61)
    old = catalog.record("p", "theme", "FemDom", native(), audience(), checked_at=past.isoformat())
    assert catalog.search("p", portrait())[0]["needs_refresh"] is True
    new = catalog.record("p", "theme", "Design", native("UX design"))
    catalog.record("p", "theme", "FemDom", native(), audience(), checked_at=old["checked_at"])
    assert catalog.get("p", "theme") == new


@pytest.mark.asyncio
async def test_negative_fit_still_describes_community_and_returning_portrait_reuses_cache():
    store = MemoryRuntimeStateStore()
    product = SimpleNamespace(id=uuid4(), name="Tool", description="Example tool", known_audience=[])
    calls = []

    async def judge(system, prompt):
        calls.append(prompt)
        return AudienceFitJudgment(
            verdict="UNRELATED", confidence=0.95, rationale="Different target audience",
            evidence=["FemDom"], community_audience=audience(),
        )

    fit = TelegramAudienceSemanticFit(store, enabled=True, judge=judge)
    args = dict(product=product, handle="theme", title="FemDom", metadata=native())
    first = await fit.evaluate(icp=portrait(), **args)
    assert first["direct_fit"] is False
    assert TelegramAudienceCatalog(store).get(product.id, "theme")["audience"]["interests"]
    await fit.evaluate(icp=portrait("Designers"), **args)
    original = portrait()
    original.pain = "Changed acquisition hypothesis"
    third = await fit.evaluate(icp=original, **args)
    assert third["status"] == "CACHED"
    assert len(calls) == 2
    product.price = 10
    changed_product = await fit.evaluate(icp=original, **args)
    assert changed_product["status"] == "EVALUATED"
    assert len(calls) == 3
