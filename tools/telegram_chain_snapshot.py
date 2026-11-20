"""Read a single authorized product's saved inputs; no Telegram, LLM or writes."""

import hashlib
import json
import os
import re
from datetime import UTC, datetime

PRODUCT = "52d7e59e-5ac5-4363-b829-c93e33e48272"
PROJECT = "124cdd70-49b0-48b3-aee0-a037dda4bcd0"
BASELINE = "feb889c7cd07259ecac46c88cdc4a6308fb61a77"


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def redact(value):
    if isinstance(value, dict):
        return {
            key: redact(item)
            for key, item in value.items()
            if key.lower()
            not in {
                "password",
                "secret",
                "credential",
                "session",
                "api_key",
                "access_token",
                "refresh_token",
                "auth_token",
                "phone_number",
            }
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                return json.dumps(redact(json.loads(value)), ensure_ascii=False)
            except json.JSONDecodeError:
                pass
        value = re.sub(r"https?://[^\s<>\]\)]+", "[URL_REDACTED]", value)
        return re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[EMAIL_REDACTED]", value)
    return value


def capture(store, settings, *, release=None):
    from app.telegram_community_registry import TelegramCommunityRegistry

    project = store.get("customer_acquisition_projects", PROJECT)
    intake = store.get("product_intake", PRODUCT)
    if not project or project.get("deleted_at") or project.get("product_id") != PRODUCT or not intake:
        raise ValueError("COMPARISON_SCOPE_UNAVAILABLE")
    product = intake["product"]
    # Only the scoped facts required for the experiment, never connection/session records.
    communities = []
    for row in TelegramCommunityRegistry(store).list_for_product(PRODUCT):
        metadata = TelegramCommunityRegistry(store).hydrate_metadata(row)
        messages = [
            item
            for item in metadata.get("recent_context", [])
            if isinstance(item, dict) and isinstance(item.get("message_id"), int)
        ]
        latest = max(messages, key=lambda item: item["message_id"]) if messages else None
        communities.append(
            {
                "title": row.get("title"),
                "url": row.get("url"),
                "kind": row.get("kind"),
                "canonical_key": row.get("canonical_key"),
                "metadata": {
                    key: metadata.get(key)
                    for key in (
                        "handle",
                        "about",
                        "native_research_status",
                        "source_checked_at",
                        "action_target_mode",
                        "surface_capabilities",
                        "community_fit_pass",
                        "community_fit_reason",
                        "action_target_url",
                        "action_target_specific",
                        "access_state",
                    )
                },
                "latest_saved_message": {
                    key: latest.get(key)
                    for key in (
                        "message_id",
                        "text",
                        "url",
                        "published_at",
                    )
                }
                if latest
                else None,
            }
        )
    raw = {
        "schema": 1,
        "captured_at": datetime.now(UTC).isoformat(),
        "release": release or os.environ.get("PARTIZAN_RELEASE_SHA"),
        "source": "SAVED_PRODUCTION_RECORDS_NO_NETWORK_REFRESH",
        "project_id": PROJECT,
        "product": product,
        "existing_audience": store.get("icp_generation", PRODUCT),
        "project_confirmed": project.get("understanding_confirmed"),
        "settings": {
            key: getattr(settings, key)
            for key in (
                "llm_model",
                "openai_task_models",
                "openai_task_reasoning_effort",
                "telegram_writer_v18_enabled",
                "persisted_voice_writer_enabled",
                "telegram_audience_semantic_enabled",
            )
        },
        "writer_examples_configured": bool(settings.telegram_writer_examples_path),
        "communities": communities,
    }
    return raw


def preflight(raw):
    from app.voice_profiles import voice_source_readiness_issues

    enriched = dict(raw["product"])
    icps = (raw.get("existing_audience") or {}).get("icps", [])
    # Presence of a real current portrait can remove the missing-audience issue,
    # but cannot repair an undifferentiated product brief.
    if (raw.get("existing_audience") or {}).get("portrait_version") == "audience_portrait_v2":
        enriched["audience_portraits"] = [
            {
                key: row.get(key)
                for key in (
                    "title",
                    "description",
                    "audience_terms",
                )
            }
            for row in icps[:3]
        ]
    return {
        "status": "PREFLIGHT_ONLY_NO_MODEL_CALLS",
        "source_hash": digest(raw),
        "baseline_release_matches": raw["release"] == BASELINE,
        "captured_at": raw["captured_at"],
        "release": raw["release"],
        "settings": raw["settings"],
        "writer_examples_configured": raw["writer_examples_configured"],
        "product": redact(raw["product"]),
        "existing_audience": redact(raw["existing_audience"]),
        "voice_readiness_issues_on_saved_card": voice_source_readiness_issues(enriched),
        "community_count": len(raw["communities"]),
        "saved_targets": [
            {
                "handle": row["metadata"].get("handle"),
                "kind": row["kind"],
                "has_saved_message": bool(row["latest_saved_message"]),
                "native_checked_at": row["metadata"].get("source_checked_at"),
            }
            for row in raw["communities"]
        ],
        "model_calls": 0,
        "telegram_calls": 0,
        "production_writes": 0,
        "fresh_source_or_profile_read": False,
    }


if __name__ == "__main__":
    from app.config import get_settings
    from app.runtime_store import get_runtime_store

    # The deployed baseline module is imported intentionally, with no changed application files.
    print(json.dumps(preflight(capture(get_runtime_store(), get_settings())), ensure_ascii=False))
