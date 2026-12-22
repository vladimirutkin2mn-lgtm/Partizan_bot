from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import autonomous_growth_worker, autonomous_opportunity_refresh, openai_usage
from app import workspace_llm_attribution as attribution
from app.distribution_types import DistributionPlatform
from app.runtime_store import MemoryRuntimeStateStore

_active_scope = ContextVar("test_workspace_llm_scope", default=None)


@pytest.fixture
def pilot(monkeypatch):
    store = MemoryRuntimeStateStore()
    project_id, product_id = uuid4(), uuid4()
    store.put("customer_acquisition_projects", str(project_id), {
        "id": str(project_id), "product_id": str(product_id),
    })
    monkeypatch.setattr(attribution, "get_settings", lambda: SimpleNamespace(
        workspace_llm_cost_project_id=project_id,
        workspace_llm_cost_operator_account_id=uuid4(),
    ))

    @contextmanager
    def fake_cost_scope(project, product):
        token = _active_scope.set((project, product) if project is not None else None)
        try:
            yield
        finally:
            _active_scope.reset(token)

    monkeypatch.setattr(openai_usage, "workspace_llm_cost_context", fake_cost_scope)
    return store, project_id, product_id


@pytest.mark.parametrize("once, explicitly_targeted, observed", [
    (False, False, True), (True, False, False), (False, True, False),
])
def test_only_recurring_worker_attributes_real_provider_steps(
    pilot, monkeypatch, once, explicitly_targeted, observed,
):
    store, project_id, product_id = pilot
    store.ephemeral = False  # Fake durable store: this never calls a database.
    steps = {}

    def service(name):
        async def run_once(**kwargs):
            with attribution.scheduled_workspace_llm_cost_context(store, product_id):
                steps[name] = _active_scope.get()
            return SimpleNamespace(model_dump_json=lambda: "{}")
        return SimpleNamespace(run_once=run_once, store=store)

    monkeypatch.setattr(
        autonomous_growth_worker.customer_autopilot_service,
        "reconcile_safety_policy", lambda **kwargs: None,
    )
    worker = autonomous_growth_worker.AutonomousGrowthWorker(
        sweep_service=service("draft"),
        opportunity_refresh_service=service("discover"),
        autoresearch_execution_service=service("challenger_draft"),
        autoresearch_loop_service=service("hypothesis"),
    )
    worker.run(
        once=once, interval_seconds=300,
        product_id=product_id if explicitly_targeted else None,
        max_runs=1, emit=lambda _: None,
    )
    expected = (project_id, product_id) if observed else None
    assert steps == {
        "discover": expected, "draft": expected, "challenger_draft": expected, "hypothesis": None,
    }
    with attribution.scheduled_workspace_llm_cost_context(store, product_id):
        assert _active_scope.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_discovery_rounds_use_unique_pilot_binding(pilot, monkeypatch, shared):
    store, project_id, product_id = pilot
    other_project_id = uuid4()
    store.put("customer_acquisition_projects", str(other_project_id), {
        "id": str(other_project_id),
        "product_id": str(product_id if shared else uuid4()),
    })
    scopes = {}

    class AudienceService:
        async def discover(self, product, icps):
            scopes["initial"] = _active_scope.get()
            return SimpleNamespace(opportunity_count=1)

        async def discover_with_hints(self, product, icps, **kwargs):
            scopes["adaptive"] = _active_scope.get()
            return SimpleNamespace(opportunity_count=1)

    service = autonomous_opportunity_refresh.AutonomousOpportunityRefreshService(
        store=store, audience_service=AudienceService(),
    )
    monkeypatch.setattr(service, "_candidate_mandates", lambda _: [
        SimpleNamespace(product_id=product_id, allowed_platforms=[DistributionPlatform.TELEGRAM]),
    ])
    monkeypatch.setattr(service, "_project_id_for_product", lambda _: project_id)
    monkeypatch.setattr(service, "_adaptive_discovery_hints", lambda **_: ["same hint"])

    async def preflight(*args):
        assert _active_scope.get() is None
        return {}

    async def apply(_project_id, distribution, _preflight, *, mandate):
        assert mandate.product_id == product_id
        assert _active_scope.get() is None
        return distribution

    monkeypatch.setattr(service, "_preflight_live_comment_targets", preflight)
    monkeypatch.setattr(service, "_apply_comment_preflight_to_distribution", apply)
    monkeypatch.setattr(
        autonomous_opportunity_refresh.product_intake_service,
        "get_product", lambda pid: SimpleNamespace(id=pid),
    )
    monkeypatch.setattr(autonomous_opportunity_refresh.icp_service, "get", lambda _: [])
    monkeypatch.setattr(
        autonomous_opportunity_refresh.distribution_play_service,
        "generate", lambda *args, **kwargs: SimpleNamespace(play_count=1, ready_count=1),
    )
    with attribution.scheduled_workspace_llm_work(True):
        result = await service.run_once()
    assert result[0]["status"] == "REFRESHED"
    assert "telegram_channel_window" not in result[0]  # No explicit comment permission in this fixture.
    expected = None if shared else (project_id, product_id)
    assert scopes == {"initial": expected, "adaptive": expected}
