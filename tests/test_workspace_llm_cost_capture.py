import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from app.config import Settings
from app.openai_usage import log_openai_usage, openai_usage_context, workspace_llm_cost_context
from app.runtime_store import MemoryRuntimeStateStore
from app.workspace_llm_costs import workspace_llm_costs


def _capture_fixture(monkeypatch):
    project_id, product_id, owner = uuid4(), uuid4(), uuid4()
    settings = Settings(
        _env_file=None,
        workspace_llm_cost_project_id=project_id,
        workspace_llm_cost_operator_account_id=owner,
    )
    store = MemoryRuntimeStateStore()
    store.put("customer_acquisition_projects", str(project_id), {
        "product_id": str(product_id),
        "customer_account_id": str(owner),
    })
    monkeypatch.setattr("app.openai_usage.get_settings", lambda: settings)
    monkeypatch.setattr("app.runtime_store.get_runtime_store", lambda: store)
    response = SimpleNamespace(
        id="synthetic-response",
        model="actual-model",
        service_tier="default",
        created_at=1_795_992_300,
        usage=SimpleNamespace(input_tokens=500, output_tokens=100),
        output=[SimpleNamespace(type="web_search_call")],
    )
    return project_id, product_id, response


def _log(response):
    log_openai_usage(response, options={"model": "requested-alias"}, duration_seconds=0.1)


def test_workspace_capture_is_explicit_scoped_and_preserves_other_usage_collectors(monkeypatch):
    project_id, product_id, response = _capture_fixture(monkeypatch)
    recorded, diagnostic = [], []
    monkeypatch.setattr(
        "app.workspace_llm_costs.record_openai_response",
        lambda pid, payload, **_: recorded.append((pid, payload)),
    )
    with openai_usage_context("discovery_trace", product_id, collector=diagnostic):
        _log(response)  # Product ID alone is not authorization to attribute the run.
    with workspace_llm_cost_context(project_id, product_id):
        with openai_usage_context("audience_discovery", uuid4()):
            _log(response)  # Conflict with the workflow's project/product.
        with workspace_llm_cost_context(uuid4(), product_id):
            _log(response)  # A nested non-pilot scope must not inherit the pilot.
        with openai_usage_context("audience_discovery", product_id):
            _log(response)
    _log(response)

    assert len(diagnostic) == len(recorded) == 1
    assert "response_model" not in diagnostic[0]
    saved_project, saved = recorded[0]
    assert saved_project == project_id
    assert saved["response_model"] == "actual-model"
    assert saved["model"] == "requested-alias"
    assert saved["service_tier"] == "default"
    assert saved["provider_created_at"] == response.created_at
    assert saved["web_search_calls"] == 1


def test_workspace_capture_is_best_effort_and_only_tracks_the_configured_owner(monkeypatch):
    project_id, product_id, response = _capture_fixture(monkeypatch)
    attempts = []

    def unavailable(pid, payload, **_kwargs):
        attempts.append((pid, payload["response_id"]))
        raise OSError("ledger is unavailable")

    monkeypatch.setattr("app.workspace_llm_costs.record_openai_response", unavailable)
    with workspace_llm_cost_context(project_id, product_id):
        _log(response)

    from app.runtime_store import get_runtime_store

    get_runtime_store().put("customer_acquisition_projects", str(project_id), {
        "product_id": str(product_id),
        "customer_account_id": str(uuid4()),
    })
    with workspace_llm_cost_context(project_id, product_id):
        _log(response)
    assert attempts == [(project_id, response.id)]


def test_attributed_response_flows_into_the_daily_estimate_once(monkeypatch):
    project_id, product_id, response = _capture_fixture(monkeypatch)
    from app.openai_usage import get_settings
    from app.runtime_store import get_runtime_store

    store = get_runtime_store()
    monkeypatch.setattr("app.workspace_llm_costs.get_runtime_store", lambda: store)
    get_settings().workspace_llm_cost_tariffs_json = json.dumps({
        "version": "synthetic",
        "models": {"actual-model": {"default": {
            "input_per_million": "2",
            "cached_input_per_million": "1",
            "output_per_million": "8",
            "web_search_per_call": "0.01",
            "max_input_tokens": 272000,
        }}},
    })
    response.created_at = int(datetime.now(UTC).timestamp())
    response.usage.input_tokens_details = SimpleNamespace(cached_tokens=100)
    with workspace_llm_cost_context(project_id, product_id):
        with openai_usage_context("telegram_paid_discovery", product_id):
            _log(response)
            _log(response)
    week = workspace_llm_costs(project_id, store=store).periods["7"]
    assert week.request_count == week.priced_request_count == 1
    assert week.estimated_cost_usd == 0.0117
    assert week.daily[-1].by_task[0].task == "DISCOVERY"
