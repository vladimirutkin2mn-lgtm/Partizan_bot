import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.customer_channel_schemas import CustomerChannelPreferencesUpdateRequest
from app.customer_channels import CustomerChannelService
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_meta_oauth import CustomerMetaOAuthError, CustomerMetaOAuthService
from app.customer_schemas import CustomerMetaConnectionRequest
from app.growth_balance import GROWTH_BALANCE_RAIL_NAMESPACE
from app.growth_balance_execution_safety import customer_growth_balance_execution_readiness
from app.main import app
from app.meta_direct_billing import (
    META_DIRECT_BILLING_EXECUTION_BLOCKER,
    META_DIRECT_BILLING_NAMESPACE,
    HttpxManagedMetaAccountClient,
    MetaAccountProbe,
    MetaAccountProbeError,
    MetaDirectBillingService,
    MetaDirectBillingVerificationRequest,
)
from app.meta_marketing_api import HttpxMetaMarketingApiClient, MetaMarketingApiError
from app.paid_provider_connections import (
    MetaAccountMode,
    PaidProviderConnectionCreateRequest,
    PaidProviderConnectionService,
    PaidProviderConnectionStatus,
    PaidProviderConnectionView,
    paid_provider_connection_service,
)
from app.runtime_store import MemoryRuntimeStateStore


class ProbeClient:
    def __init__(self):
        self.result = MetaAccountProbe(
            account_id="123",
            active=True,
            can_advertise=True,
            currency="USD",
            country="US",
            payment_method_present=True,
            page_access=True,
            instagram_access=True,
        )
        self.fail = False
        self.calls = 0

    def probe(self, connection, token):
        self.calls += 1
        assert connection.ad_account_id == "123"
        if self.fail:
            raise MetaAccountProbeError("Provider error containing a sensitive payload")
        return self.result


@pytest.fixture
def setup():
    store = MemoryRuntimeStateStore()
    product_id = uuid4()
    payload = PaidProviderConnectionCreateRequest(
        account_mode=MetaAccountMode.PARTIZAN_MANAGED,
        ad_account_id="act_123",
        page_id="456",
        instagram_actor_id="789",
        access_token_env="META_MANAGED_TEST_TOKEN",
        api_version="v99.0",
        country_codes=["US"],
    )
    connections = PaidProviderConnectionService(store)
    connection = connections.upsert_meta(product_id, payload)
    client = ProbeClient()
    clock = [datetime(2026, 11, 8, 12, tzinfo=UTC)]
    token = ["synthetic-secret"]
    service = MetaDirectBillingService(
        store,
        client=client,
        secret_resolver=SimpleNamespace(resolve=lambda _: token[0]),
        now=lambda: clock[0],
    )
    return SimpleNamespace(
        store=store,
        product_id=product_id,
        payload=payload,
        connection=connection,
        client=client,
        service=service,
        clock=clock,
        token=token,
        connections=connections,
    )


def confirmation():
    return MetaDirectBillingVerificationRequest(
        payment_setup_confirmed=True,
        confirmation_source="META_BILLING_UI",
    )


def test_verified_payment_setup_does_not_create_issuing_or_enable_execution(setup):
    assert setup.service.view(setup.product_id).status == "NEEDS_VERIFICATION"
    result = setup.service.verify(setup.product_id, confirmation())
    assert result.payment_setup_ready is True
    assert result.status == "VERIFIED"
    assert result.execution_ready is False
    assert result.account_currency == "USD"
    assert result.account_country == "US"
    assert setup.store.list_namespace(GROWTH_BALANCE_RAIL_NAMESPACE) == []
    assert "synthetic-secret" not in json.dumps(setup.store.list_namespace(META_DIRECT_BILLING_NAMESPACE))
    assert "access_token" not in result.model_dump_json()


@pytest.mark.parametrize(
    "change",
    [
        {"account_id": "other"},
        {"active": False},
        {"can_advertise": False},
        {"currency": "EUR"},
        {"country": ""},
        {"page_access": False},
        {"instagram_access": False},
        {"payment_method_present": False},
    ],
)
def test_operator_confirmation_cannot_override_failed_meta_probe(setup, change):
    setup.client.result = replace(setup.client.result, **change)
    result = setup.service.verify(setup.product_id, confirmation())
    assert result.status == "BLOCKED"
    assert result.blocker
    assert result.payment_setup_ready is False
    assert result.execution_ready is False


def test_failed_refresh_revokes_previous_positive_setup_without_exposing_provider_error(setup):
    setup.service.verify(setup.product_id, confirmation())
    setup.client.fail = True
    result = setup.service.verify(setup.product_id, confirmation())
    assert result.payment_setup_ready is False
    assert "sensitive" not in result.model_dump_json()
    assert setup.service.view(setup.product_id).status == "BLOCKED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("ad_account_id", "999"),
        ("page_id", "888"),
        ("instagram_actor_id", "777"),
        ("api_version", "v98.0"),
        ("access_token_env", "META_OTHER_TEST_TOKEN"),
    ],
)
def test_rebinding_invalidates_previous_verification(setup, field, value):
    setup.service.verify(setup.product_id, confirmation())
    setup.connections.upsert_meta(setup.product_id, setup.payload.model_copy(update={field: value}))
    assert setup.service.view(setup.product_id).payment_setup_ready is False


def test_token_rotation_expiry_and_pause_invalidate_setup(setup):
    setup.service.verify(setup.product_id, confirmation())
    setup.token[0] = "rotated-secret"
    assert setup.service.view(setup.product_id).status == "NEEDS_VERIFICATION"
    setup.service.verify(setup.product_id, confirmation())
    setup.clock[0] += timedelta(hours=24)
    assert setup.service.view(setup.product_id).status == "STALE"
    setup.connections.upsert_meta(
        setup.product_id,
        setup.payload.model_copy(update={"status": PaidProviderConnectionStatus.PAUSED}),
    )
    assert setup.service.view(setup.product_id).payment_setup_ready is False


def test_existing_connections_default_to_customer_owned_and_cannot_be_direct_verified(setup):
    old = setup.connection.model_dump()
    old.pop("account_mode")
    assert PaidProviderConnectionView.model_validate(old).account_mode == MetaAccountMode.CUSTOMER_OWNED
    setup.connections.upsert_meta(
        setup.product_id,
        setup.payload.model_copy(update={"account_mode": MetaAccountMode.CUSTOMER_OWNED}),
    )
    with pytest.raises(ValueError, match="Partizan-managed"):
        setup.service.verify(setup.product_id, confirmation())


@pytest.mark.parametrize("extra", [{"card_number": "never-store-this"}, {"payment_setup_ready": True}])
def test_verification_payload_rejects_card_details_and_caller_supplied_readiness(extra):
    with pytest.raises(ValidationError):
        MetaDirectBillingVerificationRequest(**confirmation().model_dump(), **extra)


@pytest.mark.parametrize("customer_bound", [False, True])
def test_managed_activation_stays_blocked_even_with_a_ready_legacy_settlement(setup, customer_bound):
    if customer_bound:
        project_id = uuid4()
        setup.store.put(
            CUSTOMER_PROJECT_NAMESPACE,
            str(project_id),
            {
                "id": str(project_id),
                "product_id": str(setup.product_id),
            },
        )
    result = customer_growth_balance_execution_readiness(
        setup.store,
        setup.product_id,
        settlement=SimpleNamespace(readiness=lambda _: (True, "READY")),
    )
    assert result == (False, META_DIRECT_BILLING_EXECUTION_BLOCKER, None)


def test_managed_http_activation_and_resume_are_blocked_but_pause_remains_available(setup, monkeypatch):
    calls = []
    monkeypatch.setattr(httpx, "post", lambda *a, **k: calls.append(k) or httpx.Response(200, json={}))
    client = HttpxMetaMarketingApiClient()
    with pytest.raises(MetaMarketingApiError, match=META_DIRECT_BILLING_EXECUTION_BLOCKER):
        client.set_status(
            connection=setup.connection, access_token="secret", object_id="cmp", status="ACTIVE"
        )
    assert calls == []
    client.set_status(connection=setup.connection, access_token="secret", object_id="cmp", status="PAUSED")
    assert [call["data"]["status"] for call in calls] == ["PAUSED"]


def test_managed_resume_is_blocked_before_any_injected_provider_client_call(setup, monkeypatch):
    from app.customer_paid_campaign_lifecycle import MetaCustomerPaidProviderController
    from app.paid_control_resume_boundary import paid_control_resume_scope

    class NoProviderCalls:
        def get_campaign_state(self, **kwargs):
            raise AssertionError("Managed resume must stop before reaching the provider")

        def set_status(self, **kwargs):
            raise AssertionError("Managed resume must not activate the provider")

    controller = MetaCustomerPaidProviderController(
        setup.store,
        client=NoProviderCalls(),
        connection_service=setup.connections,
    )
    snapshot = SimpleNamespace(
        product_id=setup.product_id,
        pause_state="CONFIRMED",
        pause_reason="CUSTOMER_PAUSED",
        requires_reconciliation=False,
        budget_guardrail_triggered=False,
    )
    monkeypatch.setattr(controller, "get", lambda _: snapshot)
    action_id = uuid4()
    with (
        paid_control_resume_scope(action_id),
        pytest.raises(
            ValueError,
            match=META_DIRECT_BILLING_EXECUTION_BLOCKER,
        ),
    ):
        controller.resume_customer_pause(action_id, expected_reason="CUSTOMER_PAUSED")


def test_http_probe_reads_exact_assets_paginates_and_does_not_return_billing_details(setup, monkeypatch):
    calls = []

    def get(url, *, params, headers, timeout):
        calls.append((url, params, headers))
        assert timeout == 20
        assert headers == {"Authorization": "Bearer synthetic-secret"}
        if url.endswith("/act_123"):
            return httpx.Response(
                200,
                json={
                    "account_id": "123",
                    "account_status": 1,
                    "currency": "USD",
                    "business_country_code": "US",
                    "user_tasks": ["ADVERTISE"],
                    "funding_source": "private-id",
                    "funding_source_details": {"sensitive": "must-not-persist"},
                },
            )
        if url.endswith("/promote_pages"):
            if "after" not in params:
                return httpx.Response(
                    200,
                    json={
                        "data": [{"id": "other-page"}],
                        "paging": {
                            "next": "https://untrusted.example/with-token",
                            "cursors": {"after": "next"},
                        },
                    },
                )
            return httpx.Response(200, json={"data": [{"id": "456"}]})
        assert url.endswith("/instagram_accounts")
        return httpx.Response(200, json={"data": [{"id": "789"}]})

    monkeypatch.setattr(httpx, "get", get)
    setup.service._client = HttpxManagedMetaAccountClient()
    result = setup.service.verify(setup.product_id, confirmation())
    assert result.payment_setup_ready is True
    assert len(calls) == 4
    assert all(url.startswith("https://graph.facebook.com/v99.0/") for url, _, _ in calls)
    stored = json.dumps(setup.store.list_namespace(META_DIRECT_BILLING_NAMESPACE))
    assert "private-id" not in stored and "must-not-persist" not in stored


def test_http_probe_failure_is_sanitized(setup, monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(403, json={"error": "private-token"}))
    setup.service._client = HttpxManagedMetaAccountClient()
    result = setup.service.verify(setup.product_id, confirmation())
    assert result.status == "BLOCKED"
    assert "private-token" not in result.model_dump_json()


@pytest.mark.parametrize(
    "field,value",
    [
        ("account_status", True),
        ("user_tasks", [{"not": "a task"}]),
        ("funding_source", {"not": "an id"}),
        ("funding_source", True),
    ],
)
def test_malformed_account_metadata_cannot_verify_setup(setup, monkeypatch, field, value):
    account = {
        "account_id": "123",
        "account_status": 1,
        "currency": "USD",
        "business_country_code": "US",
        "user_tasks": ["ADVERTISE"],
        "funding_source": "source-id",
    }
    account[field] = value

    def get(url, **kwargs):
        if url.endswith("/act_123"):
            return httpx.Response(200, json=account)
        return httpx.Response(200, json={"data": [{"id": "456"}, {"id": "789"}]})

    monkeypatch.setattr(httpx, "get", get)
    setup.service._client = HttpxManagedMetaAccountClient()
    assert setup.service.verify(setup.product_id, confirmation()).payment_setup_ready is False


def test_customer_channel_uses_partizan_setup_without_customer_oauth_or_issuing(setup, monkeypatch):
    project_id = uuid4()
    project = {"id": str(project_id), "product_id": str(setup.product_id)}
    setup.store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), project)
    monkeypatch.setattr(customer_funnel_service, "get_project_payload", lambda *args: dict(project))
    channels = CustomerChannelService(setup.store, settings=Settings(meta_oauth_public_ready=False))
    channels._direct_billing = setup.service
    setup.service.verify(setup.product_id, confirmation())
    row = next(row for row in channels.list(project_id, "test-token") if row.platform == "INSTAGRAM")
    assert row.meta_account_mode == MetaAccountMode.PARTIZAN_MANAGED
    assert row.meta_payment_setup_ready is True
    assert row.execution_ready is False
    assert "being prepared" in row.execution_blocker
    assert "connect Meta" not in row.execution_blocker
    assert "META_MANAGED_TEST_TOKEN" not in row.model_dump_json()
    with pytest.raises(ValueError, match="being prepared"):
        channels.update(
            project_id,
            "test-token",
            CustomerChannelPreferencesUpdateRequest(
                channels=[{"platform": "INSTAGRAM", "mode": "AUTO"}],
            ),
        )


def test_customer_oauth_cannot_replace_an_operator_managed_binding(setup, monkeypatch):
    project = {"product_id": str(setup.product_id)}
    monkeypatch.setattr(customer_funnel_service, "get_project_payload", lambda *args: project)
    monkeypatch.setattr(paid_provider_connection_service, "get_meta", lambda _: setup.connection)
    with pytest.raises(CustomerMetaOAuthError, match="Partizan manages"):
        CustomerMetaOAuthService(store=setup.store).connect(
            uuid4(),
            "customer-token",
            CustomerMetaConnectionRequest(
                ad_account_id="other-account",
                page_id="other-page",
                country_codes=["US"],
            ),
        )


def test_staged_customer_connection_cannot_replace_operator_managed_account(setup, monkeypatch):
    from app import customer_autopilot

    monkeypatch.setattr(customer_autopilot, "paid_provider_connection_service", setup.connections)
    project = {customer_autopilot.STAGED_META_CONNECTION_KEY: {"ad_account_id": "old-customer-account"}}
    result = customer_autopilot.customer_autopilot_service._materialize_staged_meta(project, setup.product_id)
    assert result.account_mode == MetaAccountMode.PARTIZAN_MANAGED
    assert result.ad_account_id == "123"


@pytest.mark.parametrize("existing_customer_connection", [False, True])
def test_concurrent_operator_assignment_wins_over_customer_oauth(setup, existing_customer_connection):
    class RacingStore(MemoryRuntimeStateStore):
        before_write = None

        def _run_hook(self):
            hook, self.before_write = self.before_write, None
            if hook:
                hook()

        def put_if_absent(self, *args):
            self._run_hook()
            return super().put_if_absent(*args)

        def compare_and_swap(self, *args):
            self._run_hook()
            return super().compare_and_swap(*args)

    store = RacingStore()
    connections = PaidProviderConnectionService(store)
    customer = setup.payload.model_copy(update={"account_mode": MetaAccountMode.CUSTOMER_OWNED})
    if existing_customer_connection:
        connections.upsert_meta(setup.product_id, customer)
    store.before_write = lambda: connections.upsert_meta(setup.product_id, setup.payload)
    with pytest.raises(ValueError, match="setup changed"):
        connections.upsert_customer_meta(setup.product_id, customer)
    assert connections.get_meta(setup.product_id).account_mode == MetaAccountMode.PARTIZAN_MANAGED


def test_direct_billing_routes_require_operator_and_only_return_sanitized_setup(setup, monkeypatch):
    from app import paid_provider_routes

    settings = Settings(operator_auth_required=True, operator_api_key="test-operator")
    app.dependency_overrides[get_settings] = lambda: settings
    monkeypatch.setattr(paid_provider_routes.product_intake_service, "get_product", lambda _: object())
    monkeypatch.setattr(paid_provider_routes, "MetaDirectBillingService", lambda: setup.service)
    path = f"/v1/products/{setup.product_id}/paid-provider-connections/meta/direct-billing"
    try:
        with TestClient(app) as client:
            assert client.get(path).status_code == 401
            assert client.post(path + "/verify", json=confirmation().model_dump()).status_code == 401
            response = client.post(
                path + "/verify",
                json=confirmation().model_dump(),
                headers={
                    "X-Partizan-Operator-Key": "test-operator",
                },
            )
            assert response.status_code == 200
            assert response.json()["payment_setup_ready"] is True
            assert response.json()["execution_ready"] is False
            assert "synthetic-secret" not in response.text
    finally:
        app.dependency_overrides.clear()
