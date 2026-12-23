"""Rebind only proven audience matches after a confirmed description edit and fresh ranking."""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import ValidationError

from app.product_revisions import product_revision
from app.product_source_quality import is_campaign_asset_brief, is_distinct_product_value
from app.runtime_store import RuntimeStateStore, SnapshotChange
from app.schemas import ICPGenerationResponse, ProductProfileView
from app.telegram_audience_decisions import audience_fingerprint
from app.telegram_audience_semantic_fit import PROMPT_VERSION
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
)

_PROJECTS = "customer_acquisition_projects"
_HISTORY = "customer_product_revision_history"
# Links and public handles may be embedded in the brief, outside reference_links.
_ADDRESS = re.compile(r"(?i)(?:https?://|[\w-]+\.[a-zа-я]{2,}|@\w+)\S*")


def validated_audience_revision(product_id, revision_id, ranking: dict | None) -> str | None:
    """Both snapshots must be real, complete rankings for their respective product versions."""
    try:
        result = ICPGenerationResponse.model_validate(ranking)
    except ValidationError:
        return None
    if (
        not revision_id or result.product_revision_id != revision_id
        or str(result.product_id) != str(product_id)
        or result.ranked_count != len(result.icps) or result.generated_count < result.ranked_count
        or len({icp.id for icp in result.icps}) != result.ranked_count
    ):
        return None
    facts = set()
    for icp in result.icps:
        fields = (icp.title, icp.description, icp.pain, icp.desired_outcome, icp.trigger)
        if (
            icp.product_id != result.product_id or not all(field.strip() for field in fields)
            or "Deterministic local fallback for contract testing." in icp.rationale
        ):
            return None
        facts.add(fields)
    return audience_fingerprint(result.icps) if len(facts) == result.ranked_count else None


def _complete_card(card: dict, product_id: str) -> bool:
    try:
        profile = ProductProfileView.model_validate(card)
    except ValidationError:
        return False
    return (
        card["id"] == product_id and profile.status == "CONFIRMED"
        and profile.revision_id == product_revision(card)
        and not profile.contradictions and not profile.missing_information
        and all((value or "").strip() for value in (
            profile.name, profile.description, profile.input_brief, profile.product_type, profile.market,
            profile.language, profile.problem_or_desire,
        ))
        and any(value.strip() for value in profile.known_audience)
        and any(value.strip() for value in profile.use_cases)
        and not is_campaign_asset_brief(profile.description)
        and is_distinct_product_value(profile.description, profile.value_proposition)
    )


def _description_only(history: dict, product_id: str, current: dict) -> bool:
    old = history.get("old_product")
    return (
        history.get("changed_fields") == ["description"]
        and old == (history.get("old_intake") or {}).get("product")
        and current == history.get("new_product")
        and _complete_card(old, product_id) and _complete_card(current, product_id)
        and old["revision_id"] != current["revision_id"]
        and all(old.get(k) == current.get(k) for k in (old.keys() | current.keys()) - {
            "input_brief", "description", "revision_id",
        })
        and all(_ADDRESS.findall(old[k]) == _ADDRESS.findall(current[k])
                for k in ("input_brief", "description"))
    )


def _timestamp(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _strong_match(row: dict, old_revision: str, audience: str, count: int, cutoff: datetime) -> bool:
    fit = row.get("audience_fit") or {}
    meta = row.get("metadata") or {}
    native = row.get("native_snapshot") or {}
    decided = _timestamp(fit.get("decided_at"))
    if (
        row.get("kind") not in {"GROUP", "CHANNEL"}
        or native.get("native_research_status") != "VERIFIED"
        or fit.get("product_revision_id") != old_revision or fit.get("audience_revision_id") != audience
        or fit.get("status") != "CONFIRMED" or fit.get("confirmed") is not True
        or not decided or decided != _timestamp(fit.get("confirmed_at")) or decided >= cutoff
        or meta.get("audience_decision") != "CONFIRMED" or meta.get("community_fit_pass") is not True
        or meta.get("registry_confirmed") is not True or meta.get("community_fit_reason") != fit.get("reason")
    ):
        return False
    if fit.get("reason") == "USER_MANUALLY_CONFIRMED":
        return True
    semantic = meta.get("semantic_audience_fit") or {}
    confidence = semantic.get("confidence")
    evidence = semantic.get("evidence")
    return (
        fit.get("reason") in {"SEMANTIC_DIRECT_FIT", "SEMANTIC_DIRECT_FIT_CACHED"}
        and semantic.get("verdict") == "DIRECT" and semantic.get("prompt_version") == PROMPT_VERSION
        and type(confidence) in (float, int) and 0.85 <= confidence <= 1
        and semantic.get("audience_segments_evaluated") == count
        and isinstance(evidence, list) and any(isinstance(item, str) and item.strip() for item in evidence)
        and fit.get("terms") == evidence[:4]
    )


def carry_forward_confirmations(store: RuntimeStateStore, product_id) -> int:
    """An optional atomic update. A concurrent edit or decision cancels the whole batch."""
    key = str(product_id)
    projects = store.list_namespace(_PROJECTS, match={"product_id": key})
    if len(projects) != 1:
        return 0
    project = projects[0]
    project_id, scan = project.get("id"), project.get("product_revision_scan_id")
    if (
        not project_id or not scan or not project.get("customer_account_id")
        or project.get("understanding_confirmed") is not True or project.get("deleted_at")
        or project.get("archived_at") or project.get("status") in {"DELETED", "ARCHIVED"}
    ):
        return 0
    history_id = f"{project_id}:{scan}"
    history = store.get(_HISTORY, history_id) or {}
    cutoff = _timestamp(history.get("confirmed_at"))
    intake = store.get("product_intake", key) or {}
    current = intake.get("product") or {}
    if (
        not cutoff or not history.get("previous_audience_revision_id")
        or history.get("project_id") != project_id or history.get("product_id") != key
        or history.get("scan_id") != scan or history.get("changed_by") != project["customer_account_id"]
        or project.get("product_revision_id") != current.get("revision_id")
        or not _description_only(history, key, current)
    ):
        return 0
    ranking = store.get("icp_generation", key)
    audience = validated_audience_revision(key, current["revision_id"], ranking)
    if not audience or audience != history["previous_audience_revision_id"]:
        return 0

    old_revision = history["old_product"]["revision_id"]
    # Even a verified public handle can move to a different numeric Telegram peer.
    # Guard its current ownership alongside the row, without refreshing native access or rights.
    changes: list[SnapshotChange] = []
    guards: list[SnapshotChange] = [
        (_PROJECTS, project_id, project, project),
        (_HISTORY, history_id, history, history),
        ("product_intake", key, intake, intake),
        ("icp_generation", key, ranking, ranking),
    ]
    for row in store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, match={"product_id": key}):
        if not _strong_match(row, old_revision, audience, len(ranking["icps"]), cutoff):
            continue
        native = row["native_snapshot"]
        peer = str(native.get("telegram_entity_id") or "")
        handle = str(native.get("handle") or "").strip().lstrip("@").casefold()
        if not peer.isdecimal() or int(peer) <= 0 or row.get("id") != f"{key}:entity:{peer}" or not handle:
            continue
        alias_id = f"{key}:handle:{handle}"
        alias = store.get(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, alias_id)
        if not alias or alias.get("registry_id") != row["id"] or alias.get("product_id") != key:
            continue
        guards.append((TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, alias_id, alias, alias))
        fit = {
            **row["audience_fit"],
            "product_revision_id": current["revision_id"],
            "carried_from_product_revision_id": old_revision,
            "carried_by_scan_id": scan,
        }
        changes.append((TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row, {**row, "audience_fit": fit}))
    return len(changes) if changes and store.replace_snapshots(guards + changes) else 0
