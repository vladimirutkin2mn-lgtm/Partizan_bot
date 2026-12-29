"""Private per-window deduplication. No raw target, account or wait ID leaves this module."""

from datetime import datetime
from hashlib import sha256
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.customer_telegram_activity import timestamp
from app.telegram_native_flood_wait import TELEGRAM_RESEARCH_FLOOD_WAIT_NAMESPACE

_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_LIMIT = 8192


class Ledger(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    channels: set[_Digest] = Field(default_factory=set, max_length=_LIMIT)
    groups: set[_Digest] = Field(default_factory=set, max_length=_LIMIT)
    waits: dict[_Digest, tuple[AwareDatetime, AwareDatetime]] = Field(default_factory=dict, max_length=1024)
    wait_samples: int = Field(default=0, ge=0)
    waits_incomplete: bool = False

    def additions(self, evidence, allowed):
        """One count per category and one for the union, even if a chat changes format."""
        old = self.channels | self.groups
        delta = {}
        for name in ("channels", "groups"):
            peers = evidence.get(name)
            known = getattr(self, name)
            if peers is None or len(known.union(peers)) > _LIMIT:
                delta[name] = None
                continue
            gain = len(set(peers) - known)
            delta[name] = gain if gain or name not in evidence.get("partial", ()) else None
            known.update(peers)
        added = len((self.channels | self.groups) - old)
        # When only one category was measured a partial gain is a confirmed minimum.
        complete = (not evidence.get("partial")
                    and ("CHANNEL" not in allowed or delta["channels"] is not None)
                    and ("GROUP" not in allowed or delta["groups"] is not None))
        delta["communities"] = added if added or complete else None
        delta["complete"] = complete
        return delta

    def observe_waits(self, store, start, now):
        """Expired records may have been cleared. This is only the observed shared-session history."""
        pending = {}
        for row in store.list_namespace(TELEGRAM_RESEARCH_FLOOD_WAIT_NAMESPACE):
            at, until = timestamp(row.get("recorded_at")), timestamp(row.get("blocked_until"))
            if (until and until <= start) or (at and at > now):
                continue
            if (not at or not until or not row.get("id") or row.get("status") != "TELEGRAM_FLOOD_WAIT"
                    or at >= until or type(row.get("seconds")) is not int
                    or (until - at).total_seconds() != row["seconds"]):
                self.waits_incomplete = True
                continue
            key = sha256(str(row["id"]).encode()).hexdigest()
            if key not in self.waits:
                pending[key] = (at, until)
            if len(pending) + len(self.waits) > 1024:
                self.waits_incomplete = True
                return
        self.waits.update(pending)
        self.wait_samples += 1

    def wait_totals(self, start: datetime, end: datetime):
        """Clip to observed time. Concurrent waits block the same session only once."""
        cursor, seconds, count, starts = start, 0.0, 0, 0
        for at, until in sorted(self.waits.values()):
            if at > end or until <= max(at, start):
                raise ValueError("Invalid recorded wait")
            count += 1
            starts += int(at >= start)
            right = min(end, until)
            seconds += max(0, (right - max(at, cursor)).total_seconds())
            cursor = max(cursor, right)
        known = count or (self.wait_samples and not self.waits_incomplete)
        return {"samples": self.wait_samples, "events": count if known else None,
                "starts": starts if known else None, "seconds": int(seconds) if known else None,
                **({"partial": True} if self.waits_incomplete else {})}
