"""Scoped, dated profile facts. Prepared material is explicitly review-only."""

from datetime import UTC, datetime, timedelta

from app.product_revisions import product_revision
from app.runtime_store import get_runtime_store
from app.telegram_profile_generation import ASSET_NAMESPACE, TelegramProfileGenerationService
from app.voice_profiles import VoiceProfileService, fingerprint

OBSERVATION_NAMESPACE = "telegram_profile_writer_observation"
CONTEXT_HISTORY_NAMESPACE = "telegram_profile_writer_context_history"
CONNECTION_NAMESPACE = "customer_telegram_connection"


class TelegramProfileContextService:
    def __init__(self, store=None, *, now=None):
        self.store = store if store is not None else get_runtime_store()
        self.now = now or (lambda: datetime.now(UTC))

    def connection_fingerprint(self, project_id):
        row = self.store.get(CONNECTION_NAMESPACE, str(project_id))
        if not row or row.get("status") != "ACTIVE":
            return None
        return fingerprint({key: row.get(key) for key in ("telegram_user_id", "connected_at")})

    def scope_fingerprint(self, project_id):
        project = self.store.get("customer_acquisition_projects", str(project_id))
        if not project or project.get("deleted_at"):
            return None
        intake = self.store.get("product_intake", str(project.get("product_id")))
        if not intake:
            return None
        return fingerprint(
            {"product": str(project["product_id"]), "revision": product_revision(intake["product"])}
        )

    def record_readback(self, project_id, profile, *, connection_fingerprint, started_at, scope_fingerprint):
        """Called only after the existing publisher completes a profile readback."""
        project = self.store.get("customer_acquisition_projects", str(project_id))
        if not project or project.get("deleted_at"):
            return
        product_id = project.get("product_id")
        intake = self.store.get("product_intake", str(product_id))
        if not intake or not connection_fingerprint:
            return
        if (
            self.connection_fingerprint(project_id) != connection_fingerprint
            or self.scope_fingerprint(project_id) != scope_fingerprint
        ):
            return  # Reconnection during I/O invalidates this observation.
        row = {
            "project_id": str(project_id),
            "product_id": str(product_id),
            "product_revision": product_revision(intake["product"]),
            "connection_fingerprint": connection_fingerprint,
            "observed_at": started_at,
            "status": "READ_BACK",
            "display_name": (profile.display_name or "")[:129],
            "bio": profile.about[:512],
            "username": profile.username,
            "avatar_present": profile.avatar is not None,
            "stories": {"status": "NOT_READ"},
        }
        # No avatar access_hash/file_reference, session or connection credentials.
        row["fingerprint"] = fingerprint(row)
        self.store.put_if_absent(
            f"{OBSERVATION_NAMESPACE}_history",
            f"{project_id}:{row['fingerprint']}",
            row,
        )
        old = self.store.get(OBSERVATION_NAMESPACE, str(project_id))
        if old is None:
            self.store.put_if_absent(OBSERVATION_NAMESPACE, str(project_id), row)
        elif old["observed_at"] <= started_at:
            self.store.compare_and_swap(OBSERVATION_NAMESPACE, str(project_id), old, row)

    def remember(self, *, project_id, product_id, context):
        VoiceProfileService(self.store)._verify_project(project_id, product_id)
        self.store.put_if_absent(
            CONTEXT_HISTORY_NAMESPACE,
            f"{project_id}:{product_id}:{context['fingerprint']}",
            {"project_id": str(project_id), "product_id": str(product_id), "context": context},
        )

    def writer_context(
        self, *, project_id, product_id, review_plan_id=None, identity_id=None, voice_version_id=None
    ):
        VoiceProfileService(self.store)._verify_project(project_id, product_id)
        result = {"use": "Profile facts only; author_voice defines the speaking style."}
        row = self.store.get(OBSERVATION_NAMESPACE, str(project_id))
        intake = self.store.get("product_intake", str(product_id))
        identity = self.store.get("distribution_identity", str(identity_id)) if identity_id else None
        connection = self.store.get(CONNECTION_NAMESPACE, str(project_id)) or {}
        config = (identity or {}).get("profile_config") or {}
        same_account = (
            identity
            and identity.get("platform") == "TELEGRAM"
            and identity.get("status") == "ACTIVE"
            and config.get("publisher_mode") == "CLIENT_OWNED"
            and str(config.get("customer_project_id")) == str(project_id)
            and config.get("telegram_user_id") == connection.get("telegram_user_id")
        )
        if row and intake and same_account and row["product_id"] == str(product_id):
            observed = datetime.fromisoformat(row["observed_at"])
            if (
                timedelta(0) <= self.now() - observed <= timedelta(hours=24)
                and row["connection_fingerprint"] == self.connection_fingerprint(project_id)
                and row["product_revision"] == product_revision(intake["product"])
            ):
                result["observed"] = {
                    key: row[key]
                    for key in (
                        "status",
                        "observed_at",
                        "display_name",
                        "bio",
                        "username",
                        "avatar_present",
                        "stories",
                    )
                }
        if review_plan_id:
            plans = TelegramProfileGenerationService(self.store)
            plan = plans.get(project_id=project_id, product_id=product_id, plan_id=review_plan_id)
            plans.require_current(plan)
            if voice_version_id and plan["source"]["voice_id"] != str(voice_version_id):
                raise ValueError("PROFILE_REVIEW_VOICE_MISMATCH")
            if plan["status"] != "PREPARED":
                raise ValueError("PROFILE_REVIEW_TEXT_NOT_PREPARED")
            result["prepared_for_review"] = {
                "status": "NOT_APPLIED_NOT_PUBLISHED",
                "plan_id": review_plan_id,
                "display_name": plan["text"]["display_name"],
                "bio": plan["bio"],
                "cta_url": plan["source"]["cta_url"],
                "cta_in_prepared_bio": True,
                "destination_reachable": "NOT_CHECKED",
                "story_caption": plan["text"]["story_caption"],
                "images": {
                    purpose: (
                        "PREPARED"
                        if (self.store.get(ASSET_NAMESPACE, f"{review_plan_id}:{purpose}") or {}).get(
                            "status"
                        )
                        == "PREPARED"
                        else "NOT_PREPARED"
                    )
                    for purpose in ("avatar", "story")
                },
            }
            if "observed" in result:
                result["prepared_for_review"]["cta_in_observed_bio"] = (
                    plan["source"]["cta_url"] in (result["observed"]["bio"])
                )
        if len(result) == 1:
            return None
        result["fingerprint"] = fingerprint(result)
        return result
