"""Durable, fail-closed idempotency for paid Telegram draft generation.

A request manifest is derived from the *exact* system/user prompt bytes, voice
version and product/project scope. No request text is stored in the manifest
record; only the response draft is persisted on success. A reserved, failed or
unknown request must never launch another possibly paid provider call merely
because a caller retries. Recovery requires a separately reviewed operation.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.voice_profiles import fingerprint, utcnow

VOICE_DRAFT_GENERATION_NAMESPACE = "voice_draft_generations"
VOICE_DRAFT_REQUEST_SCHEMA = "persisted_telegram_draft_request_v1"


class PreviouslyRejectedDraft(RuntimeError):
    """The exact request already failed validation. No generation is in flight."""


@dataclass(frozen=True, slots=True)
class VoiceDraftReservation:
    key: str
    expected: dict
    cached_draft: dict | None = None


class VoiceDraftCache:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store if store is not None else get_runtime_store()

    @staticmethod
    def _manifest(
        *, project_id: UUID | None, product_id: UUID,
        voice_version_id: UUID | None, voice_content_hash: str | None,
        system_prompt: str, user_context: str, request_context: dict | None = None,
    ) -> VoiceDraftReservation:
        request_hash = fingerprint({
            "schema": VOICE_DRAFT_REQUEST_SCHEMA,
            "system": system_prompt,
            "user": user_context,
            **({"context": request_context} if request_context is not None else {}),
        })
        # Include all ownership/version fields in the key. A trial version
        # must not inherit the champion's cached answer, even with the same
        # context. A change of text, policy or source changes request_hash.
        key = fingerprint({
            "request_hash": request_hash,
            "project_id": str(project_id) if project_id is not None else None,
            "product_id": str(product_id),
            "voice_version_id": str(voice_version_id) if voice_version_id is not None else None,
            "voice_content_hash": voice_content_hash,
        })
        expected = {
            "id": key, "project_id": str(project_id) if project_id is not None else None,
            "product_id": str(product_id),
            "voice_version_id": str(voice_version_id) if voice_version_id is not None else None,
            "voice_content_hash": voice_content_hash,
            "request_hash": request_hash,
            "status": "RESERVED", "created_at": utcnow(),
        }
        return VoiceDraftReservation(key=key, expected=expected)

    def already_requested(self, **kwargs) -> bool:
        """Read-only check of another sender's exact request. Never return its draft."""
        key = self._manifest(**kwargs).key
        row = self._store.get(VOICE_DRAFT_GENERATION_NAMESPACE, key)
        return row is not None and row.get("status") != "PROVIDER_REFUSED"

    def reserve(
        self, *, project_id: UUID | None, product_id: UUID,
        voice_version_id: UUID | None, voice_content_hash: str | None,
        system_prompt: str, user_context: str, request_context: dict | None = None,
    ) -> VoiceDraftReservation:
        manifest = self._manifest(
            project_id=project_id, product_id=product_id, voice_version_id=voice_version_id,
            voice_content_hash=voice_content_hash, system_prompt=system_prompt,
            user_context=user_context, request_context=request_context,
        )
        key, expected = manifest.key, manifest.expected
        if self._store.put_if_absent(
            VOICE_DRAFT_GENERATION_NAMESPACE, key, expected
        ):
            return VoiceDraftReservation(key=key, expected=expected)
        existing = self._store.get(VOICE_DRAFT_GENERATION_NAMESPACE, key)
        if existing is None:
            raise RuntimeError("VOICE_DRAFT_CACHE_STATE_UNAVAILABLE")
        for field in (
            "id", "project_id", "product_id", "voice_version_id",
            "voice_content_hash", "request_hash",
        ):
            if existing.get(field) != expected[field]:
                raise PermissionError("VOICE_DRAFT_CACHE_SCOPE_CONFLICT")
        if existing.get("status") == "PROVIDER_REFUSED":
            if self._store.compare_and_swap(VOICE_DRAFT_GENERATION_NAMESPACE, key, existing, expected):
                return VoiceDraftReservation(key=key, expected=expected)
            raise RuntimeError("VOICE_DRAFT_ALREADY_RESERVED_OR_UNRECONCILED")
        if existing.get("status") == "SUCCEEDED":
            payload = existing.get("draft")
            if not isinstance(payload, dict):
                raise RuntimeError("VOICE_DRAFT_CACHE_CORRUPT")
            return VoiceDraftReservation(
                key=key, expected=existing, cached_draft=dict(payload)
            )
        if existing.get("status") == "POLICY_REJECTED":
            raise PreviouslyRejectedDraft("VOICE_DRAFT_ALREADY_RESERVED_OR_UNRECONCILED")
        # RESERVED can mean another worker has the request in flight;
        # UNKNOWN may mean the provider charged us before a timeout.
        raise RuntimeError("VOICE_DRAFT_ALREADY_RESERVED_OR_UNRECONCILED")

    def complete(self, reservation: VoiceDraftReservation, draft: dict) -> None:
        if reservation.cached_draft is not None:
            raise RuntimeError("VOICE_DRAFT_ALREADY_COMPLETE")
        completed = {
            **reservation.expected, "status": "SUCCEEDED",
            "completed_at": utcnow(), "draft": dict(draft),
        }
        if not self._store.compare_and_swap(
            VOICE_DRAFT_GENERATION_NAMESPACE, reservation.key,
            reservation.expected, completed,
        ):
            raise RuntimeError("VOICE_DRAFT_CACHE_COMMIT_CONFLICT")

    def stop(self, reservation: VoiceDraftReservation, *, status: str) -> None:
        if status not in {"PROVIDER_OUTCOME_UNKNOWN", "POLICY_REJECTED", "PROVIDER_REFUSED"}:
            raise ValueError("VOICE_DRAFT_INVALID_STOP_STATUS")
        stopped = {
            **reservation.expected, "status": status, "completed_at": utcnow()
        }
        if not self._store.compare_and_swap(
            VOICE_DRAFT_GENERATION_NAMESPACE, reservation.key,
            reservation.expected, stopped,
        ):
            raise RuntimeError("VOICE_DRAFT_CACHE_COMMIT_CONFLICT")
