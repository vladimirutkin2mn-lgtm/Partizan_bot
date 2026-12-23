"""Reviewable, zero-model-call rescans for existing account-owned products.

A source scan only creates a project-scoped proposal. The founder must confirm
specific product facts before durable product state changes. Old versions and
publications remain available. Product changes invalidate dependent research and
voice use; the legacy endpoints are compatibility adapters.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from app.customer_product_sources import PRODUCT_SOURCE_NAMESPACE
from app.models import ProductProfileStatus
from app.product_intake import PRODUCT_INTAKE_NAMESPACE, product_intake_service
from app.product_revisions import (
    REVISION_NAMESPACE,
    carry_forward_product_change,
    cleared_research_preview,
    invalidate_project_results,
    product_revision,
    record_revision,
    semantic_facts,
)
from app.product_source import ProductSourceReadError, read_public_product_source
from app.product_source_quality import is_campaign_asset_brief, is_distinct_product_value
from app.product_understanding_autofill import infer_telegram_channel
from app.runtime_store import RuntimeStateStore
from app.schemas import ProductProfileView
from app.voice_profiles import (
    VOICE_ASSIGNMENT_NAMESPACE,
    VOICE_VERSION_NAMESPACE,
    VoiceAssignment,
    VoiceProfileService,
    fingerprint,
    source_snapshot,
    voice_source_readiness_issues,
)

PROJECT_NAMESPACE = "customer_acquisition_projects"
PROPOSAL_NAMESPACE = "customer_product_rescan_proposals"
HISTORY_NAMESPACE = "customer_product_revision_history"


def _digest(value: dict | None) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _trim(value: str | None, limit: int) -> str:
    return (value or "").strip()[:limit]


def _card_history(product: dict) -> dict:
    # Keep owner edits auditable without making a search preference invalidate audience evidence.
    facts = semantic_facts(product)
    if languages := product.get("telegram_search_languages"):
        facts["telegram_search_languages"] = languages
    return facts


class ProductRescanService:
    def __init__(self, store: RuntimeStateStore):
        self.store = store

    def _project(self, project_id: UUID, account_id: str) -> dict:
        project = self.store.get(PROJECT_NAMESPACE, str(project_id))
        if project is None or project.get("deleted_at"):
            raise KeyError("PROJECT_NOT_FOUND")
        if str(project.get("customer_account_id") or "") != str(account_id):
            raise PermissionError("PROJECT_ACCOUNT_MISMATCH")
        return project

    def _source_product(self, project: dict) -> tuple[dict | None, dict | None]:
        product_id = project.get("product_id")
        if not product_id:
            return None, None
        row = self.store.get(PRODUCT_INTAKE_NAMESPACE, str(product_id))
        if row is None:
            raise RuntimeError("PROJECT_PRODUCT_RECORD_MISSING")
        return row, row.get("product") or None

    def _bot_correction_guard(self, project_id: UUID, project: dict, product: dict | None) -> dict | None:
        """Only an owner-paused Telegram project with one unambiguous channel can be corrected."""
        product_id = project.get("product_id")
        if (
            project.get("id") != str(project_id) or not product_id or not product
            or project.get("project_type") != "TELEGRAM_COMMUNITY"
            or project.get("autopilot_pause_reason") != "CUSTOMER"
            or project.get("archived_at") or project.get("status") in {"ARCHIVED", "DELETED"}
            or product.get("id") != product_id or product.get("telegram_bot_url")
        ):
            return None
        addresses = {
            str(project[field]).strip().rstrip("/")
            for field in ("reference_url", "product_link", "website_url") if project.get(field)
        }
        if len(addresses) != 1:
            return None
        channel = re.fullmatch(
            r"https?://(?:www\.)?(?:t\.me|telegram\.me)/(?:"
            r"(?:\+|joinchat/)[a-z0-9_-]+|([a-z][a-z0-9_]{4,31}))",
            addresses.pop(), re.IGNORECASE | re.ASCII,
        )
        if not channel or (channel[1] or "").lower().endswith("bot"):
            return None
        owners = self.store.list_namespace(PROJECT_NAMESPACE, match={"product_id": product_id})
        if owners != [project]:
            return None
        mandate = self.store.get("growth_mandate", product_id) or {}
        if mandate.get("product_id") != product_id or mandate.get("status") != "PAUSED":
            return None
        return mandate

    def _generated_voice(self, project_id: UUID, project: dict, product: dict | None) -> dict:
        """Read-only, owner-scoped view of every stored author-voice version.

        The prior voice remains visible for audit after a product revision, but
        is never described as safe to use when its product fingerprint is stale.
        No provider call, voice promotion, or publication is performed.
        """
        product_id = str(project.get("product_id") or "")
        if not product_id:
            return {"status": "NOT_GENERATED", "versions": [], "active_version_id": None}
        assignment_raw = self.store.get(
            VOICE_ASSIGNMENT_NAMESPACE, f"{project_id}:{product_id}",
        )
        assignment = (
            VoiceAssignment.model_validate(assignment_raw)
            if assignment_raw else None
        )
        if assignment and (
            str(assignment.project_id) != str(project_id)
            or str(assignment.product_id) != product_id
        ):
            raise PermissionError("VOICE_SCOPE_NOT_AUTHORIZED")

        service = VoiceProfileService(self.store)
        rows = sorted(
            (
                row for row in self.store.list_namespace(VOICE_VERSION_NAMESPACE)
                if str(row.get("project_id")) == str(project_id)
                and str(row.get("product_id")) == product_id
            ),
            key=lambda row: str(row.get("created_at") or ""),
            reverse=True,
        )
        current_fingerprint = fingerprint(source_snapshot(product)) if product else None
        needs_review = (
            project.get("voice_refresh_status") == "REVIEW_REQUIRED"
            or (bool(product) and bool(voice_source_readiness_issues(product)))
        )
        versions = []
        for row in rows:
            version = service.get_version(
                project_id=project_id, product_id=UUID(product_id),
                version_id=UUID(str(row["id"])),
            )
            is_assigned = bool(assignment and assignment.active_version_id == version.id)
            source_matches = version.source_fingerprint == current_fingerprint
            status = (
                "PREVIOUS_VOICE_REVIEW_REQUIRED"
                if is_assigned and (needs_review or not source_matches)
                else "ASSIGNED_VOICE"
                if is_assigned
                else "UNREVIEWED_CANDIDATE"
                if version.evidence_status == "CHALLENGER_UNREVIEWED"
                else "SAVED_NOT_ASSIGNED"
            )
            versions.append({
                "version_id": str(version.id),
                "version": version.version,
                "origin": version.origin.value,
                "created_at": version.created_at,
                "generator_prompt_version": version.generator_prompt_version,
                "source_matches_current_product": source_matches,
                "evidence_status": version.evidence_status,
                "status": status,
                "character": version.profile.model_dump(mode="json"),
            })
        return {
            "status": "REVIEW_REQUIRED" if needs_review or (
                assignment and not any(
                    row["status"] == "ASSIGNED_VOICE" for row in versions
                )
            ) else "SAVED" if versions else "NOT_GENERATED",
            "active_version_id": str(assignment.active_version_id) if assignment else None,
            "versions": versions,
        }

    def current(self, project_id: UUID, account_id: str) -> dict:
        project = self._project(project_id, account_id)
        row, product = self._source_product(project)
        existing = self.store.get(PROPOSAL_NAMESPACE, str(project_id))
        pending = existing if existing and existing.get("status") == "PENDING" else None
        pending_review_current = bool(
            pending
            and pending.get("account_id") == str(account_id)
            and pending.get("project_baseline_hash") == _digest(project)
            and pending.get("product_baseline_hash") == _digest(row)
        )
        history = sorted(
            (item for item in self.store.list_namespace(HISTORY_NAMESPACE)
             if str(item.get("project_id")) == str(project_id)),
            key=lambda item: str(item.get("confirmed_at") or ""),
        )
        versions = sorted(
            ({"revision_id": item.get("revision_id"),
              "confirmed_at": item.get("confirmed_at"),
              "changed_by": item.get("changed_by"), "reason": item.get("reason"),
              "facts": semantic_facts(item.get("facts") or {})}
             for item in self.store.list_namespace(REVISION_NAMESPACE)
             if product and str(item.get("product_id")) == str(product.get("id"))),
            key=lambda item: str(item.get("confirmed_at") or ""),
        )
        # A mutable project brief is not proof of the original submission.
        earliest = (history[0].get("old_intake") or {}).get("brief") if history else None
        original = self.store.get(PRODUCT_SOURCE_NAMESPACE, str(project_id))
        if original and str(original.get("project_id")) != str(project_id):
            original = None
        return {
            "project_id": str(project_id),
            "product": product,
            "product_revision_id": (product or {}).get("revision_id"),
            "pending": pending,
            "pending_review_current": pending_review_current,
            "can_correct_telegram_bot": bool(self._bot_correction_guard(project_id, project, product)),
            "voice": self._generated_voice(project_id, project, product),
            "dependent_research_status": "REFRESH_REQUIRED"
            if project.get("research_requires_refresh") and not (
                product and project.get("research_product_revision_id") == product.get("revision_id")
                and project.get("research_state") == "READY"
            ) else "NO_REFRESH_MARKER",
            "history": {
                "versions": versions,
                "earliest_saved_input": earliest,
                "original_submission_available": bool(original),
                "original_submission": original,
                "changes": [{
                    "confirmed_at": item.get("confirmed_at"),
                    "before": _card_history(item["old_product"]) if item.get("old_product") else None,
                    "after": _card_history(item["new_product"]) if item.get("new_product") else None,
                    "changed_by": item.get("changed_by"), "reason": item.get("reason"),
                    "changed_fields": item.get("changed_fields", []),
                } for item in history],
            },
        }

    async def scan(self, project_id: UUID, account_id: str) -> dict:
        project = self._project(project_id, account_id)
        row, product = self._source_product(project)
        link = str(
            project.get("reference_url")
            or project.get("product_link")
            or project.get("website_url")
            or ""
        ).strip()
        source = None
        source_status = "NO_PUBLIC_LINK"
        if link:
            try:
                source = await read_public_product_source(link)
                source_status = (
                    "INSUFFICIENT_PUBLIC_EVIDENCE"
                    if source.needs_founder_context else "PUBLIC_SOURCE_READ"
                )
            except ProductSourceReadError:
                # Never replace the confirmed product with a guessed scraped page.
                source_status = "SOURCE_UNAVAILABLE"
        saved_description = str((product or {}).get("description") or "")
        project_brief = str(project.get("customer_brief") or "")
        description = (
            _trim(source.description, 2000)
            if source and not source.needs_founder_context
            and len((source.description or "").strip()) >= 40
            else _trim(
                project_brief if project_brief and not is_campaign_asset_brief(project_brief)
                else saved_description if not is_campaign_asset_brief(saved_description) else "",
                2000,
            )
        )
        previous_value = str((product or {}).get("value_proposition") or "")
        value = (
            _trim(previous_value, 1600)
            if is_distinct_product_value(saved_description, previous_value) else ""
        )
        audience = (product or {}).get("known_audience") or []
        suggested_name = str((product or {}).get("name") or project.get("project_name") or "")
        inferred = infer_telegram_channel(
            project_name=str(project.get("project_name") or ""),
            saved_name=suggested_name,
            description=description,
            project_type=str(project.get("project_type") or ""),
            source_url=link,
        )
        if inferred:
            suggested_name = (
                inferred.name if is_campaign_asset_brief(suggested_name)
                else suggested_name
            )
            description = inferred.description
            if not value:
                value = inferred.value_proposition
            if not audience:
                audience = [inferred.known_audience]
        audience_text = _trim(str(audience[0]) if audience else "", 500)
        proposal = {
            "status": "PENDING",
            "scan_id": str(uuid4()),
            "project_id": str(project_id),
            "account_id": str(account_id),
            "product_id": str(project.get("product_id") or ""),
            "source_url": link,
            "source_status": source_status,
            "source_excerpt": _trim(
                (source.description or source.text) if source else "", 1500
            ),
            "source_question": source.clarification_question if source else (
                "What do people get from this product or community?"
            ),
            "proposed": {
                "name": _trim(suggested_name, 120),
                "description": description,
                "value_proposition": value,
                "known_audience": audience_text,
            },
            "can_confirm": bool(
                len(suggested_name.strip()) >= 2
                and len(description.strip()) >= 20
                and len(value.strip()) >= 12
                and len(audience_text.strip()) >= 8
            ),
            "inference_basis": inferred.inference_basis if inferred else None,
            "inference_notice": inferred.inference_notice if inferred else None,
            "product_baseline_hash": _digest(row),
            "project_baseline_hash": _digest(project),
            "scanned_at": datetime.now(UTC).isoformat(),
        }
        # The proposal is independent from the confirmed product and voice.
        self.store.put(PROPOSAL_NAMESPACE, str(project_id), proposal)
        return proposal

    def confirm(
        self, project_id: UUID, account_id: str, *,
        scan_id: UUID, name: str, description: str,
        value_proposition: str | None = None,
        known_audience: str | None = None,
        product_facts: dict | None = None,
        change_reason: str | None = None,
    ) -> dict:
        project = self._project(project_id, account_id)
        pending = self.store.get(PROPOSAL_NAMESPACE, str(project_id))
        if (
            pending is None or pending.get("status") != "PENDING"
            or pending.get("scan_id") != str(scan_id)
            or pending.get("account_id") != str(account_id)
        ):
            raise ValueError("RESCAN_PROPOSAL_NOT_CURRENT")
        if _digest(project) != pending["project_baseline_hash"]:
            raise ValueError("PROJECT_CHANGED_SINCE_RESCAN")
        old_row, old_product = self._source_product(project)
        if _digest(old_row) != pending["product_baseline_hash"]:
            raise ValueError("PRODUCT_CHANGED_SINCE_RESCAN")

        product_id = UUID(str(project.get("product_id"))) if project.get("product_id") else (
            uuid5(NAMESPACE_URL, f"partizan-rescan:{project_id}:{scan_id}")
        )
        name, description = name.strip(), description.strip()
        inferred = infer_telegram_channel(
            project_name=name,
            saved_name=str((old_product or {}).get("name") or ""),
            description=description,
            project_type=str(project.get("project_type") or ""),
            source_url=str(pending.get("source_url") or ""),
        )
        # Optional advanced edits override inference. When the founder edits
        # the single-line brief, recompute rather than reuse a stale proposal.
        same_brief = (
            name == pending["proposed"]["name"]
            and description == pending["proposed"]["description"]
        )
        auto_value = (
            pending["proposed"]["value_proposition"] if same_brief
            else inferred.value_proposition if inferred else ""
        )
        auto_audience = (
            pending["proposed"]["known_audience"] if same_brief
            else inferred.known_audience if inferred else ""
        )
        value_proposition = (value_proposition if value_proposition is not None else auto_value).strip()
        known_audience = (known_audience if known_audience is not None else auto_audience).strip()
        if (
            len(name) < 2 or len(description) < 20
            or len(value_proposition) < 12 or len(known_audience) < 8
        ):
            raise ValueError("PRODUCT_FACTS_NOT_INFERABLE_ADD_ONE_SENTENCE")
        if old_product:
            profile = ProductProfileView.model_validate(old_product).model_copy(update={
                "input_brief": description,
                "name": name,
                "description": description,
                "value_proposition": value_proposition,
                "known_audience": [known_audience],
                "product_type": inferred.product_type if inferred else old_product.get("product_type"),
                "status": ProductProfileStatus.CONFIRMED,
            })
        else:
            profile = ProductProfileView(
                id=product_id, input_brief=description,
                name=name, description=description, problem_or_desire=None,
                value_proposition=value_proposition, usp=None, use_cases=[],
                market=str(project.get("market") or "") or None, language=None,
                price=None, pricing_model=None, goal=project.get("goal"),
                budget=project.get("budget_usd"), max_cac=None,
                allowed_channels=[], constraints=[], known_audience=[known_audience],
                known_competitors=[],
                reference_links=[pending["source_url"]] if pending["source_url"] else [],
                assumptions=[], contradictions=[], status=ProductProfileStatus.CONFIRMED,
                product_type=inferred.product_type if inferred else None,
            )
        semantic_changed = not old_product or (
            description != old_product.get("description") or name != old_product.get("name")
        )
        if product_facts is not None:
            # Full analysis of the proposed product, not a patch onto old semantics.
            fields = (
                "known_audience",
                "problem_or_desire",
                "usp",
                "use_cases",
                "product_type",
                "business_model",
                "customer_hypotheses",
                "confidence",
                "missing_information",
                "assumptions",
                "contradictions",
                "known_competitors",
                "language",
                "telegram_search_languages",
                "market",
                "price",
                "pricing_model",
            )
            profile = profile.model_copy(
                update={k: product_facts.get(k) for k in fields if k in product_facts}
            )
        elif semantic_changed and old_product:
            profile = profile.model_copy(
                update={
                    "usp": None,
                    "use_cases": [],
                    "customer_hypotheses": [],
                    "problem_or_desire": None,
                    "assumptions": [],
                    "contradictions": [],
                    "product_type": inferred.product_type if inferred else None,
                }
            )
        profile = profile.model_copy(
            update={"revision_id": product_revision(profile.model_dump(mode="json"))}
        )
        changed_facts = old_product is None or product_revision(old_product) != profile.revision_id
        new_row = dict(old_row) if old_row else {
            "brief": description, "reference_links": profile.reference_links,
            "questions": [], "answers": [], "answered_fields": [],
        }
        if changed_facts:
            new_row.update({"questions": [], "answers": [], "answered_fields": []})
        new_row["brief"] = description
        new_row["product"] = profile.model_dump(mode="json")
        carry_forward_product_change(old_row, new_row)
        history_key = f"{project_id}:{scan_id}"
        previous_card = _card_history(old_product or {})
        updated_card = _card_history(new_row["product"])
        history = {
            "project_id": str(project_id), "product_id": str(product_id),
            "scan_id": str(scan_id), "old_product": old_product, "old_intake": old_row,
            "new_product": new_row["product"],
            "source_status": pending["source_status"],
            "source_url": pending["source_url"],
            "inference_basis": pending.get("inference_basis"),
            "inference_notice": pending.get("inference_notice"),
            "confirmed_at": datetime.now(UTC).isoformat(),
            "changed_by": str(account_id), "reason": (change_reason or "").strip() or None,
            "changed_fields": [key for key in dict.fromkeys((*updated_card, *previous_card))
                               if updated_card.get(key) != previous_card.get(key)],
        }
        # A release must never start paid regeneration for a historical edit. Bind recovery
        # to a new card review with an already active Telegram search and its cost notice.
        if old_product and old_product.get("status") == "CONFIRMED":
            if changed_facts and (pending.get("impact") or {}).get("active_telegram") is True:
                history["telegram_refresh_revision_id"] = profile.revision_id
            elif not changed_facts and project.get("research_requires_refresh"):
                prior = self.store.get(
                    HISTORY_NAMESPACE, f"{project_id}:{project.get('product_revision_scan_id')}",
                ) or {}
                if (
                    prior.get("telegram_refresh_revision_id") == profile.revision_id
                    and prior.get("product_id") == str(product_id)
                    and prior.get("changed_by") == str(account_id)
                ):
                    history["telegram_refresh_revision_id"] = profile.revision_id
        if changed_facts and old_product and old_product.get("revision_id") == product_revision(old_product):
            from app.telegram_fit_reuse import validated_audience_revision

            history["previous_audience_revision_id"] = validated_audience_revision(
                product_id, old_product["revision_id"], self.store.get("icp_generation", str(product_id)),
            )
        if not self.store.put_if_absent(HISTORY_NAMESPACE, history_key, history):
            raise ValueError("RESCAN_ALREADY_CONFIRMED")
        if old_row:
            changed = self.store.compare_and_swap(
                PRODUCT_INTAKE_NAMESPACE, str(product_id), old_row, new_row
            )
        else:
            changed = self.store.put_if_absent(
                PRODUCT_INTAKE_NAMESPACE, str(product_id), new_row
            )
        if not changed:
            self.store.delete(HISTORY_NAMESPACE, history_key)
            raise ValueError("PRODUCT_CHANGED_SINCE_RESCAN")
        updated_project = dict(project)
        updated_project.update({
            "product_id": str(product_id),
            "understanding_confirmed": True,
            "customer_brief": description,
            "brief": description,
            "product_revision_scan_id": str(scan_id),
            "product_updated_at": datetime.now(UTC).isoformat(),
            "product_revision_id": profile.revision_id,
        })
        if changed_facts:
            if old_product is not None:
                updated_project["preview"] = cleared_research_preview(project.get("preview"))
                updated_project["research_requires_refresh"] = True
            updated_project.update({
                "voice_refresh_status": "REVIEW_REQUIRED", "research_state": "NOT_STARTED",
            })
            updated_project.pop("research", None)
            updated_project.pop("research_product_revision_id", None)
        if not self.store.compare_and_swap(
            PROJECT_NAMESPACE, str(project_id), project, updated_project
        ):
            # Revert only if no other operation has modified the new product.
            if old_row:
                self.store.compare_and_swap(
                    PRODUCT_INTAKE_NAMESPACE, str(product_id), new_row, old_row
                )
            else:
                # Refuse deleting an unexpectedly modified new product.
                if self.store.get(PRODUCT_INTAKE_NAMESPACE, str(product_id)) == new_row:
                    self.store.delete(PRODUCT_INTAKE_NAMESPACE, str(product_id))
            self.store.delete(HISTORY_NAMESPACE, history_key)
            raise ValueError("PROJECT_CHANGED_SINCE_RESCAN")
        # ProductIntakeService caches state. Invalidate only the affected entry.
        product_intake_service._states.pop(product_id, None)
        record_revision(
            self.store, new_row["product"], changed_by=str(account_id), reason=history["reason"],
        )
        invalidate_project_results(self.store, product_id, old_product, new_row["product"])
        self.store.put(PROPOSAL_NAMESPACE, str(project_id), {
            **pending, "status": "CONFIRMED", "confirmed_at": history["confirmed_at"],
        })
        return {
            "status": "CONFIRMED",
            "project_id": str(project_id), "product_id": str(product_id),
            "scan_id": str(scan_id), "voice_refresh_status": updated_project.get("voice_refresh_status"),
            "product_revision_id": profile.revision_id, "facts_changed": changed_facts,
        }
