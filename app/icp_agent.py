import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from app.llm import LLMMessage, LLMProvider
from app.marketing_intelligence import MarketingTask, render_marketing_guidance
from app.openai_usage import openai_usage_context
from app.schemas import AudiencePriorityScores, CommunicationHypothesis

PORTRAIT_VERSION = "audience_portrait_v2"


class ICPCandidate(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10)
    audience_terms: list[str] = Field(min_length=1, max_length=12)
    communication_hypotheses: list[CommunicationHypothesis] = Field(default_factory=list)
    dimensions: AudiencePriorityScores
    rationale: list[str] = Field(default_factory=list)


class ICPGeneration(BaseModel):
    candidates: list[ICPCandidate] = Field(min_length=1, max_length=20)


@dataclass(frozen=True, slots=True)
class RankedICPCandidate:
    candidate: ICPCandidate
    total_score: float
    score_explanation: str
    duplicate_of: str | None = None


@dataclass(frozen=True, slots=True)
class ICPRankingResult:
    generated_count: int
    ranked: list[RankedICPCandidate]
    duplicate_clusters: dict[str, list[str]]
    generation_source: str = "llm"


SYSTEM_PROMPT = """You describe who could be interested in a product for Partizan.
Prompt version: audience_portrait_v2.

Produce audience portraits and their associated communication hypotheses in ONE response.
Use the language of the product description. Produce only as many genuinely different
audiences as the product supports. ONE portrait is sufficient. Never pad the list.

Audience portraits answer WHO could be interested in the product. Describe stable shared
interests, roles, activities, needs or contexts that identify a group of people. Include
only material language, geography or eligibility constraints grounded in the product.
The title, description and audience_terms are used to find and assess communities.
audience_terms must name audience interests, roles or activities in natural search language.
Avoid generic product brand names unless that brand itself identifies an audience interest.

Communication hypotheses describe possible pains, desires, purchase situations, triggers,
alternatives and message hooks WITHIN an audience. Put these ONLY in communication_hypotheses.
Different urgency, willingness to pay, switching or access-loss situations do not create
different portraits when the people share the same underlying interests and needs.
For a FemDom product, interest in FemDom can define one adult audience. Looking for a paid
channel and losing access to a previous channel are possible hypotheses within that audience.
Community suitability requires audience overlap. It does not require explicit purchase
intent, a request for recommendations or evidence of a particular communication hypothesis.

For each portrait return three integer priority scores from 1 to 10:
- product_fit: how directly the described people could benefit from or enjoy the actual offer;
- evidence_strength: support for this audience in supplied product facts or customer evidence;
- ease_of_targeting: how concretely this audience can be located through observable interests or roles.
Their equally weighted average determines priority. Purchase urgency and willingness to pay
are communication hypotheses and do not determine audience suitability.

Use only product capabilities and commercial terms supported by the input. A goal of getting
paying customers does not establish paid channel access, subscriptions, pricing or features.
Keep uncertainties explicit in rationale. A high score is a prioritization hypothesis
for testing. Scores and communication hypotheses are proposals
for testing. Do not claim observed demand, validated personas or measured conversion without evidence.
If product facts are sparse, keep the portrait broad and state the missing information.

Return the requested structured schema only.
"""


class ICPEngine:
    def __init__(self, provider: LLMProvider | None) -> None:
        self._provider = provider

    async def generate(self, product_profile: dict[str, Any]) -> ICPRankingResult:
        source = "local_fallback"
        if self._provider is None:
            generation = self._fallback_generation(product_profile)
        else:
            try:
                with openai_usage_context("icp_generation", product_profile.get("id")):
                    generation = await self._provider.parse(
                        messages=self._build_messages(product_profile),
                        response_model=ICPGeneration,
                    )
                source = "llm"
            except Exception:
                generation = self._fallback_generation(product_profile)
        return self.rank(generation.candidates, generation_source=source)

    def rank(
        self, candidates: list[ICPCandidate], *, generation_source: str = "llm"
    ) -> ICPRankingResult:
        scored = [
            RankedICPCandidate(
                candidate=candidate.model_copy(deep=True),
                total_score=self.calculate_score(candidate.dimensions),
                score_explanation=self.explain_score(candidate.dimensions),
            )
            for candidate in candidates
        ]
        scored.sort(key=lambda item: (-item.total_score, item.candidate.title.lower()))
        unique: list[RankedICPCandidate] = []
        clusters: dict[str, list[str]] = {}
        for item in scored:
            canonical = self._find_near_duplicate(item.candidate, unique)
            if canonical is None:
                unique.append(item)
                continue
            clusters.setdefault(canonical.candidate.title, []).append(item.candidate.title)
            for hypothesis in item.candidate.communication_hypotheses:
                if hypothesis not in canonical.candidate.communication_hypotheses:
                    canonical.candidate.communication_hypotheses.append(hypothesis)
        return ICPRankingResult(
            generated_count=len(candidates),
            ranked=unique,
            duplicate_clusters=clusters,
            generation_source=generation_source,
        )

    def calculate_score(self, dimensions: AudiencePriorityScores) -> float:
        values = dimensions.model_dump()
        return round(sum(values.values()) / len(values) * 10, 1)

    def explain_score(self, dimensions: AudiencePriorityScores) -> str:
        values = dimensions.model_dump()
        strongest = sorted(values.items(), key=lambda item: (-item[1], item[0]))[:2]
        weakest = min(values.items(), key=lambda item: (item[1], item[0]))
        strong_text = ", ".join(f"{name}={score}/10" for name, score in strongest)
        return (
            f"Main drivers: {strong_text}. "
            f"Main constraint: {weakest[0]}={weakest[1]}/10. "
            "Priority is the equal-weight mean of audience fit, evidence and findability."
        )

    def _build_messages(self, product_profile: dict[str, Any]) -> list[LLMMessage]:
        facts = "\n".join(
            f"{key}: {value}"
            for key, value in product_profile.items()
            if value not in (None, "", [], {}) and key not in {"id", "status"}
        )
        marketing_guidance = render_marketing_guidance(MarketingTask.ICP_GENERATION)
        return [
            LLMMessage(role="system", content=f"{marketing_guidance}\n\n{SYSTEM_PROMPT}"),
            LLMMessage(role="user", content=f"Confirmed ProductProfile:\n{facts}"),
        ]

    def _find_near_duplicate(
        self, candidate: ICPCandidate, existing: list[RankedICPCandidate]
    ) -> RankedICPCandidate | None:
        candidate_tokens = self._tokens(f"{candidate.title} {candidate.description}")
        for item in existing:
            other_tokens = self._tokens(f"{item.candidate.title} {item.candidate.description}")
            union = candidate_tokens | other_tokens
            if union and len(candidate_tokens & other_tokens) / len(union) >= 0.72:
                return item
        return None

    @staticmethod
    def _tokens(text: str) -> set[str]:
        words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", text.lower())
        stopwords = {"and", "the", "for", "with", "that", "this", "who",
                     "для", "или", "это", "которые", "пользователи", "люди"}
        return {word for word in words if len(word) > 2 and word not in stopwords}

    def _fallback_generation(self, product: dict[str, Any]) -> ICPGeneration:
        audiences = list(dict.fromkeys(
            term.strip() for item in product.get("known_audience", [])
            for term in str(item).split(";") if term.strip()
        ))
        name = str(product.get("name") or "Product")
        description = str(product.get("description") or product.get("value_proposition") or name)
        audience_interest = str(product.get("problem_or_desire") or description)
        return ICPGeneration(candidates=[
            ICPCandidate(
                title=audience[:200],
                description=f"Audience to validate from supplied facts: {audience}",
                audience_terms=[audience[:160]],
                communication_hypotheses=[],
                dimensions=AudiencePriorityScores(product_fit=5, evidence_strength=1, ease_of_targeting=1),
                rationale=["Local fallback from supplied facts. Audience needs analysis."],
            )
            for audience in (audiences or [f"People interested in {audience_interest}"])[:20]
        ])
