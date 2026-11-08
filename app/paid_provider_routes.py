from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from app.meta_budget_routes import router as meta_budget_router
from app.meta_direct_billing import (
    MetaDirectBillingService,
    MetaDirectBillingSetupView,
    MetaDirectBillingVerificationRequest,
)
from app.operator_auth import require_operator
from app.paid_provider_connections import (
    PaidProviderConnectionCreateRequest,
    PaidProviderConnectionView,
    paid_provider_connection_service,
)
from app.product_intake import product_intake_service
from app.tiktok_paid_provider import (
    TikTokPaidProviderConnectionCreateRequest,
    TikTokPaidProviderConnectionView,
    tiktok_paid_provider_connection_service,
)

router = APIRouter(tags=["paid-provider-connections"], dependencies=[Depends(require_operator)])
router.include_router(meta_budget_router)


def _require_product(product_id: UUID) -> None:
    try:
        product_intake_service.get_product(product_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Product not found") from exc


@router.put(
    "/products/{product_id}/paid-provider-connections/meta",
    response_model=PaidProviderConnectionView,
    status_code=status.HTTP_200_OK,
)
async def upsert_meta_paid_provider_connection(
    product_id: UUID,
    payload: PaidProviderConnectionCreateRequest,
) -> PaidProviderConnectionView:
    _require_product(product_id)
    return paid_provider_connection_service.upsert_meta(product_id, payload)


@router.get(
    "/products/{product_id}/paid-provider-connections/meta",
    response_model=PaidProviderConnectionView,
)
async def get_meta_paid_provider_connection(
    product_id: UUID,
) -> PaidProviderConnectionView:
    connection = paid_provider_connection_service.get_meta(product_id)
    if connection is None:
        raise HTTPException(status_code=404, detail="Meta paid provider connection not found")
    return connection


@router.get(
    "/products/{product_id}/paid-provider-connections/meta/direct-billing",
    response_model=MetaDirectBillingSetupView,
)
async def get_meta_direct_billing_setup(product_id: UUID) -> MetaDirectBillingSetupView:
    _require_product(product_id)
    try:
        return MetaDirectBillingService().view(product_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Meta connection not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/products/{product_id}/paid-provider-connections/meta/direct-billing/verify",
    response_model=MetaDirectBillingSetupView,
)
def verify_meta_direct_billing_setup(
    product_id: UUID, payload: MetaDirectBillingVerificationRequest,
) -> MetaDirectBillingSetupView:
    _require_product(product_id)
    try:
        return MetaDirectBillingService().verify(product_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Meta connection not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put(
    "/products/{product_id}/paid-provider-connections/tiktok",
    response_model=TikTokPaidProviderConnectionView,
    status_code=status.HTTP_200_OK,
)
async def upsert_tiktok_paid_provider_connection(
    product_id: UUID,
    payload: TikTokPaidProviderConnectionCreateRequest,
) -> TikTokPaidProviderConnectionView:
    _require_product(product_id)
    return tiktok_paid_provider_connection_service.upsert(product_id, payload)


@router.get(
    "/products/{product_id}/paid-provider-connections/tiktok",
    response_model=TikTokPaidProviderConnectionView,
)
async def get_tiktok_paid_provider_connection(
    product_id: UUID,
) -> TikTokPaidProviderConnectionView:
    connection = tiktok_paid_provider_connection_service.get(product_id)
    if connection is None:
        raise HTTPException(status_code=404, detail="TikTok paid provider connection not found")
    return connection
