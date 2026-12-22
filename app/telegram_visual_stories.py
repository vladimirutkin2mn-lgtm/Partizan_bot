"""A reviewed story is independent of community actions and never rewrites the Telegram profile."""

import secrets
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from app import telegram_story_image as images
from app.customer_telegram_communities import timestamp
from app.telegram_sender_formats import GRANT, PROJECT
from app.telegram_story_limits import (
    DAY,
    GENERATION_TTL,
    LIMITS,
    PACE,
    SEND_TTL,
    append_time,
    window,
    with_wait,
)
from app.telegram_story_profiles import PROFILES, Directory, StoryError, digest
from app.telegram_story_transport import StoryTransport, StoryTransportError
from app.workspace_pool_targets import SENDER_WAIT


def _now():
    return datetime.now(UTC)


def _generating(state, now):
    return bool(state.get("job") and timestamp(state["job"]["started"]) + GENERATION_TTL > now)


def _status(draft, now):
    if draft["status"] == "SENDING" and timestamp(draft["started"]) + SEND_TTL <= now:
        # A worker stopped after reserving the send. Never assume Telegram rejected it.
        return "UNKNOWN"
    return draft["status"]


def _can_dismiss(draft, now):
    return bool(draft and _status(draft, now) == "UNKNOWN" and timestamp(draft["started"]) + PACE <= now)


def _fingerprint(profile, draft, content):
    return digest(
        "public-86400-no-caption-v1",
        profile.id,
        draft["id"],
        draft["photo_id"],
        draft["avatar"],
        draft["product"],
        sha256(content).hexdigest(),
    )


class VisualStories:
    def __init__(self, directory: Directory, transport=None):
        self.directory = directory
        self.store = directory.store
        self.project = directory.project
        self.transport = transport or StoryTransport()

    def _commit(self, profile, old, new, *changes):
        if not self.store.replace_snapshots([(PROFILES, profile.id, old, new), *changes]):
            raise StoryError("STORY_BUSY")

    def _state(self, profile):
        return self.store.get(PROFILES, profile.id) or {}

    def _permission(self, profile):
        if not self.directory.enabled(profile):
            raise StoryError("STORY_PAUSED")
        project = self.directory.owned()
        grant = self.store.get(GRANT, str(self.project))
        return project, grant

    def _blocker(self, profile, state, limits, now):
        draft = state.get("draft")
        if profile.pool_intake:
            return "STORY_POOL_READ_ONLY", None
        if _generating(state, now):
            return "STORY_BUSY", None
        if draft and _status(draft, now) != "DRAFT":
            if _status(draft, now) == "UNKNOWN":
                return "STORY_UNCONFIRMED", timestamp(draft["started"]) + PACE
            return "STORY_BUSY", None
        if not self.directory.enabled(profile):
            return "STORY_PAUSED", None
        until, code = window(limits, now, generating=not draft)
        wait = self.directory.wait(profile)
        if wait and wait > (until or now):
            return "STORY_FLOOD_WAIT", wait
        if code:
            return code, until
        checked = timestamp(state.get("checked_at"))
        if not checked or checked > now or checked + DAY <= now:
            return "STORY_REFRESH_REQUIRED", None
        if not state.get("photos") or not state.get("avatar"):
            return "STORY_NO_PHOTO", None
        if draft:
            if draft["avatar"] != state["avatar"] or draft["photo_id"] not in state["photos"]:
                return "STORY_AVATAR_CHANGED", None
            if self.directory.owned()["product_id"] != draft["product"]:
                return "STORY_DRAFT_CHANGED", None
        elif blocker := images.configuration_blocker():
            return blocker, None
        return None, None

    def _card(self, profile, now):
        state = self._state(profile)
        limits = self.store.get(LIMITS, profile.account) or {}
        blocker, until = self._blocker(profile, state, limits, now)
        draft = state.get("draft")
        url = f"/customer/workspace/{self.project}/telegram/visual-stories/{profile.id}/images/"
        photos = state.get("photos", [])
        busy = _generating(state, now)
        error = "STORY_IMAGE_FAILED" if state.get("job") and not busy else state.get("last_error")
        return {
            "id": profile.id,
            "role": "POOL" if profile.pool_intake else "PRIMARY",
            "display_name": state.get("display_name", profile.name),
            "username": state.get("username", profile.username),
            "about": state.get("about", ""),
            "photos": [{"id": key, "url": url + key} for key in photos],
            "avatar_id": photos[0] if photos and state.get("avatar") else None,
            "checked_at": state.get("checked_at"),
            "reference_id": state["job"]["photo_id"] if busy else state.get("reference_id"),
            "can_dismiss": _can_dismiss(draft, now),
            "generating": busy,
            "last_error": error,
            "blocker": blocker,
            "next_at": until.isoformat() if until else None,
            "can_generate": not blocker and not draft,
            "can_publish": not blocker and bool(draft),
            "draft": None
            if not draft
            else {
                **{key: draft[key] for key in ("id", "photo_id", "fingerprint", "created_at")},
                "url": url + draft["id"],
                "status": _status(draft, now),
            },
            "history": [
                {"id": item["id"], "published_at": item["published_at"], "url": url + item["id"]}
                for item in state.get("history", [])
            ],
        }

    def view(self):
        return {
            "project_id": str(self.project),
            "profiles": [self._card(p, _now()) for p in self.directory.profiles()],
        }

    def _record_error(self, profile, exc):
        if exc.code in {"STORY_ACCOUNT_CHANGED", "STORY_AVATAR_CHANGED"}:
            state = self._state(profile)
            if state:
                self.store.compare_and_swap(PROFILES, profile.id, state, {**state, "checked_at": None})
        for _ in range(3):
            old = self.store.get(LIMITS, profile.account)
            new = with_wait(old or {}, exc, _now())
            if new == (old or {}) or self.store.replace_snapshots([(LIMITS, profile.account, old, new)]):
                break
        if exc.code == "STORY_FLOOD_WAIT":
            # A weekly story cooldown does not block unrelated account traffic.
            new = with_wait({}, exc, _now())
            for _ in range(3):
                old = self.store.get(SENDER_WAIT, profile.account)
                if old and old["until"] >= new["until"]:
                    break
                if self.store.replace_snapshots(
                    [(SENDER_WAIT, profile.account, old, {"until": new["until"]})]
                ):
                    break

    async def refresh(self, profile_id):
        profile = self.directory.resolve(profile_id)
        wait = self.directory.wait(profile)
        if wait and wait > _now():
            raise StoryError("STORY_FLOOD_WAIT")
        old = self.store.get(PROFILES, profile.id)
        state = old or {}
        if _generating(state, _now()) or (
            state.get("draft") and _status(state["draft"], _now()) == "SENDING"
        ):
            raise StoryError("STORY_BUSY")
        try:
            if profile.pool_intake:
                gallery = await self.directory.read_pool(profile)
            else:
                gallery = await self.transport.read(self.project, profile.user)
        except StoryTransportError as exc:
            self._record_error(profile, exc)
            raise StoryError(exc.code) from None
        self.directory.save_gallery(profile, old, gallery, _now())

    async def prepare(self, profile_id, photo_id, *, prepared_photo: bytes | None = None):
        profile = self.directory.resolve(profile_id)
        state = self._state(profile)
        limits = self.store.get(LIMITS, profile.account)
        reason, _ = self._blocker(profile, state, limits or {}, _now())
        if reason or state.get("draft"):
            raise StoryError(reason or "STORY_DRAFT_CHANGED")
        if photo_id not in state["photos"]:
            raise StoryError("STORY_REFERENCE_INVALID")
        project, grant = self._permission(profile)
        # Telegram knows about stories posted elsewhere. Check before reserving a paid edit.
        try:
            await self.transport.check(self.project, profile.user, state["avatar"])
        except StoryTransportError as exc:
            self._record_error(profile, exc)
            raise StoryError(exc.code) from None
        now = _now()
        if self._permission(profile) != (project, grant):
            raise StoryError("STORY_PAUSED")
        job = {
            "id": uuid4().hex,
            "started": now.isoformat(),
            "product": project["product_id"],
            "photo_id": photo_id,
            "scene": images.next_scene(state.get("scene")) if prepared_photo is None else None,
            "prepared_sha": sha256(prepared_photo).hexdigest() if prepared_photo is not None else None,
            "grant": digest(grant),
        }
        limited = {**(limits or {}), "attempts": append_time(limits or {}, "attempts", now)}
        self._commit(
            profile,
            state,
            {**state, "job": job, "last_error": None, "scene": job["scene"] or state.get("scene")},
            (LIMITS, profile.account, limits, limited),
            (PROJECT, str(self.project), project, project),
            (GRANT, str(self.project), grant, grant),
        )
        return job["id"]

    async def generate(self, profile_id, job_id, *, prepared_photo: bytes | None = None):
        # Background task. A stopped process frees the generation slot after five minutes.
        # The already reserved attempt is never automatically retried or charged twice.
        state = self.store.get(PROFILES, profile_id) or {}
        job = state.get("job")
        if not job or job["id"] != job_id or job.get("running") or not _generating(state, _now()):
            return
        running = {**state, "job": {**job, "running": True}}
        if not self.store.compare_and_swap(PROFILES, profile_id, state, running):
            return
        try:
            profile = self.directory.resolve(profile_id)
            project, grant = self._permission(profile)
            if job["grant"] != digest(grant) or project["product_id"] != job["product"]:
                raise StoryError("STORY_PAUSED")
            # A review-only job cannot fall back to an edit or accept another frame.
            supplied_sha = sha256(prepared_photo).hexdigest() if prepared_photo is not None else None
            if supplied_sha != job.get("prepared_sha"):
                raise StoryError("STORY_PHOTO_INVALID")
            content = await images.generate(
                self.directory.media(profile, job["photo_id"]),
                job["scene"],
                project_id=self.project,
                product_id=UUID(job["product"]),
                prepared_photo=prepared_photo,
            )
            if prepared_photo is not None and content != prepared_photo:
                raise StoryError("STORY_PHOTO_INVALID")
            updated, permission = self._permission(profile)
            if (
                permission != grant or updated.get("product_id") != job["product"]
                or not _generating(running, _now())
            ):
                raise StoryError("STORY_PAUSED")
            draft = {
                "id": job_id,
                "status": "DRAFT",
                "created_at": _now().isoformat(),
                "photo_id": job["photo_id"],
                "avatar": state["avatar"],
                "product": job["product"],
            }
            draft["fingerprint"] = _fingerprint(profile, draft, content)
            self._commit(
                profile,
                running,
                {
                    **state,
                    "job": None,
                    "draft": draft,
                    "reference_id": draft["photo_id"],
                },
                self.directory.insert_image(profile, job_id, content),
            )
            return
        except (images.StoryImageError, StoryError) as exc:
            reason = exc.code
        except Exception:
            reason = "STORY_IMAGE_FAILED"
        self.store.compare_and_swap(
            PROFILES, profile_id, running, {**state, "job": None, "last_error": reason}
        )

    def _review(self, profile_id, draft_id, fingerprint, *, discard=False):
        profile = self.directory.resolve(profile_id)
        state = self._state(profile)
        draft = state.get("draft")
        if (
            profile.pool_intake
            or not draft
            or (draft["status"] != "DRAFT" and not (discard and _can_dismiss(draft, _now())))
            or draft["id"] != draft_id
            or draft["fingerprint"] != fingerprint
        ):
            raise StoryError("STORY_DRAFT_CHANGED")
        return profile, state, draft

    def discard(self, profile_id, draft_id, fingerprint):
        profile, state, draft = self._review(profile_id, draft_id, fingerprint, discard=True)
        self._commit(
            profile,
            state,
            {**state, "draft": None, "last_error": None},
            *self.directory.remove_image(profile, draft_id),
        )

    async def publish(self, profile_id, draft_id, fingerprint):
        profile, state, draft = self._review(profile_id, draft_id, fingerprint)
        old = self.store.get(LIMITS, profile.account)
        limits = old or {}
        now = _now()
        reason, _ = self._blocker(profile, state, limits, now)
        if reason:
            raise StoryError(reason)
        project, grant = self._permission(profile)
        content = self.directory.media(profile, draft_id)
        if _fingerprint(profile, draft, content) != fingerprint:
            raise StoryError("STORY_DRAFT_CHANGED")
        # Reserve before I/O, including against a reconnect or a lost Telegram response.
        sending = {
            **draft,
            "status": "SENDING",
            "started": now.isoformat(),
            "random_id": secrets.randbelow(2**63 - 1) + 1,
        }
        busy = {**state, "draft": sending}
        held = {**limits, "sent": append_time(limits, "sent", now)}
        self._commit(
            profile,
            state,
            busy,
            (LIMITS, profile.account, old, held),
            (PROJECT, str(self.project), project, project),
            (GRANT, str(self.project), grant, grant),
        )

        def allowed():
            try:
                current, permission = self._permission(profile)
                return (
                    current.get("product_id") == draft["product"] and permission == grant
                    and self._state(profile) == busy and self.store.get(LIMITS, profile.account) == held
                    and (self.directory.wait(profile) or now) <= _now()
                )
            except Exception:
                # No Telegram send if the grant cannot be re-verified.
                return False

        try:
            receipt = await self.transport.publish(
                self.project,
                profile.user,
                draft["avatar"],
                content,
                sending["random_id"],
                still_allowed=allowed,
            )
        except StoryTransportError as exc:
            updated = {**state, "last_error": exc.code}
            if exc.uncertain:
                updated["draft"] = {**sending, "status": "UNKNOWN"}
            self._commit(
                profile,
                busy,
                updated,
                (LIMITS, profile.account, held, held if exc.uncertain else with_wait(limits, exc, _now())),
            )
            self._record_error(profile, exc)
            raise StoryError(exc.code) from None

        entry = {
            **sending,
            "status": "PUBLISHED",
            "story_id": receipt.story_id,
            "published_at": receipt.published_at.isoformat(),
        }
        history = [entry, *state.get("history", [])]
        removed = [
            change for item in history[10:] for change in self.directory.remove_image(profile, item["id"])
        ]
        done = {**state, "draft": None, "history": history[:10], "last_error": None}
        final = {**held, "sent": append_time(limits, "sent", receipt.published_at)}
        self._commit(profile, busy, done, (LIMITS, profile.account, held, final), *removed)
