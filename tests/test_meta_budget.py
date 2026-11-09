from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.growth_balance import (
    GROWTH_BALANCE_RAIL_NAMESPACE,
    GROWTH_BALANCE_TOPUP_NAMESPACE,
    GrowthBalanceService,
)
from app.meta_budget import MetaBudgetService, usd_cents
from app.paid_provider_connections import (
    MetaAccountMode,
    PaidProviderConnectionCreateRequest,
    PaidProviderConnectionService,
)
from app.runtime_store import MemoryRuntimeStateStore


@pytest.fixture
def wallet():
    store = MemoryRuntimeStateStore()
    project_id, product_id, experiment_id = uuid4(), uuid4(), uuid4()
    store.put(
        CUSTOMER_PROJECT_NAMESPACE,
        str(project_id),
        {
            "id": str(project_id),
            "product_id": str(product_id),
        },
    )
    store.put(
        "distribution_experiment",
        str(experiment_id),
        {
            "id": str(experiment_id),
            "product_id": str(product_id),
        },
    )
    store.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        "checkout",
        {
            "project_id": str(project_id),
            "amount_cents": 11000,
            "state": "PAID",
        },
    )
    connection = PaidProviderConnectionService(store).upsert_meta(
        product_id,
        PaidProviderConnectionCreateRequest(
            account_mode=MetaAccountMode.PARTIZAN_MANAGED,
            ad_account_id="act_123",
            page_id="456",
            access_token_env="META_TEST_TOKEN",
            country_codes=["US"],
            test_days=3,
            api_version="v99.0",
        ),
    )
    balance = GrowthBalanceService(store)
    clock = [datetime.now(UTC)]
    budgets = MetaBudgetService(store, balance_service=balance, now=lambda: clock[0])
    budgets.allocate_treasury(
        "123",
        reference="pool-1",
        amount_usd=100,
        evidence_ref="synthetic-cash-allocation",
        verified_until=clock[0] + timedelta(hours=24),
    )
    return SimpleNamespace(
        store=store,
        project=project_id,
        product=product_id,
        experiment=experiment_id,
        connection=connection,
        balance=balance,
        budgets=budgets,
        clock=clock,
    )


def reserve(wallet, amount=100, action=None, **overrides):
    return wallet.budgets.reserve(
        **{
            "action_id": action or uuid4(),
            "product_id": wallet.product,
            "experiment_id": wallet.experiment,
            "connection": wallet.connection,
            "media_budget_usd": amount,
            **overrides,
        }
    )


def staged(wallet, amount=100, campaign="cmp-1"):
    row = reserve(wallet, amount)
    from uuid import UUID

    action = UUID(row["action_id"])
    wallet.budgets.begin_creation(action)
    wallet.budgets.bind_campaign(action, campaign)
    wallet.budgets.creation_finished(action, success=True)
    return action


def observe(wallet, action, spend=20, **overrides):
    return wallet.budgets.observe(
        action,
        **{
            "account_id": "123",
            "campaign_id": "cmp-1",
            "spend_usd": spend,
            "currency": "USD",
            "paused": True,
            **overrides,
        },
    )


def test_reserve_all_in_but_charge_only_actual_spend_once(wallet):
    action = staged(wallet)
    summary = wallet.balance.summary(wallet.project, 0)
    assert (summary.used_usd, summary.reserved_usd, summary.available_usd) == (0, 110, 0)
    observe(wallet, action)
    observe(wallet, action)
    # An old or already projected analytics total cannot hide or double the debit.
    for aggregate in (0, 20):
        summary = wallet.balance.summary(wallet.project, aggregate)
        assert summary.acquisition_spend_usd == 20
        assert summary.management_fee_usd == 2
        assert (summary.used_usd, summary.reserved_usd, summary.available_usd) == (22, 88, 0)
    assert len(wallet.store.list_namespace("distribution_experiment_spend")) == 1
    assert wallet.budgets.treasury_view("123")["committed_cents"] == 10000
    assert wallet.store.list_namespace(GROWTH_BALANCE_RAIL_NAMESPACE) == []


def test_repeated_bank_receipt_matches_spend_without_second_debit_or_cash_credit(wallet):
    action = staged(wallet)
    observe(wallet, action)
    before = wallet.balance.summary(wallet.project, 20)
    data = dict(
        reference="bank-1",
        amount_usd=20,
        allocations_usd={action: Decimal("20")},
        evidence_ref="synthetic-statement",
    )
    first = wallet.budgets.record_bank_receipt("123", **data)
    assert wallet.budgets.record_bank_receipt("123", **data) == first
    assert wallet.balance.summary(wallet.project, 20) == before
    assert wallet.budgets.treasury_view("123")["available_cents"] == 0
    with pytest.raises(ValueError, match="reused"):
        wallet.budgets.record_bank_receipt("123", **{**data, "amount_usd": 21})
    with pytest.raises(ValueError, match="exceeds observed"):
        wallet.budgets.record_bank_receipt("123", **{**data, "reference": "bank-2"})
    with pytest.raises(ValueError, match="another Meta account"):
        wallet.budgets.record_bank_receipt("999", **data)


def test_unallocated_bank_cost_blocks_account_without_charging_customer(wallet):
    action = staged(wallet)
    observe(wallet, action)
    wallet.budgets.record_bank_receipt(
        "123",
        reference="bank",
        amount_usd=21,
        allocations_usd={action: Decimal("20")},
        evidence_ref="synthetic",
    )
    account = wallet.budgets.treasury_view("123")
    assert account["unallocated_bank_cents"] == 100
    assert account["requires_reconciliation"] is True
    assert wallet.balance.summary(wallet.project, 20).used_usd == 22


def test_shared_wallet_serializes_parallel_reservations(wallet):
    def attempt(_):
        try:
            reserve(wallet, 60)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(8))) == 1
    assert wallet.balance.summary(wallet.project, 0).reserved_usd == 66


def test_treasury_serializes_projects_on_same_account(wallet):
    product, project = uuid4(), uuid4()
    wallet.store.put(
        CUSTOMER_PROJECT_NAMESPACE, str(project), {"id": str(project), "product_id": str(product)}
    )
    wallet.store.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        "second",
        {
            "project_id": str(project),
            "amount_cents": 11000,
            "state": "PAID",
        },
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(reserve, wallet, 80), pool.submit(reserve, wallet, 80, product_id=product)]
        success = 0
        for task in tasks:
            try:
                task.result()
                success += 1
            except ValueError:
                pass
    assert success == 1
    assert wallet.budgets.treasury_view("123")["available_cents"] == 2000


def test_telegram_service_charge_cannot_consume_meta_hold(wallet):
    reserve(wallet)
    with pytest.raises(ValueError, match="enough available"):
        wallet.balance.record_service_charge(
            wallet.project,
            charge_key="tg",
            amount_usd=0.001,
            category="TELEGRAM_EXECUTION_FEE",
            acquisition_spend_usd=0,
        )


def test_service_charge_and_meta_reservation_use_same_lock(wallet):
    # Cap 100 needs $110; the Telegram charge and cap cannot both fit.
    def charge():
        return wallet.balance.record_service_charge(
            wallet.project,
            charge_key="tg",
            amount_usd=0.001,
            category="TELEGRAM_EXECUTION_FEE",
            acquisition_spend_usd=0,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(reserve, wallet), pool.submit(charge)]
        failures = 0
        for task in tasks:
            try:
                task.result()
            except ValueError:
                failures += 1
    assert failures == 1
    assert wallet.budgets.project_totals(wallet.project)["available_micros"] >= 0


def test_only_observed_other_provider_spend_is_counted_with_direct_spend(wallet):
    for entry_id, amount, evidence in (
        ("observed-spend", 4.005, "OBSERVED"),
        ("legacy-spend", 5.995, None),
        ("estimated-spend", 100, "ESTIMATE"),
        ("synthetic-spend", 100, "SYNTHETIC"),
    ):
        payload = {
            "experiment_id": str(wallet.experiment),
            "amount": amount,
            "category": "DISTRIBUTION_SPEND",
            "properties": {"source": "ANOTHER_PROVIDER"},
        }
        if evidence is not None:
            payload["evidence_kind"] = evidence
        wallet.store.put("distribution_experiment_spend", entry_id, payload)
    action = staged(wallet, amount=90)
    observe(wallet, action, 20)
    balance = wallet.balance.summary(wallet.project, 0)
    assert balance.acquisition_spend_usd == 30
    assert balance.management_fee_usd == 3
    assert balance.reserved_usd == 77
    assert balance.available_usd == 0


def test_project_fee_rounds_cumulative_spend_not_each_campaign(wallet):
    first = staged(wallet, 0.05, "cmp-1")
    second = staged(wallet, 0.05, "cmp-2")
    observe(wallet, first, 0.05)
    observe(wallet, second, 0.05, campaign_id="cmp-2")
    balance = wallet.balance.summary(wallet.project, 0)
    assert balance.acquisition_spend_usd == 0.10
    assert balance.management_fee_usd == 0.01
    assert balance.used_usd == 0.11


def test_failed_creation_expiry_and_pause_never_release_hold_or_allow_blind_retry(wallet):
    row = reserve(wallet)
    from uuid import UUID

    action = UUID(row["action_id"])
    wallet.budgets.begin_creation(action)
    wallet.budgets.creation_finished(action, success=False)
    wallet.clock[0] += timedelta(days=5)
    assert reserve(wallet, action=action)["end_time"] == row["end_time"]
    assert wallet.balance.summary(wallet.project, 0).reserved_usd == 110
    with pytest.raises(ValueError, match="already attempted"):
        wallet.budgets.begin_creation(action)
    with pytest.raises(ValueError, match="binding changed"):
        reserve(wallet, amount=99, action=action)


def test_campaign_identity_cannot_cross_projects_or_accounts(wallet):
    action = staged(wallet, 50)
    other = reserve(wallet, 40)
    from uuid import UUID

    with pytest.raises(ValueError, match="already assigned"):
        wallet.budgets.bind_campaign(UUID(other["action_id"]), "cmp-1")
    with pytest.raises(ValueError, match="does not match"):
        observe(wallet, action, account_id="999")
    assert wallet.budgets.get(action)["spent_cents"] == 0


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0.001", "1e9999", None, True])
def test_money_rejects_invalid_or_subcent_values(value):
    with pytest.raises(ValueError):
        usd_cents(value)


@pytest.mark.parametrize("currency", [None, "EUR", ""])
def test_missing_or_wrong_currency_retains_hold_and_blocks_new_campaigns(wallet, currency):
    action = staged(wallet)
    row = observe(wallet, action, currency=currency)
    assert row["issue"] == "INVALID_SPEND_REPORT"
    assert row["spent_cents"] == 0
    assert wallet.balance.summary(wallet.project, 0).reserved_usd == 110
    with pytest.raises(ValueError, match="reconciliation"):
        reserve(wallet, 1)


def test_regression_never_refunds_and_overrun_is_accounted_in_full(wallet):
    action = staged(wallet)
    observe(wallet, action, 20)
    assert observe(wallet, action, 10)["issue"] == "SPEND_REGRESSION"
    assert wallet.balance.summary(wallet.project, 0).used_usd == 22
    assert observe(wallet, action, 105)["issue"] in {"MEDIA_CAP_EXCEEDED", "PROJECT_FUNDS_DEFICIT"}
    assert wallet.balance.summary(wallet.project, 0).used_usd == 115.5


def test_hold_releases_only_after_delayed_fresh_final_evidence(wallet):
    action = staged(wallet)
    observe(wallet, action, 20)
    kwargs = {"evidence_ref": "synthetic-final-statement", "expected_spend_usd": 20}
    with pytest.raises(ValueError, match="48 hours"):
        wallet.budgets.reconcile_final(action, **kwargs)
    wallet.clock[0] += timedelta(hours=49)
    with pytest.raises(ValueError, match="Refresh"):
        wallet.budgets.reconcile_final(action, **kwargs)
    observe(wallet, action, 20)
    with pytest.raises(ValueError, match="must match"):
        wallet.budgets.reconcile_final(action, **{**kwargs, "expected_spend_usd": 19})
    wallet.budgets.reconcile_final(action, **kwargs)
    balance = wallet.balance.summary(wallet.project, 0)
    assert (balance.used_usd, balance.reserved_usd, balance.available_usd) == (22, 0, 88)
    assert wallet.budgets.treasury_view("123")["available_cents"] == 8000
    assert observe(wallet, action, 21)["issue"] == "SPEND_AFTER_RECONCILIATION"
    assert wallet.balance.summary(wallet.project, 0).used_usd == 23.1


def test_liquidity_and_paid_funds_are_required_independently(wallet):
    wallet.store.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        "checkout",
        {
            "project_id": str(wallet.project),
            "amount_cents": 11000,
            "state": "PENDING",
        },
    )
    with pytest.raises(ValueError, match="10% fee"):
        reserve(wallet)
    wallet.clock[0] += timedelta(hours=25)
    with pytest.raises(ValueError, match="current verification"):
        reserve(wallet)


def test_real_issuing_rail_requires_explicit_migration(wallet):
    wallet.store.put(GROWTH_BALANCE_RAIL_NAMESPACE, str(wallet.project), {"card_id": "synthetic-card"})
    with pytest.raises(ValueError, match="existing Issuing rail"):
        reserve(wallet)


def test_cash_reverification_never_credits_the_same_money_again(wallet):
    wallet.clock[0] += timedelta(hours=25)
    assert wallet.budgets.treasury_view("123")["verification_current"] is False
    wallet.budgets.verify_treasury(
        "123",
        dedicated_cash_usd=100,
        evidence_ref="synthetic-renewed-evidence",
        verified_until=wallet.clock[0] + timedelta(hours=24),
    )
    view = wallet.budgets.treasury_view("123")
    assert view["verification_current"] is True
    assert view["allocated_cents"] == 10000
    with pytest.raises(ValueError, match="below ledger"):
        wallet.budgets.verify_treasury(
            "123",
            dedicated_cash_usd=99,
            evidence_ref="synthetic-deficit",
            verified_until=wallet.clock[0] + timedelta(hours=24),
        )
    assert wallet.budgets.treasury_view("123")["verification_current"] is False
    with pytest.raises(ValueError, match="current verification"):
        reserve(wallet)


def test_new_small_allocation_does_not_refresh_old_expired_cash(wallet):
    wallet.clock[0] += timedelta(hours=25)
    wallet.budgets.allocate_treasury(
        "123",
        reference="pool-2",
        amount_usd=1,
        evidence_ref="synthetic-extra-dollar",
        verified_until=wallet.clock[0] + timedelta(hours=24),
    )
    assert wallet.budgets.treasury_view("123")["verification_current"] is False


def test_new_creation_rechecks_refunded_funding(wallet):
    row = reserve(wallet)
    from uuid import UUID

    wallet.store.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        "refund-adjustment",
        {
            "project_id": str(wallet.project),
            "amount_cents": -100,
            "state": "PAID",
        },
    )
    with pytest.raises(ValueError, match="no longer covers"):
        wallet.budgets.begin_creation(UUID(row["action_id"]))


def test_only_unattempted_reservation_can_release_immediately(wallet):
    row = reserve(wallet)
    from uuid import UUID

    action = UUID(row["action_id"])
    wallet.budgets.cancel_unattempted(action)
    assert wallet.balance.summary(wallet.project, 0).available_usd == 110
    action = staged(wallet)
    with pytest.raises(ValueError, match="no provider creation attempt"):
        wallet.budgets.cancel_unattempted(action)


def test_accounting_survives_crash_before_analytics_projection(wallet, monkeypatch):
    action = staged(wallet)
    original = wallet.store.put

    def broken_projection(namespace, key, payload):
        if namespace == "distribution_experiment_spend":
            raise RuntimeError("synthetic write failure")
        original(namespace, key, payload)

    monkeypatch.setattr(wallet.store, "put", broken_projection)
    with pytest.raises(RuntimeError):
        observe(wallet, action, 20)
    assert wallet.balance.summary(wallet.project, 0).used_usd == 22
    monkeypatch.setattr(wallet.store, "put", original)
    observe(wallet, action, 20)
    assert wallet.balance.summary(wallet.project, 0).used_usd == 22
    assert len(wallet.store.list_namespace("distribution_experiment_spend")) == 1


def test_budget_routes_require_operator_and_renew_cash_without_crediting(wallet, monkeypatch):
    from fastapi.testclient import TestClient

    from app import meta_budget_routes
    from app.config import Settings, get_settings
    from app.main import app
    from app.paid_provider_connections import PaidProviderConnectionService

    app.dependency_overrides[get_settings] = lambda: Settings(
        operator_auth_required=True,
        operator_api_key="synthetic-operator",
    )
    monkeypatch.setattr(meta_budget_routes, "MetaBudgetService", lambda: wallet.budgets)
    monkeypatch.setattr(
        meta_budget_routes, "paid_provider_connection_service", PaidProviderConnectionService(wallet.store)
    )
    path = f"/v1/products/{wallet.product}/paid-provider-connections/meta/direct-billing"
    headers = {"X-Partizan-Operator-Key": "synthetic-operator"}
    try:
        with TestClient(app) as client:
            for suffix in ("/treasury-allocations", "/treasury-verification", "/bank-receipts"):
                assert client.post(path + suffix, json={}).status_code == 401
            assert client.get(path + "/budgets").status_code == 401
            assert client.get(path + "/budgets", headers=headers).json()["execution_ready"] is False
            data = {
                "dedicated_cash_usd": 100,
                "evidence_ref": "synthetic-proof",
                "verified_until": (wallet.clock[0] + timedelta(hours=24)).isoformat(),
            }
            response = client.post(path + "/treasury-verification", json=data, headers=headers)
            assert response.status_code == 200
            assert wallet.budgets.treasury_view("123")["allocated_cents"] == 10000
            assert (
                client.post(
                    path + "/treasury-verification",
                    json={**data, "card_number": "forbidden"},
                    headers=headers,
                ).status_code
                == 422
            )
    finally:
        app.dependency_overrides.clear()
