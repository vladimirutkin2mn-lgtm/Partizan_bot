"""P6 offline profile emulator. No transport, secrets, DNS or provider calls.

The persisted state is deliberately separate from the P3 pool session and the
legacy Telegram profile. Only a synthetic neutral seed can enter this emulator.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, fields
from urllib.parse import urlsplit

from app.community_targets import AccountIdentity
from app.runtime_store import RuntimeStateStore, SnapshotChange

SYNTHETIC_PROFILES = "profile_synthetic_provider_v1"
COLLECTIONS = (
    "gallery",
    "stories",
    "links",
    "pins",
    "materials",
    "comments",
    "memberships",
    "permissions",
    "dialog_links",
)
OWNED_COLLECTIONS = ("materials", "comments", "memberships", "permissions", "pins")


class SyntheticProfileError(ValueError):
    pass


def synthetic_url(value: str) -> str:
    """Reserved .invalid domain only: never accept a real redirect target."""
    try:
        parsed = urlsplit(value)
        if (
            not isinstance(value, str)
            or len(value) > 240
            or not parsed.hostname
            or not parsed.hostname.endswith(".invalid")
            or parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.port
            or parsed.query
            or parsed.fragment
            or any(c.isspace() for c in value)
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise SyntheticProfileError("synthetic_destination_required") from None
    return value


def _asset(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value))


@dataclass(frozen=True, slots=True)
class SyntheticProfile:
    display_name: str
    bio: str = ""
    username: str | None = None
    avatar_sha256: str | None = None
    gallery: tuple[str, ...] = ()
    stories: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    pins: tuple[str, ...] = ()
    materials: tuple[str, ...] = ()
    comments: tuple[str, ...] = ()
    memberships: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    dialog_links: tuple[str, ...] = ()

    def __post_init__(self):
        if (
            not isinstance(self.display_name, str)
            or not self.display_name.strip()
            or len(self.display_name) > 129
            or not isinstance(self.bio, str)
            or len(self.bio) > 70
            or any(ord(c) < 32 for c in self.display_name + self.bio)
            or (self.username is not None and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", self.username))
            or (self.avatar_sha256 is not None and not re.fullmatch(r"[a-f0-9]{64}", self.avatar_sha256))
        ):
            raise SyntheticProfileError("invalid_synthetic_profile")
        for name in COLLECTIONS:
            entries = getattr(self, name)
            if (
                not isinstance(entries, tuple)
                or len(entries) > 100
                or not all(isinstance(item, str) for item in entries)
                or len(entries) != len(set(entries))
            ):
                raise SyntheticProfileError("invalid_synthetic_inventory")
            for item in entries:
                if name == "links":
                    synthetic_url(item)
                elif not _asset(item):
                    raise SyntheticProfileError("invalid_synthetic_inventory")

    def payload(self) -> dict:
        return json.loads(json.dumps(asdict(self)))

    @classmethod
    def parse(cls, row: dict) -> SyntheticProfile:
        if (
            not isinstance(row, dict)
            or set(row) != {f.name for f in fields(cls)}
            or any(not isinstance(row[name], list) for name in COLLECTIONS)
        ):
            raise SyntheticProfileError("invalid_synthetic_profile")
        return cls(**{k: tuple(v) if k in COLLECTIONS else v for k, v in row.items()})


class SyntheticProfileProvider:
    """Persist a deterministic emulator in the same CAS store as P5.

    A mutation and its journal can be committed together; the caller must
    independently read back the resulting snapshot before ACTIVE or CLOSED.
    Manual edits in tests use a separate CAS, just as an out-of-band edit would.
    """

    def __init__(self, store: RuntimeStateStore):
        self.store = store

    def seed_neutral(self, identity: AccountIdentity, profile: SyntheticProfile) -> None:
        if not isinstance(profile, SyntheticProfile):
            raise SyntheticProfileError("invalid_synthetic_profile")
        if any(getattr(profile, name) for name in COLLECTIONS if name != "gallery"):
            raise SyntheticProfileError("neutral_inventory_required")
        if re.search(r"https?://|t\.me/|tg://", profile.bio, re.IGNORECASE):
            raise SyntheticProfileError("neutral_inventory_required")
        row = {
            "native_key": identity.key,
            "revision": 1,
            "neutral": profile.payload(),
            "current": profile.payload(),
            "synthetic": True,
        }
        if not self.store.put_if_absent(SYNTHETIC_PROFILES, identity.key, row):
            # Never reset an existing provider snapshot, including after failure.
            raise SyntheticProfileError("synthetic_profile_already_registered")

    def read(self, native_key: str) -> dict | None:
        row = deepcopy(self.store.get(SYNTHETIC_PROFILES, native_key))
        if row is None:
            return None
        if (
            row.get("synthetic") is not True
            or row.get("native_key") != native_key
            or type(row.get("revision")) is not int
            or row["revision"] < 1
        ):
            raise SyntheticProfileError("invalid_synthetic_snapshot")
        SyntheticProfile.parse(row["neutral"])
        SyntheticProfile.parse(row["current"])
        return row

    def change(self, old: dict, profile: SyntheticProfile) -> SnapshotChange:
        if old.get("synthetic") is not True:
            raise SyntheticProfileError("synthetic_profile_required")
        new = {**deepcopy(old), "revision": old["revision"] + 1, "current": profile.payload()}
        return SYNTHETIC_PROFILES, old["native_key"], old, new

    def simulate_manual_change(
        self, native_key: str, expected_revision: int, profile: SyntheticProfile
    ) -> None:
        old = self.read(native_key)
        if not old or old["revision"] != expected_revision:
            raise SyntheticProfileError("synthetic_revision_changed")
        if not self.store.replace_snapshots([self.change(old, profile)]):
            raise SyntheticProfileError("synthetic_revision_changed")
