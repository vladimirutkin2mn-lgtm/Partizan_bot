"""Product review and editing; link refresh is an optional source operation."""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.customer_product_rescan import PROPOSAL_NAMESPACE, ProductRescanService, _digest
from app.llm import get_llm_provider
from app.product_agent import ProductIntakeAgent
from app.product_source import (
    ProductSourceReadError,
    description_source_context,
    product_analysis_brief,
    read_public_product_source,
)


class ProductCardService(ProductRescanService):
    async def draft(
        self,
        project_id: UUID,
        account_id: str,
        *,
        refresh_source: bool = False,
        analyze: bool = False,
        description: str | None = None,
    ) -> dict:
        project = self._project(project_id, account_id)
        row, current = self._source_product(project)
        previous = self.store.get(PROPOSAL_NAMESPACE, str(project_id))
        current = current or {}
        brief = (
            description
            if description is not None
            else (current.get("description") or project.get("customer_brief") or project.get("brief") or "")
        )
        proposed = deepcopy(current)
        name = current.get("name") or project.get("project_name") or "Product"
        source = description_source_context(brief)
        source_status = "SAVED_PRODUCT" if current else "FOUNDER_DESCRIPTION"
        if refresh_source:
            link = project.get("reference_url") or project.get("product_link") or project.get("website_url")
            if link:
                try:
                    source = await read_public_product_source(str(link))
                    source_status = (
                        "INSUFFICIENT_PUBLIC_EVIDENCE"
                        if source.needs_founder_context
                        else "PUBLIC_SOURCE_READ"
                    )
                except ProductSourceReadError:
                    source_status = "SOURCE_UNAVAILABLE"
        if analyze or refresh_source or not current:
            analysis = await ProductIntakeAgent(get_llm_provider()).analyze(
                brief=(
                    f"Name: {name}\nMarket: {project.get('market') or ''}\n"
                    f"Goal: {project.get('goal') or ''}\n" + product_analysis_brief(source, brief)
                ),
                reference_links=[source.link] if source.link else [],
            )
            proposed = analysis.model_dump(mode="json")
            proposed["name"] = analysis.name or name
            # An inaccessible URL must not replace the founder's own description.
            if source_status in {"FOUNDER_DESCRIPTION", "INSUFFICIENT_PUBLIC_EVIDENCE", "SOURCE_UNAVAILABLE"}:
                proposed["description"] = brief
        analysis_snapshot = deepcopy(proposed)
        audiences = proposed.get("known_audience") or proposed.get("customer_hypotheses") or []
        proposed["known_audience"] = (
            audiences[0]
            if isinstance(audiences, list) and audiences
            else (audiences if isinstance(audiences, str) else "")
        )
        if self.store.get("customer_acquisition_projects", str(project_id)) != project:
            raise ValueError("PROJECT_CHANGED_DURING_ANALYSIS")
        if self.store.get("product_intake", str(project.get("product_id"))) != row:
            raise ValueError("PRODUCT_CHANGED_DURING_ANALYSIS")
        draft = {
            "status": "PENDING",
            "scan_id": str(uuid4()),
            "project_id": str(project_id),
            "account_id": account_id,
            "product_id": str(project.get("product_id") or ""),
            "source_url": str(
                source.link or project.get("reference_url") or project.get("product_link") or ""
            ),
            "source_status": source_status,
            "source_excerpt": source.description[:1500],
            "proposed": proposed,
            "analysis": analysis_snapshot,
            "can_confirm": bool(
                proposed.get("description")
                and proposed.get("value_proposition")
                and proposed.get("known_audience")
            ),
            "product_baseline_hash": _digest(row),
            "project_baseline_hash": _digest(project),
            "scanned_at": datetime.now(UTC).isoformat(),
        }
        if previous is None:
            saved = self.store.put_if_absent(PROPOSAL_NAMESPACE, str(project_id), draft)
        else:
            saved = self.store.compare_and_swap(PROPOSAL_NAMESPACE, str(project_id), previous, draft)
        if not saved:
            raise ValueError("PRODUCT_DRAFT_CHANGED_DURING_ANALYSIS")
        return draft

    async def save(self, project_id: UUID, account_id: str, payload) -> dict:
        project = self._project(project_id, account_id)
        pending = self.store.get(PROPOSAL_NAMESPACE, str(project_id))
        if (
            not pending
            or pending.get("scan_id") != str(payload.scan_id)
            or pending.get("status") != "PENDING"
        ):
            raise ValueError("PRODUCT_DRAFT_NOT_CURRENT")
        if pending.get("account_id") != account_id:
            raise PermissionError("PROJECT_ACCOUNT_MISMATCH")
        if _digest(project) != pending["project_baseline_hash"]:
            raise ValueError("PROJECT_CHANGED_SINCE_REVIEW")
        self._source_product(project)
        facts = dict(pending.get("analysis") or pending["proposed"])
        # Editing the description triggers the same analyzer as first intake.
        # The previous product is never an implicit source of the new facts.
        if payload.description.strip() != str(pending["proposed"].get("description") or "").strip():
            analysis = await ProductIntakeAgent(get_llm_provider()).analyze(
                brief=(
                    f"Name: {payload.name}\nDescription: {payload.description}\n"
                    f"Market: {project.get('market') or ''}\nGoal: {project.get('goal') or ''}"
                ),
                reference_links=[],
            )
            facts = analysis.model_dump(mode="json")
        supplied = payload.model_dump(
            exclude_unset=True, exclude={"scan_id", "name", "description", "change_reason"},
        )
        facts.update(supplied)
        if facts.get("contradictions"):
            raise ValueError("PRODUCT_FACTS_NEED_CLARIFICATION")
        audience = facts.get("known_audience") or facts.get("customer_hypotheses") or ""
        if isinstance(audience, list):
            audience = audience[0] if audience else ""
        if isinstance(facts.get("known_audience"), str):
            facts["known_audience"] = [facts["known_audience"]] if facts["known_audience"] else []
        if not facts.get("known_audience") and audience:
            facts["known_audience"] = [audience]
        # Pass a complete set of semantic fields; optional cleared fields are
        # meaningful, not an instruction to retain the old product's facts.
        return self.confirm(
            project_id,
            account_id,
            scan_id=payload.scan_id,
            name=payload.name,
            description=payload.description,
            value_proposition=facts.get("value_proposition") or "",
            known_audience=audience,
            product_facts=facts,
            change_reason=payload.change_reason,
        )
