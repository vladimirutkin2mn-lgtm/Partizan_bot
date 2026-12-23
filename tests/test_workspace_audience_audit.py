"""Exercise real preview, ranking, ownership and serialization with synthetic providers."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.customer_account import customer_account_service
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.icp_service import ICP_NAMESPACE
from app.main import app
from app.openai_usage import log_openai_usage
from app.product_revisions import cleared_research_preview
from app.runtime_store import get_runtime_store
from app.search import SearchHit


class Search:
    count = 0

    async def search(self, query, *, limit):
        self.count += 1
        log_openai_usage(
            SimpleNamespace(
                id=f"internal-response-id-{self.count}", model="example-web", service_tier="default",
                output=[SimpleNamespace(type="web_search_call")],
                usage=SimpleNamespace(input_tokens=70, output_tokens=11),
            ),
            options={"model": "example-web"}, duration_seconds=0.25,
        )
        if self.count > 1:
            return [SearchHit(
                "Orchard growers", "https://t.me/urban_gardeners/42",
                "Orchard growers discuss apple trees for small balconies.", query.query, query.source_class,
            )]
        return [SearchHit(
            "Growers t.me/+private_invitation", "https://t.me/+private_invitation",
            "Apples for urban gardeners", query.query, query.source_class,
        )]


def _register(email):
    preview = customer_funnel_service.create_preview(CustomerPreviewRequest(
        brief="Orchard newsletter for urban gardeners growing apples in small spaces.",
        market="United Kingdom", goal="Grow an audience", budget_usd=100,
    ))
    client = TestClient(app)
    response = client.post("/customer/account/register", json={
        "email": email, "password": "correct-horse-42",
        "project_id": str(preview.project_id), "customer_token": preview.customer_token,
    })
    assert response.status_code == 200
    return SimpleNamespace(
        client=client, owner=UUID(response.json()["account_id"]), store=get_runtime_store(),
        key=str(preview.project_id), path=f"/customer/workspace/{preview.project_id}",
        audit=f"/customer/workspace/{preview.project_id}/audience-audit",
    )


@pytest.fixture()
def case(monkeypatch):
    customer_account_service.reset()
    customer_funnel_service.reset()
    obj = _register("operator@example.com")
    obj.provider = Search()
    monkeypatch.setattr(get_settings(), "workspace_llm_cost_operator_account_id", obj.owner)
    monkeypatch.setattr(get_settings(), "workspace_llm_cost_project_id", uuid4())
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: None)
    monkeypatch.setattr(customer_funnel_service._broad_research, "_search_provider", obj.provider)
    return obj


def _generate(case):
    response = case.client.post(case.path + "/preview-research")
    assert response.status_code == 200, response.text
    assert response.json()["research_status"] == "FOUND"
    assert "web_measurements" not in response.text
    return case.store.get(CUSTOMER_PROJECT_NAMESPACE, case.key)


def test_operator_reads_retained_ranking_without_new_search_or_billing(case, monkeypatch):
    assert case.client.get(case.audit).json()["status"] == "NOT_GENERATED"
    workspace = case.client.get(case.path).json()
    assert workspace["audience_audit_available"] is True and workspace["llm_costs_available"] is False
    project = _generate(case)
    assert _generate(case) == project
    assert case.provider.count == 1
    assert "web_measurements" not in cleared_research_preview(project["preview"])
    ordinary = case.client.get(case.path)
    assert "generation_diagnostics" not in ordinary.text and "web_measurements" not in ordinary.text
    assert "example-web" not in ordinary.text

    def fail(*args, **kwargs):
        pytest.fail("GET must not generate, bill or write")

    monkeypatch.setattr("app.icp_service.get_llm_provider", fail)
    for method in ("put", "compare_and_swap", "put_if_absent", "delete"):
        monkeypatch.setattr(case.store, method, fail)
    response = case.client.get(case.audit)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    report = response.json()
    assert report["status"] == "READY"
    assert report["source"] == "NO_PROVIDER" and report["messages"] == []
    assert len(report["candidates"]) == report["generated_count"] == 12
    assert len(report["icps"]) == report["ranked_count"] == 11
    assert report["duration_ms"] >= 0 and report["calls"] == []
    assert report["preview"]["query"] and report["preview"]["duration_ms"] >= 0
    [web] = report["preview"]["calls"]
    assert web["model"] == "example-web" and web["duration_ms"] == 250
    assert web["web_search_calls"] == 1 and web["estimated_cost_usd"] is None
    for omitted in ("internal-response-id", "private_invitation", "customer_token", project["product_id"]):
        assert omitted not in response.text
    assert case.client.get(case.audit).json() == report and case.provider.count == 1


def test_historical_report_never_invents_original_prompt_candidates_timing_or_cost(case):
    project = _generate(case)
    key = project["product_id"]
    row = case.store.get(ICP_NAMESPACE, key)
    row.pop("generation_diagnostics")
    project["preview"].pop("web_measurements")
    case.store.put(CUSTOMER_PROJECT_NAMESPACE, case.key, project)
    case.store.put(ICP_NAMESPACE, key, row)
    template = case.client.get(case.audit).json()
    assert template["source"] == "LEGACY_TEMPLATE" and template["messages"] == []
    row["icps"][0]["rationale"] = ["Independent reasoning. token=mytestvalue founder@example.org"]
    case.store.put(ICP_NAMESPACE, key, row)
    response = case.client.get(case.audit)
    data = response.json()
    assert data["source"] == "UNKNOWN" and data["prompt_kind"] == "RECONSTRUCTED"
    assert [m["role"] for m in data["messages"]] == ["system", "user"]
    assert data["duration_ms"] is None and data["created_at"] is None
    assert not data["candidates"] and not data["calls"]
    assert data["preview"]["query"] and data["preview"]["duration_ms"] is None
    assert not data["preview"]["calls"]
    assert "mytestvalue" not in response.text and "founder@example.org" not in response.text
    assert case.provider.count == 1


def test_access_requires_live_grant_and_configured_operator(case, monkeypatch):
    assert TestClient(app).get(case.audit).status_code == 401
    other = _register("customer@example.com")
    assert other.client.get(case.audit).status_code == 403
    assert other.client.get(other.audit).status_code == 404
    assert other.client.get(other.path).json()["audience_audit_available"] is False
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), "workspace_llm_cost_project_id", None)
        assert case.client.get(case.audit).status_code == 404
        project = _generate(case)
        assert "generation_diagnostics" not in case.store.get(ICP_NAMESPACE, project["product_id"])
        assert "web_measurements" not in project["preview"]
    project["customer_token_hash"] = "changed"
    case.store.put(CUSTOMER_PROJECT_NAMESPACE, case.key, project)
    assert case.client.get(case.audit).status_code == 403


@pytest.mark.parametrize("failure", ["revision", "shared", "mismatched_product", "malformed"])
def test_inconsistent_data_never_returns_report(case, failure):
    project = _generate(case)
    key = project["product_id"]
    row = case.store.get(ICP_NAMESPACE, key)
    expected = "UNAVAILABLE"
    if failure == "revision":
        row["product_revision_id"] = "0" * 64
        expected = "STALE"
    elif failure == "shared":
        second = str(uuid4())
        case.store.put(CUSTOMER_PROJECT_NAMESPACE, second, {**project, "id": second})
    elif failure == "malformed":
        row["generation_diagnostics"]["source"] = "malformed"
    else:
        row["icps"][0]["product_id"] = str(uuid4())
    case.store.put(ICP_NAMESPACE, key, row)
    assert case.client.get(case.audit).json() == {"project_id": case.key, "status": expected}


def test_actual_model_and_preview_have_distinct_metrics_and_redacted_content(case, monkeypatch):
    from app.icp_agent import ICPEngine, ICPGeneration

    calls = []

    async def parse(*, messages, response_model):
        calls.append([message.response_input() for message in messages])
        log_openai_usage(
            SimpleNamespace(
                id="internal-model-response", model="example-model", service_tier="default",
                output=[], usage=SimpleNamespace(input_tokens=155, output_tokens=92),
            ),
            options={"model": "requested-model"}, duration_seconds=1.2,
        )
        candidates = ICPEngine(None)._fallback_generation({}).candidates
        candidates[0].description = "https://example.org/private/path"
        candidates[1].rationale = ["Growers interested in fruit. contact@private.example"]
        return ICPGeneration(candidates=candidates)

    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: SimpleNamespace(parse=parse))
    _generate(case)
    response = case.client.get(case.audit)
    data = response.json()
    assert data["status"] == "READY"
    assert data["source"] == "MODEL" and data["prompt_kind"] == "RECORDED"
    assert len(calls) == 1 and len(data["messages"]) == len(calls[0]) == 2
    assert "urban gardeners" in data["messages"][1]["content"]
    assert data["candidates"][0]["description"] == "[URL]"
    assert all(part not in response.text for part in ("private/path", "contact@", "internal-model-response"))
    assert data["calls"][0]["duration_ms"] == 1200 and data["calls"][0]["input_tokens"] == 155
    assert [row["model"] for row in data["calls"]] == ["example-model"]
    assert [row["model"] for row in data["preview"]["calls"]] == ["example-web"]
    assert data["preview"]["telegram_invite"] is True
    assert case.provider.count == 1


def _telegram_workspace(case, monkeypatch):
    from app.product_agent import ProductAnalysis
    from app.product_source import ProductSourceContext, ProductSourceType

    link = "https://t.me/orchard_example_bot"
    brief = "Для тех, кто выращивает яблоки в городе."

    async def source(_link):
        return ProductSourceContext(
            source_type=ProductSourceType.TELEGRAM, source_label="Telegram", link=link,
            title="Orchard", description=brief, text=brief,
            needs_founder_context=False, clarification_question=None,
        )

    async def parse(*args, **kwargs):
        return ProductAnalysis(
            name="Orchard", description=brief, product_type="Telegram bot",
            known_audience=["Urban gardeners"], problem_or_desire="Growing apples in a small space.",
            market="RU and EN", language="English", value_proposition="Practical advice on apple trees",
            use_cases=["Grow small trees"], customer_hypotheses=["Gardeners with balconies"],
            usp="Small garden guides",
        )

    monkeypatch.setattr("app.customer_product_card.read_public_product_source", source)
    monkeypatch.setattr("app.customer_product_card.get_llm_provider", lambda: SimpleNamespace(parse=parse))
    created = case.client.post("/customer/account/projects", json={
        "name": "Orchard_2", "project_type": "TELEGRAM_COMMUNITY", "reference_url": link,
        "brief": brief, "market": "Русские и англоговорящие", "goal": "Grow an audience", "budget_usd": 100,
    })
    assert created.status_code == 201
    key = created.json()["project_id"]
    product = f"/customer/account/projects/{key}/product"
    workspace = f"/customer/workspace/{key}"
    pending = case.client.get(product).json()["pending"]
    assert case.client.post(workspace + "/preview-research").status_code == 409
    assert case.provider.count == 0
    confirmed = case.client.post(product + "/confirm", json={
        "scan_id": pending["scan_id"], "name": pending["proposed"]["name"],
        "description": pending["proposed"]["description"],
    })
    assert confirmed.status_code == 200, confirmed.text
    return key, workspace, confirmed


def test_new_workspace_telegram_card_preview_and_revision_match(case, monkeypatch):
    key, workspace, confirmed = _telegram_workspace(case, monkeypatch)
    assert case.client.post(workspace + "/preview-research").json()["research_status"] == "FOUND"
    report = case.client.get(workspace + "/audience-audit").json()
    assert report["status"] == "READY"
    assert report["revision"] == confirmed.json()["product_revision_id"]
    assert report["preview"]["telegram_invite"] is False
    assert "site:t.me" in report["preview"]["query"] and "English" in report["preview"]["query"]
    assert len(report["preview"]["calls"]) == case.provider.count == 2
    first, second = report["preview"]["attempts"]
    assert (first["language"], second["language"]) == ("ru", "en")
    assert first["rank"] == 1 and first["results"][0]["reason"] == "invite"
    assert second["query"] == report["preview"]["query"]
    assert second["results"][0]["target"] == "@urban_gardeners/42"
    assert "private_invitation" not in str(report)
    snapshot = case.client.get(workspace)
    assert snapshot.json()["preview_product_revision_id"] == report["revision"]
    assert snapshot.json()["preview_stage"] == "IDLE"
    assert "web_measurements" not in snapshot.text and "urban_gardeners/42" not in str(first)
    assert case.client.get(case.audit).json()["status"] == "NOT_GENERATED"

    # Previously saved invitations remain readable without exposing the token or rerunning research.
    project = case.store.get(CUSTOMER_PROJECT_NAMESPACE, key)
    project["preview"]["free_opportunity"]["url"] = "https://t.me/+historical_secret"
    case.store.put(CUSTOMER_PROJECT_NAMESPACE, key, project)
    historical = case.client.get(workspace + "/audience-audit")
    assert historical.json()["preview"]["telegram_invite"] is True
    assert "historical_secret" not in historical.text
    assert case.provider.count == 2


def test_preview_empty_trace_survives_read_only_audit(case, monkeypatch):
    _, workspace, _ = _telegram_workspace(case, monkeypatch)
    queries = []

    async def empty(query, *, limit):
        queries.append(query.query)
        return []

    monkeypatch.setattr(case.provider, "search", empty)
    response = case.client.post(workspace + "/preview-research")
    assert response.json()["research_status"] == "NEEDS_MORE_RESEARCH"
    assert "attempts" not in response.text
    for _ in range(2):
        report = case.client.get(workspace + "/audience-audit").json()["preview"]
        assert [a["query"] for a in report["attempts"]] == queries
        assert [a["outcome"] for a in report["attempts"]] == ["empty"] * 6
    assert len(queries) == 6
    assert case.client.get(workspace + "/preview-status").json() == {"stage": "IDLE"}


def test_preview_status_and_duplicate_run_are_project_scoped(case):
    from app.preview_progress import preview_run

    status = case.path + "/preview-status"
    other = _register("somebody@example.com")
    with preview_run(case.store, UUID(case.key)) as run:
        response = case.client.get(status)
        assert response.headers["cache-control"] == "private, no-store"
        assert response.json()["stage"] == "AUDIENCE"
        assert set(response.json()) == {"stage", "started_at"}
        assert TestClient(app).get(status).status_code == 401
        assert other.client.get(status).status_code == 403
        assert other.client.get(other.path + "/preview-status").json() == {"stage": "IDLE"}
        run.searching()
        assert case.client.get(status).json()["stage"] == "SEARCH"
        assert case.client.get(case.path).json()["preview_stage"] == "SEARCH"
        duplicate = case.client.post(case.path + "/preview-research")
        assert duplicate.status_code == 409 and "PREVIEW_ALREADY_RUNNING" in duplicate.text
        assert case.provider.count == 0
    assert case.client.get(status).json() == {"stage": "IDLE"}


def test_cached_negative_decisions_stay_separate_from_new_attempts(case, monkeypatch):
    _, workspace, _ = _telegram_workspace(case, monkeypatch)
    queries = []

    async def reject(query, *, limit):
        queries.append(query.query)
        return [SearchHit(
            "Private", "https://t.me/+synthetic_private_marker", "Test", query.query, query.source_class,
        )] if len(queries) == 1 else []

    monkeypatch.setattr(case.provider, "search", reject)
    for _ in range(2):
        result = case.client.post(workspace + "/preview-research")
        assert result.json()["research_status"] == "NEEDS_MORE_RESEARCH"
    response = case.client.get(workspace + "/audience-audit")
    rows = response.json()["preview"]["attempts"]
    assert rows[0]["outcome"] == "cached_rejections" and rows[0]["cached"]
    assert rows[0]["results"][0]["reason"] == "invite"
    assert all(r["cached"] and r["outcome"] == "empty" for r in rows[1:6])
    assert "synthetic_private_marker" not in response.text
    assert len(queries) == len(set(queries)) == len(rows)
