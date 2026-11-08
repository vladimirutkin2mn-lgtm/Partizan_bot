from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.meta_budget import MetaBudgetService
from app.meta_paid_control import MetaPaidControlService
from app.operator_auth import require_operator
from app.paid_provider_connections import MetaAccountMode, paid_provider_connection_service

router = APIRouter(dependencies=[Depends(require_operator)])
_PREFIX = "/products/{product_id}/paid-provider-connections/meta/direct-billing"


class TreasuryAllocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    amount_usd: Decimal = Field(gt=0, le=1_000_000, max_digits=9, decimal_places=2)
    evidence_ref: str = Field(min_length=1, max_length=200)
    verified_until: AwareDatetime
    dedicated_funds_confirmed: Literal[True]


class BankReceiptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    amount_usd: Decimal = Field(gt=0, le=1_000_000, max_digits=9, decimal_places=2)
    allocations_usd: dict[UUID, Decimal]
    evidence_ref: str = Field(min_length=1, max_length=200)


class TreasuryVerificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dedicated_cash_usd: Decimal = Field(ge=0, le=1_000_000, max_digits=9, decimal_places=2)
    evidence_ref: str = Field(min_length=1, max_length=200)
    verified_until: AwareDatetime


class FinalReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_spend_usd: Decimal = Field(ge=0, le=1_000_000, max_digits=9, decimal_places=2)
    evidence_ref: str = Field(min_length=1, max_length=200)
    final_spend_confirmed: Literal[True]


def _account(product_id: UUID) -> str:
    connection = paid_provider_connection_service.get_meta(product_id)
    if connection is None:
        raise HTTPException(404, "Meta connection not found")
    if connection.account_mode != MetaAccountMode.PARTIZAN_MANAGED:
        raise HTTPException(409, "Direct budgets require a Partizan-managed Meta account")
    return connection.ad_account_id


@router.get(f"{_PREFIX}/budgets")
def get_meta_budgets(product_id: UUID) -> dict:
    account_id = _account(product_id)
    service = MetaBudgetService()
    return {
        "treasury": service.treasury_view(account_id),
        "budgets": [r for r in service._rows() if r["product_id"] == str(product_id)],
        "execution_ready": False,
    }


@router.post(f"{_PREFIX}/treasury-allocations")
def allocate_meta_treasury(product_id: UUID, payload: TreasuryAllocationRequest) -> dict:
    account_id = _account(product_id)
    try:
        return MetaBudgetService().allocate_treasury(
            account_id,
            reference=payload.reference,
            amount_usd=payload.amount_usd,
            evidence_ref=payload.evidence_ref,
            verified_until=payload.verified_until,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post(f"{_PREFIX}/bank-receipts")
def record_meta_bank_receipt(product_id: UUID, payload: BankReceiptRequest) -> dict:
    account_id = _account(product_id)
    try:
        return MetaBudgetService().record_bank_receipt(
            account_id,
            reference=payload.reference,
            amount_usd=payload.amount_usd,
            allocations_usd=payload.allocations_usd,
            evidence_ref=payload.evidence_ref,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post(f"{_PREFIX}/treasury-verification")
def verify_meta_treasury(product_id: UUID, payload: TreasuryVerificationRequest) -> dict:
    account_id = _account(product_id)
    try:
        return MetaBudgetService().verify_treasury(
            account_id,
            dedicated_cash_usd=payload.dedicated_cash_usd,
            evidence_ref=payload.evidence_ref,
            verified_until=payload.verified_until,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post(f"{_PREFIX}/budgets/{{action_id}}/reconcile-final")
def reconcile_meta_budget(
    product_id: UUID,
    action_id: UUID,
    payload: FinalReconciliationRequest,
) -> dict:
    _account(product_id)
    service = MetaBudgetService()
    row = service.get(action_id)
    if row is None or row["product_id"] != str(product_id):
        raise HTTPException(404, "Meta budget not found for this product")
    try:
        # Refresh from the pinned provider account, never accept a customer-supplied
        # PAUSED flag, timestamp or cumulative cost as verification.
        snapshot = MetaPaidControlService().sync(action_id)
        if snapshot.sync_state != "SYNCED" or snapshot.pause_state != "CONFIRMED":
            raise ValueError("Meta pause and current spend could not be verified")
        return service.reconcile_final(
            action_id,
            evidence_ref=payload.evidence_ref,
            expected_spend_usd=payload.expected_spend_usd,
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post(f"{_PREFIX}/budgets/{{action_id}}/cancel-unattempted")
def cancel_unattempted_meta_budget(product_id: UUID, action_id: UUID) -> dict:
    _account(product_id)
    service = MetaBudgetService()
    row = service.get(action_id)
    if row is None or row["product_id"] != str(product_id):
        raise HTTPException(404, "Meta budget not found for this product")
    try:
        return service.cancel_unattempted(action_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
