from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, UUID, uuid5

from app.distribution_analytics_schemas import DistributionCostCategory, DistributionEvidenceKind
from app.growth_balance_budget_lock import growth_balance_budget_lock
from app.paid_provider_connections import MetaAccountMode, PaidProviderConnectionView
from app.runtime_store import RuntimeStateStore, get_runtime_store

if TYPE_CHECKING:
    from app.growth_balance import GrowthBalanceService

META_BUDGET_NAMESPACE = "meta_direct_billing_budgets"
META_TREASURY_NAMESPACE = "meta_direct_billing_treasury_allocations"
META_TREASURY_CHECK_NAMESPACE = "meta_direct_billing_treasury_checks"
META_BANK_NAMESPACE = "meta_direct_billing_bank_receipts"
REPORT_MAX_AGE = timedelta(minutes=15)
FINAL_REPORT_DELAY = timedelta(hours=48)


def usd_cents(value: object) -> int:
    """Accept finite, nonnegative USD with exact cent precision; never round a cap up."""
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal("0.01")):
            raise ValueError("Expected a finite USD amount with cent precision")
    except (ValueError, ArithmeticError) as exc:
        raise ValueError("Expected a finite USD amount with cent precision") from exc
    return int(amount * 100)


def fee_cents(media_cents: int) -> int:
    return int((Decimal(media_cents) / 10).quantize(Decimal(1), rounding=ROUND_HALF_UP))


class MetaBudgetService:
    """Server-derived project holds and conservative, operator-funded Meta treasury.

    Campaign media spend is the customer debit. A bank receipt only matches that
    liability; it never charges the customer again or replenishes treasury.
    """

    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        *,
        balance_service: GrowthBalanceService | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        from app.growth_balance import GrowthBalanceService

        self._store = store or get_runtime_store()
        self._balance = balance_service or GrowthBalanceService(self._store)
        self._now = now or (lambda: datetime.now(UTC))

    def get(self, action_id: UUID) -> dict | None:
        return self._store.get(META_BUDGET_NAMESPACE, str(action_id))

    def project_rows(self, project_id: UUID) -> list[dict]:
        return [r for r in self._rows() if r["project_id"] == str(project_id)]

    def project_totals(self, project_id: UUID, *, rows: list[dict] | None = None) -> dict:
        from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
        from app.growth_balance import GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE

        rows = self.project_rows(project_id) if rows is None else rows
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
        # Observed non-managed spend + authoritative direct ledger. The analytics
        # projection can lag/retry without either hiding other spend or double billing Meta.
        product_id = project.get("product_id")
        experiments = {
            r["id"]
            for r in self._store.list_namespace("distribution_experiment")
            if product_id and r.get("product_id") == product_id
        }
        campaigns = {r.get("campaign_id") for r in rows if r.get("campaign_id")}
        other_spend_usd = 0.0
        for entry in self._store.list_namespace("distribution_experiment_spend"):
            if entry.get("experiment_id") not in experiments:
                continue
            category = entry.get("category") or DistributionCostCategory.DISTRIBUTION_SPEND
            evidence = entry.get("evidence_kind") or DistributionEvidenceKind.OBSERVED
            if (
                category != DistributionCostCategory.DISTRIBUTION_SPEND
                or evidence != DistributionEvidenceKind.OBSERVED
            ):
                continue
            props = entry.get("properties") or {}
            if props.get("source") == "META_MARKETING_API" and props.get("campaign_id") in campaigns:
                continue
            other_spend_usd += float(entry["amount"])
        other_cents = self._balance._usd_to_cents(round(other_spend_usd, 3), allow_zero=True)
        limit = self._store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project_id)) or {}
        # A capped project's future campaign costs must have a per-action reservation.
        # Keep already-booked legacy debits even if an old analytics projection disappears.
        authorized_other = int(limit.get("historical_media_cents", other_cents))
        spent = authorized_other
        committed = authorized_other
        provider_excess = max(other_cents - authorized_other, 0)
        for row in rows:
            debit = row.get("customer_spent_cents", row["spent_cents"])
            spent += debit
            provider_excess += row["spent_cents"] - debit
            committed += debit if row["state"] == "RECONCILED" else max(row["media_cap_cents"], debit)
        # A later tariff change cannot retroactively add to the customer's
        # historical debit. New direct campaigns retain their cumulative 10% fee.
        historical_fee = int(limit.get("historical_fee_cents", fee_cents(authorized_other)))
        actual_fee = historical_fee + fee_cents(spent) - fee_cents(authorized_other)
        reserved = committed - spent + fee_cents(committed) - fee_cents(spent)
        available_micros = (
            self._balance._funded_cents(project_id) * 10_000
            - self._balance._service_charge_micros(project_id)
            - self._balance._fee_hold_micros(project_id)
            - (spent + actual_fee + reserved) * 10_000
        )
        return {
            "spent_cents": spent,
            "provider_excess_cents": provider_excess,
            "observed_other_cents": other_cents,
            "fee_cents": actual_fee,
            "reserved_cents": reserved,
            "available_micros": available_micros,
        }

    def allocate_treasury(
        self,
        account_id: str,
        *,
        reference: str,
        amount_usd: object,
        evidence_ref: str,
        verified_until: datetime,
    ) -> dict:
        amount = usd_cents(amount_usd)
        now = self._now()
        if amount <= 0 or not reference.strip() or not evidence_ref.strip():
            raise ValueError("A positive dedicated allocation and evidence reference are required")
        if verified_until.tzinfo is None or not now < verified_until <= now + timedelta(hours=24):
            raise ValueError("Treasury verification must expire within 24 hours")
        payload = {
            "account_id": account_id,
            "reference": reference,
            "amount_cents": amount,
            "evidence_ref": evidence_ref,
            "verified_until": verified_until.isoformat(),
        }
        with growth_balance_budget_lock(self._store):
            key = f"{account_id}:{reference}"
            previous = self._store.get(META_TREASURY_NAMESPACE, key)
            if previous is not None:
                if any(previous[k] != payload[k] for k in payload):
                    raise ValueError("Treasury allocation reference was reused")
                return previous
            payload["created_at"] = now.isoformat()
            self._store.put(META_TREASURY_NAMESPACE, key, payload)
        return payload

    def treasury_view(self, account_id: str) -> dict:
        credits = [
            r for r in self._store.list_namespace(META_TREASURY_NAMESPACE) if r["account_id"] == account_id
        ]
        rows = [r for r in self._rows() if r["account_id"] == account_id]
        receipts = [
            r for r in self._store.list_namespace(META_BANK_NAMESPACE) if r["account_id"] == account_id
        ]
        allocated = sum(r["amount_cents"] for r in credits)
        committed = sum(
            r["spent_cents"] if r["state"] == "RECONCILED" else max(r["media_cap_cents"], r["spent_cents"])
            for r in rows
        )
        unmatched = sum(r["unallocated_cents"] for r in receipts)
        verified = (
            bool(credits) and min(datetime.fromisoformat(r["verified_until"]) for r in credits) > self._now()
        )
        check = self._store.get(META_TREASURY_CHECK_NAMESPACE, account_id)
        if check is not None:
            if check["blocked"]:
                verified = False
            elif check["allocated_cents"] == allocated:
                verified = datetime.fromisoformat(check["verified_until"]) > self._now()
        return {
            "account_id": account_id,
            "allocated_cents": allocated,
            "committed_cents": committed,
            "unallocated_bank_cents": unmatched,
            "expected_dedicated_cash_cents": max(allocated - sum(r["amount_cents"] for r in receipts), 0),
            "available_cents": allocated - committed - unmatched,
            "verification_current": verified,
            "requires_reconciliation": bool(unmatched or any(r.get("issue") for r in rows)),
        }

    def verify_treasury(
        self,
        account_id: str,
        *,
        dedicated_cash_usd: object,
        evidence_ref: str,
        verified_until: datetime,
    ) -> dict:
        """Renew evidence for remaining dedicated cash without crediting it again."""
        cash = usd_cents(dedicated_cash_usd)
        now = self._now()
        if (
            not evidence_ref.strip()
            or verified_until.tzinfo is None
            or not now < verified_until <= now + timedelta(hours=24)
        ):
            raise ValueError("Treasury evidence must be nonempty and expire within 24 hours")
        with growth_balance_budget_lock(self._store):
            view = self.treasury_view(account_id)
            blocked = cash < view["expected_dedicated_cash_cents"] or view["allocated_cents"] <= 0
            record = {
                "account_id": account_id,
                "allocated_cents": view["allocated_cents"],
                "dedicated_cash_cents": cash,
                "evidence_ref": evidence_ref,
                "verified_until": verified_until.isoformat(),
                "checked_at": now.isoformat(),
                "blocked": blocked,
            }
            self._store.put(META_TREASURY_CHECK_NAMESPACE, account_id, record)
            if blocked:
                raise ValueError("Dedicated cash is below ledger funds; reconcile missing withdrawals")
            return record

    def reserve(
        self,
        *,
        action_id: UUID,
        product_id: UUID,
        experiment_id: UUID,
        connection: PaidProviderConnectionView,
        media_budget_usd: object,
    ) -> dict:
        from app.config import get_settings
        from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
        from app.growth_balance import GROWTH_BALANCE_RAIL_NAMESPACE

        if connection.account_mode != MetaAccountMode.PARTIZAN_MANAGED:
            raise ValueError("Direct Meta budget requires a Partizan-managed account")
        if connection.budget_minor_unit_factor != 100 or get_settings().partizan_managed_spend_fee_pct != 10:
            raise ValueError("Direct Meta budgets require USD cents and the agreed 10% fee")
        cap = usd_cents(media_budget_usd)
        if cap <= 0:
            raise ValueError("Meta media cap must be positive")
        projects = [
            r
            for r in self._store.list_namespace(CUSTOMER_PROJECT_NAMESPACE)
            if r.get("product_id") == str(product_id)
        ]
        if len(projects) != 1:
            raise ValueError("A unique customer project is required for the Meta budget")
        project_id = UUID(projects[0]["id"])
        binding = {
            "action_id": str(action_id),
            "product_id": str(product_id),
            "experiment_id": str(experiment_id),
            "project_id": str(project_id),
            "account_id": connection.ad_account_id,
            "page_id": connection.page_id,
            "instagram_actor_id": connection.instagram_actor_id,
            "media_cap_cents": cap,
            "connection": connection.model_dump(mode="json"),
        }
        with growth_balance_budget_lock(self._store):
            existing = self.get(action_id)
            if existing is not None:
                if any(existing[k] != v for k, v in binding.items()):
                    raise ValueError("Meta budget binding changed; reconcile the existing campaign")
                return existing
            rail = self._store.get(GROWTH_BALANCE_RAIL_NAMESPACE, str(project_id)) or {}
            transactions = self._store.list_namespace("customer_growth_balance_transactions")
            limit_cents = self._balance._launch_limit_cents(project_id)
            if limit_cents is not None:
                from app.growth_balance_authorization_reservations import validate_provider_launch_limit

                validate_provider_launch_limit(self._store, project_id)
            elif rail.get("card_id") or any(r.get("project_id") == str(project_id) for r in transactions):
                raise ValueError("Reconcile the existing Issuing rail before direct Meta billing")
            rows = self.project_rows(project_id)
            if any(r.get("issue") for r in rows):
                raise ValueError("Project Meta budgets require reconciliation")
            treasury = self.treasury_view(connection.ad_account_id)
            if not treasury["verification_current"] or treasury["requires_reconciliation"]:
                raise ValueError("Meta treasury requires current verification and reconciliation")
            if treasury["available_cents"] < cap:
                raise ValueError("Insufficient dedicated Meta treasury liquidity")
            now = self._now()
            payload = {
                **binding,
                "currency": "USD",
                "state": "RESERVED",
                "spent_cents": 0,
                "campaign_id": None,
                "issue": None,
                "created_at": now.isoformat(),
                "end_time": (now + timedelta(days=connection.test_days)).isoformat(),
                "last_report_at": None,
                "paused_since": None,
            }
            totals = self.project_totals(project_id, rows=[*rows, payload])
            if totals["available_micros"] < 0:
                raise ValueError("Growth Balance cannot cover the media cap and 10% fee")
            if limit_cents is not None:
                if totals["provider_excess_cents"]:
                    raise ValueError("Project provider spending requires reconciliation")
                funded_micros = self._balance._funded_cents(project_id) * 10_000
                committed_micros = funded_micros - totals["available_micros"]
                if committed_micros > limit_cents * 10_000:
                    raise ValueError("The launch limit cannot cover the media cap and management fee")
            self._put(payload)
            return payload

    def begin_creation(self, action_id: UUID) -> None:
        with growth_balance_budget_lock(self._store):
            row = self._require(action_id)
            if row["state"] != "RESERVED":
                raise ValueError("Meta creation was already attempted; reconcile before retry")
            treasury = self.treasury_view(row["account_id"])
            if (
                not treasury["verification_current"]
                or treasury["requires_reconciliation"]
                or treasury["available_cents"] < 0
            ):
                raise ValueError("Meta treasury requires current verification and reconciliation")
            project_id = UUID(row["project_id"])
            rows = self.project_rows(project_id)
            totals = self.project_totals(project_id, rows=rows)
            if totals["available_micros"] < 0:
                raise ValueError("Growth Balance no longer covers the reserved media and fee")
            limit = self._balance._launch_limit_cents(project_id)
            if limit is not None:
                funded = self._balance._funded_cents(project_id) * 10_000
                uncovered = funded - totals["available_micros"] > limit * 10_000
                if totals["provider_excess_cents"] or any(r.get("issue") for r in rows) or uncovered:
                    raise ValueError("Reconcile project commitments before starting another paid campaign")
            if datetime.fromisoformat(row["end_time"]) <= self._now():
                raise ValueError("Reserved Meta campaign has expired; reconcile before retry")
            row["state"] = "CREATING"
            self._put(row)

    def cancel_unattempted(self, action_id: UUID) -> dict:
        with growth_balance_budget_lock(self._store):
            row = self._require(action_id)
            if row["state"] != "RESERVED" or row["campaign_id"] is not None or row["spent_cents"]:
                raise ValueError("Only a reservation with no provider creation attempt can be cancelled")
            row["state"] = "RECONCILED"
            row["reconciled_at"] = self._now().isoformat()
            row["final_evidence_ref"] = "NO_PROVIDER_CREATION_ATTEMPT"
            self._put(row)
            return row

    def bind_campaign(self, action_id: UUID, campaign_id: str) -> None:
        if not campaign_id:
            raise ValueError("Meta campaign ID is required")
        with growth_balance_budget_lock(self._store):
            row = self._require(action_id)
            if row["campaign_id"] not in {None, campaign_id}:
                raise ValueError("Meta reservation is already bound to a different campaign")
            if any(
                r["action_id"] != str(action_id) and r.get("campaign_id") == campaign_id for r in self._rows()
            ):
                raise ValueError("Meta campaign is already assigned to another project/action")
            row["campaign_id"] = campaign_id
            self._put(row)

    def creation_finished(self, action_id: UUID, *, success: bool) -> None:
        with growth_balance_budget_lock(self._store):
            row = self._require(action_id)
            row["state"] = "STAGED" if success else "UNKNOWN"
            row["issue"] = None if success else "CREATION_RECONCILIATION_REQUIRED"
            self._put(row)

    def observe(
        self,
        action_id: UUID,
        *,
        account_id: str,
        campaign_id: str,
        spend_usd: object,
        currency: str | None,
        paused: bool,
    ) -> dict:
        with growth_balance_budget_lock(self._store):
            row = self._require(action_id)
            if row["account_id"] != account_id or row["campaign_id"] != campaign_id:
                raise ValueError("Meta spend does not match the reserved account/campaign")
            try:
                spent = usd_cents(spend_usd)
                if currency != "USD":
                    raise ValueError("Meta spend currency must be USD")
            except ValueError:
                row["issue"] = "INVALID_SPEND_REPORT"
                self._put(row)
                return row
            if spent < row["spent_cents"]:
                row["issue"] = "SPEND_REGRESSION"
            else:
                if row["state"] == "RECONCILED" and spent != row["spent_cents"]:
                    row["issue"] = "SPEND_AFTER_RECONCILIATION"
                if self._balance._launch_limit_cents(UUID(row["project_id"])) is not None:
                    # The provider's statement remains authoritative for treasury.
                    # A released reservation cannot be charged again on a late report.
                    previous = row.get("customer_spent_cents", row["spent_cents"])
                    ceiling = max(previous, row["media_cap_cents"])
                    if row["state"] == "RECONCILED":
                        ceiling = previous
                    row["customer_spent_cents"] = max(previous, min(spent, ceiling))
                row["spent_cents"] = spent
                if spent > row["media_cap_cents"]:
                    row["issue"] = "MEDIA_CAP_EXCEEDED"
                row["last_report_at"] = self._now().isoformat()
            row["last_reported_cents"] = spent
            row["paused_since"] = (row["paused_since"] or self._now().isoformat()) if paused else None
            if not paused:
                row["issue"] = row["issue"] or "MANAGED_EXECUTION_NOT_RELEASED"
            rows = [
                r if r["action_id"] != row["action_id"] else row
                for r in self.project_rows(UUID(row["project_id"]))
            ]
            if self.project_totals(UUID(row["project_id"]), rows=rows)["available_micros"] < 0:
                row["issue"] = "PROJECT_FUNDS_DEFICIT"
            self._put(row)
            self._project_analytics(row)
            return row

    def mark_unknown(self, action_id: UUID) -> None:
        with growth_balance_budget_lock(self._store):
            row = self._require(action_id)
            row["issue"] = "PROVIDER_STATE_UNKNOWN"
            row["paused_since"] = None
            self._put(row)

    def record_bank_receipt(
        self,
        account_id: str,
        *,
        reference: str,
        amount_usd: object,
        allocations_usd: dict[UUID, Decimal],
        evidence_ref: str,
    ) -> dict:
        amount = usd_cents(amount_usd)
        allocations = {str(k): usd_cents(v) for k, v in allocations_usd.items()}
        if amount <= 0 or not reference.strip() or not evidence_ref.strip():
            raise ValueError("A positive bank receipt and evidence reference are required")
        if any(v <= 0 for v in allocations.values()) or sum(allocations.values()) > amount:
            raise ValueError("Bank allocations must be positive and cannot exceed the receipt")
        payload = {
            "account_id": account_id,
            "reference": reference,
            "amount_cents": amount,
            "allocations_cents": allocations,
            "evidence_ref": evidence_ref,
            "unallocated_cents": amount - sum(allocations.values()),
        }
        with growth_balance_budget_lock(self._store):
            key = f"{account_id}:{reference}"
            previous = self._store.get(META_BANK_NAMESPACE, key)
            if previous is not None:
                if any(previous[k] != v for k, v in payload.items()):
                    raise ValueError("Bank receipt reference was reused")
                return previous
            receipts = self._store.list_namespace(META_BANK_NAMESPACE)
            for action_id, cents in allocations.items():
                row = self._require(UUID(action_id))
                if row["account_id"] != account_id:
                    raise ValueError("Bank receipt allocation belongs to another Meta account")
                matched = sum(r["allocations_cents"].get(action_id, 0) for r in receipts)
                if matched + cents > row["spent_cents"]:
                    raise ValueError("Bank allocation exceeds observed campaign media spend")
            payload["created_at"] = self._now().isoformat()
            self._store.put(META_BANK_NAMESPACE, key, payload)
        return payload

    def reconcile_final(self, action_id: UUID, *, evidence_ref: str, expected_spend_usd: object) -> dict:
        """Operator confirms final provider evidence; PAUSED/expiry alone never releases a hold."""
        with growth_balance_budget_lock(self._store):
            row = self._require(action_id)
            now = self._now()
            recoverable = {
                None,
                "PROVIDER_STATE_UNKNOWN",
                "INVALID_SPEND_REPORT",
                "MANAGED_EXECUTION_NOT_RELEASED",
                "SPEND_REGRESSION",
            }
            if row["issue"] not in recoverable or not evidence_ref.strip():
                raise ValueError("Resolve the Meta discrepancy and supply final spend evidence")
            if (
                usd_cents(expected_spend_usd) != row["spent_cents"]
                or row.get("last_reported_cents") != row["spent_cents"]
            ):
                raise ValueError("Final evidence must match the latest and already accounted spend")
            if not row["paused_since"] or not row["last_report_at"]:
                raise ValueError("A confirmed pause and successful spend report are required")
            if now - datetime.fromisoformat(row["paused_since"]) < FINAL_REPORT_DELAY:
                raise ValueError("Wait 48 hours after the confirmed pause for delayed Meta reporting")
            if now - datetime.fromisoformat(row["last_report_at"]) > REPORT_MAX_AGE:
                raise ValueError("Refresh the Meta spend report before final reconciliation")
            row["state"] = "RECONCILED"
            row["issue"] = None
            row["final_evidence_ref"] = evidence_ref
            row["reconciled_at"] = now.isoformat()
            self._put(row)
            return row

    def _rows(self) -> list[dict]:
        return self._store.list_namespace(META_BUDGET_NAMESPACE)

    def _require(self, action_id: UUID) -> dict:
        row = self.get(action_id)
        if row is None:
            raise ValueError("Meta budget reservation is missing")
        return row

    def _put(self, row: dict) -> None:
        self._store.put(META_BUDGET_NAMESPACE, row["action_id"], row)

    def _project_analytics(self, row: dict) -> None:
        # Replaceable projection, not another customer debit. Ledger is persisted
        # first; a crash before this write is repaired by the next observation.
        spend_id = str(uuid5(NAMESPACE_URL, f"meta-managed:{row['account_id']}:{row['campaign_id']}"))
        self._store.put(
            "distribution_experiment_spend",
            spend_id,
            {
                "spend_id": spend_id,
                "experiment_id": row["experiment_id"],
                "amount": row.get("customer_spent_cents", row["spent_cents"]) / 100,
                "category": "DISTRIBUTION_SPEND",
                "evidence_kind": "OBSERVED",
                "publisher_mode": None,
                "action_type": "PAID_CAMPAIGN",
                "occurred_at": row["last_report_at"],
                "properties": {
                    "source": "META_MARKETING_API",
                    "campaign_id": row["campaign_id"],
                    "ad_account_id": row["account_id"],
                    "account_currency": "USD",
                    "budget_action_id": row["action_id"],
                    "provider_spend_cents": row["spent_cents"],
                    "customer_spend_cents": row.get("customer_spent_cents", row["spent_cents"]),
                    "cumulative_projection": True,
                },
            },
        )
