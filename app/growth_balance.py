from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID, uuid4

import stripe

from app.config import Settings, get_settings
from app.customer_funnel import (
    CUSTOMER_PROJECT_NAMESPACE,
    CustomerProjectNotFoundError,
    customer_funnel_service,
)
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.stripe_objects import stripe_field

GROWTH_BALANCE_TOPUP_NAMESPACE = "customer_growth_balance_topups"
GROWTH_BALANCE_RAIL_NAMESPACE = "customer_growth_balance_rails"
GROWTH_BALANCE_TRANSACTION_NAMESPACE = "customer_growth_balance_transactions"
GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE = "customer_growth_balance_service_charges"
GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE = "customer_growth_balance_launch_limits"
GROWTH_BALANCE_FEE_HOLD_NAMESPACE = "customer_growth_balance_fee_holds"
GROWTH_BALANCE_LOCK_NAMESPACE = "customer_growth_balance_locks"
ISSUING_LAUNCH_LIMIT_BLOCKER = "PROJECT_LIMIT_REQUIRES_CAMPAIGN_BUDGET"
ADVERTISING_MERCHANT_CATEGORY = "advertising_services"
_PENDING_LIQUIDITY_HOLD = timedelta(minutes=31)
_LIQUIDITY_LOCK_TTL = timedelta(seconds=60)
_LIQUIDITY_LOCK_KEY = "stripe_issuing_liquidity"
_CENT = Decimal("0.01")
_MICRO_USD = Decimal("0.000001")
_MICROS_PER_CENT = 10_000


@dataclass(frozen=True)
class GrowthBalanceSummary:
    funded_usd: float
    acquisition_spend_usd: float
    management_fee_pct: int
    management_fee_usd: float
    execution_fee_usd: float
    used_usd: float
    available_usd: float
    acquisition_capacity_usd: float
    remaining_acquisition_capacity_usd: float
    settlement_ready: bool
    settlement_status: str
    reserved_usd: float = 0.0
    launch_limit_usd: float | None = None
    launch_limit_remaining_usd: float | None = None
    spendable_usd: float = 0.0
    provider_excess_usd: float = 0.0
    launch_limit_reconciliation_required: bool = False


class GrowthBalanceSettlementService:
    """Stripe Issuing-backed Partizan-funded acquisition rail.

    Customer funds stay represented by the Growth Balance ledger. Provider spend is
    paid from a Partizan-owned, pre-funded Stripe Issuing liquidity pool through one
    virtual card per customer project. Cards are restricted to advertising merchants
    and an all-time limit derived from funded Growth Balance acquisition capacity.

    Sensitive PAN/CVC data is never retrieved or stored here. Provider billing binding
    is an operator-controlled step and paid activation remains blocked until that
    binding is explicitly confirmed.
    """

    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        *,
        settings: Settings | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._settings_override = settings

    def _require_issuing_allowed(self, project_id: UUID) -> None:
        if self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id)) is not None:
            raise ValueError(ISSUING_LAUNCH_LIMIT_BLOCKER)

    def readiness(self, project_id: UUID) -> tuple[bool, str]:
        if self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id)) is not None:
            return False, ISSUING_LAUNCH_LIMIT_BLOCKER
        configured, status = self._configuration_readiness()
        if not configured:
            return False, status
        rail = self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id))
        if rail is None:
            return False, "STRIPE_ISSUING_CARD_NOT_PROVISIONED"
        if rail.get("binding_status") != "BOUND":
            return False, "META_BILLING_NOT_BOUND_TO_PARTIZAN_CARD"
        return True, "READY"

    def funding_readiness(
        self,
        project_id: UUID,
        *,
        required_liquidity_cents: int,
    ) -> tuple[bool, str]:
        if self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id)) is not None:
            if self._settings().stripe_secret_key is None:
                return False, "STRIPE_CHECKOUT_NOT_CONFIGURED"
            return True, "STRIPE_CHECKOUT_READY_SPEND_RAIL_DEFERRED"
        configured, status = self._configuration_readiness()
        if not configured:
            return False, status
        settings = self._settings()
        try:
            cardholder = self._retrieve_cardholder(str(settings.stripe_issuing_cardholder_id))
            if str(stripe_field(cardholder, "status", "")).lower() != "active":
                return False, "STRIPE_ISSUING_CARDHOLDER_INACTIVE"
            requirements = stripe_field(cardholder, "requirements")
            if stripe_field(requirements, "disabled_reason") or stripe_field(
                requirements, "past_due"
            ):
                return False, "STRIPE_ISSUING_CARDHOLDER_REQUIREMENTS_DUE"
            issuing_available = self._retrieve_issuing_available_cents(
                settings.stripe_issuing_currency
            )
        except stripe.StripeError:
            return False, "STRIPE_ISSUING_UNAVAILABLE"
        if issuing_available < max(int(required_liquidity_cents), 0):
            return False, "STRIPE_ISSUING_LIQUIDITY_INSUFFICIENT"
        return True, "READY_FOR_FUNDING"

    def provision_or_update(self, project_id: UUID, acquisition_capacity_cents: int) -> dict:
        self._require_issuing_allowed(project_id)
        if acquisition_capacity_cents <= 0:
            raise ValueError("Growth Balance acquisition capacity must be positive")
        settings = self._require_configured()
        controls = self._spending_controls(acquisition_capacity_cents)
        rail = self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id))
        bound = bool(rail and rail.get("binding_status") == "BOUND")
        target_status = "active" if bound else "inactive"
        try:
            if rail and rail.get("card_id"):
                card = self._modify_card(
                    str(rail["card_id"]),
                    status=target_status,
                    spending_controls=controls,
                    metadata={
                        "partizan_project_id": str(project_id),
                        "partizan_purpose": "growth_balance_acquisition",
                    },
                    idempotency_key=(
                        f"partizan-issuing-limit-{project_id}-{acquisition_capacity_cents}-{target_status}"
                    ),
                )
            else:
                card = self._create_card(
                    cardholder=str(settings.stripe_issuing_cardholder_id),
                    currency=settings.stripe_issuing_currency,
                    type="virtual",
                    status="inactive",
                    spending_controls=controls,
                    metadata={
                        "partizan_project_id": str(project_id),
                        "partizan_purpose": "growth_balance_acquisition",
                    },
                    idempotency_key=f"partizan-issuing-card-{project_id}",
                )
        except stripe.StripeError as exc:
            raise RuntimeError("Stripe Issuing card provisioning failed") from exc

        payload = dict(rail or {})
        payload.update(
            {
                "project_id": str(project_id),
                "provider": "stripe_issuing",
                "card_id": str(stripe_field(card, "id") or payload.get("card_id") or ""),
                "card_last4": str(stripe_field(card, "last4") or payload.get("card_last4") or ""),
                "card_status": str(stripe_field(card, "status", target_status)),
                "currency": settings.stripe_issuing_currency,
                "allowed_categories": [ADVERTISING_MERCHANT_CATEGORY],
                "acquisition_limit_cents": int(acquisition_capacity_cents),
                "binding_status": payload.get("binding_status") or "UNBOUND",
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        payload.setdefault("created_at", datetime.now(UTC).isoformat())
        self._store.put(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id), payload)
        return payload

    def confirm_meta_binding(self, project_id: UUID, ad_account_id: str) -> dict:
        from app.growth_balance_authorization_reservations import begin_issuing_binding

        rail = self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id))
        if rail is None or not rail.get("card_id"):
            raise ValueError("Partizan-funded Stripe Issuing card is not provisioned")
        if int(rail.get("acquisition_limit_cents") or 0) <= 0:
            raise ValueError("Fund the Growth Balance before binding provider billing")
        self._require_configured()
        begin_issuing_binding(self._store, project_id)
        try:
            card = self._modify_card(
                str(rail["card_id"]),
                status="active",
                spending_controls=self._spending_controls(
                    int(rail["acquisition_limit_cents"])
                ),
                metadata={
                    "partizan_project_id": str(project_id),
                    "partizan_purpose": "growth_balance_acquisition",
                    "partizan_meta_ad_account_id": ad_account_id,
                },
                idempotency_key=f"partizan-issuing-bind-{project_id}-{ad_account_id}",
            )
        except stripe.StripeError as exc:
            raise RuntimeError("Stripe Issuing card activation failed") from exc
        rail["binding_status"] = "BOUND"
        rail["bound_provider"] = "meta"
        rail["bound_provider_account_id"] = ad_account_id
        rail["bound_at"] = datetime.now(UTC).isoformat()
        rail["card_status"] = str(stripe_field(card, "status", "active"))
        rail["updated_at"] = datetime.now(UTC).isoformat()
        self._store.put(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id), rail)
        return rail

    def pause(self, project_id: UUID, reason: str) -> None:
        rail = self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id))
        if rail is None or not rail.get("card_id"):
            return
        self._require_configured()
        try:
            card = self._modify_card(
                str(rail["card_id"]),
                status="inactive",
                idempotency_key=f"partizan-issuing-pause-{project_id}-{reason}",
            )
        except stripe.StripeError as exc:
            raise RuntimeError("Stripe Issuing card pause failed") from exc
        rail["card_status"] = str(stripe_field(card, "status", "inactive"))
        rail["paused_reason"] = reason
        rail["paused_at"] = datetime.now(UTC).isoformat()
        rail["updated_at"] = datetime.now(UTC).isoformat()
        self._store.put(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id), rail)

    def activate(self, project_id: UUID) -> None:
        self._require_issuing_allowed(project_id)
        rail = self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id))
        if rail is None or rail.get("binding_status") != "BOUND" or not rail.get("card_id"):
            raise ValueError("Partizan-funded card must be bound to Meta before activation")
        self._require_configured()
        try:
            card = self._modify_card(
                str(rail["card_id"]),
                status="active",
                spending_controls=self._spending_controls(
                    int(rail.get("acquisition_limit_cents") or 0)
                ),
                idempotency_key=f"partizan-issuing-activate-{project_id}",
            )
        except stripe.StripeError as exc:
            raise RuntimeError("Stripe Issuing card activation failed") from exc
        rail["card_status"] = str(stripe_field(card, "status", "active"))
        rail["paused_reason"] = None
        rail["updated_at"] = datetime.now(UTC).isoformat()
        self._store.put(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id), rail)

    def uses_ledger(self, project_id: UUID) -> bool:
        return self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id)) is not None

    def settled_spend_cents(self, project_id: UUID) -> int:
        total = sum(
            int(item.get("spend_delta_cents") or 0)
            for item in self._store.list_namespace(GROWTH_BALANCE_TRANSACTION_NAMESPACE)
            if str(item.get("project_id")) == str(project_id)
        )
        return max(total, 0)

    def record_transaction(self, transaction: object) -> bool:
        transaction_id = str(stripe_field(transaction, "id", "")).strip()
        card_id = self._object_id(stripe_field(transaction, "card"))
        if not transaction_id or not card_id:
            return False
        rail = self._rail_for_card(card_id)
        if rail is None:
            return False
        currency = str(stripe_field(transaction, "currency", "")).lower()
        if currency != str(rail.get("currency") or "").lower():
            self.pause(UUID(str(rail["project_id"])), "UNEXPECTED_TRANSACTION_CURRENCY")
            raise ValueError("Issuing transaction currency does not match Growth Balance rail")
        merchant_data = stripe_field(transaction, "merchant_data")
        category = str(stripe_field(merchant_data, "category", ""))
        transaction_type = str(stripe_field(transaction, "type", ""))
        amount_cents = int(stripe_field(transaction, "amount", 0))
        payload = {
            "transaction_id": transaction_id,
            "project_id": str(rail["project_id"]),
            "card_id": card_id,
            "amount_cents": amount_cents,
            "spend_delta_cents": -amount_cents,
            "currency": currency,
            "type": transaction_type,
            "merchant_category": category,
            "merchant_name": str(stripe_field(merchant_data, "name", "")),
            "authorization_id": self._object_id(stripe_field(transaction, "authorization")),
            "updated_at": datetime.now(UTC).isoformat(),
        }
        self._store.put(GROWTH_BALANCE_TRANSACTION_NAMESPACE, transaction_id, payload)
        if transaction_type == "capture" and category != ADVERTISING_MERCHANT_CATEGORY:
            self.pause(UUID(str(rail["project_id"])), "UNEXPECTED_MERCHANT_CATEGORY")
        return True

    def authorize_request(self, authorization: object) -> bool:
        card_id = self._object_id(stripe_field(authorization, "card"))
        if not card_id:
            return False
        rail = self._rail_for_card(card_id)
        if rail is None:
            return False
        if self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(rail["project_id"])) is not None:
            return False
        if rail.get("binding_status") != "BOUND" or rail.get("card_status") != "active":
            return False
        pending = stripe_field(authorization, "pending_request")
        amount_cents = int(stripe_field(pending, "amount", 0))
        currency = str(
            stripe_field(pending, "currency") or stripe_field(authorization, "currency", "")
        ).lower()
        merchant_data = stripe_field(authorization, "merchant_data")
        if currency != str(rail.get("currency") or "").lower():
            return False
        if str(stripe_field(merchant_data, "category", "")) != ADVERTISING_MERCHANT_CATEGORY:
            return False
        if amount_cents <= 0:
            return False
        remaining = max(
            int(rail.get("acquisition_limit_cents") or 0)
            - self.settled_spend_cents(UUID(str(rail["project_id"]))),
            0,
        )
        if amount_cents > remaining:
            return False
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(rail["project_id"]))
        if project is None:
            return False
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            return False
        try:
            from app.autonomy_schemas import GrowthMandateStatus
            from app.autonomy_service import growth_mandate_service

            mandate = growth_mandate_service.get(UUID(str(product_id_raw)))
        except (KeyError, ValueError):
            return False
        return mandate.status == GrowthMandateStatus.ACTIVE

    def rail_view(self, project_id: UUID) -> dict:
        rail = self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id))
        ready, status = self.readiness(project_id)
        if rail is None:
            return {
                "project_id": str(project_id),
                "provider": self._settings().growth_balance_settlement_provider,
                "settlement_ready": ready,
                "settlement_status": status,
            }
        return {
            "project_id": str(project_id),
            "provider": rail.get("provider"),
            "settlement_ready": ready,
            "settlement_status": status,
            "card_id": rail.get("card_id"),
            "card_last4": rail.get("card_last4"),
            "card_status": rail.get("card_status"),
            "currency": rail.get("currency"),
            "binding_status": rail.get("binding_status"),
            "bound_provider": rail.get("bound_provider"),
            "bound_provider_account_id": rail.get("bound_provider_account_id"),
            "acquisition_limit_usd": GrowthBalanceService._cents_to_usd(
                int(rail.get("acquisition_limit_cents") or 0)
            ),
        }

    def _configuration_readiness(self) -> tuple[bool, str]:
        settings = self._settings()
        if settings.growth_balance_settlement_provider != "stripe_issuing":
            return False, "PARTIZAN_FUNDED_PAYMENT_RAIL_NOT_CONFIGURED"
        if settings.stripe_secret_key is None:
            return False, "STRIPE_NOT_CONFIGURED"
        if not settings.stripe_issuing_cardholder_id:
            return False, "STRIPE_ISSUING_CARDHOLDER_NOT_CONFIGURED"
        return True, "CONFIGURED"

    def _require_configured(self) -> Settings:
        ready, status = self._configuration_readiness()
        if not ready:
            raise ValueError(f"Partizan-funded payment rail is not ready ({status})")
        return self._settings()

    def _settings(self) -> Settings:
        return self._settings_override or get_settings()

    def _set_stripe_key(self) -> None:
        settings = self._require_configured()
        stripe.api_key = settings.stripe_secret_key.get_secret_value()

    def _retrieve_cardholder(self, cardholder_id: str):
        self._set_stripe_key()
        return stripe.issuing.Cardholder.retrieve(cardholder_id)

    def _retrieve_issuing_available_cents(self, currency: str) -> int:
        self._set_stripe_key()
        balance = stripe.Balance.retrieve()
        issuing = stripe_field(balance, "issuing")
        available = stripe_field(issuing, "available", [])
        return sum(
            int(stripe_field(item, "amount", 0))
            for item in available
            if str(stripe_field(item, "currency", "")).lower() == currency.lower()
        )

    def _create_card(self, **kwargs):
        self._set_stripe_key()
        return stripe.issuing.Card.create(**kwargs)

    def _modify_card(self, card_id: str, **kwargs):
        self._set_stripe_key()
        return stripe.issuing.Card.modify(card_id, **kwargs)

    def _rail_for_card(self, card_id: str) -> dict | None:
        return next(
            (
                item
                for item in self._store.list_namespace(GROWTH_BALANCE_RAIL_NAMESPACE)
                if str(item.get("card_id") or "") == card_id
            ),
            None,
        )

    @staticmethod
    def _spending_controls(amount_cents: int) -> dict:
        if amount_cents <= 0:
            raise ValueError("Stripe Issuing card limit must be positive")
        return {
            "allowed_categories": [ADVERTISING_MERCHANT_CATEGORY],
            "spending_limits": [{"amount": int(amount_cents), "interval": "all_time"}],
        }

    @staticmethod
    def _object_id(value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        return str(stripe_field(value, "id", ""))


class GrowthBalanceService:
    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        *,
        settlement_service: GrowthBalanceSettlementService | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._settlement = settlement_service or GrowthBalanceSettlementService(self._store)

    def prepare_checkout(
        self,
        project_id: UUID,
        customer_token: str,
        amount_usd: float,
    ) -> tuple[int, str | None, int]:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        amount_cents = self._usd_to_cents(amount_usd)
        lock_token = self._acquire_liquidity_lock()
        try:
            if self._has_active_pending_checkout(project_id):
                raise ValueError("A Growth Balance checkout is already pending for this project")
            fee_pct = int(get_settings().partizan_managed_spend_fee_pct)
            existing_funded = self._funded_cents(project_id)
            incremental_capacity = max(
                self._max_acquisition_cents(existing_funded + amount_cents, fee_pct)
                - self._max_acquisition_cents(existing_funded, fee_pct),
                0,
            )
            required_liquidity = self._outstanding_acquisition_cents() + incremental_capacity
            funding_readiness = getattr(self._settlement, "funding_readiness", None)
            if funding_readiness is None:
                ready, status = self._settlement.readiness(project_id)
            else:
                ready, status = funding_readiness(
                    project_id,
                    required_liquidity_cents=required_liquidity,
                )
            if not ready:
                raise ValueError(
                    "Growth Balance funding is disabled until the Partizan-funded provider "
                    f"payment rail is ready ({status})"
                )
            generation = int(project.get("growth_balance_checkout_generation") or 0) + 1
            reservation_key = self._reservation_key(project_id, generation)
            reservation = {
                "reservation_key": reservation_key,
                "project_id": str(project_id),
                "checkout_generation": generation,
                "amount_cents": amount_cents,
                "currency": "usd",
                "state": "RESERVED",
                "created_at": datetime.now(UTC).isoformat(),
            }
            if not self._store.put_if_absent(
                GROWTH_BALANCE_TOPUP_NAMESPACE,
                reservation_key,
                reservation,
            ):
                raise ValueError("Growth Balance liquidity reservation already exists")
            project["growth_balance_checkout_generation"] = generation
            self._persist_project(project)
            return generation, project.get("stripe_customer_id"), amount_cents
        finally:
            self._release_liquidity_lock(lock_token)

    def mark_checkout_pending(
        self,
        project_id: UUID,
        customer_token: str,
        *,
        session_id: str,
        amount_cents: int,
        checkout_generation: int | None = None,
    ) -> None:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        generation = (
            int(checkout_generation)
            if checkout_generation is not None
            else int(project.get("growth_balance_checkout_generation") or 0)
        )
        if generation <= 0:
            raise ValueError("Growth Balance Checkout generation is missing")
        reservation_key = self._reservation_key(project_id, generation)
        reservation = self._store.get(GROWTH_BALANCE_TOPUP_NAMESPACE, reservation_key)
        if reservation is None or reservation.get("state") != "RESERVED":
            raise ValueError("Growth Balance liquidity reservation is missing")
        if (
            int(reservation.get("amount_cents") or 0) != int(amount_cents)
            or str(reservation.get("project_id") or "") != str(project_id)
        ):
            raise ValueError("Growth Balance liquidity reservation does not match Checkout")
        payload = {
            "session_id": session_id,
            "project_id": str(project_id),
            "checkout_generation": generation,
            "amount_cents": int(amount_cents),
            "currency": "usd",
            "state": "PENDING",
            "created_at": str(reservation["created_at"]),
        }
        created = self._store.put_if_absent(
            GROWTH_BALANCE_TOPUP_NAMESPACE,
            session_id,
            payload,
        )
        if not created:
            existing = self._store.get(GROWTH_BALANCE_TOPUP_NAMESPACE, session_id)
            if existing is None or (
                str(existing.get("project_id")) != str(project_id)
                or int(existing.get("amount_cents") or 0) != int(amount_cents)
                or int(existing.get("checkout_generation") or 0) != generation
            ):
                raise ValueError("Growth Balance Checkout Session is already bound differently")
        reservation["state"] = "CHECKOUT_CREATED"
        reservation["session_id"] = session_id
        reservation["updated_at"] = datetime.now(UTC).isoformat()
        self._store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, reservation_key, reservation)

    def pending(self, session_id: str) -> dict | None:
        return self._store.get(GROWTH_BALANCE_TOPUP_NAMESPACE, session_id)

    def active_pending_checkout(self, project_id: UUID) -> dict | None:
        now = datetime.now(UTC)
        rows = [
            item
            for item in self._store.list_namespace(GROWTH_BALANCE_TOPUP_NAMESPACE)
            if str(item.get("project_id") or "") == str(project_id)
            and item.get("state") == "PENDING"
            and item.get("session_id")
            and self._pending_is_active(item, now)
        ]
        if not rows:
            return None
        return max(
            rows,
            key=lambda item: int(item.get("checkout_generation") or 0),
        )

    def close_pending_checkout(
        self,
        project_id: UUID,
        *,
        session_id: str,
        state: str,
    ) -> None:
        if state not in {"EXPIRED", "CANCELLED"}:
            raise ValueError("Unsupported Growth Balance checkout terminal state")
        record = self._store.get(GROWTH_BALANCE_TOPUP_NAMESPACE, session_id)
        if record is None or str(record.get("project_id") or "") != str(project_id):
            raise ValueError("Growth Balance Checkout Session is not linked to this project")
        if record.get("state") == "PAID":
            raise ValueError("Paid Growth Balance Checkout cannot be closed")
        if record.get("state") != "PENDING":
            return
        now = datetime.now(UTC).isoformat()
        record["state"] = state
        record["updated_at"] = now
        self._store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, session_id, record)

        generation = int(record.get("checkout_generation") or 0)
        if generation <= 0:
            return
        reservation_key = self._reservation_key(project_id, generation)
        reservation = self._store.get(GROWTH_BALANCE_TOPUP_NAMESPACE, reservation_key)
        if (
            reservation is not None
            and str(reservation.get("session_id") or "") == session_id
            and reservation.get("state") == "CHECKOUT_CREATED"
        ):
            reservation["state"] = state
            reservation["updated_at"] = now
            self._store.put(
                GROWTH_BALANCE_TOPUP_NAMESPACE,
                reservation_key,
                reservation,
            )

    def credit_paid_checkout(
        self,
        project_id: UUID,
        *,
        session_id: str,
        amount_cents: int,
        currency: str,
        stripe_customer_id: str | None = None,
    ) -> bool:
        record = self.pending(session_id)
        if record is None:
            record = self._recover_paid_checkout_record(
                project_id,
                session_id=session_id,
                amount_cents=amount_cents,
                currency=currency,
            )
        if record is None:
            return False
        if str(record.get("project_id")) != str(project_id):
            return False
        if int(record.get("amount_cents") or 0) != int(amount_cents):
            return False
        if str(record.get("currency") or "").lower() != currency.lower():
            return False
        if record.get("state") != "PAID":
            record["state"] = "PAID"
            record["paid_at"] = datetime.now(UTC).isoformat()
            self._store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, session_id, record)

            project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
            if project is None:
                raise CustomerProjectNotFoundError(project_id)
            if stripe_customer_id:
                project["stripe_customer_id"] = stripe_customer_id
            project["growth_balance_last_funded_at"] = datetime.now(UTC).isoformat()
            if not project.get("launch_unlocked"):
                project["launch_unlocked"] = True
                project["launch_entitlement_source"] = "GROWTH_BALANCE"
                project["launch_unlocked_at"] = datetime.now(UTC).isoformat()
                if project.get("status") in {"PREVIEW", "CHECKOUT_PENDING"}:
                    project["status"] = "UNLOCKED"
            self._persist_project(project)
        self._sync_project_rail(project_id)
        return True

    def _recover_paid_checkout_record(
        self,
        project_id: UUID,
        *,
        session_id: str,
        amount_cents: int,
        currency: str,
    ) -> dict | None:
        """Recover a Stripe-paid checkout when session persistence lost a race.

        The liquidity reservation is written before Stripe Checkout is created. If the
        Checkout creation succeeds but the following session-id write fails, Stripe's
        signed completion webhook can safely reconnect the paid session to that exact
        project/amount reservation instead of accepting money without customer credit.
        """

        candidates = [
            item
            for item in self._store.list_namespace(GROWTH_BALANCE_TOPUP_NAMESPACE)
            if item.get("reservation_key")
            and item.get("state") in {"RESERVED", "CHECKOUT_CREATED"}
            and str(item.get("project_id") or "") == str(project_id)
            and int(item.get("amount_cents") or 0) == int(amount_cents)
            and str(item.get("currency") or "").lower() == currency.lower()
            and (not item.get("session_id") or str(item.get("session_id")) == session_id)
        ]
        if not candidates:
            return None
        reservation = max(
            candidates,
            key=lambda item: int(item.get("checkout_generation") or 0),
        )
        generation = int(reservation.get("checkout_generation") or 0)
        if generation <= 0:
            return None
        record = {
            "session_id": session_id,
            "project_id": str(project_id),
            "checkout_generation": generation,
            "amount_cents": int(amount_cents),
            "currency": currency.lower(),
            "state": "PENDING",
            "created_at": str(reservation.get("created_at") or datetime.now(UTC).isoformat()),
            "recovered_from_reservation": True,
        }
        created = self._store.put_if_absent(
            GROWTH_BALANCE_TOPUP_NAMESPACE,
            session_id,
            record,
        )
        if not created:
            return self._store.get(GROWTH_BALANCE_TOPUP_NAMESPACE, session_id)
        reservation["state"] = "CHECKOUT_CREATED"
        reservation["session_id"] = session_id
        reservation["recovered_at"] = datetime.now(UTC).isoformat()
        self._store.put(
            GROWTH_BALANCE_TOPUP_NAMESPACE,
            str(reservation["reservation_key"]),
            reservation,
        )
        return record

    def _launch_limit_cents(self, project_id: UUID) -> int | None:
        record = self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id))
        return int(record["limit_cents"]) if record is not None else None

    def set_launch_limit(
        self, project_id: UUID, *, limit_usd: Decimal, previous_limit_usd: Decimal | None,
    ) -> GrowthBalanceSummary:
        from app.distribution_analytics_service import distribution_analytics_service
        from app.growth_balance_authorization_reservations import validate_provider_launch_limit
        from app.growth_balance_budget_lock import growth_balance_budget_lock
        from app.launch_limit_delivery import validate_existing_provider_commitments
        from app.meta_budget import MetaBudgetService

        limit_cents = self._usd_to_cents(limit_usd)
        previous_cents = None if previous_limit_usd is None else self._usd_to_cents(previous_limit_usd)
        with growth_balance_budget_lock(self._store):
            project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
            if project is None:
                raise CustomerProjectNotFoundError(project_id)
            saved = self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id)) or {}
            current = saved.get("limit_cents")
            if current != previous_cents and current != limit_cents:
                raise ValueError("The launch limit changed. Refresh and review the current amount.")
            validate_provider_launch_limit(self._store, project_id)
            if current is None:
                validate_existing_provider_commitments(self._store, project_id)
            spend = 0.0
            historical_media = saved.get("historical_media_cents", 0)
            if project.get("product_id"):
                analytics = distribution_analytics_service.product_analytics(UUID(project["product_id"]))
                spend = float(analytics.total_costs.distribution_spend)
                budgets = MetaBudgetService(self._store, balance_service=self)
                ledger = budgets.project_totals(project_id, rows=[])
                cents = self._usd_to_cents(spend, allow_zero=True)
                if cents > ledger["observed_other_cents"]:
                    raise ValueError(
                        "Reconcile historical provider spending before changing the launch limit."
                    )
                spend = self._cents_to_usd(ledger["observed_other_cents"])
                if current is None:
                    historical_media = budgets.project_totals(project_id)["observed_other_cents"]
            before = self._summary_for_limit(project_id, spend, limit_cents)
            if current == limit_cents:
                return before
            committed = self._usd_to_micros(before.used_usd, allow_zero=True) + self._usd_to_micros(
                before.reserved_usd, allow_zero=True
            )
            if limit_cents * _MICROS_PER_CENT < committed:
                raise ValueError("The launch limit must cover all recorded spending and reservations.")
            historical_fee = saved.get("historical_fee_cents", self._fee_cents(
                historical_media, before.management_fee_pct
            ))
            self._store.put(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id), {
                "project_id": str(project_id), "limit_cents": limit_cents,
                "historical_media_cents": historical_media, "historical_fee_cents": historical_fee,
                "confirmed_at": datetime.now(UTC).isoformat(),
            })
            return self.summary(project_id, spend)

    def summary(self, project_id: UUID, acquisition_spend_usd: float) -> GrowthBalanceSummary:
        limit_cents = self._launch_limit_cents(project_id)
        return self._summary_for_limit(project_id, acquisition_spend_usd, limit_cents)

    def _summary_for_limit(
        self, project_id: UUID, acquisition_spend_usd: float, limit_cents: int | None,
    ) -> GrowthBalanceSummary:
        from app.meta_budget import MetaBudgetService

        settings = get_settings()
        fee_pct = int(settings.partizan_managed_spend_fee_pct)
        funded_cents = self._funded_cents(project_id)
        uses_ledger = getattr(self._settlement, "uses_ledger", lambda _project_id: False)(
            project_id
        )
        issuing_spend = max(int(self._settlement.settled_spend_cents(project_id)), 0) if uses_ledger else 0
        caller_spend = self._usd_to_cents(acquisition_spend_usd, allow_zero=True)
        spend_cents = issuing_spend if uses_ledger else caller_spend
        budgets = MetaBudgetService(self._store, balance_service=self)
        direct_rows = budgets.project_rows(project_id)
        reserved_cents = 0
        provider_excess_cents = issuing_spend if limit_cents is not None else 0
        fee_cents = self._fee_cents(spend_cents, fee_pct)
        if direct_rows:
            fee_pct = 10
            direct = budgets.project_totals(project_id, rows=direct_rows)
            spend_cents = direct["spent_cents"]
            fee_cents = direct["fee_cents"]
            reserved_cents = direct["reserved_cents"]
            provider_excess_cents += direct["provider_excess_cents"]
        elif limit_cents is not None:
            # Previously unused Issuing cards can coexist with a capped project.
            # Historical provider debits survive even when a caller passes no analytics.
            ledger = budgets.project_totals(project_id, rows=[])
            spend_cents = ledger["spent_cents"]
            provider_excess_cents += ledger["provider_excess_cents"]
            saved = self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id)) or {}
            fee_cents = int(saved.get("historical_fee_cents", self._fee_cents(spend_cents, fee_pct)))
        execution_fee_micros = self._service_charge_micros(project_id)
        funded_micros = funded_cents * _MICROS_PER_CENT
        provider_cost_micros = (spend_cents + fee_cents) * _MICROS_PER_CENT
        used_micros = provider_cost_micros + execution_fee_micros
        reserved_micros = reserved_cents * _MICROS_PER_CENT + self._fee_hold_micros(project_id)
        committed_micros = used_micros + reserved_micros
        available_micros = max(funded_micros - committed_micros, 0)
        remaining_limit_micros = (
            max(limit_cents * _MICROS_PER_CENT - committed_micros, 0) if limit_cents is not None else None
        )
        spendable_micros = available_micros
        if remaining_limit_micros is not None:
            spendable_micros = min(available_micros, remaining_limit_micros)
        reconciliation = limit_cents is not None and (
            provider_excess_cents > 0 or any(r.get("issue") for r in direct_rows)
        )
        if reconciliation:
            spendable_micros = 0
        effective_funded_cents = max(
            funded_cents - (execution_fee_micros // _MICROS_PER_CENT),
            0,
        )
        capacity_cents = self._max_acquisition_cents(effective_funded_cents, fee_pct)
        remaining_capacity_cents = max(capacity_cents - spend_cents, 0)
        settlement_ready, settlement_status = self._settlement.readiness(project_id)
        if direct_rows:
            remaining_capacity_cents = self._max_acquisition_cents(
                available_micros // _MICROS_PER_CENT, fee_pct,
            )
            settlement_ready, settlement_status = False, "META_DIRECT_BILLING_LAUNCH_PREFLIGHT_PENDING"
        if limit_cents is not None:
            capacity_cents = min(capacity_cents, self._max_acquisition_cents(limit_cents, fee_pct))
            remaining_capacity_cents = min(
                remaining_capacity_cents,
                self._max_acquisition_cents(spendable_micros // _MICROS_PER_CENT, fee_pct),
            )
        return GrowthBalanceSummary(
            launch_limit_usd=self._cents_to_usd(limit_cents) if limit_cents is not None else None,
            launch_limit_remaining_usd=(
                self._micros_to_usd(remaining_limit_micros) if remaining_limit_micros is not None else None
            ),
            spendable_usd=self._micros_to_usd(spendable_micros),
            provider_excess_usd=self._cents_to_usd(provider_excess_cents),
            launch_limit_reconciliation_required=reconciliation,
            funded_usd=self._cents_to_usd(funded_cents),
            acquisition_spend_usd=self._cents_to_usd(spend_cents),
            management_fee_pct=fee_pct,
            management_fee_usd=self._cents_to_usd(fee_cents),
            execution_fee_usd=self._micros_to_usd(execution_fee_micros),
            used_usd=self._micros_to_usd(used_micros),
            available_usd=self._micros_to_usd(available_micros),
            acquisition_capacity_usd=self._cents_to_usd(capacity_cents),
            remaining_acquisition_capacity_usd=self._cents_to_usd(remaining_capacity_cents),
            settlement_ready=settlement_ready,
            settlement_status=settlement_status,
            reserved_usd=self._micros_to_usd(reserved_micros),
        )

    def _fee_hold_micros(self, project_id: UUID) -> int:
        return sum(
            int(hold["amount_micros"])
            for hold in self._store.list_namespace(GROWTH_BALANCE_FEE_HOLD_NAMESPACE)
            if hold.get("project_id") == str(project_id)
            and self._store.get(GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE, hold["storage_key"]) is None
        )

    def fee_already_committed(self, project_id: UUID, charge_key: str) -> bool:
        key = f"{project_id}:{charge_key}"
        return (
            self._store.get(GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE, key) is not None
            or self._store.get(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, key) is not None
        )

    def reserve_service_charge(
        self, project_id: UUID, *, charge_key: str, amount_usd: float, category: str,
        acquisition_spend_usd: float,
    ) -> str | None:
        from app.growth_balance_budget_lock import growth_balance_budget_lock

        amount = self._usd_to_micros(amount_usd)
        key = f"{project_id}:{charge_key}"
        with growth_balance_budget_lock(self._store):
            settled = self._store.get(GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE, key)
            hold = self._store.get(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, key)
            existing = settled or hold
            if existing and (existing["amount_micros"] != amount or existing["category"] != category):
                raise ValueError("Growth Balance service charge key was reused")
            if settled:
                return None
            if hold is None:
                before = self.summary(project_id, acquisition_spend_usd)
                if self._usd_to_micros(before.spendable_usd, allow_zero=True) < amount:
                    raise ValueError("Growth Balance or launch limit cannot cover the execution fee")
                hold = {"project_id": str(project_id), "storage_key": key, "amount_micros": amount,
                        "category": category, "attempts": []}
            token = str(uuid4())
            hold["attempts"] = [*hold["attempts"], token]
            self._store.put(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, key, hold)
            return token

    def release_service_charge_hold(self, project_id: UUID, charge_key: str, token: str | None) -> None:
        from app.growth_balance_budget_lock import growth_balance_budget_lock

        if token is None:
            return
        key = f"{project_id}:{charge_key}"
        with growth_balance_budget_lock(self._store):
            hold = self._store.get(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, key)
            if not hold or token not in hold["attempts"]:
                return
            hold["attempts"].remove(token)
            if hold["attempts"]:
                self._store.put(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, key, hold)
            else:
                self._store.delete(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, key)

    def record_service_charge(
        self,
        project_id: UUID,
        *,
        charge_key: str,
        amount_usd: float,
        category: str,
        acquisition_spend_usd: float,
        metadata: dict | None = None,
    ) -> bool:
        from app.growth_balance_budget_lock import growth_balance_budget_lock

        with growth_balance_budget_lock(self._store):
            return self._record_service_charge_locked(
                project_id, charge_key=charge_key, amount_usd=amount_usd,
                category=category, acquisition_spend_usd=acquisition_spend_usd, metadata=metadata,
            )

    def _record_service_charge_locked(
        self, project_id: UUID, *, charge_key: str, amount_usd: float, category: str,
        acquisition_spend_usd: float, metadata: dict | None = None,
    ) -> bool:
        amount_micros = self._usd_to_micros(amount_usd)
        if amount_micros <= 0:
            raise ValueError("Growth Balance service charge must be positive")
        normalized_key = str(charge_key).strip()
        if not normalized_key:
            raise ValueError("Growth Balance service charge key is required")
        storage_key = f"{project_id}:{normalized_key}"
        existing = self._store.get(GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE, storage_key)
        if existing is not None:
            if (
                str(existing.get("project_id")) != str(project_id)
                or int(existing.get("amount_micros") or 0) != amount_micros
                or str(existing.get("category") or "") != str(category)
            ):
                raise ValueError("Growth Balance service charge key was reused")
            return False

        hold = self._store.get(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, storage_key)
        if hold:
            if hold["amount_micros"] != amount_micros or hold["category"] != category:
                raise ValueError("Growth Balance service charge key was reused")
        else:
            before = self.summary(project_id, acquisition_spend_usd)
            if self._usd_to_micros(before.spendable_usd, allow_zero=True) < amount_micros:
                raise ValueError(
                    "Growth Balance does not have enough available funds within the launch limit"
                )

        payload = {
            "project_id": str(project_id),
            "charge_key": normalized_key,
            "amount_micros": amount_micros,
            "category": str(category),
            "metadata": dict(metadata or {}),
            "created_at": datetime.now(UTC).isoformat(),
        }
        if self._store.put_if_absent(
            GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE,
            storage_key,
            payload,
        ):
            if hold:
                self._store.delete(GROWTH_BALANCE_FEE_HOLD_NAMESPACE, storage_key)
            return True
        existing = self._store.get(GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE, storage_key)
        if existing is None:
            raise RuntimeError("Growth Balance service charge reservation disappeared")
        if (
            str(existing.get("project_id")) != str(project_id)
            or int(existing.get("amount_micros") or 0) != amount_micros
            or str(existing.get("category") or "") != str(category)
        ):
            raise ValueError("Growth Balance service charge key was reused")
        return False

    def confirm_meta_binding(self, project_id: UUID, ad_account_id: str) -> dict:
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        if project is None:
            raise CustomerProjectNotFoundError(project_id)
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise ValueError("Customer project does not have a researched Product")
        from app.paid_provider_connections import paid_provider_connection_service

        connection = paid_provider_connection_service.get_meta(UUID(str(product_id_raw)))
        if connection is None:
            raise ValueError("Connect Meta before binding Partizan-funded billing")
        if str(connection.ad_account_id) != ad_account_id:
            raise ValueError("Meta ad account does not match the customer connection")
        return self._settlement.confirm_meta_binding(project_id, ad_account_id)

    def pause_rail(self, project_id: UUID, reason: str) -> None:
        pause = getattr(self._settlement, "pause", None)
        if pause is not None:
            pause(project_id, reason)

    def activate_rail(self, project_id: UUID) -> None:
        activate = getattr(self._settlement, "activate", None)
        if activate is not None:
            activate(project_id)

    def authorize_request(self, authorization: object) -> bool:
        authorize = getattr(self._settlement, "authorize_request", None)
        return bool(authorize and authorize(authorization))

    def record_issuing_transaction(self, transaction: object) -> bool:
        record = getattr(self._settlement, "record_transaction", None)
        return bool(record and record(transaction))

    def rail_view(self, project_id: UUID) -> dict:
        view = getattr(self._settlement, "rail_view", None)
        if view is None:
            ready, status = self._settlement.readiness(project_id)
            return {
                "project_id": str(project_id),
                "settlement_ready": ready,
                "settlement_status": status,
            }
        return view(project_id)

    def reset(self) -> None:
        if self._store.ephemeral:
            from app.meta_budget import (
                META_BANK_NAMESPACE,
                META_BUDGET_NAMESPACE,
                META_TREASURY_CHECK_NAMESPACE,
                META_TREASURY_NAMESPACE,
            )

            for namespace in (
                META_BANK_NAMESPACE, META_BUDGET_NAMESPACE,
                META_TREASURY_NAMESPACE, META_TREASURY_CHECK_NAMESPACE,
            ):
                self._store.clear_namespace(namespace)
            self._store.clear_namespace(GROWTH_BALANCE_TOPUP_NAMESPACE)
            self._store.clear_namespace(GROWTH_BALANCE_RAIL_NAMESPACE)
            self._store.clear_namespace(GROWTH_BALANCE_TRANSACTION_NAMESPACE)
            self._store.clear_namespace(GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE)
            self._store.clear_namespace(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE)
            self._store.clear_namespace(GROWTH_BALANCE_FEE_HOLD_NAMESPACE)
            self._store.clear_namespace(GROWTH_BALANCE_LOCK_NAMESPACE)

    def _sync_project_rail(self, project_id: UUID) -> None:
        # A capped project's funded wallet can exceed its launch limit. Never
        # issue or expand a merchant card against that wallet on a later top-up.
        if self._launch_limit_cents(project_id) is not None:
            return
        provision = getattr(self._settlement, "provision_or_update", None)
        if provision is None:
            return
        fee_pct = int(get_settings().partizan_managed_spend_fee_pct)
        capacity_cents = self._max_acquisition_cents(self._funded_cents(project_id), fee_pct)
        if capacity_cents > 0:
            provision(project_id, capacity_cents)

    def _funded_cents(self, project_id: UUID) -> int:
        return sum(
            int(item.get("amount_cents") or 0)
            for item in self._store.list_namespace(GROWTH_BALANCE_TOPUP_NAMESPACE)
            if str(item.get("project_id")) == str(project_id) and item.get("state") == "PAID"
        )

    def _outstanding_acquisition_cents(self) -> int:
        fee_pct = int(get_settings().partizan_managed_spend_fee_pct)
        funded_by_project: dict[str, int] = {}
        pending_capacity = 0
        now = datetime.now(UTC)
        campaign_funded_projects = {
            str(limit.get("project_id"))
            for limit in self._store.list_namespace(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE)
        }
        for item in self._store.list_namespace(GROWTH_BALANCE_TOPUP_NAMESPACE):
            project_id = str(item.get("project_id") or "")
            amount = int(item.get("amount_cents") or 0)
            if not project_id or amount <= 0 or project_id in campaign_funded_projects:
                continue
            state = item.get("state")
            if state == "PAID":
                funded_by_project[project_id] = funded_by_project.get(project_id, 0) + amount
            elif state in {"RESERVED", "PENDING"} and self._pending_is_active(item, now):
                pending_capacity += self._max_acquisition_cents(amount, fee_pct)
        outstanding = pending_capacity
        for project_id, funded_cents in funded_by_project.items():
            capacity = self._max_acquisition_cents(funded_cents, fee_pct)
            settled = 0
            uses_ledger = getattr(self._settlement, "uses_ledger", lambda _project_id: False)(
                UUID(project_id)
            )
            if uses_ledger:
                settled = int(self._settlement.settled_spend_cents(UUID(project_id)))
            outstanding += max(capacity - settled, 0)
        return outstanding

    def _has_active_pending_checkout(self, project_id: UUID) -> bool:
        now = datetime.now(UTC)
        return any(
            str(item.get("project_id")) == str(project_id)
            and item.get("state") in {"RESERVED", "PENDING"}
            and self._pending_is_active(item, now)
            for item in self._store.list_namespace(GROWTH_BALANCE_TOPUP_NAMESPACE)
        )

    def _acquire_liquidity_lock(self) -> str:
        now = datetime.now(UTC)
        token = uuid4().hex
        payload = {"token": token, "created_at": now.isoformat()}
        if self._store.put_if_absent(
            GROWTH_BALANCE_LOCK_NAMESPACE,
            _LIQUIDITY_LOCK_KEY,
            payload,
        ):
            return token
        existing = self._store.get(GROWTH_BALANCE_LOCK_NAMESPACE, _LIQUIDITY_LOCK_KEY)
        if existing is not None and self._lock_is_stale(existing, now):
            self._store.delete(GROWTH_BALANCE_LOCK_NAMESPACE, _LIQUIDITY_LOCK_KEY)
            if self._store.put_if_absent(
                GROWTH_BALANCE_LOCK_NAMESPACE,
                _LIQUIDITY_LOCK_KEY,
                payload,
            ):
                return token
        raise ValueError("Growth Balance liquidity allocation is busy; retry shortly")

    def _release_liquidity_lock(self, token: str) -> None:
        existing = self._store.get(GROWTH_BALANCE_LOCK_NAMESPACE, _LIQUIDITY_LOCK_KEY)
        if existing is not None and existing.get("token") == token:
            self._store.delete(GROWTH_BALANCE_LOCK_NAMESPACE, _LIQUIDITY_LOCK_KEY)

    @staticmethod
    def _lock_is_stale(item: dict, now: datetime) -> bool:
        created_raw = item.get("created_at")
        if not created_raw:
            return True
        try:
            created = datetime.fromisoformat(str(created_raw))
        except ValueError:
            return True
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return now - created > _LIQUIDITY_LOCK_TTL

    @staticmethod
    def _reservation_key(project_id: UUID, checkout_generation: int) -> str:
        return f"reservation:{project_id}:{checkout_generation}"

    @staticmethod
    def _pending_is_active(item: dict, now: datetime) -> bool:
        created_raw = item.get("created_at")
        if not created_raw:
            return False
        try:
            created = datetime.fromisoformat(str(created_raw))
        except ValueError:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return now - created <= _PENDING_LIQUIDITY_HOLD

    def _persist_project(self, project: dict) -> None:
        project["updated_at"] = datetime.now(UTC).isoformat()
        self._store.put(CUSTOMER_PROJECT_NAMESPACE, str(project["id"]), project)

    def _service_charge_micros(self, project_id: UUID) -> int:
        return sum(
            max(int(item.get("amount_micros") or 0), 0)
            for item in self._store.list_namespace(GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE)
            if str(item.get("project_id") or "") == str(project_id)
        )

    @staticmethod
    def _usd_to_micros(value: float, *, allow_zero: bool = False) -> int:
        amount = Decimal(str(value)).quantize(_MICRO_USD, rounding=ROUND_HALF_UP)
        if amount < 0 or (amount == 0 and not allow_zero):
            raise ValueError("Growth Balance amount must be positive")
        return int(amount * Decimal(1_000_000))

    @staticmethod
    def _micros_to_usd(value: int) -> float:
        return float((Decimal(value) / Decimal(1_000_000)).quantize(_MICRO_USD))

    @staticmethod
    def _fee_cents(spend_cents: int, fee_pct: int) -> int:
        return int(
            (Decimal(spend_cents) * Decimal(fee_pct) / Decimal(100)).quantize(
                Decimal("1"),
                rounding=ROUND_HALF_UP,
            )
        )

    @classmethod
    def _max_acquisition_cents(cls, funded_cents: int, fee_pct: int) -> int:
        if funded_cents <= 0:
            return 0
        guess = funded_cents * 100 // (100 + fee_pct)
        while guess > 0 and guess + cls._fee_cents(guess, fee_pct) > funded_cents:
            guess -= 1
        while guess + 1 + cls._fee_cents(guess + 1, fee_pct) <= funded_cents:
            guess += 1
        return guess

    @staticmethod
    def _usd_to_cents(value: float, *, allow_zero: bool = False) -> int:
        amount = Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)
        if amount < 0 or (amount == 0 and not allow_zero):
            raise ValueError("Growth Balance amount must be positive")
        return int(amount * 100)

    @staticmethod
    def _cents_to_usd(value: int) -> float:
        return float((Decimal(value) / Decimal(100)).quantize(_CENT))


growth_balance_settlement_service = GrowthBalanceSettlementService()
growth_balance_service = GrowthBalanceService(
    settlement_service=growth_balance_settlement_service,
)
