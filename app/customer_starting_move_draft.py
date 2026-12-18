from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID

from app.action_drafting import (
    ACTION_DRAFT_SYSTEM_PROMPT,
    DistributionContentDraft,
    SelectedActionTarget,
)
from app.customer_channel_schemas import (
    CustomerStartingMoveDraftEditRequest,
    CustomerStartingMoveDraftReviewStatus,
    CustomerStartingMoveDraftView,
    CustomerStartingMoveView,
)
from app.customer_starting_move import CustomerStartingMoveService, customer_starting_move_service
from app.database_advisory_lock import postgres_session_advisory_lock
from app.llm import LLMMessage, LLMProvider, get_llm_provider
from app.openai_usage import openai_usage_context, workspace_llm_cost_context
from app.product_intake import product_intake_service
from app.product_revisions import assert_source_current, product_revision, starting_move_result_current
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ProductProfileView, product_prompt_facts

CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE = "customer_starting_move_draft"

REVIEW_ONLY_DRAFT_PROMPT = f"""{ACTION_DRAFT_SYSTEM_PROMPT}

This request is a REVIEW_ONLY customer test draft, not an executable DistributionAction.
The customer has selected a research focus, not granted publishing, account, or spend permission.
Ground the draft in the supplied public source evidence. Do not invent platform permissions or results.
Do not add a direct product link. Do not imply that the draft has been approved, scheduled, or published.
The draft may be a platform-native contribution concept or creative brief that a human can review first.
"""


class CustomerStartingMoveDraftComposer:
    def __init__(self, provider: LLMProvider | None = None) -> None:
        self._provider = provider

    async def compose(
        self,
        *,
        product: ProductProfileView,
        move: CustomerStartingMoveView,
        target: SelectedActionTarget,
    ) -> DistributionContentDraft:
        if self._provider is None:
            return self._mock_draft(product=product, move=move, target=target)
        with openai_usage_context("starting_move_draft", product.id):
            return await self._provider.parse(
                messages=[
                    LLMMessage(role="system", content=REVIEW_ONLY_DRAFT_PROMPT),
                    LLMMessage(
                        role="user",
                        content=(
                            f"Product: {product_prompt_facts(product.model_dump(mode='json'))}\n"
                            f"Selected starting move: {move.model_dump(mode='json')}\n"
                            f"Evidence target: {target}\n"
                            "Prepare one concise first-test draft for review. Keep claims factual and "
                            "source-bound. Publishing and spend remain outside this task."
                        ),
                    ),
                ],
                response_model=DistributionContentDraft,
            )

    @staticmethod
    def _mock_draft(
        *,
        product: ProductProfileView,
        move: CustomerStartingMoveView,
        target: SelectedActionTarget,
    ) -> DistributionContentDraft:
        product_value = product.value_proposition or product.description
        problem = product.problem_or_desire or product.description
        return DistributionContentDraft(
            title=f"First {move.channel_label} test for {product.name}"[:300],
            context_text=target.context_text[:8000],
            content_text=(
                f"Review draft: start from the audience problem visible in “{move.title}”. "
                f"Offer one useful perspective on {problem}. If the product is relevant to the "
                f"conversation, introduce {product.name} transparently as the product being tested: "
                f"{product_value}. Keep the contribution useful without requiring a product link, "
                "and use the source context to shape the exact channel-native wording."
            )[:12000],
            rationale=(
                "Evidence-backed first-test draft for human review only; it does not create or "
                "approve an execution action."
            ),
        )


class CustomerStartingMoveDraftService:
    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        composer: CustomerStartingMoveDraftComposer | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._moves = (CustomerStartingMoveService(store) if store is not None else
                       customer_starting_move_service)
        self._composer = composer or CustomerStartingMoveDraftComposer(get_llm_provider())

    def view(self, project: dict) -> CustomerStartingMoveDraftView | None:
        move = self._moves.view(project)
        if move is None or move.state != "READY":
            return None
        source_url = self._source_url(move)
        if source_url is None:
            return None
        return self._saved(project, move, source_url)

    def _saved(self, project, move, source_url):
        key = self._draft_key(project, move)
        payload = self._store.get(CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE, key)
        if payload is None:
            # Two earlier key formats existed, both without a recorded revision.
            payload = self._store.get(CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE, self._source_key(project, move))
            if payload is None:
                payload = self._store.get(
                    CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE, f"{project['id']}:{move.platform.value}",
                )
        if not isinstance(payload, dict):
            return None
        try:
            draft = CustomerStartingMoveDraftView.model_validate(payload)
        except ValueError:
            return None
        if (
            str(draft.project_id) != str(project["id"])
            or draft.platform != move.platform
            or str(draft.source_url) != source_url
            or draft.source_title != move.title
            or not starting_move_result_current(self._store, project, draft.product_revision_id)
        ):
            return None
        return draft.model_copy(update={"product_revision_id": move.product_revision_id})

    async def prepare(self, project: dict) -> CustomerStartingMoveDraftView:
        move = self._moves.view(project)
        if move is None:
            raise ValueError("Choose a starting channel before preparing a test draft.")
        if move.state != "READY":
            raise ValueError("Research the selected channel before preparing a test draft.")

        source_url = self._source_url(move)
        if source_url is None:
            raise ValueError("A concrete source URL is required before preparing a test draft.")

        existing = self._saved(project, move, source_url)
        if existing is not None:
            return existing
        key = self._draft_key(project, move)
        with self._preparation_lock(key):
            existing = self._saved(project, move, source_url)
            if existing is not None:
                return existing
            return await self._generate(project, move, source_url)

    @contextmanager
    def _preparation_lock(self, key: str):
        busy = "This review draft is being prepared. Open it again shortly."
        if self._store.ephemeral:
            namespace = "customer_starting_move_inflight"
            if not self._store.put_if_absent(namespace, key, {}):
                raise ValueError(busy)
            try:
                yield
            finally:
                self._store.delete(namespace, key)
            return
        lock_id = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True)
        with postgres_session_advisory_lock(lock_id) as acquired:
            if not acquired:
                raise ValueError(busy)
            yield

    async def _generate(self, project, move, source_url):
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise ValueError("Review the product understanding before preparing a test draft.")
        product_id = UUID(str(product_id_raw))
        try:
            product = product_intake_service.get_product(product_id)
        except KeyError as exc:
            raise ValueError(
                "Review the product understanding before preparing a test draft."
            ) from exc

        self._moves._require_current_scope(project, move.product_revision_id)
        if (move.product_revision_id is not None
                and assert_source_current(self._store, product) != move.product_revision_id):
            raise ValueError("The product changed. Open the current starting move again.")
        target = SelectedActionTarget(
            url=source_url,
            context_text=self._context(move),
            source=f"customer_starting_move:{move.source.lower()}",
        )
        with workspace_llm_cost_context(project["id"], product_id):
            content = await self._composer.compose(product=product, move=move, target=target)
        self._moves._require_current_scope(project, move.product_revision_id)
        now = datetime.now(UTC)
        draft = CustomerStartingMoveDraftView(
            project_id=UUID(str(project["id"])),
            product_revision_id=move.product_revision_id,
            platform=move.platform,
            channel_label=move.channel_label,
            review_status="DRAFT",
            source_title=move.title,
            source_url=source_url,
            title=content.title,
            context_text=content.context_text,
            content_text=content.content_text,
            rationale=content.rationale,
            signal_to_watch=move.signal_to_watch,
            execution_allowed=False,
            execution_requirement=(
                "Review only. Publishing, account access, approval and acquisition spend remain "
                "separately controlled."
            ),
            provenance=move.provenance,
            created_at=now,
            updated_at=now,
        )
        if not self._store.put_if_absent(
            CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE,
            self._draft_key(project, move),
            draft.model_dump(mode="json"),
        ):
            raise ValueError("This review draft changed. Open the saved draft again.")
        return draft

    def edit(
        self,
        project: dict,
        payload: CustomerStartingMoveDraftEditRequest,
    ) -> CustomerStartingMoveDraftView:
        move, draft = self._reviewable(project, payload.product_revision_id)
        title = payload.title.strip() if payload.title is not None else None
        content_text = payload.content_text.strip()
        if len(content_text) < 10:
            raise ValueError("Review draft content must contain at least 10 characters")
        updated = draft.model_copy(
            update={
                "title": title or None,
                "content_text": content_text,
                "updated_at": datetime.now(UTC),
            }
        )
        self._update(project, move, draft, updated)
        return updated

    def accept(self, project: dict, revision: str | None = None) -> CustomerStartingMoveDraftView:
        return self._decide(project, "ACCEPTED", revision)

    def reject(self, project: dict, revision: str | None = None) -> CustomerStartingMoveDraftView:
        return self._decide(project, "REJECTED", revision)

    def _decide(
        self,
        project: dict,
        status: CustomerStartingMoveDraftReviewStatus,
        revision: str | None,
    ) -> CustomerStartingMoveDraftView:
        move, draft = self._reviewable(project, revision)
        requirement = (
            "Accepted for the customer's next setup step only. Nothing has been approved for "
            "publishing, account access or acquisition spend."
            if status == "ACCEPTED"
            else "Rejected by the customer. Nothing has been approved, published or funded."
        )
        updated = draft.model_copy(
            update={
                "review_status": status,
                "execution_allowed": False,
                "execution_requirement": requirement,
                "updated_at": datetime.now(UTC),
            }
        )
        self._update(project, move, draft, updated)
        return updated

    def _reviewable(
        self,
        project: dict,
        revision: str | None,
    ) -> tuple[CustomerStartingMoveView, CustomerStartingMoveDraftView]:
        move = self._moves.view(project)
        if move is None or move.state != "READY":
            raise ValueError("A research-backed starting move is required before draft review.")
        if not starting_move_result_current(self._store, project, revision):
            raise ValueError("The product changed. Open the current review draft again.")
        draft = self._saved(project, move, self._source_url(move))
        if draft is None:
            raise ValueError("Prepare a review draft before reviewing it.")
        if draft.review_status != "DRAFT":
            raise ValueError("Only a DRAFT starting-move review can be changed or decided.")
        return move, draft

    def _update(self, project, move, previous, updated) -> None:
        saved_project = self._moves._require_current_scope(project, move.product_revision_id)
        key = self._draft_key(project, move)
        before = previous.model_dump(mode="json")
        after = updated.model_dump(mode="json")
        if self._store.get(CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE, key) is None:
            # Migrate a legacy draft with the exact current text and review status.
            self._store.put_if_absent(CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE, key, before)
        changes = [(CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE, key, before, after)]
        if saved_project is not None:
            changes.append((
                "customer_acquisition_projects", str(project["id"]), saved_project, saved_project,
            ))
        product_id = str(project.get("product_id"))
        intake = self._store.get("product_intake", product_id)
        if intake is not None:
            if product_revision(intake["product"]) != move.product_revision_id:
                raise ValueError("The product changed. Open the current review draft again.")
            changes.append(("product_intake", product_id, intake, intake))
        if not self._store.replace_snapshots(changes):
            raise ValueError("This review draft changed. Open it again before editing or deciding.")

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(CUSTOMER_STARTING_MOVE_DRAFT_NAMESPACE)

    @staticmethod
    def _context(move: CustomerStartingMoveView) -> str:
        evidence = [
            " — ".join(part for part in (item.title, item.snippet) if part)
            for item in move.provenance[:3]
        ]
        parts = [
            f"Opportunity: {move.title}",
            f"Platform: {move.channel_label}",
            move.rationale,
            *evidence,
        ]
        return "\n".join(part for part in parts if part)[:8000]

    @staticmethod
    def _source_url(move: CustomerStartingMoveView) -> str | None:
        candidates = []
        if move.url is not None:
            candidates.append(str(move.url))
        candidates.extend(str(item.url) for item in move.provenance if item.url is not None)
        return next(
            (
                url
                for url in candidates
                if customer_starting_move_service._url_matches_platform(url, move.platform)
            ),
            None,
        )

    @staticmethod
    def _source_key(project: dict, move: CustomerStartingMoveView) -> str:
        source = (
            f"{project.get('product_id')}|{CustomerStartingMoveDraftService._source_url(move)}|{move.title}"
        )
        digest = hashlib.sha256(source.encode()).hexdigest()
        return f"{project['id']}:{move.platform.value}:{digest}"

    @classmethod
    def _draft_key(cls, project: dict, move: CustomerStartingMoveView) -> str:
        return f"{cls._source_key(project, move)}:{move.product_revision_id or 'unversioned'}"


customer_starting_move_draft_service = CustomerStartingMoveDraftService()
