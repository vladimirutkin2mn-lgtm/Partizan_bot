"""The profile scope is the owner, project and exact Telegram login, never a language or handle."""

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from cryptography.fernet import Fernet

from app.account_pool_login import PoolLoginError
from app.account_pool_store import NATIVE_INDEX_NAMESPACE, PoolError, PoolStore
from app.account_pool_telegram import TelegramLoginError, TelegramLoginProvider
from app.community_targets import AccountIdentity
from app.config import Settings
from app.customer_account import CustomerAccountService
from app.customer_telegram_communities import timestamp
from app.project_profile_assignments import SCOPES, scope_open
from app.runtime_store import RuntimeStateStore
from app.telegram_sender_formats import CONNECTION, GRANT, has_session, sender_blocker
from app.telegram_story_plan import MOODS
from app.telegram_story_transport import Gallery, StoryTransportError, read_gallery, story_client
from app.voice_profiles import VoiceProfileService
from app.workspace_pool_targets import SENDER_WAIT
from app.workspace_telegram_pool import WorkspaceTelegramPool
from app.workspace_telegram_pool_grant import granted_application

MEDIA = "telegram_visual_story_images"
PROFILES = "telegram_visual_story_profiles"


class StoryError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def digest(*parts) -> str:
    return sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Profile:
    id: str
    user: int
    name: str
    username: str | None
    pool_intake: str | None = None

    @property
    def account(self):
        return AccountIdentity(self.user).key


@dataclass(frozen=True)
class Directory:
    store: RuntimeStateStore
    settings: Settings = field(repr=False)
    owner: UUID
    project: UUID

    def owned(self):
        return CustomerAccountService(self.store).read_owned_project(
            account_id=self.owner,
            project_id=self.project,
        )

    def _profile(self, user, label, username, version, intake=None):
        key = digest(str(self.owner), str(self.project), user, intake, version)
        return Profile(key, user, label or "", (username or "").lstrip("@") or None, intake)

    def _primary(self):
        row = self.store.get(CONNECTION, str(self.project)) or {}
        user = row.get("telegram_user_id")
        if (
            row.get("project_id") == str(self.project)
            and row.get("status") == "ACTIVE"
            and type(user) is int
            and user > 0
            and has_session(self.store, row)
        ):
            return self._profile(
                user,
                row.get("display_name"),
                row.get("username"),
                [row["secret_reference"], row.get("connected_at")],
            )
        return None

    def _pool(self):
        # Only this owner's workspace imports. A global pool registration, assignment
        # or knowledge of another account's ID is never a grant to read its photos.
        app = granted_application(self.store, self.settings, self.owner, self.project)
        if not app:
            return
        pool = WorkspaceTelegramPool(
            self.store,
            self.settings,
            self.owner,
            self.project,
            app,
            TelegramLoginProvider(),
        )
        for view in pool.list_accounts():
            if (
                view["account_status"] not in {"AUTHORIZED", "NEEDS_SETUP"}
                or view["session_status"] != "ACTIVE"
            ):
                continue
            row = pool._owned(view["id"])
            session = pool._pool.get_session(row["session_id"])
            identity = AccountIdentity(row["native_id"])
            index = self.store.get(NATIVE_INDEX_NAMESPACE, identity.key) or {}
            if (
                index.get("account_id") != row["account_id"]
                or sender_blocker(self.store, identity, datetime.now(UTC))
                or self.store.list_namespace(
                    CONNECTION,
                    match={
                        "telegram_user_id": row["native_id"],
                        "status": "ACTIVE",
                    },
                )
            ):
                continue
            yield (
                self._profile(
                    row["native_id"],
                    "",
                    view["username"],
                    [app.revision, row["session_id"], session["secret_ref"]],
                    row["id"],
                ),
                app,
                session,
            )

    def profiles(self):
        self.owned()
        primary = self._primary()
        if primary:
            yield primary
        try:
            for profile, _, _ in self._pool():
                yield profile
        except (PoolError, PoolLoginError, TelegramLoginError, ValueError, KeyError, TypeError):
            # An unavailable optional pool must not hide the customer's own account.
            return

    def resolve(self, profile_id: str) -> Profile:
        for profile in self.profiles():
            if profile.id == profile_id:
                return profile
        raise StoryError("STORY_ACCOUNT_CHANGED")

    def enabled(self, profile: Profile, *, preview: bool = False) -> bool:
        if profile.pool_intake:
            # An owner-scoped pool session may provide references, never send or
            # inherit the Telegram session of the project's primary publisher.
            if not preview or self.resolve(profile.id) != profile:
                return False
        elif self._primary() != profile or self.store.get(NATIVE_INDEX_NAMESPACE, profile.account):
            return False
        project = self.owned()
        grant = self.store.get(GRANT, str(self.project)) or {}
        authorized = timestamp(grant.get("authorized_at"))
        now = datetime.now(UTC)
        return bool(
            project.get("product_id")
            and not project.get("deleted_at")
            and not project.get("archived_at")
            and not project.get("autopilot_pause_reason")
            and project.get("status") not in {"PAUSED", "ARCHIVED", "DELETED"}
            and (project.get("channel_preferences") or {}).get("TELEGRAM") == "AUTO"
            and (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
            and scope_open(self.store.get(SCOPES, str(self.project)))
            and grant.get("project_id") == str(self.project)
            and grant.get("status") == "ENABLED"
            and not grant.get("revoked_at")
            and not grant.get("paused_at")
            and authorized
            and authorized <= now
            and not sender_blocker(self.store, AccountIdentity(profile.user), now)
            and not any(
                r.get("project_id") != str(self.project)
                for r in self.store.list_namespace(
                    CONNECTION,
                    match={
                        "telegram_user_id": profile.user,
                        "status": "ACTIVE",
                    },
                )
            )
        )

    def story_tone(self, product_id: UUID) -> str:
        """Optional project voice hints. Never expose free text, bios or product data."""
        if not self.settings.persisted_voice_writer_enabled:
            return ""
        product = (self.store.get("product_intake", str(product_id)) or {}).get("product")
        if (not isinstance(product, dict) or product.get("status") != "CONFIRMED"
                or product.get("id") != str(product_id)):
            return ""
        try:
            voice = VoiceProfileService(self.store).active(
                project_id=self.project, product_id=product_id, product_data=product
            )
        except (KeyError, ValueError, PermissionError, RuntimeError):
            return ""
        words = re.findall(r"[a-z]+", voice.profile.default_tone.lower())
        return " ".join(list(dict.fromkeys(word for word in words if word in MOODS))[:3])

    def wait(self, profile):
        row = self.store.get(SENDER_WAIT, profile.account)
        return (timestamp(row.get("until")) or datetime.max.replace(tzinfo=UTC)) if row else None

    async def read_pool(self, profile: Profile) -> Gallery:
        # There is intentionally no send path for pool credentials.
        for candidate, app, session in self._pool():
            if profile != candidate:
                continue
            if session.get("retry_after") and timestamp(session["retry_after"]) > datetime.now(UTC):
                raise StoryError("STORY_FLOOD_WAIT")
            secret = PoolStore(self.store, self.settings).read_secret(session["secret_ref"])
            async with story_client(app, secret) as client:
                return await read_gallery(client, profile.user)
        raise StoryTransportError("STORY_ACCOUNT_CHANGED")

    def _cipher(self):
        return Fernet(self.settings.provider_secret_encryption_key.get_secret_value().encode())

    def media(self, profile, image_id):
        row = self.store.get(MEDIA, f"{profile.id}:{image_id}")
        if not row:
            raise StoryError("STORY_DRAFT_CHANGED")
        data = self._cipher().decrypt(row["jpeg"].encode())
        if sha256(data).hexdigest() != row["sha"]:
            raise StoryError("STORY_DRAFT_CHANGED")
        return data

    def insert_image(self, profile, image_id, content):
        payload = {"jpeg": self._cipher().encrypt(content).decode(), "sha": sha256(content).hexdigest()}
        return MEDIA, f"{profile.id}:{image_id}", None, payload

    def remove_image(self, profile, image_id):
        key = f"{profile.id}:{image_id}"
        old = self.store.get(MEDIA, key)
        return [(MEDIA, key, old, None)] if old else []

    def save_gallery(self, profile, old, gallery, now):
        self.resolve(profile.id)
        current = old or {}
        before = set(current.get("photos", []))
        photos, changes = [], []
        for photo in gallery.photos:
            key = digest(profile.id, photo.id, sha256(photo.content).hexdigest())
            photos.append(key)
            if key not in before:
                changes.append(self.insert_image(profile, key, photo.content))
        for removed in before.difference(photos):
            changes.extend(self.remove_image(profile, removed))
        state = {
            **current,
            "display_name": gallery.display_name,
            "username": gallery.username,
            "about": gallery.about,
            "photos": photos,
            "avatar": gallery.avatar_id,
            "checked_at": now.isoformat(),
            "premium": gallery.premium,
            "last_error": None,
            "reference_id": current.get("reference_id") if current.get("reference_id") in photos else None,
        }
        if not self.store.replace_snapshots([*changes, (PROFILES, profile.id, old, state)]):
            raise StoryError("STORY_BUSY")
