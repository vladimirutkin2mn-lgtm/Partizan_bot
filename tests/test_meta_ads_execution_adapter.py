import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.audience_intelligence_service import audience_intelligence_service
from app.config import get_settings
from app.creative_execution_adapters import MetaCreativeAdsExecutionAdapter
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.distribution_analytics_service import distribution_analytics_service
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_event_ingestion import DISTRIBUTION_EVENT_KEY_HEADER, distribution_event_key_service
from app.distribution_execution_schemas import DistributionActionExecutionRequest
from app.distribution_execution_service import distribution_execution_service
from app.distribution_play_service import distribution_play_service
from app.execution_adapters import (
    AdapterExecutionOutcome,
    DistributionAdapterExecuteRequest,
    DistributionExecutionAdapterService,
    ExecutionAdapterRegistry,
    MetaAdsExecutionAdapter,
    distribution_execution_adapter_service,
)
from app.growth_balance import GROWTH_BALANCE_TOPUP_NAMESPACE, growth_balance_service
from app.icp_service import icp_service
from app.main import app
from app.meta_ad_preview import ensure_meta_ad_preview, get_meta_ad_preview
from app.meta_budget import MetaBudgetService
from app.meta_campaign_delivery import META_PLACEMENT_KEY, MetaPlacement
from app.meta_direct_billing import META_DIRECT_BILLING_NAMESPACE, MetaDirectBillingService
from app.meta_marketing_api import HttpxMetaMarketingApiClient, MetaMarketingApiClient, MetaMarketingApiError
from app.paid_campaign import paid_campaign_spec_service
from app.paid_provider_connections import (
    MetaAccountMode,
    PaidProviderConnectionCreateRequest,
    paid_provider_connection_service,
)
from app.product_intake import product_intake_service
from app.runtime_store import get_runtime_store

client = TestClient(app)


class FakeSecretResolver:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def resolve(self, name: str) -> str | None:
        assert name == "META_TEST_TOKEN"
        return self.value


class FakeMetaClient:
    def __init__(self, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.calls: list[tuple[str, dict]] = []

    def _record(self, step: str, kwargs: dict, identifier: str) -> str:
        self.calls.append((step, kwargs))
        if self.fail_at == step:
            raise MetaMarketingApiError(f"provider failed at {step}")
        return identifier

    def create_campaign(self, **kwargs) -> str:
        return self._record("campaign", kwargs, "cmp_123")

    def create_ad_set(self, **kwargs) -> str:
        return self._record("adset", kwargs, "set_123")

    def verify_staged_ad_set(self, **kwargs) -> None:
        self._record("verify_adset", kwargs, "set_123")

    def create_ad_creative(self, **kwargs) -> str:
        return self._record("creative", kwargs, "creative_123")

    def create_ad(self, **kwargs) -> str:
        return self._record("ad", kwargs, "ad_123")


@pytest.fixture(autouse=True)
def reset_state() -> None:
    customer_funnel_service.reset()
    growth_balance_service.reset()
    product_intake_service.reset()
    icp_service.reset()
    audience_intelligence_service.reset()
    distribution_play_service.reset()
    distribution_control_plane_service.reset()
    distribution_execution_service.reset()
    distribution_analytics_service.reset()
    distribution_execution_adapter_service.reset()
    paid_campaign_spec_service.reset()
    paid_provider_connection_service.reset()


def _product() -> str:
    response = client.post(
        "/v1/products",
        json={
            "brief": (
                "Product: Oracle\n"
                "Description: AI entertainment product with personalized relationship readings.\n"
                "Problem: People want clarity when relationships feel uncertain.\n"
                "Value proposition: Personalized readings available on demand.\n"
                "Market: US\n"
                "Language: English\n"
                "Budget: 200\n"
                "Max CAC: 5\n"
                "Goal: Acquire 100 paid users"
            )
        },
    )
    product_id = response.json()["product"]["id"]
    assert client.post(f"/v1/products/{product_id}/confirm").status_code == 200
    assert client.post(f"/v1/products/{product_id}/icps/generate").status_code == 200
    assert client.post(f"/v1/products/{product_id}/distribution/discover").status_code == 200
    return product_id


def _approved_instagram_paid_action(
    product_id: str, *, destination: str | None = "https://example.com/oracle",
) -> str:
    plays = client.post(f"/v1/products/{product_id}/distribution-plays/generate")
    assert plays.status_code == 200
    play = next(
        item for item in plays.json()["plays"] if item["tactic_id"] == "instagram_ads"
    )
    prepared = client.post(
        f"/v1/products/{product_id}/distribution-plays/{play['id']}/actions/prepare",
        json={"destination_url": destination} if destination else {},
    )
    assert prepared.status_code == 200
    action_id = prepared.json()["action"]["id"]
    approved = client.post(f"/v1/distribution-actions/{action_id}/approve")
    assert approved.status_code == 200
    return action_id


def _connect_meta(product_id: str) -> None:
    paid_provider_connection_service.upsert_meta(
        UUID(product_id),
        PaidProviderConnectionCreateRequest(
            ad_account_id="act_123456789",
            page_id="page_123",
            instagram_actor_id="ig_123",
            access_token_env="META_TEST_TOKEN",
            api_version="v99.0",
            country_codes=["US"],
            default_image_url="https://cdn.example.com/oracle-ad.jpg",
            budget_minor_unit_factor=100,
            test_days=5,
        ),
    )


def _service(
    fake_client: MetaMarketingApiClient, secret: str | None, *, adapter_type=MetaAdsExecutionAdapter,
) -> DistributionExecutionAdapterService:
    adapter = adapter_type(
        client=fake_client,
        secret_resolver=FakeSecretResolver(secret),
        connection_service=paid_provider_connection_service,
        spec_service=paid_campaign_spec_service,
    )
    return DistributionExecutionAdapterService(
        registry=ExecutionAdapterRegistry([adapter]),
        store=get_runtime_store(),
    )


def test_meta_provider_creates_paused_stack_and_keeps_experiment_approved() -> None:
    product_id = _product()
    action_id = _approved_instagram_paid_action(product_id)
    _connect_meta(product_id)
    fake = FakeMetaClient()
    service = _service(fake, "top-secret-token")

    result = service.execute(
        UUID(action_id),
        DistributionAdapterExecuteRequest(),
    )

    assert result.receipt.outcome == AdapterExecutionOutcome.STAGED
    assert result.plan.action.status.value == "APPROVED"
    assert result.plan.experiment.status.value == "APPROVED"
    assert [step for step, _ in fake.calls] == ["campaign", "adset", "creative", "ad"]
    assert result.receipt.metadata["provider_ids"] == {
        "campaign_id": "cmp_123",
        "ad_set_id": "set_123",
        "creative_id": "creative_123",
        "ad_id": "ad_123",
    }
    assert result.receipt.metadata["spend_started"] is False
    assert result.receipt.metadata["all_spend_objects_status"] == "PAUSED"
    assert "top-secret-token" not in result.receipt.model_dump_json()

    repeated = service.execute(
        UUID(action_id),
        DistributionAdapterExecuteRequest(retry=True),
    )
    assert repeated.receipt.outcome == AdapterExecutionOutcome.STAGED
    assert len(fake.calls) == 4


def test_meta_provider_is_unavailable_without_connection_or_secret() -> None:
    product_id = _product()
    action_id = _approved_instagram_paid_action(product_id)
    fake = FakeMetaClient()

    without_connection = _service(fake, "top-secret-token").execute(
        UUID(action_id),
        DistributionAdapterExecuteRequest(),
    )
    assert without_connection.receipt.outcome == AdapterExecutionOutcome.UNAVAILABLE
    assert not fake.calls

    get_runtime_store().clear_namespace("distribution_execution_adapter_receipt")
    _connect_meta(product_id)
    without_secret = _service(fake, None).execute(
        UUID(action_id),
        DistributionAdapterExecuteRequest(),
    )
    assert without_secret.receipt.outcome == AdapterExecutionOutcome.UNAVAILABLE
    assert not fake.calls


def test_partial_meta_failure_preserves_ids_and_blocks_blind_retry() -> None:
    product_id = _product()
    action_id = _approved_instagram_paid_action(product_id)
    _connect_meta(product_id)
    fake = FakeMetaClient(fail_at="creative")
    service = _service(fake, "top-secret-token")

    result = service.execute(
        UUID(action_id),
        DistributionAdapterExecuteRequest(),
    )

    assert result.receipt.outcome == AdapterExecutionOutcome.FAILED
    assert result.plan.action.status.value == "APPROVED"
    assert result.plan.experiment.status.value == "APPROVED"
    assert result.receipt.requires_operator_confirmation is True
    assert result.receipt.metadata["partial_provider_ids"] == {
        "campaign_id": "cmp_123",
        "ad_set_id": "set_123",
    }
    assert result.receipt.metadata["spend_started"] is False

    with pytest.raises(ValueError, match="reconcile"):
        service.execute(
            UUID(action_id),
            DistributionAdapterExecuteRequest(retry=True),
        )


def _managed_action(placement=MetaPlacement.BOTH, *, instagram_identity=True, preview_link=None):
    product_id = _product()
    _connect_meta(product_id)
    old = paid_provider_connection_service.get_meta(UUID(product_id))
    payload = PaidProviderConnectionCreateRequest(
        **{**old.model_dump(exclude={"product_id", "provider", "status"}),
           "account_mode": MetaAccountMode.PARTIZAN_MANAGED,
           "instagram_actor_id": old.instagram_actor_id if instagram_identity else None},
    )
    connection = paid_provider_connection_service.upsert_meta(UUID(product_id), payload)
    store = get_runtime_store()
    project = uuid4()
    row = {"id": str(project), "product_id": product_id, META_PLACEMENT_KEY: placement}
    if preview_link:
        row.update({"product_link": preview_link, "meta_ad_preview_enabled": True})
        ensure_meta_ad_preview(row)
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), row)
    destination = None if preview_link else "https://example.com/oracle"
    action_id = UUID(_approved_instagram_paid_action(product_id, destination=destination))
    store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, "synthetic-checkout", {
        "project_id": str(project), "amount_cents": 110_000, "state": "PAID",
    })
    store.put(META_DIRECT_BILLING_NAMESPACE, product_id, {
        "fingerprint": MetaDirectBillingService._fingerprint(connection, "top-secret-token"),
        "checked_at": datetime.now(UTC).isoformat(), "blocker": None,
        "confirmation_source": "META_BILLING_UI", "currency": "USD", "country": "US",
    })
    budgets = MetaBudgetService(store)
    budgets.allocate_treasury(
        connection.ad_account_id, reference="synthetic-pool", amount_usd=1000,
        evidence_ref="synthetic-allocation", verified_until=datetime.now(UTC) + timedelta(hours=24),
    )
    return action_id, project, budgets


def test_managed_staging_reserves_before_provider_and_sends_fixed_lifetime_limit():
    action, project, budgets = _managed_action()
    store = get_runtime_store()
    project_payload = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project))
    project_payload[META_PLACEMENT_KEY] = MetaPlacement.FACEBOOK
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project), project_payload)
    fake = FakeMetaClient()
    result = _service(fake, "top-secret-token").execute(action, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.STAGED
    budget = budgets.get(action)
    assert budget["state"] == "STAGED"
    assert budget["campaign_id"] == "cmp_123"
    assert fake.calls[0][1]["spend_cap_minor_units"] == budget["media_cap_cents"]
    assert fake.calls[1][1]["lifetime_budget_minor_units"] == budget["media_cap_cents"]
    assert fake.calls[1][1]["end_time"] == budget["end_time"]
    assert fake.calls[1][1]["placement"] == MetaPlacement.BOTH
    assert fake.calls[2][0] == "verify_adset"
    assert result.receipt.metadata["meta_delivery"] == {
        "placement": "BOTH", "objective": "OUTCOME_TRAFFIC",
        "optimization_goal": "LINK_CLICKS", "measurement_event": "SIGNUP",
    }
    assert paid_campaign_spec_service.get(action).optimization_event == "LINK_CLICKS"
    assert "daily_budget_minor_units" not in result.receipt.metadata
    assert growth_balance_service.summary(project, 0).reserved_usd > 0


def test_managed_failed_creation_preserves_reserve_and_campaign_identity():
    action, project, budgets = _managed_action()
    fake = FakeMetaClient(fail_at="adset")
    result = _service(fake, "top-secret-token").execute(action, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.FAILED
    assert budgets.get(action)["state"] == "UNKNOWN"
    assert budgets.get(action)["campaign_id"] == "cmp_123"
    assert growth_balance_service.summary(project, 0).reserved_usd > 0


def test_managed_insufficient_funds_stops_before_any_provider_mutation():
    action, _, _ = _managed_action()
    get_runtime_store().clear_namespace(GROWTH_BALANCE_TOPUP_NAMESPACE)
    fake = FakeMetaClient()
    result = _service(fake, "top-secret-token").execute(action, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.UNAVAILABLE
    assert fake.calls == []


@pytest.mark.parametrize(
    ("placement", "platforms"),
    [(MetaPlacement.FACEBOOK, ["facebook"]), (MetaPlacement.INSTAGRAM, ["instagram"]),
     (MetaPlacement.BOTH, ["facebook", "instagram"])],
)
def test_managed_http_payload_has_campaign_cap_lifetime_budget_and_end(monkeypatch, placement, platforms):
    # Use a normal validated connection, then select the managed mode.
    product = uuid4()
    _connect_meta(str(product))
    connection = paid_provider_connection_service.get_meta(product).model_copy(
        update={"account_mode": MetaAccountMode.PARTIZAN_MANAGED},
    )
    api = HttpxMetaMarketingApiClient()
    calls = []
    monkeypatch.setattr(api, "_post_id", lambda **kwargs: calls.append(kwargs) or "id")
    end = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    api.create_campaign(
        connection=connection, access_token="synthetic", name="cap", spend_cap_minor_units=10000,
    )
    api.create_ad_set(connection=connection, access_token="synthetic", campaign_id="id", name="set",
                      daily_budget_minor_units=1, lifetime_budget_minor_units=10000, end_time=end,
                      placement=placement)
    assert calls[0]["data"]["spend_cap"] == "10000"
    assert calls[1]["data"]["lifetime_budget"] == "10000"
    assert calls[1]["data"]["end_time"] == end
    assert "daily_budget" not in calls[1]["data"]
    assert json.loads(calls[1]["data"]["targeting"])["publisher_platforms"] == platforms
    assert all(call["data"]["status"] == "PAUSED" for call in calls)
    with pytest.raises(MetaMarketingApiError, match="lifetime budget"):
        api.create_ad_set(connection=connection, access_token="synthetic", campaign_id="id", name="set",
                          daily_budget_minor_units=10000, placement=placement)


@pytest.mark.parametrize(
    ("placement", "instagram_identity", "message"),
    [(None, True, "Choose Meta placements"), (MetaPlacement.INSTAGRAM, False, "Instagram identity")],
)
def test_managed_placement_requires_explicit_selection_and_compatible_identity(
    placement, instagram_identity, message,
):
    action, _, budgets = _managed_action(placement, instagram_identity=instagram_identity)
    fake = FakeMetaClient()
    result = _service(fake, "top-secret-token").execute(action, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.UNAVAILABLE
    assert message in result.receipt.message
    assert budgets.get(action) is None
    assert fake.calls == []


def test_managed_facebook_stages_without_an_instagram_identity():
    action, _, _ = _managed_action(MetaPlacement.FACEBOOK, instagram_identity=False)
    fake = FakeMetaClient()
    result = _service(fake, "top-secret-token").execute(action, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.STAGED
    assert fake.calls[1][1]["placement"] == MetaPlacement.FACEBOOK
    creative = next(call for step, call in fake.calls if step == "creative")
    assert creative["connection"].instagram_actor_id is None


def test_managed_staging_stops_if_meta_returns_different_placements(monkeypatch):
    action, _, budgets = _managed_action(MetaPlacement.INSTAGRAM)
    api = HttpxMetaMarketingApiClient()
    posted = []
    ids = iter(["cmp_123", "set_123"])
    monkeypatch.setattr(api, "_post_id", lambda **kwargs: posted.append(kwargs) or next(ids))
    monkeypatch.setattr(api, "_get_json", lambda **_kwargs: {
        "id": "set_123", "campaign_id": "cmp_123", "configured_status": "PAUSED",
        "optimization_goal": "LINK_CLICKS", "targeting": {"publisher_platforms": ["facebook", "instagram"]},
    })

    result = _service(api, "top-secret-token").execute(action, DistributionAdapterExecuteRequest())

    assert result.receipt.outcome == AdapterExecutionOutcome.FAILED
    assert result.receipt.requires_operator_confirmation is True
    assert budgets.get(action)["state"] == "UNKNOWN"
    assert len(posted) == 2


def test_managed_paused_campaign_link_verifies_signup_in_the_same_experiment(monkeypatch):
    settings = get_settings().model_copy(update={"partizan_public_base_url": "https://partizan.test"})
    monkeypatch.setattr("app.distribution_execution_service.get_settings", lambda: settings)
    action, _, _ = _managed_action(MetaPlacement.INSTAGRAM)
    spec = paid_campaign_spec_service.get(action)
    api = HttpxMetaMarketingApiClient()
    posted = []
    ids = iter(["cmp_123", "set_123", "creative_123", "ad_123"])
    monkeypatch.setattr(api, "_post_id", lambda **kwargs: posted.append(kwargs) or next(ids))
    monkeypatch.setattr(api, "_get_json", lambda **_kwargs: {
        "id": "set_123", "campaign_id": "cmp_123", "configured_status": "PAUSED",
        "optimization_goal": "LINK_CLICKS", "targeting": {"publisher_platforms": ["instagram"]},
    })

    result = _service(api, "top-secret-token").execute(action, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.STAGED
    assert result.plan.experiment.status.value == "APPROVED"
    assert result.receipt.metadata["meta_ad_set_verified"] is True
    story = json.loads(posted[2]["data"]["object_story_spec"])
    assert story["instagram_user_id"] == "ig_123"
    redirect = client.get(urlsplit(story["link_data"]["link"]).path, follow_redirects=False)
    assert redirect.status_code == 302
    destination = parse_qs(urlsplit(redirect.headers["location"]).query)
    payload = {
        "event_id": str(uuid4()), "event_type": "SIGNUP", "actor_id": "synthetic-signup",
        "experiment_id": destination["ptz_experiment"][0], "action_id": destination["ptz_action"][0],
    }
    assert payload["experiment_id"] == str(spec.experiment_id)
    assert payload["action_id"] == str(action)
    event_url = f"/v1/products/{spec.product_id}/distribution-events"
    key = distribution_event_key_service.rotate(spec.product_id).event_key
    headers = {DISTRIBUTION_EVENT_KEY_HEADER: key}
    rehearsal = client.post(f"{event_url}/verify", headers=headers, json=payload)
    assert rehearsal.status_code == 200
    assert rehearsal.json()["experiment_id"] == payload["experiment_id"]
    assert rehearsal.json()["persisted"] is False
    assert client.post(event_url, headers=headers, json=payload).status_code == 409
    assert distribution_analytics_service.experiment_analytics(spec.experiment_id).metrics.signups == 0

    # A local fixture simulates the later active lifecycle; no Meta activation is called.
    distribution_execution_service.mark_executed(
        action, DistributionActionExecutionRequest(external_reference="synthetic-active-ad"),
    )
    assert client.post(event_url, headers=headers, json=payload).status_code == 201
    assert client.post(event_url, headers=headers, json=payload).json()["duplicate"] is True
    assert distribution_analytics_service.experiment_analytics(spec.experiment_id).metrics.signups == 1


def test_managed_meta_stages_the_exact_preview_and_measures_the_bot(monkeypatch):
    destination = "https://t.me/example_review_bot"
    settings = get_settings().model_copy(update={"partizan_public_base_url": "https://partizan.example"})
    monkeypatch.setattr("app.distribution_execution_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.execution_adapters.get_settings", lambda: settings)
    action_id, project_id, _ = _managed_action(preview_link=destination)
    spec = paid_campaign_spec_service.get(action_id)
    preview = get_meta_ad_preview(project_id, spec.meta_preview.version)
    assert preview.destination_url == destination
    assert spec.meta_delivery.measurement_event == "BOT_START"
    assert "bot starts" in spec.success_metric and "signups" not in spec.kill_criteria
    pinned_ref = {"project_id": str(project_id), "version": preview.version}

    # Change the project's landing link to reproduce an edit after this action was prepared.
    store = get_runtime_store()
    row = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
    row["product_link"] = "https://example.test/new-landing"
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), row)
    assert ensure_meta_ad_preview(row).version != preview.version
    api = FakeMetaClient()
    service = _service(api, "top-secret-token", adapter_type=MetaCreativeAdsExecutionAdapter)
    result = service.execute(action_id, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.STAGED
    assert result.receipt.metadata["creative_source"] == "META_AD_PREVIEW"
    assert result.receipt.metadata["meta_preview"] == pinned_ref
    assert result.receipt.metadata["spend_started"] is False
    assert result.receipt.metadata["image_blob_id"] == str(preview.image_blob_id)
    creative = dict(api.calls)["creative"]
    assert (
        creative["primary_text"], creative["headline"], creative["cta_type"],
    ) == (preview.primary_text, preview.headline, preview.cta_type)
    assert str(creative["connection"].default_image_url) == (
        f"https://partizan.example/v1/public/creative-blobs/{preview.image_blob_id}"
    )
    redirect = client.get(urlsplit(creative["destination_url"]).path, follow_redirects=False)
    final = urlsplit(redirect.headers["location"])
    assert f"{final.scheme}://{final.netloc}{final.path}" == preview.destination_url
    assert parse_qs(final.query)["ptz_experiment"] == [str(spec.experiment_id)]
    assert result.plan.action.operational_metadata["meta_preview"] == pinned_ref
    assert result.plan.experiment.status.value == "APPROVED"

    key = distribution_event_key_service.rotate(spec.product_id).event_key
    verified = client.post(
        f"/v1/products/{spec.product_id}/distribution-events/verify",
        headers={DISTRIBUTION_EVENT_KEY_HEADER: key},
        json={"event_id": str(uuid4()), "event_type": "BOT_START", "experiment_id": str(spec.experiment_id)},
    )
    assert verified.status_code == 200
    assert verified.json()["persisted"] is False


def test_missing_public_image_origin_keeps_preview_out_of_meta(monkeypatch):
    action_id, _, budgets = _managed_action(preview_link="https://t.me/example_review_bot")
    settings = get_settings().model_copy(update={"partizan_public_base_url": None})
    monkeypatch.setattr("app.execution_adapters.get_settings", lambda: settings)
    api = FakeMetaClient()
    result = _service(api, "top-secret-token").execute(action_id, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.UNAVAILABLE
    assert "public HTTPS" in result.receipt.message
    assert api.calls == []
    assert budgets.get(action_id) is None


def test_disabling_meta_after_a_preview_stops_prepared_campaign_before_reservation():
    action_id, project_id, budgets = _managed_action(preview_link="https://t.me/example_review_bot")
    store = get_runtime_store()
    row = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
    row["meta_ad_preview_enabled"] = False
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), row)

    api = FakeMetaClient()
    result = _service(api, "top-secret-token").execute(action_id, DistributionAdapterExecuteRequest())
    assert result.receipt.outcome == AdapterExecutionOutcome.UNAVAILABLE
    assert "disabled" in result.receipt.message
    assert api.calls == []
    assert budgets.get(action_id) is None


def test_meta_http_client_sends_paused_objects_and_explicit_geo(monkeypatch) -> None:
    requests: list[tuple[str, dict]] = []

    class Response:
        status_code = 200

        def __init__(self, identifier: str) -> None:
            self.identifier = identifier

        def json(self) -> dict[str, str]:
            return {"id": self.identifier}

    identifiers = iter(["cmp", "set", "creative", "ad"])

    def fake_post(url, *, data, headers, timeout):
        assert headers == {"Authorization": "Bearer token-value"}
        assert timeout == 20.0
        requests.append((url, dict(data)))
        return Response(next(identifiers))

    monkeypatch.setattr("app.meta_marketing_api.httpx.post", fake_post)
    connection = paid_provider_connection_service.upsert_meta(
        UUID("11111111-1111-1111-1111-111111111111"),
        PaidProviderConnectionCreateRequest(
            ad_account_id="123",
            page_id="456",
            instagram_actor_id="789",
            access_token_env="META_TEST_TOKEN",
            api_version="v99.0",
            country_codes=["US", "GB"],
            default_image_url="https://cdn.example.com/image.jpg",
        ),
    )
    meta = HttpxMetaMarketingApiClient()

    campaign_id = meta.create_campaign(
        connection=connection,
        access_token="token-value",
        name="campaign",
    )
    ad_set_id = meta.create_ad_set(
        connection=connection,
        access_token="token-value",
        campaign_id=campaign_id,
        name="ad set",
        daily_budget_minor_units=4000,
    )
    creative_id = meta.create_ad_creative(
        connection=connection,
        access_token="token-value",
        name="creative",
        destination_url="https://example.com/tracked",
        primary_text="Useful product context",
        headline="Oracle",
    )
    meta.create_ad(
        connection=connection,
        access_token="token-value",
        ad_set_id=ad_set_id,
        creative_id=creative_id,
        name="ad",
    )

    assert requests[0][1]["status"] == "PAUSED"
    assert requests[1][1]["status"] == "PAUSED"
    assert requests[3][1]["status"] == "PAUSED"
    assert '"countries": ["US", "GB"]' in requests[1][1]["targeting"]
    assert requests[1][1]["daily_budget"] == "4000"
    assert all("token-value" not in url for url, _ in requests)
