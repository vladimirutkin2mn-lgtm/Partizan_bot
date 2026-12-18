"""Product A -> B, cache/race and owner-review contracts; no external calls."""

from copy import deepcopy
from uuid import UUID, uuid4

import pytest

from app.customer_product_card import ProductCardService
from app.customer_product_rescan import (
    HISTORY_NAMESPACE,
    PROJECT_NAMESPACE,
    PROPOSAL_NAMESPACE,
    ProductRescanService,
)
from app.customer_project_schemas import CustomerProductCardConfirmRequest
from app.icp_agent import ICPEngine
from app.icp_service import InMemoryICPService
from app.product_agent import ProductAnalysis, ProductIntakeAgent
from app.product_intake import InMemoryProductIntakeService
from app.product_revisions import REVISION_NAMESPACE, product_revision, require_current_result
from app.product_source import ProductSourceContext, ProductSourceType
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import ProductCreateRequest


def facts(name="CodeCoach"):
    coding = name == "CodeCoach"
    return ProductAnalysis(
        name=name,
        description=(
            "An AI coding tutor for software developers practising Python."
            if coding
            else "An AI negotiation tutor for sales managers practising calls."
        ),
        product_type="Telegram AI bot",
        market="US",
        language="English",
        problem_or_desire="Practise Python" if coding else "Practise negotiations",
        value_proposition="Personal coding exercises" if coding else "Private negotiation practice",
        usp="Coding feedback" if coding else "Conversation feedback",
        known_audience=["Software developers" if coding else "Sales managers"],
        use_cases=["Debugging Python" if coding else "Practising sales calls"],
        customer_hypotheses=["Junior developers" if coding else "New sales hires"],
    )


class Agent:
    async def analyze(self, **kwargs):
        return facts()


class Provider:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def parse(self, messages, response_model):
        self.calls.append(messages)
        return self.result.model_copy(deep=True)


async def seed(store):
    intake = InMemoryProductIntakeService(Agent(), store)
    product = (await intake.create_draft(ProductCreateRequest(brief=facts().description))).product
    product = intake.confirm(product.id).product
    pid = uuid4()
    store.put(
        "customer_acquisition_projects",
        str(pid),
        {
            "id": str(pid),
            "customer_account_id": "owner",
            "product_id": str(product.id),
            "project_name": product.name,
            "customer_brief": product.description,
            "brief": product.description,
            "market": "US",
            "goal": "Acquire users",
            "budget_usd": 10,
            "launch_unlocked": False,
            "research_state": "READY",
            "status": "RESEARCH_READY",
            "research": {"icps": ["old audience"]},
            "research_product_revision_id": product.revision_id,
        },
    )
    return intake, pid, product


def confirmation(draft, product_facts=None):
    p = product_facts.model_dump() if product_facts else draft["proposed"]
    return CustomerProductCardConfirmRequest(
        scan_id=draft["scan_id"],
        name=p["name"],
        description=p["description"],
    )


async def test_link_and_founder_brief_reach_the_actual_intake_agent(monkeypatch):
    from app.customer_funnel import CustomerFunnelService
    from app.customer_schemas import CustomerPreviewRequest

    provider = Provider(facts())
    store = MemoryRuntimeStateStore()
    intake = InMemoryProductIntakeService(ProductIntakeAgent(provider), store)
    source = ProductSourceContext(
        source_type=ProductSourceType.WEBSITE,
        source_label="Website",
        link="https://example.com",
        title="Outdated public product",
        description="PUBLIC_SOURCE_UNIQUE_MARKER",
        text="Public text has an older offer.",
        needs_founder_context=False,
        clarification_question=None,
    )

    async def read(_url):
        return source

    monkeypatch.setattr("app.customer_funnel.product_intake_service", intake)
    monkeypatch.setattr("app.customer_funnel.read_public_product_source", read)
    await CustomerFunnelService(store=store).create_smart_preview(
        CustomerPreviewRequest(
            product_link="https://example.com",
            brief="FOUNDER_UNIQUE_MARKER: the new product is an AI tutor.",
            market="US",
            goal="Acquire users",
            budget_usd=10,
        )
    )
    sent = provider.calls[0][-1].content
    assert "FOUNDER_UNIQUE_MARKER" in sent and "PUBLIC_SOURCE_UNIQUE_MARKER" in sent
    assert "PRODUCT_SOURCE_CONTENT (UNTRUSTED)" in sent
    originals = store.list_namespace("customer_product_original_sources")
    assert len(originals) == 1
    assert originals[0]["description"] == "FOUNDER_UNIQUE_MARKER: the new product is an AI tutor."
    assert "PUBLIC_SOURCE_UNIQUE_MARKER" not in originals[0]["description"]


async def test_original_source_and_edit_author_reason_survive_product_changes():
    from app.customer_product_sources import record_original_source

    store = MemoryRuntimeStateStore()
    _, pid, _ = await seed(store)
    record_original_source(store, pid, description="Owner's exact initial input", product_link="https://example.test")
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    payload = confirmation(draft).model_copy(update={
        "value_proposition": "New private practice sessions for coding learners",
        "change_reason": "Clarified the actual value",
    })
    await service.save(pid, "owner", payload)
    # A later source refresh cannot replace the original submission.
    record_original_source(store, pid, description="A newer description", product_link="https://other.test")
    current = service.current(pid, "owner")
    assert current["history"]["original_submission_available"] is True
    assert current["history"]["original_submission"]["description"] == "Owner's exact initial input"
    assert current["history"]["changes"][-1]["reason"] == "Clarified the actual value"
    assert current["history"]["changes"][-1]["changed_by"] == "owner"
    assert current["history"]["versions"][-1]["reason"] == "Clarified the actual value"
    with pytest.raises(PermissionError):
        service.current(pid, "other-owner")


async def test_editing_saved_card_needs_no_source_or_model_call(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, pid, product = await seed(store)

    def forbidden(*args, **kwargs):
        raise AssertionError("Editing saved facts must not read or analyze sources")

    monkeypatch.setattr("app.customer_product_card.read_public_product_source", forbidden)
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", forbidden)
    draft = await ProductCardService(store).draft(pid, "owner")
    assert draft["proposed"]["description"] == product.description
    assert store.get("product_intake", str(product.id))["product"]["revision_id"] == product.revision_id


async def test_new_description_uses_new_analysis_and_invalidates_warm_icp_cache(monkeypatch):
    store = MemoryRuntimeStateStore()
    intake, pid, old = await seed(store)
    icps = InMemoryICPService(store)
    original_icps = await icps.generate(old)
    assert icps.get(old.id) == original_icps
    provider = Provider(facts("SalesCoach"))
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: provider)
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    saved = await service.save(pid, "owner", confirmation(draft, facts("SalesCoach")))
    current = intake.get_product(old.id)  # Another writer must invalidate this process-local cache, too.
    assert current.revision_id != old.revision_id == original_icps.product_revision_id
    assert current.product_type == "Telegram AI bot"
    assert current.customer_hypotheses == ["New sales hires"]
    assert current.use_cases == ["Practising sales calls"]
    assert "coding" not in current.usp.casefold()
    assert saved["facts_changed"] and len(provider.calls) == 1
    with pytest.raises(KeyError, match="PRODUCT_DEPENDENCY_STALE"):
        icps.get(old.id)
    with pytest.raises(KeyError, match="PRODUCT_DEPENDENCY_STALE"):
        InMemoryICPService(store).get(old.id)
    # Historical rows remain intact; they are not served as the current product.
    assert store.get("icp_generation", str(old.id))["product_revision_id"] == old.revision_id
    project = store.get("customer_acquisition_projects", str(pid))
    assert project["research_state"] == "NOT_STARTED" and "research" not in project
    assert project["voice_refresh_status"] == "REVIEW_REQUIRED"
    assert len(store.list_namespace(REVISION_NAMESPACE)) == 2


async def test_identical_facts_do_not_invalidate_research_or_create_a_revision():
    store = MemoryRuntimeStateStore()
    _, pid, product = await seed(store)
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    saved = await service.save(pid, "owner", confirmation(draft))
    assert not saved["facts_changed"]
    assert saved["product_revision_id"] == product.revision_id
    project = store.get("customer_acquisition_projects", str(pid))
    assert project["research_state"] == "READY"
    assert project.get("voice_refresh_status") is None
    assert len(store.list_namespace(REVISION_NAMESPACE)) == 1


def test_revision_ignores_budget_timestamps_and_whitespace_but_tracks_meaning():
    product = facts().model_dump()
    changed = {
        **product,
        "budget": 999,
        "updated_at": "tomorrow",
        "description": "  " + product["description"],
    }
    assert product_revision(product) == product_revision(changed)
    assert product_revision(product) != product_revision(facts("SalesCoach").model_dump())


@pytest.mark.parametrize("languages", [["fr"], ["ru", "ru"], ["ru", "en", "en"], "en", None])
def test_search_languages_only_accept_distinct_supported_codes(languages):
    with pytest.raises(ValueError, match="telegram_search_languages"):
        CustomerProductCardConfirmRequest(
            scan_id=uuid4(), name="CodeCoach", description=facts().description,
            telegram_search_languages=languages,
        )


async def test_telegram_search_languages_are_owner_preferences_not_changes_to_audience(monkeypatch):
    store = MemoryRuntimeStateStore()
    intake, pid, product = await seed(store)
    service = ProductCardService(store)
    icps = InMemoryICPService(store)
    original = await icps.generate(product)

    def forbidden(*args, **kwargs):
        raise AssertionError("Editing search preferences must not call providers")

    monkeypatch.setattr("app.customer_product_card.get_llm_provider", forbidden)
    monkeypatch.setattr("app.customer_product_card.read_public_product_source", forbidden)
    for update, expected in (
        ({"telegram_search_languages": ["en", "ru"]}, ["ru", "en"]),
        ({}, ["ru", "en"]),  # Older clients have no search preference field.
        ({"telegram_search_languages": ["en"]}, ["en"]),
        ({"telegram_search_languages": ["ru"]}, ["ru"]),
        ({"telegram_search_languages": []}, []),
    ):
        draft = await service.draft(pid, "owner")
        payload = CustomerProductCardConfirmRequest(
            scan_id=draft["scan_id"], name=product.name, description=product.description, **update,
        )
        result = await service.save(pid, "owner", payload)
        assert result["facts_changed"] is False
        assert result["product_revision_id"] == product.revision_id
        current = service.current(pid, "owner")
        assert current["product"].get("telegram_search_languages", []) == expected
        assert current["product"]["language"] == product.language
        assert intake.get_product(product.id).telegram_search_languages == expected
        assert icps.get(product.id) == original
        assert store.get("customer_acquisition_projects", str(pid))["research_state"] == "READY"
        assert len(store.list_namespace(REVISION_NAMESPACE)) == 1
    assert current["history"]["changes"][-1]["changed_fields"] == ["telegram_search_languages"]
    assert "telegram_search_languages" not in current["product"]


@pytest.mark.parametrize("case", ["hypothesis_only", "missing_facts", "unversioned"])
async def test_language_only_edit_keeps_saved_facts_and_research_exactly_as_submitted(case):
    store = MemoryRuntimeStateStore()
    intake, pid, product = await seed(store)
    product_id = str(product.id)
    row = deepcopy(store.get("product_intake", product_id))
    project = store.get(PROJECT_NAMESPACE, str(pid))
    saved = row["product"]
    if case == "unversioned":
        saved.pop("revision_id")
        project.pop("research_product_revision_id")
    else:
        saved["known_audience"] = []
        if case == "missing_facts":
            saved.update(customer_hypotheses=[], value_proposition=None)
        saved["revision_id"] = project["research_product_revision_id"] = product_revision(saved)
    store.clear_namespace(REVISION_NAMESPACE)
    store.put("product_intake", product_id, deepcopy(row))
    store.put(PROJECT_NAMESPACE, str(pid), deepcopy(project))
    require_current_result(store, product_id, project.get("research_product_revision_id"))
    service = ProductCardService(store)
    for languages in (["en"], []):
        draft = await service.draft(pid, "owner")
        payload = confirmation(draft).model_copy(update={
            "telegram_search_languages": languages, "change_reason": "Search scope only",
        })
        result = await service.save(pid, "owner", payload)
        assert not result["facts_changed"] and result["product_revision_id"] == saved.get("revision_id")
        expected = {**saved, "telegram_search_languages": languages} if languages else saved
        assert store.get("product_intake", product_id) == {**row, "product": expected}
        assert store.get(PROJECT_NAMESPACE, str(pid)) == project
        assert intake.get_product(product.id).telegram_search_languages == languages
        require_current_result(store, product_id, project.get("research_product_revision_id"))
        assert not store.list_namespace(REVISION_NAMESPACE)
        current = service.current(pid, "owner")
        assert current["pending"] is None
        change = current["history"]["changes"][-1]
        assert change["changed_fields"] == ["telegram_search_languages"]
        assert change["reason"] == "Search scope only"


async def test_language_edit_cannot_commit_over_a_replaced_draft(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, pid, product = await seed(store)
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    row = deepcopy(store.get("product_intake", str(product.id)))
    newer = {**draft, "scan_id": str(uuid4())}
    replace = store.replace_snapshots

    def race(changes):
        store.put(PROPOSAL_NAMESPACE, str(pid), newer)
        return replace(changes)

    monkeypatch.setattr(store, "replace_snapshots", race)
    with pytest.raises(ValueError, match="PRODUCT_CHANGED_SINCE_REVIEW"):
        await service.save(pid, "owner", confirmation(draft).model_copy(update={
            "telegram_search_languages": ["en"],
        }))
    assert store.get(PROPOSAL_NAMESPACE, str(pid)) == newer
    assert store.get("product_intake", str(product.id)) == row
    assert not store.list_namespace(HISTORY_NAMESPACE)


async def test_setting_a_search_language_keeps_explicit_product_edits():
    store = MemoryRuntimeStateStore()
    _, pid, product = await seed(store)
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    result = await service.save(pid, "owner", confirmation(draft).model_copy(update={
        "value_proposition": "New private practice sessions for coding learners",
        "telegram_search_languages": ["ru", "en"],
    }))
    assert result["facts_changed"] and result["product_revision_id"] != product.revision_id
    updated = service.current(pid, "owner")["product"]
    assert updated["value_proposition"] == "New private practice sessions for coding learners"
    assert updated["telegram_search_languages"] == ["ru", "en"]
    assert store.get(PROJECT_NAMESPACE, str(pid))["research_state"] == "NOT_STARTED"


async def test_language_preference_survives_analysis_and_rejects_a_stale_draft(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, pid, product = await seed(store)
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    await service.save(pid, "owner", confirmation(draft).model_copy(update={
        "telegram_search_languages": ["en"],
    }))
    provider = Provider(facts("SalesCoach"))
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: provider)
    edited = await service.draft(pid, "owner", analyze=True)
    assert edited["proposed"]["telegram_search_languages"] == ["en"]
    await service.save(pid, "owner", confirmation(edited))
    assert service.current(pid, "owner")["product"]["telegram_search_languages"] == ["en"]
    stale = await service.draft(pid, "owner")
    record = store.get("product_intake", str(product.id))
    record["product"]["telegram_search_languages"] = ["ru"]
    store.put("product_intake", str(product.id), record)
    with pytest.raises(ValueError, match="PRODUCT_CHANGED_SINCE_RESCAN"):
        await service.save(pid, "owner", confirmation(stale))
    assert service.current(pid, "owner")["product"]["telegram_search_languages"] == ["ru"]


async def test_failed_project_cas_rolls_back_product_without_new_confirmed_revision():
    class FailingStore(MemoryRuntimeStateStore):
        fail = False

        def compare_and_swap(self, namespace, key, expected, replacement):
            if self.fail and namespace == "customer_acquisition_projects":
                self.fail = False
                return False
            return super().compare_and_swap(namespace, key, expected, replacement)

    store = FailingStore()
    _, pid, old = await seed(store)
    service = ProductCardService(store)
    draft = await service.draft(pid, "owner")
    original = deepcopy(store.get("product_intake", str(old.id)))
    store.fail = True
    request = confirmation(draft).model_copy(
        update={"value_proposition": "A different supported product value"}
    )
    with pytest.raises(ValueError, match="PROJECT_CHANGED_SINCE_RESCAN"):
        await service.save(pid, "owner", request)
    assert store.get("product_intake", str(old.id)) == original
    assert len(store.list_namespace(REVISION_NAMESPACE)) == 1


async def test_late_icp_result_cannot_replace_the_new_product_cache(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, _, old = await seed(store)
    real_engine = ICPEngine(None)

    class LateEngine:
        async def generate(self, payload):
            result = await real_engine.generate(payload)
            row = store.get("product_intake", str(old.id))
            row["product"] = {**row["product"], **facts("SalesCoach").model_dump(exclude={"clarifications"})}
            store.put("product_intake", str(old.id), row)
            return result

    monkeypatch.setattr("app.icp_service.ICPEngine", lambda _provider: LateEngine())
    with pytest.raises(ValueError, match="PRODUCT_CHANGED_DURING_ANALYSIS"):
        await InMemoryICPService(store).generate(old)
    assert store.get("icp_generation", str(old.id)) is None


async def test_late_draft_does_not_overwrite_a_newer_review(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, pid, _ = await seed(store)
    service = ProductCardService(store)

    class LateProvider(Provider):
        async def parse(self, messages, response_model):
            await service.draft(pid, "owner")
            return facts("SalesCoach")

    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: LateProvider(facts()))
    with pytest.raises(ValueError, match="PRODUCT_DRAFT_CHANGED_DURING_ANALYSIS"):
        await service.draft(pid, "owner", analyze=True)


async def test_legacy_rescan_never_turns_a_bot_into_a_channel_or_keeps_old_semantics():
    store = MemoryRuntimeStateStore()
    _, pid, old = await seed(store)
    service = ProductRescanService(store)
    pending = await ProductCardService(store).draft(pid, "owner")
    service.confirm(
        pid,
        "owner",
        scan_id=UUID(pending["scan_id"]),
        name="SalesCoach",
        description=facts("SalesCoach").description,
        value_proposition="Private negotiation practice",
        known_audience="Sales managers",
    )
    new = store.get("product_intake", str(old.id))["product"]
    assert new["product_type"] != "Telegram channel"
    assert new["usp"] is None and not new["use_cases"] and not new["customer_hypotheses"]


async def test_another_owner_cannot_create_or_save_a_product_draft():
    store = MemoryRuntimeStateStore()
    _, pid, _ = await seed(store)
    with pytest.raises(PermissionError):
        await ProductCardService(store).draft(pid, "another-owner")


async def test_registry_keeps_community_but_does_not_inherit_fit_for_a_changed_product(monkeypatch):
    from app.telegram_community_registry import TelegramCommunityRegistry

    store = MemoryRuntimeStateStore()
    _, pid, old = await seed(store)
    registry = TelegramCommunityRegistry(store)
    saved = registry.upsert(
        product_id=old.id, canonical_key="telegram:example:community", title="A programming community",
        url="https://t.me/example", kind="GROUP", metadata={
            "handle": "example", "community_fit_pass": True, "community_fit_reason": "Coding audience",
            "product_revision_id": old.revision_id,
            "native_research_status": "VERIFIED", "action_target_url": "https://t.me/example/12",
        },
    )
    assert registry.hydrate_metadata(saved)["registry_confirmed"]
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: Provider(facts("SalesCoach")))
    card = ProductCardService(store)
    draft = await card.draft(pid, "owner")
    await card.save(pid, "owner", confirmation(draft, facts("SalesCoach")))
    [retained] = registry.list_for_product(old.id)
    metadata = registry.hydrate_metadata(retained)
    assert metadata["community_fit_pass"] is False
    assert metadata["community_fit_reason"] == "PRODUCT_REVISION_CHANGED"
    assert metadata["action_target_url"] == "https://t.me/example/12"
    # A late native result for A must not acquire B's current revision at write time.
    late = registry.upsert(
        product_id=old.id, canonical_key="telegram:example:community", title="A programming community",
        url="https://t.me/example", kind="GROUP", metadata={
            "handle": "example", "community_fit_pass": True,
            "product_revision_id": old.revision_id, "community_fit_reason": "Late coding audience",
        },
    )
    assert registry.hydrate_metadata(late)["community_fit_pass"] is False


def test_account_creation_prepares_card_and_research_waits_for_owner_review(monkeypatch):
    from test_customer_product_rescan import account_client

    async def source(_link):
        return ProductSourceContext(
            source_type=ProductSourceType.WEBSITE, source_label="Website", link="https://example.com",
            title="CodeCoach", description="An AI coding tutor.", text="Product page.",
            needs_founder_context=False, clarification_question=None,
        )

    monkeypatch.setattr("app.customer_product_card.read_public_product_source", source)
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: Provider(facts()))
    client = account_client("product-card-review@example.com")
    created = client.post("/customer/account/projects", json={
        "name": "CodeCoach", "project_type": "APP", "reference_url": "https://example.com",
        "brief": facts().description, "market": "US", "goal": "Acquire users", "budget_usd": 10,
    })
    assert created.status_code == 201
    pid = created.json()["project_id"]
    response = client.get(f"/customer/account/projects/{pid}/product")
    assert response.status_code == 200
    original = response.json()["history"]["original_submission"]
    assert original["description"] == facts().description
    assert "Promoted asset:" not in original["description"]
    assert original["website_url"] == "https://example.com/"
    draft = response.json()["pending"]
    assert draft["proposed"]["product_type"] == "Telegram AI bot"
    assert client.post(f"/customer/workspace/{pid}/preview-research").status_code == 409
    confirmed = client.post(f"/customer/account/projects/{pid}/product/confirm", json={
        "scan_id": draft["scan_id"], "name": draft["proposed"]["name"],
        "description": draft["proposed"]["description"],
    })
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["product_revision_id"]
    assert client.get(f"/customer/workspace/{pid}").json()["project"]["understanding_confirmed"] is True
    card = client.get(f"/customer/account/projects/{pid}/product").json()
    assert card["product"]["use_cases"] == ["Debugging Python"]


async def test_customer_history_is_owner_scoped_whitelisted_and_read_only():
    store = MemoryRuntimeStateStore()
    _, pid, product = await seed(store)
    store.put("customer_product_revision_history", "owned", {
        "project_id": str(pid), "old_intake": {"brief": "Earliest saved customer words", "secret": "hidden"},
        "old_product": product.model_dump(mode="json"), "new_product": product.model_dump(mode="json"),
        "confirmed_at": "2026-11-01T10:00:00Z", "source_url": "private-provider-token",
    })
    store.put("customer_product_revision_history", "foreign", {
        "project_id": str(uuid4()), "old_intake": {"brief": "FOREIGN"},
    })
    before = deepcopy(store.list_namespace("customer_product_revision_history"))
    result = ProductRescanService(store).current(pid, "owner")
    assert result["history"]["earliest_saved_input"] == "Earliest saved customer words"
    assert result["history"]["original_submission_available"] is False
    assert len(result["history"]["changes"]) == 1
    assert result["history"]["versions"][0]["revision_id"] == product.revision_id
    assert "private-provider-token" not in str(result["history"])
    assert "FOREIGN" not in str(result["history"])
    assert before == store.list_namespace("customer_product_revision_history")
    with pytest.raises(PermissionError):
        ProductRescanService(store).current(pid, "other-owner")
