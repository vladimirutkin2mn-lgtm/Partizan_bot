"""Immutable evidence captured during normal action preparation, never backfilled."""

import hashlib

from app.product_revisions import product_revision, semantic_facts

ACTION_BASIS_NAMESPACE = "distribution_action_basis"


def content_fingerprint(content):
    return hashlib.sha256(str(content or "").encode()).hexdigest()


def action_basis(product, play, opportunity, action):
    facts = product.model_dump(mode="json")
    metadata = getattr(opportunity, "metadata", None) or {}
    return {
        "product_id": str(product.id),
        "action_id": str(action.id),
        "prepared_at": action.prepared_at.isoformat(),
        "product_revision_id": product_revision(facts),
        "product_facts": semantic_facts(facts),
        "content_fingerprint": content_fingerprint(action.content_text),
        "target_fingerprint": content_fingerprint(action.target_url),
        "approach": {
            "play_id": str(play.id),
            "tactic": play.tactic_class.value,
            "hypothesis": play.hypothesis,
            "execution_steps": play.execution_steps,
            "success_metric": play.success_metric,
        },
        "placement_reason": opportunity.rationale,
        "placement_evidence": {
            key: metadata[key]
            for key in ("audience_decision", "community_fit_reason", "source_type")
            if metadata.get(key) is not None
        },
    }


def record_action_basis(store, product, play, opportunity, action):
    store.put_if_absent(
        ACTION_BASIS_NAMESPACE, str(action.id), action_basis(product, play, opportunity, action)
    )
