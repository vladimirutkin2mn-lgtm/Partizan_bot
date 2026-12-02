"""Recorded acquisition events, kept distinct from confirmed execution volume."""

from collections import Counter
from datetime import date, datetime, timedelta
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from app.customer_telegram_activity import timestamp


class AcquisitionDay(BaseModel):
    day: date
    count: int


class AcquisitionSummary(BaseModel):
    kind: Literal["WORK", "PAID", "SIGNUP", "BOT_START", "VISIT"] = "WORK"
    label: str = "Confirmed publications"
    count: int = 0
    publication_count: int = 0
    community_count: int | None = None
    cost_per_result_usd: float | None = None
    measured_platforms: list[str] = Field(default_factory=list)
    channel_counts: dict[str, int] = Field(default_factory=dict)
    last_event_at: datetime | None = None
    daily: list[AcquisitionDay] = Field(default_factory=list)
    definition: str = "Confirmed work is not a measure of acquired customers."
    coverage_note: str = "Clicks and customer actions are not measured by these records."


def observed_acquisition_event(row: dict) -> bool:
    properties = row.get("properties", {})
    if not isinstance(properties, dict):
        return False
    # Native events have no evidence_kind; imports may store it on the envelope.
    return all(
        layer.get("evidence_kind") in (None, "OBSERVED")
        and layer.get("synthetic") is not True and layer.get("test") is not True
        for layer in (row, properties)
    )


class MeasurementProjection:
    """Use saved experiment ownership. Never return actor identifiers or invent a feed heartbeat."""

    def __init__(self, events: list[dict], experiments: dict, payments: list, now: datetime):
        self.records = {"PAID": list(payments), "SIGNUP": [], "BOT_START": [], "VISIT": []}
        candidates = []
        for row in events:
            experiment = experiments.get(str(row.get("experiment_id")))
            kind = row.get("event_type")
            if not experiment or kind not in {"SIGNUP", "BOT_START", "VISIT"}:
                continue
            if not observed_acquisition_event(row):
                continue
            occurred = timestamp(row.get("occurred_at"))
            actor = str(row.get("actor_id") or "").strip()
            if not occurred or occurred > now or (kind != "VISIT" and not actor):
                continue
            candidates.append((occurred, str(row.get("event_id") or ""), kind, actor, experiment))
        seen = set()
        for occurred, event_id, kind, actor, experiment in sorted(candidates, key=lambda r: r[:2]):
            # First identified start/signup per product, not one per experiment.
            key = (kind, actor) if kind != "VISIT" else (kind, event_id)
            if key in seen:
                continue
            seen.add(key)
            self.records[kind].append(
                (occurred, actor, str(experiment.get("platform") or "OTHER"), str(experiment.get("id")))
            )
        self.kind = next((kind for kind, rows in self.records.items() if rows), "WORK")

    def period(self, *, start, days, publications, costs, complete) -> AcquisitionSummary:
        labels = {
            "PAID": "Attributed paying customers",
            "SIGNUP": "Attributed first signups",
            "BOT_START": "Attributed first bot starts",
            "VISIT": "Recorded visit events",
        }
        destinations = [self._community(p.target_url, p.platform) for p in publications]
        communities = len(set(destinations)) if all(destinations) else None
        publication_days = Counter(p.published_at.date() for p in publications)
        if self.kind == "WORK":
            return AcquisitionSummary(
                count=len(publications),
                publication_count=len(publications),
                community_count=communities,
                channel_counts=dict(Counter(p.platform for p in publications)),
                daily=[
                    AcquisitionDay(
                        day=start + timedelta(days=i), count=publication_days[start + timedelta(days=i)]
                    )
                    for i in range(days)
                ],
            )
        history = self.records[self.kind]
        rows = [row for row in history if row[0].date() >= start]
        platforms = {row[2] for row in history}
        # A period ratio is withheld when spending includes unmeasured channels or
        # unassigned costs. No arbitrary research-to-publication allocation is made.
        coverage = all(platform in platforms or amount == 0 for _, platform, amount in costs)
        count = len(rows)
        daily = Counter(row[0].date() for row in rows)
        definition = (
            "Visit event records, not unique people, verified page loads or customers."
            if self.kind == "VISIT"
            else "First recorded attributed event per identified account across this product; "
            "each account counted once."
        )
        return AcquisitionSummary(
            kind=self.kind,
            label=labels[self.kind],
            count=count,
            publication_count=len(publications),
            community_count=communities,
            measured_platforms=sorted(platforms),
            channel_counts=dict(Counter(row[2] for row in rows)),
            last_event_at=max(row[0] for row in history),
            cost_per_result_usd=sum(row[2] for row in costs) / 1e6 / count
            if complete and coverage and count
            else None,
            daily=[
                AcquisitionDay(day=start + timedelta(days=i), count=daily[start + timedelta(days=i)])
                for i in range(days)
            ],
            definition=definition,
            coverage_note=(
                "Only recorded attributed events are counted. Event history is not a live feed-health check; "
                "zero means no matching record in this period, not a claim of complete customer coverage. "
                "Attribution does not establish incremental impact."
                + (
                    " Costs and measurement coverage differ; no cost per result is calculated."
                    if not coverage
                    else ""
                )
            ),
        )

    @staticmethod
    def _community(url, platform):
        try:
            parsed = urlsplit(str(url or ""))
            parts = parsed.path.strip("/").split("/")
            if platform == "TELEGRAM" and parsed.hostname in {"t.me", "www.t.me", "telegram.me"}:
                name = "/".join(parts[:2]) if parts[0] == "c" else parts[0]
                return "telegram:" + name.casefold() if name and not name.startswith("+") else None
            if platform == "REDDIT" and len(parts) > 1 and parts[0] == "r":
                return "reddit:" + parts[1].casefold()
        except (ValueError, TypeError):
            pass
        return None
