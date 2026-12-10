from uuid import UUID

import pytest

from app.config import Settings
from app.growth_balance import (
    GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE,
    GROWTH_BALANCE_RAIL_NAMESPACE,
    GROWTH_BALANCE_TOPUP_NAMESPACE,
    GrowthBalanceService,
)
from app.growth_balance_authorization_reservations import (
    begin_issuing_binding,
    validate_provider_launch_limit,
)
from app.growth_balance_funding_policy import CheckoutFirstGrowthBalanceSettlementService
from app.runtime_store import MemoryRuntimeStateStore

PROJECT_ID = UUID("22222222-2222-2222-2222-222222222222")


class FakeIssuingRail(CheckoutFirstGrowthBalanceSettlementService):
    def __init__(self, store: MemoryRuntimeStateStore) -> None:
        super().__init__(
            store,
            settings=Settings(
                _env_file=None,
                growth_balance_settlement_provider="stripe_issuing",
                stripe_secret_key="sk_test_partizan",
                stripe_issuing_cardholder_id="ich_partizan",
                stripe_issuing_currency="usd",
            ),
        )
        self.created: list[dict] = []
        self.modified: list[tuple[str, dict]] = []

    def _create_card(self, **kwargs):
        self.created.append(kwargs)
        return {
            "id": "ic_partizan_project",
            "last4": "4242",
            "status": kwargs["status"],
        }

    def _modify_card(self, card_id: str, **kwargs):
        self.modified.append((card_id, kwargs))
        return {
            "id": card_id,
            "last4": "4242",
            "status": kwargs.get("status", "inactive"),
        }


def test_capped_wallet_can_be_funded_without_provisioning_or_binding_an_issuing_card() -> None:
    store = MemoryRuntimeStateStore()
    settlement = FakeIssuingRail(store)
    settlement.provision_or_update(PROJECT_ID, 5000)  # Existing but unused, inactive card.
    validate_provider_launch_limit(store, PROJECT_ID)
    store.put(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(PROJECT_ID), {
        "project_id": str(PROJECT_ID), "limit_cents": 1000,
    })
    balance = GrowthBalanceService(store, settlement_service=settlement)
    store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, "topup", {
        "project_id": str(PROJECT_ID), "state": "PAID", "amount_cents": 100000,
    })
    assert settlement.funding_readiness(PROJECT_ID, required_liquidity_cents=90000)[0]
    assert not settlement.readiness(PROJECT_ID)[0]
    assert balance._outstanding_acquisition_cents() == 0
    balance._sync_project_rail(PROJECT_ID)
    with pytest.raises(ValueError, match="campaign-level"):
        settlement.confirm_meta_binding(PROJECT_ID, "act_meta")
    with pytest.raises(ValueError, match="PROJECT_LIMIT"):
        settlement.activate(PROJECT_ID)
    assert len(settlement.created) == 1
    assert settlement.modified == []


def test_binding_already_in_progress_prevents_installing_a_conflicting_limit() -> None:
    store = MemoryRuntimeStateStore()
    FakeIssuingRail(store).provision_or_update(PROJECT_ID, 5000)
    begin_issuing_binding(store, PROJECT_ID)
    with pytest.raises(ValueError, match="Issuing commitments"):
        validate_provider_launch_limit(store, PROJECT_ID)


def test_paused_issuing_rail_stays_inactive_when_capacity_syncs() -> None:
    store = MemoryRuntimeStateStore()
    service = FakeIssuingRail(store)

    service.provision_or_update(PROJECT_ID, 90_909)
    service.confirm_meta_binding(PROJECT_ID, "act_123")
    service.pause(PROJECT_ID, "MANDATE_PAUSED")
    updated = service.provision_or_update(PROJECT_ID, 120_000)

    assert service.created[0]["idempotency_key"] == f"partizan-issuing-card-{PROJECT_ID}"
    assert service.modified[-1][1]["status"] == "inactive"
    assert service.modified[-1][1]["spending_controls"]["spending_limits"] == [
        {"amount": 120_000, "interval": "all_time"}
    ]
    assert all("idempotency_key" not in kwargs for _, kwargs in service.modified)
    assert updated["card_status"] == "inactive"
    assert updated["paused_reason"] == "MANDATE_PAUSED"
    assert updated["acquisition_limit_cents"] == 120_000


def test_repeated_pause_after_reactivation_performs_fresh_provider_mutation() -> None:
    store = MemoryRuntimeStateStore()
    service = FakeIssuingRail(store)

    service.provision_or_update(PROJECT_ID, 90_909)
    service.confirm_meta_binding(PROJECT_ID, "act_123")
    service.pause(PROJECT_ID, "MANDATE_PAUSED")
    service.activate(PROJECT_ID)
    service.pause(PROJECT_ID, "MANDATE_PAUSED")

    statuses = [kwargs["status"] for _, kwargs in service.modified]
    assert statuses == ["active", "inactive", "active", "inactive"]
    assert all("idempotency_key" not in kwargs for _, kwargs in service.modified)

    rail = store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(PROJECT_ID))
    assert rail is not None
    assert rail["card_status"] == "inactive"
    assert rail["paused_reason"] == "MANDATE_PAUSED"


def test_binding_does_not_override_existing_safety_pause() -> None:
    store = MemoryRuntimeStateStore()
    service = FakeIssuingRail(store)

    service.provision_or_update(PROJECT_ID, 90_909)
    rail = store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(PROJECT_ID))
    assert rail is not None
    rail["paused_reason"] = "OPERATOR_PAUSED"
    store.put(GROWTH_BALANCE_RAIL_NAMESPACE, str(PROJECT_ID), rail)

    bound = service.confirm_meta_binding(PROJECT_ID, "act_123")

    assert service.modified[-1][1]["status"] == "inactive"
    assert bound["binding_status"] == "BOUND"
    assert bound["card_status"] == "inactive"
    assert bound["paused_reason"] == "OPERATOR_PAUSED"
