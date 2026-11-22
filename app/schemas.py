from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from app.models import ProductProfileStatus


class ProductCreateRequest(BaseModel):
    brief: str = Field(min_length=20)
    reference_links: list[HttpUrl] = Field(default_factory=list)


class ClarificationQuestionView(BaseModel):
    id: UUID
    field_name: str
    question: str
    rationale: str
    priority: int = Field(ge=1, le=5)


class ProductProfileView(BaseModel):
    id: UUID
    revision_id: str | None = None
    input_brief: str
    name: str
    description: str
    problem_or_desire: str | None
    value_proposition: str | None
    usp: str | None
    use_cases: list[str]
    market: str | None
    language: str | None
    price: float | None
    pricing_model: str | None
    goal: str | None
    budget: float | None
    max_cac: float | None
    allowed_channels: list[str]
    constraints: list[str]
    known_audience: list[str]
    known_competitors: list[str]
    reference_links: list[str]
    assumptions: list[str]
    contradictions: list[str]
    product_type: str | None = None
    business_model: str | None = None
    customer_hypotheses: list[str] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0, le=1)
    missing_information: list[str] = Field(default_factory=list)
    status: ProductProfileStatus


class ProductIntakeResponse(BaseModel):
    product: ProductProfileView
    clarifications: list[ClarificationQuestionView]
    next_action: Literal["answer_clarifications", "confirm", "start_growth"]


class ClarificationAnswerRequest(BaseModel):
    question_id: UUID
    answer: str = Field(min_length=1)


class ICPScoreBreakdownView(BaseModel):
    pain_intensity: int = Field(ge=1, le=10)
    purchase_intent: int = Field(ge=1, le=10)
    willingness_to_pay: int = Field(ge=1, le=10)
    ease_of_targeting: int = Field(ge=1, le=10)
    market_size: int = Field(ge=1, le=10)
    competitive_headroom: int = Field(ge=1, le=10)
    speed_of_validation: int = Field(ge=1, le=10)


class AudiencePriorityScores(BaseModel):
    product_fit: int = Field(ge=1, le=10)
    evidence_strength: int = Field(ge=1, le=10)
    ease_of_targeting: int = Field(ge=1, le=10)


class CommunicationHypothesis(BaseModel):
    title: str = Field(min_length=3)
    pain: str
    desired_outcome: str
    trigger: str
    willingness_to_pay: str
    alternatives: list[str] = Field(default_factory=list)
    message_hook: str
    rationale: list[str] = Field(default_factory=list)


class AudienceExpansionHypothesis(BaseModel):
    """A reserved audience idea, never an active ICP or automatic discovery input."""

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10, max_length=650)
    audience_terms: list[Annotated[str, Field(min_length=2, max_length=160)]] = Field(
        min_length=1, max_length=8,
    )
    interest_reason: str = Field(min_length=10, max_length=500)
    evidence_basis: list[Annotated[str, Field(min_length=8, max_length=350)]] = Field(
        min_length=1, max_length=4,
    )
    validation_condition: str = Field(min_length=10, max_length=500)


class ICPView(BaseModel):
    id: UUID
    product_id: UUID
    rank: int = Field(ge=1)
    title: str
    description: str
    pain: str
    desired_outcome: str
    trigger: str
    willingness_to_pay: str
    alternatives: list[str]
    message_hook: str
    score: float = Field(ge=0, le=100)
    score_breakdown: ICPScoreBreakdownView | AudiencePriorityScores
    score_explanation: str
    rationale: list[str]
    duplicate_of: str | None = None
    portrait_version: str = "legacy"
    generation_source: str = "legacy"
    audience_terms: list[str] = Field(default_factory=list)
    communication_hypotheses: list[CommunicationHypothesis] = Field(default_factory=list)


class DuplicateClusterView(BaseModel):
    canonical: str
    duplicates: list[str]


class ICPGenerationResponse(BaseModel):
    product_id: UUID
    product_revision_id: str | None = None
    generated_count: int = Field(ge=1)
    ranked_count: int = Field(ge=1)
    icps: list[ICPView] = Field(min_length=1)
    duplicate_clusters: list[DuplicateClusterView] = Field(default_factory=list)
    portrait_version: str = "legacy"
    generation_source: str = "legacy"
    generator_prompt_version: str = "legacy"
    audience_expansions: list[AudienceExpansionHypothesis] = Field(default_factory=list, max_length=4)
    expansion_summary: str = Field(default="", max_length=800)


class ChannelEvidenceView(BaseModel):
    query: str
    title: str
    url: str
    snippet: str


class ChannelOpportunityView(BaseModel):
    id: UUID
    icp_id: UUID
    source_type: Literal["community", "creator", "newsletter_site"]
    platform: str
    title: str
    url: str
    relevance_score: float = Field(ge=0, le=100)
    rationale: str
    evidence: list[ChannelEvidenceView] = Field(min_length=1)


class ChannelDiscoveryResponse(BaseModel):
    product_id: UUID
    top_icp_count: int = Field(ge=1)
    opportunity_count: int = Field(ge=30)
    opportunities: list[ChannelOpportunityView] = Field(min_length=30)


class PlayScoreBreakdownView(BaseModel):
    expected_impact: int = Field(ge=1, le=10)
    confidence: int = Field(ge=1, le=10)
    cost_efficiency: int = Field(ge=1, le=10)
    speed_to_signal: int = Field(ge=1, le=10)


class GrowthPlayView(BaseModel):
    id: UUID
    product_id: UUID
    rank: int = Field(ge=1)
    icp_id: UUID
    channel_id: UUID
    source_type: Literal["community", "creator", "newsletter_site"]
    channel_url: str
    template_id: str
    hypothesis: str
    offer: str
    execution_steps: list[str] = Field(min_length=3)
    success_metric: str
    expected_result: str
    kill_criteria: str
    scale_criteria: str
    estimated_cost_min: float = Field(ge=0)
    estimated_cost_max: float = Field(ge=0)
    effort_hours: float = Field(gt=0)
    time_to_signal_days: int = Field(ge=1, le=90)
    priority_score: float = Field(ge=0, le=100)
    score_breakdown: PlayScoreBreakdownView
    score_explanation: str
    rationale: list[str]
    status: Literal["PROPOSED", "APPROVED", "REJECTED"]


class GrowthPlayGenerationResponse(BaseModel):
    product_id: UUID
    play_count: int = Field(ge=20)
    plays: list[GrowthPlayView] = Field(min_length=20)


class GrowthPlayApprovalRequest(BaseModel):
    status: Literal["APPROVED", "REJECTED"]


class ExecutionPrepareRequest(BaseModel):
    destination_url: HttpUrl | None = None
    contact_email: str | None = None
    contact_name: str | None = Field(default=None, max_length=200)


class ExecutionEditRequest(BaseModel):
    subject: str = Field(min_length=3, max_length=160)
    body: str = Field(min_length=20, max_length=4000)


class ExecutionContactView(BaseModel):
    method: Literal["email", "platform"]
    address: str | None
    name: str | None
    contact_url: str
    source: Literal["user_override", "public_evidence", "channel_url"]


class ExecutionPackageView(BaseModel):
    id: UUID
    product_id: UUID
    play_id: UUID
    experiment_id: UUID
    contact: ExecutionContactView
    subject: str
    body: str
    tracking_url: str
    referral_token: str
    status: Literal["PREPARED", "APPROVED", "REJECTED", "SENT", "FAILED"]
    delivery_id: str | None = None


class ExperimentView(BaseModel):
    id: UUID
    product_id: UUID
    growth_play_id: UUID
    execution_package_id: UUID
    status: Literal["DRAFT", "APPROVED", "RUNNING", "FINISHED", "CANCELLED"]
    tracking_url: str
    delivery_id: str | None = None


class ExecutionRunResponse(BaseModel):
    package: ExecutionPackageView
    experiment: ExperimentView


class WorkflowStageView(BaseModel):
    name: str
    status: str


class MockWorkflowResponse(BaseModel):
    stages: list[WorkflowStageView]
