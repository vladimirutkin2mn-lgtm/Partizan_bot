import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from app.llm import LLMMessage, LLMProvider
from app.marketing_intelligence import MarketingTask, render_marketing_guidance
from app.openai_usage import openai_usage_context
from app.schemas import AudienceExpansionHypothesis, AudiencePriorityScores, CommunicationHypothesis

PORTRAIT_VERSION = "audience_portrait_v2"
GENERATOR_PROMPT_VERSION = "audience_exploration_v1"
MAX_OUTPUT_TOKENS = 4000


class ICPCandidate(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10)
    audience_terms: list[str] = Field(min_length=1, max_length=12)
    communication_hypotheses: list[CommunicationHypothesis] = Field(default_factory=list)
    dimensions: AudiencePriorityScores
    rationale: list[str] = Field(default_factory=list)


class ICPGeneration(BaseModel):
    candidates: list[ICPCandidate] = Field(min_length=1, max_length=20)
    audience_expansions: list[AudienceExpansionHypothesis] = Field(default_factory=list, max_length=4)
    expansion_summary: str = Field(default="", max_length=800)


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
    audience_expansions: list[AudienceExpansionHypothesis] = field(default_factory=list)
    expansion_summary: str = ""


SYSTEM_PROMPT = """You describe who could be interested in a product for Partizan.
Prompt version: audience_exploration_v1.
Portrait contract: audience_portrait_v2.

Explore who else could plausibly be interested, not just who the founder already named.
Return the complete compact audience map in ONE response. Use the product description's language.

Separate two outputs:
- candidates: the core audiences supported by the actual product facts, including known audiences.
- audience_expansions: up to FOUR distinct, reserved audience hypotheses beyond that core.
For each expansion give WHO (title/description), observable audience_terms, interest_reason
(why the actual offer could matter), evidence_basis (specific input facts or explicitly labeled
inferences), and validation_condition (what must be established before testing that audience).
Exploring adjacent interests, different roles/use contexts or different search vocabulary is
required; producing a fixed number is not. If no credible expansion survives, return an empty
list and briefly explain the outcome in expansion_summary. Do not expose private reasoning.

An expansion must have its own interest or use context, not just a different buying trigger.
Different vocabulary for the SAME interest usually belongs in the core's audience_terms.
Different roles within the core require separate portraits only if their needs or observable
places of discovery materially differ. Never duplicate the core as an expansion.
Do not treat all members of a broad adjacent community as interested in the niche product.
Keep inferred overlap and unknown product capabilities conditional, not established facts.

Only candidates will be used for initial search and author voice. Expansions are SAVED FOR
LATER VALIDATION, not active targets. A small budget limits which hypotheses to test first;
it does not justify omitting a compact exploration of credible audiences. Do not add searches,
web browsing or additional model calls. Keep the response concise. Never pad either list.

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
Looking for a paid resource and losing access to a previous resource are possible
communication hypotheses within the same audience, not additional audiences.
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
If product facts are sparse, keep the core grounded and state missing information.
Still examine plausible extensions, explicitly labeling what would need validation.
Do not invent an extension that depends on an unsupported product feature; state that
limitation in expansion_summary instead of advertising an imaginary capability.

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
        return self.rank(
            generation.candidates,
            generation_source=source,
            audience_expansions=generation.audience_expansions,
            expansion_summary=generation.expansion_summary,
        )

    def rank(
        self,
        candidates: list[ICPCandidate],
        *,
        generation_source: str = "llm",
        audience_expansions: list[AudienceExpansionHypothesis] | None = None,
        expansion_summary: str = "",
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
        # An adjacent hypothesis must never be merged into an active portrait or
        # passed downstream merely because it has a promising label.
        reserved = []
        seen = [item.candidate for item in unique]
        for expansion in audience_expansions or []:
            tokens = self._tokens(f"{expansion.title} {expansion.description}")
            if any(
                self._near_duplicate(tokens, self._tokens(f"{item.title} {item.description}"))
                for item in seen
            ):
                continue
            reserved.append(expansion.model_copy(deep=True))
            seen.append(expansion)
        return ICPRankingResult(
            generated_count=len(candidates),
            ranked=unique,
            duplicate_clusters=clusters,
            generation_source=generation_source,
            audience_expansions=reserved,
            expansion_summary=expansion_summary,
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
            if self._near_duplicate(candidate_tokens, other_tokens):
                return item
        return None

    @staticmethod
    def _near_duplicate(first, second):
        union = first | second
        return bool(union) and len(first & second) / len(union) >= 0.72

    @staticmethod
    def _tokens(text: str) -> set[str]:
        words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", text.lower())
        stopwords = {
            "and",
            "the",
            "for",
            "with",
            "that",
            "this",
            "who",
            "для",
            "или",
            "это",
            "которые",
            "пользователи",
            "люди",
        }
        return {word for word in words if len(word) > 2 and word not in stopwords}

    def _fallback_generation(self, product: dict[str, Any]) -> ICPGeneration:
        audiences = list(
            dict.fromkeys(
                term.strip()
                for item in product.get("known_audience", [])
                for term in str(item).split(";")
                if term.strip()
            )
        )
        name = str(product.get("name") or "Product")
        description = str(product.get("description") or product.get("value_proposition") or name)
        audience_interest = str(product.get("problem_or_desire") or description)
        return ICPGeneration(
            expansion_summary="Model exploration unavailable; no expansions inferred locally.",
            candidates=[
                ICPCandidate(
                    title=audience[:200],
                    description=f"Audience to validate from supplied facts: {audience}",
                    audience_terms=[audience[:160]],
                    communication_hypotheses=[],
                    dimensions=AudiencePriorityScores(
                        product_fit=5, evidence_strength=1, ease_of_targeting=1
                    ),
                    rationale=["Local fallback from supplied facts. Audience needs analysis."],
                )
                for audience in (audiences or [f"People interested in {audience_interest}"])[:20]
            ],
        )
