from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl, field_validator

from app.customer_account_schemas import CustomerAccountView

CustomerProjectType = Literal[
    "WEBSITE_PRODUCT",
    "TELEGRAM_COMMUNITY",
    "SOCIAL_ACCOUNT",
    "APP",
    "BUSINESS_SERVICE",
    "OTHER",
]


class CustomerAccountCreateProjectRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    project_type: CustomerProjectType
    reference_url: HttpUrl | None = None
    brief: str = Field(min_length=20, max_length=6000)
    market: str = Field(min_length=2, max_length=160)
    goal: str = Field(min_length=2, max_length=200)
    budget_usd: int = Field(ge=1, le=100_000)

    @field_validator("name", "market", "goal", "brief")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class CustomerAccountCreateProjectResponse(BaseModel):
    project_id: UUID
    account: CustomerAccountView


class CustomerAccountProjectNavView(BaseModel):
    project_id: UUID
    name: str
    project_type: CustomerProjectType | None = None
    reference_url: HttpUrl | None = None
    brief: str
    market: str
    goal: str
    budget_usd: int = Field(ge=1, le=100_000)
    created_at: datetime


class CustomerProductRescanConfirmRequest(BaseModel):
    scan_id: UUID
    name: str = Field(min_length=2, max_length=120)
    description: str = Field(min_length=3, max_length=2000)
    value_proposition: str | None = Field(default=None, min_length=12, max_length=1600)
    known_audience: str | None = Field(default=None, min_length=8, max_length=500)
    change_reason: str | None = Field(default=None, max_length=1000)

    @field_validator("name", "description", "value_proposition", "known_audience")
    @classmethod
    def normalize_value(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("A concrete product fact is required")
        return normalized


class CustomerProductCardDraftRequest(BaseModel):
    refresh_source: bool = False
    analyze: bool = False
    description: str | None = Field(default=None, min_length=20, max_length=2000)


class CustomerProductCardConfirmRequest(CustomerProductRescanConfirmRequest):
    product_type: str | None = Field(default=None, max_length=160)
    problem_or_desire: str | None = Field(default=None, max_length=1600)
    usp: str | None = Field(default=None, max_length=1600)
    use_cases: list[str] = Field(default_factory=list, max_length=12)
    customer_hypotheses: list[str] = Field(default_factory=list, max_length=12)
