from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator


class CustomerPreviewRequest(BaseModel):
    brief: str | None = Field(default=None, max_length=6000)
    product_link: str | None = Field(default=None, max_length=2000)
    website_url: HttpUrl | None = None
    market: str = Field(default="Auto-detect from product", min_length=2, max_length=160)
    goal: str | None = Field(default=None, min_length=2, max_length=200)
    budget_usd: int | None = Field(default=None, ge=1, le=100_000)

    @model_validator(mode="after")
    def require_product_source_or_description(self) -> "CustomerPreviewRequest":
        brief = (self.brief or "").strip()
        product_link = (self.product_link or "").strip()
        if not product_link and self.website_url is not None:
            product_link = str(self.website_url)
        if brief and len(brief) < 20:
            raise ValueError("Product description must be at least 20 characters")
        if not brief and not product_link:
            raise ValueError("Paste a product link or describe what you built")
        self.brief = brief or None
        self.product_link = product_link or None
        return self


class CustomerDirectionView(BaseModel):
    name: str
    potential: Literal["HIGH", "MEDIUM"]
    rationale: str


class CustomerProductUnderstandingView(BaseModel):
    product: str = Field(min_length=1, max_length=300)
    for_whom: str = Field(min_length=1, max_length=1200)
    likely_customer: str = Field(min_length=1, max_length=600)
    likely_first_audiences: list[str] = Field(default_factory=list, max_length=5)
    market: str = Field(min_length=1, max_length=300)
    product_type: str | None = Field(default=None, max_length=160)
    business_model: str | None = Field(default=None, max_length=160)
    language: str | None = Field(default=None, max_length=80)


class CustomerPreviewConfirmRequest(BaseModel):
    product: str = Field(min_length=1, max_length=300)
    for_whom: str = Field(min_length=1, max_length=1200)
    likely_customer: str = Field(min_length=1, max_length=600)
    likely_first_audiences: list[str] = Field(default_factory=list, max_length=5)
    market: str = Field(min_length=1, max_length=300)
    goal: str = Field(min_length=2, max_length=200)
    budget_usd: int = Field(ge=1, le=100_000)


class CustomerProductClarificationView(BaseModel):
    field_name: str = Field(min_length=1, max_length=120)
    question: str = Field(min_length=1, max_length=500)
    rationale: str = Field(default="", max_length=600)


class CustomerProductClarificationAnswerRequest(BaseModel):
    answer: str | None = Field(default=None, min_length=2, max_length=2000)
    product: str | None = Field(default=None, min_length=1, max_length=300)
    what_it_does: str | None = Field(default=None, min_length=2, max_length=1200)
    likely_customer: str | None = Field(default=None, min_length=2, max_length=600)
    business_model: str | None = Field(default=None, max_length=160)
    market: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def require_single_answer_or_founder_context(
        self,
    ) -> "CustomerProductClarificationAnswerRequest":
        if self.answer:
            return self
        if self.product and self.what_it_does and self.likely_customer:
            self.product = self.product.strip()
            self.what_it_does = self.what_it_does.strip()
            self.likely_customer = self.likely_customer.strip()
            self.business_model = (self.business_model or "").strip() or None
            self.market = (self.market or "").strip() or None
            return self
        raise ValueError(
            "Provide an answer, or product, what_it_does and likely_customer."
        )


class MaskedOpportunityView(BaseModel):
    category: str
    label: str


class CustomerPreviewResponse(BaseModel):
    project_id: UUID
    customer_token: str
    source_type: str = "DESCRIPTION"
    source_label: str = "Product description"
    product_link: str | None = None
    clarification: CustomerProductClarificationView | None = None
    understanding: CustomerProductUnderstandingView
    channel_count: int = Field(default=0, ge=0, le=5)
    opportunity_scope_estimate: int = Field(default=0, ge=0)
    fastest_signal: str = ""
    directions: list[CustomerDirectionView] = Field(default_factory=list)
    masked_opportunities: list[MaskedOpportunityView] = Field(default_factory=list)
    launch_price_usd: int = Field(ge=1)
    managed_spend_fee_pct: int = Field(ge=0, le=100)


class CustomerProjectView(BaseModel):
    project_id: UUID
    understanding_confirmed: bool | None = None
    status: Literal["PREVIEW", "CHECKOUT_PENDING", "UNLOCKED", "RESEARCH_READY"]
    brief: str
    product_link: str | None = None
    source_type: str = "DESCRIPTION"
    website_url: HttpUrl | None = None
    market: str
    goal: str
    budget_usd: int
    launch_unlocked: bool
    research_state: Literal["NOT_STARTED", "NEEDS_INPUT", "READY"]
    product_id: UUID | None = None
    launch_price_usd: int
    managed_spend_fee_pct: int


class CheckoutResponse(BaseModel):
    checkout_url: HttpUrl | None = None
    already_unlocked: bool = False


class CustomerAccessRecoveryRequest(BaseModel):
    session_id: str = Field(min_length=8, max_length=255)


class CustomerAccessRecoveryResponse(BaseModel):
    project_id: UUID
    customer_token: str


class CustomerClarificationView(BaseModel):
    question_id: UUID
    question: str
    rationale: str


class CustomerICPView(BaseModel):
    title: str
    description: str
    score: float
    message_hook: str


class CustomerResearchEvidenceView(BaseModel):
    query: str
    title: str
    url: HttpUrl
    snippet: str = ""


class CustomerFreeOpportunityView(BaseModel):
    surface: Literal["CREATOR", "MEDIA", "PARTNERSHIP", "SEARCH", "DIRECTORY", "COMMUNITY"]
    title: str
    url: HttpUrl | None = None
    rationale: str
    relevance_score: float | None = None
    execution_status: Literal["RESEARCH_ONLY", "OUTREACH_POSSIBLE", "MANUAL_HANDOFF"]
    execution_requirement: str
    provenance: list[CustomerResearchEvidenceView] = Field(min_length=1)
    recommended_action: str
    estimated_cost_min_usd: float = Field(ge=0)
    estimated_cost_max_usd: float = Field(ge=0)
    signal_to_watch: str


class CustomerPreviewConfirmationResponse(BaseModel):
    project_id: UUID
    product_id: UUID
    understanding: CustomerProductUnderstandingView
    directions: list[CustomerDirectionView]
    research_status: Literal["FOUND", "NEEDS_MORE_RESEARCH", "UNAVAILABLE"]
    research_message: str
    free_opportunity: CustomerFreeOpportunityView | None = None
    launch_price_usd: int = Field(ge=1)
    managed_spend_fee_pct: int = Field(ge=0, le=100)


class CustomerOpportunityView(BaseModel):
    platform: str | None = None
    kind: str
    title: str
    url: HttpUrl | None = None
    rationale: str | None = None
    relevance_score: float | None = None
    surface: Literal[
        "EXECUTION_PLATFORM",
        "CREATOR",
        "MEDIA",
        "PARTNERSHIP",
        "SEARCH",
        "DIRECTORY",
        "COMMUNITY",
    ] = "EXECUTION_PLATFORM"
    execution_status: Literal[
        "PARTIZAN_CONTROL_PLANE",
        "RESEARCH_ONLY",
        "OUTREACH_POSSIBLE",
        "MANUAL_HANDOFF",
    ] = "PARTIZAN_CONTROL_PLANE"
    execution_requirement: str | None = None
    provenance: list[CustomerResearchEvidenceView] = Field(default_factory=list)


class CustomerResearchResponse(BaseModel):
    project_id: UUID
    state: Literal["NEEDS_INPUT", "READY"]
    message: str
    product_id: UUID
    clarifications: list[CustomerClarificationView] = Field(default_factory=list)
    icps: list[CustomerICPView] = Field(default_factory=list)
    opportunities: list[CustomerOpportunityView] = Field(default_factory=list)


class CustomerClarificationAnswerRequest(BaseModel):
    question_id: UUID
    answer: str = Field(min_length=1, max_length=2000)


class CustomerLaunchLimitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit_usd: Decimal = Field(ge=Decimal("0.01"), le=100_000, decimal_places=2)
    previous_limit_usd: Decimal | None = Field(ge=Decimal("0.01"), le=100_000, decimal_places=2)
    confirm_limit: bool = Field(strict=True)


class CustomerGrowthBalanceTopUpRequest(BaseModel):
    amount_usd: float = Field(ge=1, le=100_000)


class CustomerGrowthBalanceVerifyRequest(BaseModel):
    session_id: str = Field(min_length=8, max_length=255)


class CustomerAutopilotConfigureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_max_cac: float = Field(gt=0, le=100_000)
    confirm_autonomous_spend: bool


class CustomerAutopilotStatusRequest(BaseModel):
    status: Literal["ACTIVE", "PAUSED"]


class CustomerAutoResearchStatusRequest(BaseModel):
    status: Literal["ACTIVE", "PAUSED"]


class CustomerMetaConnectResponse(BaseModel):
    authorization_url: HttpUrl


class CustomerMetaAdAccountOption(BaseModel):
    id: str
    account_id: str
    name: str
    currency: str | None = None


class CustomerMetaPageOption(BaseModel):
    id: str
    name: str


class CustomerMetaOptionsView(BaseModel):
    connected_to_meta: bool
    ad_accounts: list[CustomerMetaAdAccountOption] = Field(default_factory=list)
    pages_by_ad_account: dict[str, list[CustomerMetaPageOption]] = Field(default_factory=dict)


class CustomerMetaConnectionRequest(BaseModel):
    ad_account_id: str = Field(min_length=1, max_length=120)
    page_id: str = Field(min_length=1, max_length=120)
    instagram_actor_id: str | None = Field(default=None, max_length=120)
    country_codes: list[str] = Field(min_length=1, max_length=10)

    @field_validator("country_codes")
    @classmethod
    def normalize_country_codes(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            code = value.strip().upper()
            if len(code) != 2 or not code.isalpha():
                raise ValueError("country_codes must contain two-letter country codes")
            if code not in normalized:
                normalized.append(code)
        return normalized


class CustomerMetaConnectionView(BaseModel):
    connected: bool
    ad_account_id: str | None = None
    ad_account_name: str | None = None
    page_id: str | None = None
    instagram_actor_id: str | None = None
    country_codes: list[str] = Field(default_factory=list)


class CustomerGrowthBalanceView(BaseModel):
    funded_usd: float = Field(ge=0)
    acquisition_spend_usd: float = Field(ge=0)
    management_fee_pct: int = Field(ge=0, le=100)
    management_fee_usd: float = Field(ge=0)
    execution_fee_usd: float = Field(ge=0)
    used_usd: float = Field(ge=0)
    available_usd: float = Field(ge=0)
    reserved_usd: float = Field(default=0, ge=0)
    launch_limit_usd: float | None = Field(default=None, ge=0)
    launch_limit_remaining_usd: float | None = Field(default=None, ge=0)
    spendable_usd: float = Field(default=0, ge=0)
    provider_excess_usd: float = Field(default=0, ge=0)
    launch_limit_reconciliation_required: bool = False
    acquisition_capacity_usd: float = Field(ge=0)
    remaining_acquisition_capacity_usd: float = Field(ge=0)
    settlement_ready: bool
    settlement_status: str


class CustomerAutopilotExperimentView(BaseModel):
    experiment_id: UUID
    platform: str
    action_type: str
    status: str
    action_status: str | None = None
    budget_cap: float | None = None


class CustomerAutopilotDecisionView(BaseModel):
    recorded_at: datetime
    kind: str
    outcome: str
    decision: str | None = None
    reasons: list[str] = Field(default_factory=list)


class CustomerAutopilotOverview(BaseModel):
    project_id: UUID
    product_id: UUID | None = None
    autopilot_status: str
    setup_complete: bool
    blockers: list[str] = Field(default_factory=list)
    growth_balance: CustomerGrowthBalanceView
    paid_customers: int = Field(ge=0)
    revenue_usd: float = Field(ge=0)
    cac_usd: float | None = Field(default=None, ge=0)
    roas: float | None = Field(default=None, ge=0)
    meta: CustomerMetaConnectionView
    running_experiments: list[CustomerAutopilotExperimentView] = Field(default_factory=list)
    waiting_experiments: list[CustomerAutopilotExperimentView] = Field(default_factory=list)
    recent_decisions: list[CustomerAutopilotDecisionView] = Field(default_factory=list)
