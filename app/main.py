from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy import text

from app import customer_execution_request_routes
from app.account_pool_routes import router as account_pool_router
from app.community_catalog_routes import router as community_catalog_operator_router
from app.config import get_settings
from app.customer_account_routes import router as customer_account_router
from app.customer_autoresearch_routes import router as customer_autoresearch_router
from app.customer_channel_routes import router as customer_channel_router
from app.customer_channel_selection_routes import router as customer_channel_selection_router
from app.customer_economics_routes import router as customer_economics_router
from app.customer_growth_plan_routes import router as customer_growth_plan_router
from app.customer_learning_routes import router as customer_learning_router
from app.customer_live_opportunity_routes import router as customer_live_opportunity_router
from app.customer_marketing_memory_routes import router as customer_marketing_memory_router
from app.customer_meta_guided_routes import router as customer_meta_guided_router
from app.customer_meta_guided_setup import install_guided_meta_oauth_completion
from app.customer_project_routes import router as customer_project_router
from app.customer_reddit_routes import router as customer_reddit_router
from app.customer_results_routes import router as customer_results_router
from app.customer_routes import router as customer_router
from app.db import get_sync_engine
from app.distribution_play_routes import router as distribution_play_router
from app.distribution_routes import router as distribution_router
from app.growth_autoresearch_routes import router as growth_autoresearch_router
from app.growth_balance_funding_policy import enable_checkout_first_growth_balance_funding
from app.growth_balance_jit_routes import router as growth_balance_jit_router
from app.growth_balance_paid_recovery import install_paid_checkout_project_recovery
from app.growth_balance_payment_reversals import enable_growth_balance_payment_reversal_webhooks
from app.growth_balance_rail_ops_routes import router as growth_balance_rail_ops_router
from app.growth_balance_rail_routes import router as growth_balance_rail_router
from app.icp_service import icp_service
from app.logging import configure_logging
from app.managed_distribution_routes import customer_router as customer_managed_distribution_router
from app.operator_auth import require_control_plane_operator
from app.product_intake import product_intake_service
from app.project_growth_result_source_routes import router as growth_result_source_operator_router
from app.project_profile_allocation_routes import router as profile_allocation_operator_router
from app.publication_rating_routes import router as publication_rating_router
from app.results_telegram_membership import router as results_telegram_membership_router
from app.results_website_analytics import router as results_website_analytics_router
from app.schemas import (
    ClarificationAnswerRequest,
    ICPGenerationResponse,
    ProductCreateRequest,
    ProductIntakeResponse,
    ProductProfileView,
)
from app.telegram_candidate_pilot import router as telegram_candidate_router
from app.telegram_membership_routes import (
    customer_router as customer_telegram_membership_router,
)
from app.telegram_membership_routes import (
    operator_router as operator_telegram_membership_router,
)
from app.telegram_searxng_report import router as searxng_report_router
from app.telegram_visual_story_routes import router as telegram_visual_story_router
from app.web_routes import router as web_router
from app.workspace_telegram_pool_routes import router as workspace_telegram_pool_router

enable_checkout_first_growth_balance_funding()
install_paid_checkout_project_recovery()
enable_growth_balance_payment_reversal_webhooks()
install_guided_meta_oauth_completion()
configure_logging()

app = FastAPI(
    title="Partizan Bot API",
    version="0.8.0",
    description="Autonomous growth discovery, execution, analytics and decision API.",
    dependencies=[Depends(require_control_plane_operator)],
)
app.include_router(web_router)
app.include_router(account_pool_router)
app.include_router(customer_router)
app.include_router(customer_account_router)
app.include_router(workspace_telegram_pool_router)
app.include_router(searxng_report_router)
app.include_router(telegram_candidate_router)
app.include_router(telegram_visual_story_router)
app.include_router(customer_results_router)
app.include_router(results_telegram_membership_router)
app.include_router(results_website_analytics_router)
app.include_router(publication_rating_router)
app.include_router(customer_live_opportunity_router)
app.include_router(customer_meta_guided_router)
app.include_router(growth_balance_jit_router)
app.include_router(customer_project_router)
app.include_router(customer_marketing_memory_router)
app.include_router(customer_channel_router)
app.include_router(customer_channel_selection_router)
app.include_router(customer_execution_request_routes.customer_router)
app.include_router(customer_economics_router)
app.include_router(customer_growth_plan_router)
app.include_router(customer_learning_router)
app.include_router(customer_managed_distribution_router)
app.include_router(customer_reddit_router)
app.include_router(customer_autoresearch_router)
app.include_router(growth_balance_rail_router)
app.include_router(growth_balance_rail_ops_router)
app.include_router(growth_autoresearch_router)
app.include_router(distribution_router)
app.include_router(distribution_play_router)
app.include_router(customer_execution_request_routes.operator_router)
app.include_router(customer_telegram_membership_router)
app.include_router(operator_telegram_membership_router)
app.include_router(community_catalog_operator_router)
app.include_router(profile_allocation_operator_router)
app.include_router(growth_result_source_operator_router)


@app.get("/health", tags=["system"])
@app.get("/health/live", tags=["system"])
async def health() -> dict[str, str]:
    """Process liveness without depending on third-party providers."""

    return {"status": "ok"}


@app.get("/health/ready", tags=["system"])
def readiness() -> dict[str, str]:
    """Return ready only when the production persistence dependency is reachable."""

    try:
        with get_sync_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"status": "ok", "database": "available"}


@app.get("/version", tags=["system"])
def version() -> dict[str, str]:
    """Expose the exact release SHA currently served by this runtime."""

    settings = get_settings()
    return {
        "service": "partizan",
        "api_version": app.version,
        "release_sha": settings.partizan_release_sha,
    }


@app.post(
    "/v1/products",
    response_model=ProductIntakeResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["products"],
)
async def create_product(payload: ProductCreateRequest) -> ProductIntakeResponse:
    return await product_intake_service.create_draft(payload)


@app.get("/v1/products/{product_id}", response_model=ProductProfileView, tags=["products"])
async def get_product(product_id: UUID) -> ProductProfileView:
    try:
        return product_intake_service.get_product(product_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Product not found") from exc


@app.post(
    "/v1/products/{product_id}/clarifications",
    response_model=ProductIntakeResponse,
    tags=["products"],
)
async def answer_clarification(
    product_id: UUID,
    payload: ClarificationAnswerRequest,
) -> ProductIntakeResponse:
    try:
        return await product_intake_service.apply_answer(product_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Product or question not found") from exc


@app.post(
    "/v1/products/{product_id}/confirm",
    response_model=ProductIntakeResponse,
    tags=["products"],
)
async def confirm_product(product_id: UUID) -> ProductIntakeResponse:
    try:
        return product_intake_service.confirm(product_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Product not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post(
    "/v1/products/{product_id}/icps/generate",
    response_model=ICPGenerationResponse,
    tags=["icp"],
)
async def generate_icps(product_id: UUID) -> ICPGenerationResponse:
    try:
        product = product_intake_service.get_product(product_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Product not found") from exc
    try:
        return await icp_service.generate(product)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/v1/products/{product_id}/icps", response_model=ICPGenerationResponse, tags=["icp"])
async def get_icps(product_id: UUID) -> ICPGenerationResponse:
    try:
        return icp_service.get(product_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="ICP generation not found") from exc
