from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_EMAIL_NAMESPACE,
    CUSTOMER_ACCOUNT_PROJECT_CLAIM_NAMESPACE,
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    customer_account_service,
)
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.growth_balance import growth_balance_service
from app.main import app
from app.runtime_store import get_runtime_store


@pytest.fixture(autouse=True)
def reset_customer_account_state() -> None:
    customer_account_service.reset()
    customer_funnel_service.reset()
    growth_balance_service.reset()


def _preview():
    return customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief="AI bookkeeping assistant for US freelancers with a monthly subscription.",
            website_url="https://example.com",
            market="United States",
            goal="Get paying customers",
            budget_usd=1000,
        )
    )


def _register(client: TestClient, *, email: str = "founder@example.com"):
    preview = _preview()
    response = client.post(
        "/customer/account/register",
        json={
            "email": email,
            "password": "correct-horse-42",
            "project_id": str(preview.project_id),
            "customer_token": preview.customer_token,
        },
    )
    return preview, response


def test_confirmed_launch_limit_has_its_own_authenticated_project_scope() -> None:
    client = TestClient(app)
    preview, _ = _register(client)
    path = f"/customer/workspace/{preview.project_id}"
    target = {"limit_usd": "15.25", "previous_limit_usd": None, "confirm_limit": True}
    assert TestClient(app).put(f"{path}/spending-limit", json=target).status_code == 401
    other = TestClient(app)
    _register(other, email="other@example.test")
    assert other.put(f"{path}/spending-limit", json=target).status_code == 403
    assert client.put(f"{path}/spending-limit", json={**target, "confirm_limit": False}).status_code == 409
    for invalid in ("0", "14.001", "100000.01"):
        assert client.put(f"{path}/spending-limit", json={**target, "limit_usd": invalid}).status_code == 422
    before = client.get(path).json()
    assert before["autopilot"]["growth_balance"]["launch_limit_usd"] is None
    response = client.put(f"{path}/spending-limit", json=target)
    assert response.status_code == 200
    updated = response.json()
    assert updated["launch_limit_usd"] == updated["launch_limit_remaining_usd"] == 15.25
    assert updated["spendable_usd"] == updated["available_usd"] == updated["funded_usd"] == 0
    saved = client.get(path).json()
    assert saved["autopilot"]["growth_balance"] == updated
    assert saved["autonomous_spend_confirmed"] is False
    assert saved["target_max_cac"] is None
    assert saved["autopilot"]["autopilot_status"] == before["autopilot"]["autopilot_status"]
    stale = client.put(f"{path}/spending-limit", json={**target, "limit_usd": 20})
    assert stale.status_code == 409


def test_workspace_paid_permission_round_trip_leaves_balance_unchanged() -> None:
    client = TestClient(app)
    preview, registration = _register(client)
    assert registration.status_code == 200
    path = f"/customer/workspace/{preview.project_id}"
    before = client.get(path).json()
    assert before["autonomous_spend_confirmed"] is False
    assert before["target_max_cac"] is None
    target = {"target_max_cac": 15.25, "confirm_autonomous_spend": False}
    assert client.put(f"{path}/autopilot", json=target).status_code == 409
    assert client.get(path).json()["autonomous_spend_confirmed"] is False
    target["confirm_autonomous_spend"] = True
    assert client.put(f"{path}/autopilot", json=target).status_code == 200
    saved = client.get(path).json()
    assert saved["autonomous_spend_confirmed"] is True
    assert saved["target_max_cac"] == 15.25
    assert saved["autopilot"]["growth_balance"] == before["autopilot"]["growth_balance"]


def test_registration_claims_project_rotates_browser_token_and_sets_http_only_session() -> None:
    client = TestClient(app)
    preview, response = _register(client)

    assert response.status_code == 200
    payload = response.json()
    assert payload["email"] == "founder@example.com"
    assert payload["projects"][0]["project_id"] == str(preview.project_id)
    cookie = response.headers["set-cookie"]
    assert f"{CUSTOMER_ACCOUNT_SESSION_COOKIE}=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie

    old_token = client.get(
        f"/v1/customer-projects/{preview.project_id}",
        headers={"X-Partizan-Customer-Token": preview.customer_token},
    )
    assert old_token.status_code == 401

    workspace = client.get(f"/customer/workspace/{preview.project_id}")
    assert workspace.status_code == 200
    assert workspace.json()["project"]["project_id"] == str(preview.project_id)
    assert workspace.json()["account"]["email"] == "founder@example.com"
    assert workspace.json()["growth_results"]["measurement_state"] == "NO_DATA"
    assert workspace.json()["growth_results"]["paid_customers"] is None
    assert workspace.json()["performance"]["periods"]["7"]["customers"] is None
    assert workspace.json()["performance"]["periods"]["30"]["days"] == 30
    assert workspace.json()["performance"]["all_time_spent_usd"] == 0
    assert workspace.json()["preview_directions"]
    assert workspace.json()["preview_directions"][0]["name"] == preview.directions[0].name
    assert workspace.json()["preview_directions"][0]["rationale"] == preview.directions[0].rationale
    assert workspace.json()["llm_costs_available"] is False
    assert client.get(f"/customer/workspace/{preview.project_id}/llm-costs").status_code == 404


def test_llm_cost_report_requires_session_and_both_allowlisted_ids(monkeypatch) -> None:
    owner = TestClient(app)
    stranger = TestClient(app)
    preview, created = _register(owner)
    other, other_created = _register(stranger, email="other@example.com")
    assert created.status_code == other_created.status_code == 200
    account_id = UUID(created.json()["account_id"])
    url = f"/customer/workspace/{preview.project_id}/llm-costs"
    base = get_settings()
    settings = base.model_copy(update={
        "workspace_llm_cost_project_id": preview.project_id,
        "workspace_llm_cost_operator_account_id": uuid4(),
    })
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)

    assert owner.get(url).status_code == 404
    assert owner.get(f"/customer/workspace/{preview.project_id}").json()["llm_costs_available"] is False
    settings.workspace_llm_cost_operator_account_id = account_id
    assert TestClient(app).get(url).status_code == 401
    assert stranger.get(url).status_code == 403
    assert stranger.get(f"/customer/workspace/{other.project_id}/llm-costs").status_code == 404

    workspace = owner.get(f"/customer/workspace/{preview.project_id}").json()
    assert workspace["llm_costs_available"] is True
    assert workspace["performance"]["all_time_spent_usd"] == 0
    report = owner.get(url)
    assert report.status_code == 200
    assert report.headers["cache-control"] == "private, no-store"
    assert report.json()["periods"]["7"]["estimated_cost_usd"] is None


def test_legacy_workspace_preview_research_migrates_project_without_product_id(
    monkeypatch,
) -> None:
    async def fake_icp(_product, *, preview):
        assert preview is True
        return SimpleNamespace(icps=[])

    async def no_opportunity(_product, _icp_result):
        return ("NEEDS_MORE_RESEARCH", "Keep researching.", None)

    monkeypatch.setattr("app.customer_funnel.icp_service.generate", fake_icp)
    monkeypatch.setattr(customer_funnel_service, "_run_free_research", no_opportunity)
    client = TestClient(app)
    preview, created = _register(client)
    assert created.status_code == 200
    stored = get_runtime_store().get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    assert stored is not None
    assert stored["product_id"] is None

    response = client.post(
        f"/customer/workspace/{preview.project_id}/preview-research"
    )

    assert response.status_code == 200
    migrated = get_runtime_store().get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    assert migrated is not None
    assert migrated["product_id"]
    assert migrated["understanding_confirmed"] is True
    assert migrated["legacy_product_migration_source"] == "FOUNDER_BRIEF"


def test_registration_retry_with_same_credentials_resumes_existing_account() -> None:
    first_browser = TestClient(app)
    preview, created = _register(first_browser)
    assert created.status_code == 200
    account_id = created.json()["account_id"]

    retry_browser = TestClient(app)
    retried = retry_browser.post(
        "/customer/account/register",
        json={
            "email": "FOUNDER@example.com",
            "password": "correct-horse-42",
            "project_id": str(preview.project_id),
            "customer_token": preview.customer_token,
        },
    )

    assert retried.status_code == 200
    assert retried.json()["account_id"] == account_id
    assert retried.json()["projects"][0]["project_id"] == str(preview.project_id)
    assert retry_browser.get(f"/customer/workspace/{preview.project_id}").status_code == 200


def test_registration_with_existing_credentials_can_claim_a_new_project() -> None:
    first_browser = TestClient(app)
    first_preview, created = _register(first_browser)
    assert created.status_code == 200
    second_preview = _preview()

    second_browser = TestClient(app)
    resumed = second_browser.post(
        "/customer/account/register",
        json={
            "email": "founder@example.com",
            "password": "correct-horse-42",
            "project_id": str(second_preview.project_id),
            "customer_token": second_preview.customer_token,
        },
    )

    assert resumed.status_code == 200
    project_ids = {item["project_id"] for item in resumed.json()["projects"]}
    assert project_ids == {str(first_preview.project_id), str(second_preview.project_id)}
    assert second_browser.get(f"/customer/workspace/{second_preview.project_id}").status_code == 200


def test_registration_existing_email_with_wrong_password_does_not_claim_project() -> None:
    owner = TestClient(app)
    _, created = _register(owner)
    assert created.status_code == 200
    candidate = _preview()

    stranger = TestClient(app)
    rejected = stranger.post(
        "/customer/account/register",
        json={
            "email": "founder@example.com",
            "password": "definitely-wrong",
            "project_id": str(candidate.project_id),
            "customer_token": candidate.customer_token,
        },
    )

    assert rejected.status_code == 409
    project = get_runtime_store().get(CUSTOMER_PROJECT_NAMESPACE, str(candidate.project_id))
    assert project is not None
    assert not project.get("customer_account_id")


def test_registration_repairs_stale_email_index() -> None:
    store = get_runtime_store()
    store.put(
        CUSTOMER_ACCOUNT_EMAIL_NAMESPACE,
        "founder@example.com",
        {"account_id": "missing-account"},
    )

    client = TestClient(app)
    _, created = _register(client)

    assert created.status_code == 200
    repaired = store.get(CUSTOMER_ACCOUNT_EMAIL_NAMESPACE, "founder@example.com")
    assert repaired is not None
    assert repaired["account_id"] == created.json()["account_id"]


def test_account_login_restores_workspace_from_another_browser() -> None:
    first_browser = TestClient(app)
    preview, created = _register(first_browser)
    assert created.status_code == 200

    second_browser = TestClient(app)
    login = second_browser.post(
        "/customer/account/login",
        json={"email": "FOUNDER@example.com", "password": "correct-horse-42"},
    )
    assert login.status_code == 200

    workspace = second_browser.get(f"/customer/workspace/{preview.project_id}")
    assert workspace.status_code == 200
    assert workspace.json()["project"]["brief"].startswith("AI bookkeeping assistant")


def test_wrong_password_and_unauthenticated_workspace_fail_closed() -> None:
    owner = TestClient(app)
    preview, created = _register(owner)
    assert created.status_code == 200

    stranger = TestClient(app)
    assert stranger.get(f"/customer/workspace/{preview.project_id}").status_code == 401
    bad_login = stranger.post(
        "/customer/account/login",
        json={"email": "founder@example.com", "password": "definitely-wrong"},
    )
    assert bad_login.status_code == 401


def test_project_cannot_be_claimed_by_a_second_account() -> None:
    owner = TestClient(app)
    preview, created = _register(owner)
    assert created.status_code == 200

    second_project = _preview()
    second = TestClient(app)
    second_registration = second.post(
        "/customer/account/register",
        json={
            "email": "other@example.com",
            "password": "another-safe-password",
            "project_id": str(second_project.project_id),
            "customer_token": second_project.customer_token,
        },
    )
    assert second_registration.status_code == 200

    claim = second.post(
        "/customer/account/projects/claim",
        json={
            "project_id": str(preview.project_id),
            "customer_token": preview.customer_token,
        },
    )
    assert claim.status_code in {403, 409}


def test_project_claim_reservation_blocks_competing_account_before_token_rotation() -> None:
    owner = TestClient(app)
    _, created = _register(owner)
    assert created.status_code == 200
    candidate = _preview()
    store = get_runtime_store()
    store.put(
        CUSTOMER_ACCOUNT_PROJECT_CLAIM_NAMESPACE,
        str(candidate.project_id),
        {
            "account_id": "competing-account",
            "project_id": str(candidate.project_id),
        },
    )

    claim = owner.post(
        "/customer/account/projects/claim",
        json={
            "project_id": str(candidate.project_id),
            "customer_token": candidate.customer_token,
        },
    )

    assert claim.status_code == 409
    assert "already being claimed" in claim.json()["detail"]
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(candidate.project_id))
    assert project is not None
    assert not project.get("customer_account_id")
    still_browser_owned = owner.get(
        f"/v1/customer-projects/{candidate.project_id}",
        headers={"X-Partizan-Customer-Token": candidate.customer_token},
    )
    assert still_browser_owned.status_code == 200


def test_logout_revokes_current_session() -> None:
    client = TestClient(app)
    preview, created = _register(client)
    assert created.status_code == 200
    assert client.get(f"/customer/workspace/{preview.project_id}").status_code == 200

    logout = client.post("/customer/account/logout")
    assert logout.status_code == 204
    assert client.get(f"/customer/workspace/{preview.project_id}").status_code == 401


def test_workspace_growth_balance_checkout_resumes_existing_open_stripe_session(
    monkeypatch,
) -> None:
    client = TestClient(app)
    preview, created = _register(client)
    assert created.status_code == 200

    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.active_pending_checkout",
        lambda project_id: {
            "session_id": "cs_resume_open",
            "project_id": str(project_id),
            "amount_cents": 100,
            "state": "PENDING",
        },
    )
    monkeypatch.setattr(
        "app.customer_account_routes.retrieve_launch_checkout",
        lambda **kwargs: {
            "id": kwargs["session_id"],
            "status": "open",
            "payment_status": "unpaid",
            "url": "https://checkout.stripe.test/resume-open",
        },
    )

    def should_not_prepare(*args, **kwargs):
        raise AssertionError("open Stripe checkout must be resumed, not recreated")

    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.prepare_checkout",
        should_not_prepare,
    )

    response = client.post(
        f"/customer/workspace/{preview.project_id}/growth-balance/checkout",
        json={"amount_usd": 1},
    )

    assert response.status_code == 200
    assert response.json()["checkout_url"] == "https://checkout.stripe.test/resume-open"


def test_workspace_growth_balance_replaces_open_checkout_when_amount_changes(
    monkeypatch,
) -> None:
    client = TestClient(app)
    preview, created = _register(client)
    assert created.status_code == 200
    calls: list[tuple[str, object]] = []

    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.active_pending_checkout",
        lambda project_id: {
            "session_id": "cs_old_50",
            "project_id": str(project_id),
            "amount_cents": 5000,
            "state": "PENDING",
        },
    )
    class StripeSessionFake:
        def __getitem__(self, key):
            return {
                "id": "cs_old_50",
                "status": "open",
                "payment_status": "unpaid",
                "amount_total": 5000,
                "url": "https://checkout.stripe.test/old-50",
            }[key]

    monkeypatch.setattr(
        "app.customer_account_routes.retrieve_launch_checkout",
        lambda **kwargs: StripeSessionFake(),
    )
    monkeypatch.setattr(
        "app.customer_account_routes.expire_checkout",
        lambda **kwargs: calls.append(("expire", kwargs["session_id"])),
    )
    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.close_pending_checkout",
        lambda project_id, **kwargs: calls.append(("close", kwargs["session_id"])),
    )
    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.prepare_checkout",
        lambda project_id, customer_token, amount_usd: (2, None, 100),
    )
    monkeypatch.setattr(
        "app.customer_account_routes.create_growth_balance_checkout",
        lambda **kwargs: SimpleNamespace(
            session_id="cs_new_1",
            url="https://checkout.stripe.test/new-1",
        ),
    )
    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.mark_checkout_pending",
        lambda *args, **kwargs: None,
    )

    response = client.post(
        f"/customer/workspace/{preview.project_id}/growth-balance/checkout",
        json={"amount_usd": 1},
    )

    assert response.status_code == 200
    assert response.json()["checkout_url"] == "https://checkout.stripe.test/new-1"
    assert calls == [("expire", "cs_old_50"), ("close", "cs_old_50")]


def test_workspace_growth_balance_verify_accepts_real_stripe_resource_shape(
    monkeypatch,
) -> None:
    client = TestClient(app)
    preview, created = _register(client)
    assert created.status_code == 200
    credited: dict[str, object] = {}

    class StripeSessionFake:
        def __getitem__(self, key):
            return {
                "id": "cs_paid_10",
                "client_reference_id": str(preview.project_id),
                "metadata": {
                    "partizan_project_id": str(preview.project_id),
                    "partizan_entitlement": "growth_balance_topup",
                    "partizan_amount_cents": "1000",
                },
                "mode": "payment",
                "payment_status": "paid",
                "amount_total": 1000,
                "currency": "usd",
                "customer": "cus_paid_10",
            }[key]

    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.pending",
        lambda session_id: {
            "session_id": session_id,
            "project_id": str(preview.project_id),
            "amount_cents": 1000,
            "state": "PENDING",
        },
    )
    monkeypatch.setattr(
        "app.customer_account_routes.retrieve_launch_checkout",
        lambda **kwargs: StripeSessionFake(),
    )

    def credit(project_id, **kwargs):
        credited["project_id"] = project_id
        credited.update(kwargs)
        return True

    monkeypatch.setattr(
        "app.customer_account_routes.growth_balance_service.credit_paid_checkout",
        credit,
    )

    response = client.post(
        f"/customer/workspace/{preview.project_id}/growth-balance/verify",
        json={"session_id": "cs_paid_10"},
    )

    assert response.status_code == 200
    assert credited["project_id"] == preview.project_id
    assert credited["session_id"] == "cs_paid_10"
    assert credited["amount_cents"] == 1000
    assert credited["currency"] == "usd"
    assert credited["stripe_customer_id"] == "cus_paid_10"


def test_customer_workspace_page_is_separate_from_internal_operator_app() -> None:
    client = TestClient(app)
    page = client.get("/workspace")
    javascript = client.get("/workspace/assets/workspace.v1.js")
    css = client.get("/workspace/assets/workspace.v1.css")

    assert page.status_code == 200
    assert "Partizan Workspace" in page.text
    assert "Acquisition budget" in page.text
    assert "Saved actions & reviews" in page.text
    assert "Account access" in page.text
    assert "Target cost per acquired customer, USD" in page.text
    assert "including future deposits" in page.text
    assert "Let's find your first users." in page.text
    assert "Your next step" in page.text
    assert page.text.index("Your next step") < page.text.index("From your product analysis")
    assert "dogfooding workspace" not in page.text
    assert "/app/assets/" not in page.text
    assert javascript.status_code == 200
    assert "/customer/workspace/" in javascript.text
    assert "Find my first real opportunity →" in javascript.text
    assert "Free research. No acquisition funding or channel connection is required" in javascript.text
    assert "Ready to research your first opportunity." in javascript.text
    assert "Review product analysis →" not in javascript.text
    assert "activationAction = 'preview-research'" in javascript.text
    assert "X-Partizan-Customer-Token" not in javascript.text
    assert css.status_code == 200
