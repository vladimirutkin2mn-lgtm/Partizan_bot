from typing import TypeVar

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.icp_agent import ICPCandidate, ICPEngine
from app.icp_service import icp_service
from app.llm import LLMMessage, LLMProvider
from app.main import app
from app.product_intake import product_intake_service
from app.schemas import AudiencePriorityScores, CommunicationHypothesis

client = TestClient(app)
StructuredModelT = TypeVar("StructuredModelT", bound=BaseModel)


class FailingICPProvider(LLMProvider):
    async def parse(
        self,
        messages: list[LLMMessage],
        response_model: type[StructuredModelT],
    ) -> StructuredModelT:
        raise TimeoutError("structured provider timed out")


@pytest.fixture(autouse=True)
def reset_state() -> None:
    product_intake_service.reset()
    icp_service.reset()


def _create_product() -> str:
    response = client.post(
        "/v1/products",
        json={
            "brief": (
                "Product: Oracle\n"
                "Description: AI entertainment product with personalized relationship readings.\n"
                "Problem: People want clarity when relationships feel uncertain.\n"
                "Value proposition: Personalized readings available on demand.\n"
                "Market: US\n"
                "Goal: Acquire 100 paid users"
            )
        },
    )
    assert response.status_code == 201
    product_id = response.json()["product"]["id"]
    assert response.json()["next_action"] == "confirm"
    return product_id


def _candidate(title: str, description: str, score: int = 8) -> ICPCandidate:
    return ICPCandidate(
        title=title,
        description=description,
        audience_terms=["relationships", "astrology"],
        communication_hypotheses=[CommunicationHypothesis(
            title="A confusing interaction",
            pain="Relationship uncertainty", desired_outcome="Get clarity quickly",
            trigger="A confusing interaction with a partner",
            willingness_to_pay="Unknown", alternatives=["friends"],
            message_hook="Get a personalized perspective now",
        )],
        dimensions=AudiencePriorityScores(
            product_fit=score, evidence_strength=score, ease_of_targeting=score,
        ),
        rationale=["Test hypothesis"],
    )


def test_icp_score_explanation_is_english() -> None:
    engine = ICPEngine(None)
    explanation = engine.explain_score(
        AudiencePriorityScores(product_fit=9, evidence_strength=8, ease_of_targeting=6)
    )

    assert explanation.startswith("Main drivers:")
    assert "Main constraint:" in explanation


@pytest.mark.asyncio
async def test_icp_engine_falls_back_when_structured_provider_fails() -> None:
    engine = ICPEngine(FailingICPProvider())

    result = await engine.generate(
        {
            "name": "Oracle",
            "description": "Personalized relationship readings",
            "problem_or_desire": "Relationship uncertainty",
            "value_proposition": "Personalized readings on demand",
            "market": "US",
            "goal": "Acquire paid users",
        }
    )

    assert result.generated_count == 1
    assert result.generation_source == "local_fallback"
    assert len(result.ranked) == 1
    assert result.ranked[0].candidate.communication_hypotheses == []


def test_icp_generation_requires_confirmed_product() -> None:
    product_id = _create_product()
    response = client.post(f"/v1/products/{product_id}/icps/generate")
    assert response.status_code == 409


def test_icp_generation_returns_ranked_explainable_segments() -> None:
    product_id = _create_product()
    assert client.post(f"/v1/products/{product_id}/confirm").status_code == 200

    response = client.post(f"/v1/products/{product_id}/icps/generate")
    assert response.status_code == 200
    body = response.json()
    assert body["generated_count"] == 1
    assert body["ranked_count"] == 1
    assert len(body["icps"]) == 1
    assert body["portrait_version"] == "audience_portrait_v2"
    assert [item["rank"] for item in body["icps"]] == list(
        range(1, len(body["icps"]) + 1)
    )
    scores = [item["score"] for item in body["icps"]]
    assert scores == sorted(scores, reverse=True)
    assert all(item["score_explanation"] for item in body["icps"])
    assert all(item["audience_terms"] for item in body["icps"])
    assert body["generation_source"] == "local_fallback"


def test_icp_generation_can_be_retrieved() -> None:
    product_id = _create_product()
    client.post(f"/v1/products/{product_id}/confirm")
    generated = client.post(f"/v1/products/{product_id}/icps/generate").json()
    stored = client.get(f"/v1/products/{product_id}/icps")
    assert stored.status_code == 200
    assert stored.json() == generated


def test_score_is_deterministic_and_bounded() -> None:
    engine = ICPEngine(provider=None)
    perfect = AudiencePriorityScores(product_fit=10, evidence_strength=10, ease_of_targeting=10)
    weak = AudiencePriorityScores(product_fit=1, evidence_strength=1, ease_of_targeting=1)
    assert engine.calculate_score(perfect) == 100.0
    assert engine.calculate_score(weak) == 10.0


def test_duplicate_clustering_marks_near_identical_segments() -> None:
    engine = ICPEngine(provider=None)
    result = engine.rank(
        [
            _candidate(
                "Urgent breakup uncertainty",
                "People urgently seeking relationship clarity after a breakup event.",
                9,
            ),
            _candidate(
                "Urgent breakup clarity seekers",
                "People urgently seeking relationship clarity after a breakup event.",
                8,
            ),
            _candidate(
                "Casual astrology explorers",
                "People casually exploring relationship and astrology entertainment.",
                6,
            ),
        ]
    )
    assert result.duplicate_clusters
    duplicate_titles = {
        title
        for titles in result.duplicate_clusters.values()
        for title in titles
    }
    assert "Urgent breakup clarity seekers" in duplicate_titles
