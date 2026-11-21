"""Frozen, scoped control. Reading existing output never invokes a generator."""

import re

from telegram_chain_snapshot import PRODUCT, PROJECT


def capture_control(store):
    def scoped(namespace):
        return [
            row
            for row in store.list_namespace(namespace)
            if str(row.get("project_id")) == PROJECT or str(row.get("product_id")) == PRODUCT
        ]

    def take(row, keys):
        return {key: row[key] for key in keys.split() if key in row}

    experiments = scoped("distribution_experiment")
    action_ids = {str(row.get("action_id")) for row in experiments}
    actions = []
    for row in store.list_namespace("distribution_action"):
        if str(row.get("id")) not in action_ids or row.get("platform") != "TELEGRAM":
            continue
        item = take(
            row, "id opportunity_id action_type status target_url content_text executed_at scheduled_at"
        )
        item["content_payload"] = take(
            row.get("content_payload") or {},
            "context_text creative_plan draft_variant conversion_mechanism expected_user_next_step "
            "voice_profile_version_id voice_profile_content_hash profile_context_fingerprint",
        )
        match = re.fullmatch(r"https://t\.me/([A-Za-z0-9_]+)(?:/(\d+))?", str(row.get("target_url") or ""))
        item["public_target"] = {"handle": match[1], "post_id": match[2]} if match else None
        actions.append(item)
    previews = []
    for namespace in (
        "customer_telegram_publish_preview",
        "femdom_telegram_comment_research_preview_v1",
        "customer_starting_move_draft",
    ):
        for row in (
            store.list_namespace(namespace)
            if namespace == "femdom_telegram_comment_research_preview_v1"
            else scoped(namespace)
        ):
            item = take(
                row,
                "id project_id product_id created_at updated_at prepared_at generated_at "
                "target_url handle context_text post_excerpt comment content_text draft "
                "creative_plan writer_prompt_version voice_profile_version_id variants status "
                "prompt_version model surface post_id reviewed_at target_context_source target_context_chars",
            )
            # Variants contain action references and public text, never authorizations.
            item["namespace"] = namespace
            previews.append(item)
    materials = []
    for namespace in (
        "telegram_profile_conversion_pack",
        "customer_telegram_profile_conversion_setup",
        "telegram_profile_generation",
        "telegram_profile_writer_observation",
        "customer_telegram_profile_snapshot",
        "telegram_story_publication",
    ):
        for row in scoped(namespace):
            item = take(
                row,
                "id snapshot_id project_id product_id status created_at updated_at prepared_at "
                "observed_at applied_at published_at display_name name bio bio_text caption "
                "story_enabled writer_prompt_version prompt_version text",
            )
            profile = row.get("profile") or {}
            if profile:
                item["profile"] = take(profile, "display_name first_name last_name about bio username")
                item["avatar_present"] = bool(profile.get("avatar"))
            if "avatar" in row:
                item["avatar_present"] = bool(row["avatar"])
            item["image_present"] = bool(row.get("image"))
            item["namespace"] = namespace
            materials.append(item)
    voices = [
        take(
            row,
            "id project_id product_id version profile source_snapshot source_fingerprint "
            "content_hash created_at generator_prompt_version origin",
        )
        for row in scoped("voice_profile_versions")
    ]
    return {
        "status": "EXISTING_PRODUCTION_OUTPUTS_ONLY",
        "model_calls": 0,
        "actions": actions,
        "previews": previews,
        "profile_materials": materials,
        "voice_versions": voices,
        "assignment": store.get("voice_profile_assignments", f"{PROJECT}:{PRODUCT}"),
        "time_note": "Record timestamps are retained where persisted; capture time is not generation time.",
    }
