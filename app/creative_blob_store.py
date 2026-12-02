from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from app.runtime_store import RuntimeStateStore, SnapshotRow, get_runtime_store

CREATIVE_BLOB_NAMESPACE = "creative_blob"
_MAX_BLOB_BYTES = 12 * 1024 * 1024
_ALLOWED_MIME_TYPES = {"image/png", "image/jpeg", "image/webp", "video/mp4"}


class CreativeBlobView(BaseModel):
    id: UUID
    mime_type: str
    byte_size: int = Field(ge=1, le=_MAX_BLOB_BYTES)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    created_at: datetime


class CreativeBlobStore:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    def put(self, *, data: bytes, mime_type: str) -> CreativeBlobView:
        view, row = self.prepare_snapshot(data=data, mime_type=mime_type)
        self._store.put(*row)
        return view

    def prepare_snapshot(self, *, data: bytes, mime_type: str) -> tuple[CreativeBlobView, SnapshotRow]:
        """Prepare a blob for atomic insertion alongside its owning creative."""
        normalized_mime = mime_type.strip().lower()
        if normalized_mime not in _ALLOWED_MIME_TYPES:
            raise ValueError("Creative blob mime type is not supported")
        if not data:
            raise ValueError("Creative blob cannot be empty")
        if len(data) > _MAX_BLOB_BYTES:
            raise ValueError("Creative blob exceeds the 12 MiB limit")
        if normalized_mime == "video/mp4" and not self._looks_like_mp4(data):
            raise ValueError("Creative MP4 blob has an invalid file signature")
        blob_id = uuid4()
        view = CreativeBlobView(
            id=blob_id,
            mime_type=normalized_mime,
            byte_size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            created_at=datetime.now(UTC),
        )
        return view, (
            CREATIVE_BLOB_NAMESPACE,
            str(blob_id),
            {
                **view.model_dump(mode="json"),
                "data_b64": base64.b64encode(data).decode("ascii"),
            },
        )

    def get(self, blob_id: UUID) -> tuple[CreativeBlobView, bytes]:
        payload = self._store.get(CREATIVE_BLOB_NAMESPACE, str(blob_id))
        if payload is None:
            raise KeyError(blob_id)
        view = CreativeBlobView.model_validate(payload)
        encoded = payload.get("data_b64")
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("Creative blob payload is incomplete")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError("Creative blob payload is invalid") from exc
        if len(data) != view.byte_size or hashlib.sha256(data).hexdigest() != view.sha256:
            raise ValueError("Creative blob integrity check failed")
        if view.mime_type == "video/mp4" and not self._looks_like_mp4(data):
            raise ValueError("Creative MP4 blob integrity check failed")
        return view, data

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(CREATIVE_BLOB_NAMESPACE)

    def _looks_like_mp4(self, data: bytes) -> bool:
        return len(data) >= 12 and data[4:8] == b"ftyp"


creative_blob_store = CreativeBlobStore()
