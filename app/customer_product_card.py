"""Product review and editing; link refresh is an optional source operation."""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.customer_product_rescan import (
    HISTORY_NAMESPACE,
    PROJECT_NAMESPACE,
    PROPOSAL_NAMESPACE,
    ProductRescanService,
    _card_history,
    _digest,
)
from app.llm import get_llm_provider, local_template_mode
from app.models import ProductProfileStatus
from app.product_agent import ProductIntakeAgent
from app.product_intake import PRODUCT_INTAKE_NAMESPACE, product_intake_service
from app.product_revision_impact import product_change_impact
from app.product_revisions import (
    REVISION_NAMESPACE,
    carry_forward_product_change,
    cleared_research_preview,
    product_revision,
    semantic_facts,
)
from app.product_source import (
    ProductSourceReadError,
    description_source_context,
    product_analysis_brief,
    read_public_product_source,
)
from app.schemas import ProductProfileView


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
            provider = get_llm_provider()
            analysis = await ProductIntakeAgent(provider).analyze(
                brief=(
                    f"Name: {name}\nMarket: {project.get('market') or ''}\n"
                    f"Goal: {project.get('goal') or ''}\n" + product_analysis_brief(source, brief)
                ),
                reference_links=[source.link] if source.link else [],
                allow_fallback=current.get("status") != "CONFIRMED" or local_template_mode(provider),
            )
            proposed = analysis.model_dump(mode="json")
            proposed["name"] = analysis.name or name
            # An inaccessible URL must not replace the founder's own description.
            if source_status in {"FOUNDER_DESCRIPTION", "INSUFFICIENT_PUBLIC_EVIDENCE", "SOURCE_UNAVAILABLE"}:
                proposed["description"] = brief
        # Only an explicit card edit may change the search preference.
        proposed["telegram_search_languages"] = list(current.get("telegram_search_languages") or [])
        analysis_snapshot = deepcopy(proposed)
        audiences = proposed.get("known_audience") or proposed.get("customer_hypotheses") or []
        proposed["known_audience"] = (
            audiences[0]
            if isinstance(audiences, list) and audiences
            else (audiences if isinstance(audiences, str) else "")
        )
        impact = product_change_impact(self.store, project, current)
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
            "impact": impact,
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
        row, product = self._source_product(project)
        if payload.telegram_bot_url is not None:
            return self._confirm_telegram_bot(project_id, project, row, product, pending, payload)
        if _digest(row) != pending["product_baseline_hash"]:
            raise ValueError("PRODUCT_CHANGED_SINCE_RESCAN")
        supplied = payload.model_dump(
            exclude_unset=True,
            exclude={"scan_id", "name", "description", "change_reason", "telegram_bot_url"},
        )
        facts = dict(pending.get("analysis") or pending["proposed"])
        if (
            supplied.keys() == {"telegram_search_languages"}
            and product and product.get("status") == ProductProfileStatus.CONFIRMED
            and pending.get("source_status") == "SAVED_PRODUCT"
            and payload.name == str(product.get("name") or "").strip()
            and payload.description == str(product.get("description") or "").strip()
            # A prepared analysis may suggest new facts even with the same name and description.
            and {**product, "telegram_search_languages": []} == {**facts, "telegram_search_languages": []}
        ):
            return self._save_search_languages(project_id, project, row, pending, payload)
        # Editing the description triggers the same analyzer as first intake.
        # The previous product is never an implicit source of the new facts.
        if payload.description.strip() != str(pending["proposed"].get("description") or "").strip():
            provider = get_llm_provider()
            analysis = await ProductIntakeAgent(provider).analyze(
                brief=(
                    f"Name: {payload.name}\nDescription: {payload.description}\n"
                    f"Market: {project.get('market') or ''}\nGoal: {project.get('goal') or ''}"
                ),
                reference_links=[],
                allow_fallback=(product or {}).get("status") != "CONFIRMED" or local_template_mode(provider),
            )
            facts = analysis.model_dump(mode="json")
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

    def _save_search_languages(self, project_id, project, row, pending, payload) -> dict:
        """Preserve even unversioned evidence and incomplete legacy facts exactly as stored."""
        product_id = project["product_id"]
        product = row["product"]
        if (
            pending.get("project_id") != str(project_id) or pending.get("product_id") != product_id
            or product.get("id") != product_id
        ):
            raise ValueError("PRODUCT_DRAFT_NOT_CURRENT")
        updated = dict(product)
        languages = list(payload.telegram_search_languages)
        previous = updated.pop("telegram_search_languages", [])
        if languages:
            updated["telegram_search_languages"] = languages
        now = datetime.now(UTC).isoformat()
        scan_id = str(payload.scan_id)
        history = {
            "project_id": str(project_id), "product_id": product_id, "scan_id": scan_id,
            "old_product": product, "old_intake": row, "new_product": updated,
            "source_status": pending["source_status"], "source_url": pending.get("source_url"),
            "confirmed_at": now, "changed_by": pending["account_id"],
            "reason": (payload.change_reason or "").strip() or None,
            "changed_fields": ["telegram_search_languages"] if previous != languages else [],
        }
        confirmed = {**pending, "status": "CONFIRMED", "confirmed_at": now}
        if not self.store.replace_snapshots([
            (PROJECT_NAMESPACE, str(project_id), project, project),
            (PRODUCT_INTAKE_NAMESPACE, product_id, row, {**row, "product": updated}),
            (PROPOSAL_NAMESPACE, str(project_id), pending, confirmed),
            (HISTORY_NAMESPACE, f"{project_id}:{scan_id}", None, history),
        ]):
            raise ValueError("PRODUCT_CHANGED_SINCE_REVIEW")
        product_intake_service._states.pop(UUID(product_id), None)
        return {
            "status": "CONFIRMED", "project_id": str(project_id), "product_id": product_id,
            "scan_id": scan_id, "voice_refresh_status": project.get("voice_refresh_status"),
            "product_revision_id": product.get("revision_id"), "facts_changed": False,
        }

    def _confirm_telegram_bot(self, project_id, project, row, product, pending, payload) -> dict:
        """Replace a legacy channel destination with owner-supplied bot facts in one transaction."""
        from app.customer_funnel import CustomerFunnelService

        mandate = self._bot_correction_guard(project_id, project, product)
        if (
            not mandate or pending.get("project_id") != str(project_id)
            or pending.get("product_id") != project.get("product_id")
        ):
            raise ValueError("TELEGRAM_BOT_PROJECT_NOT_ELIGIBLE")
        if _digest(row) != pending["product_baseline_hash"]:
            raise ValueError("PRODUCT_CHANGED_SINCE_RESCAN")
        if (
            len(payload.name) < 2 or len(payload.description) < 20
            or len(payload.value_proposition or "") < 12 or len(payload.known_audience or "") < 8
        ):
            raise ValueError("TELEGRAM_BOT_EXPLICIT_FACTS_REQUIRED")

        # Only operational limits carry over. Never infer any bot features,
        # supported languages or prices from the previous channel or its draft.
        product_id = project["product_id"]
        url = payload.telegram_bot_url
        profile = ProductProfileView(
            id=product_id, name=payload.name, input_brief=payload.description,
            description=payload.description, product_type="Telegram bot",
            value_proposition=payload.value_proposition, known_audience=[payload.known_audience],
            problem_or_desire=payload.problem_or_desire, usp=payload.usp, use_cases=payload.use_cases,
            price=None, pricing_model=None, known_competitors=[], assumptions=[], contradictions=[],
            market=project.get("market"), language=None, goal=project.get("goal"),
            budget=project.get("budget_usd"), max_cac=product.get("max_cac"),
            allowed_channels=product.get("allowed_channels", []), constraints=product.get("constraints", []),
            reference_links=[url], telegram_bot_url=url, status=ProductProfileStatus.CONFIRMED,
            telegram_search_languages=(
                payload.telegram_search_languages if "telegram_search_languages" in payload.model_fields_set
                else product.get("telegram_search_languages", [])
            ),
        )
        profile.revision_id = product_revision(profile.model_dump(mode="json"))
        updated = profile.model_dump(mode="json")
        intake = {
            "product": updated, "brief": profile.description, "reference_links": [url],
            "questions": [], "answers": [], "answered_fields": [],
        }
        carry_forward_product_change(row, intake)
        now = datetime.now(UTC).isoformat()
        scan_id = str(payload.scan_id)
        revised = {
            **project, "reference_url": url, "product_link": url, "website_url": None,
            "source_type": "TELEGRAM", "source_label": "Telegram bot",
            "source_needs_founder_context": False, "source_clarification_question": None,
            "project_name": profile.name, "brief": profile.description, "customer_brief": profile.description,
            "product_revision_scan_id": scan_id, "product_updated_at": now,
            "product_revision_id": profile.revision_id, "understanding_confirmed": True,
            "research_state": "NOT_STARTED", "research_requires_refresh": True,
            "voice_refresh_status": "REVIEW_REQUIRED",
            "preview": cleared_research_preview({
                "understanding": CustomerFunnelService._understanding(profile).model_dump(mode="json"),
                "product_clarification": None,
            }),
        }
        revised.pop("research", None)
        revised.pop("research_product_revision_id", None)
        if revised.get("status") == "RESEARCH_READY":
            revised["status"] = "UNLOCKED" if revised.get("launch_unlocked") else "PREVIEW"
        previous_card, updated_card = _card_history(product), _card_history(updated)
        revision = {
            "product_id": product_id, "revision_id": profile.revision_id, "facts": semantic_facts(updated),
            "confirmed_at": now, "changed_by": pending["account_id"], "reason": payload.change_reason,
        }
        history = {
            **revision, "project_id": str(project_id), "scan_id": scan_id,
            "old_product": product, "old_intake": row, "new_product": updated,
            "source_status": "OWNER_SUPPLIED_BOT", "source_url": url,
            "changed_fields": [key for key in dict.fromkeys((*updated_card, *previous_card))
                               if updated_card.get(key) != previous_card.get(key)],
        }
        confirmed = {
            "status": "CONFIRMED", "confirmed_at": now, "project_id": str(project_id),
            "product_id": product_id, "scan_id": scan_id, "account_id": pending["account_id"],
            "source_status": history["source_status"], "source_url": url,
        }
        if not self.store.replace_snapshots([
            (PROJECT_NAMESPACE, str(project_id), project, revised),
            (PRODUCT_INTAKE_NAMESPACE, product_id, row, intake),
            (PROPOSAL_NAMESPACE, str(project_id), pending, confirmed),
            (HISTORY_NAMESPACE, f"{project_id}:{scan_id}", None, history),
            (REVISION_NAMESPACE, f"{product_id}:{profile.revision_id}", None, revision),
            # A concurrent resume invalidates the entire correction.
            ("growth_mandate", product_id, mandate, mandate),
        ]):
            raise ValueError("PRODUCT_CHANGED_SINCE_REVIEW")
        product_intake_service._states.pop(profile.id, None)
        return {
            "status": "CONFIRMED", "project_id": str(project_id), "product_id": product_id,
            "scan_id": scan_id, "voice_refresh_status": revised["voice_refresh_status"],
            "product_revision_id": profile.revision_id, "facts_changed": True,
        }
