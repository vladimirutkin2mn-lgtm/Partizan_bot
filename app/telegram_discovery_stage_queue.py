"""Persistent per-run Telegram discovery stage ledger.

A staged, restart-safe diagnostic queue layered on top of existing native,
catalog and paid guards. It NEVER schedules extra network calls or authorizes
publishing. Each run owns unique checkpoint keys, so concurrent runs cannot
clobber one another's stage outcomes.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_linked_community_leads import public_link_diagnostics
from app.telegram_searxng_reserve import CAPACITY as SEARXNG_CAPACITY

TELEGRAM_DISCOVERY_STAGE_NAMESPACE = "telegram_discovery_stage"
TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE = "telegram_discovery_latest_run"
TELEGRAM_DISCOVERY_PROSPECTING_NAMESPACE = "telegram_discovery_latest_prospecting"
TELEGRAM_DISCOVERY_RETENTION_NAMESPACE = "telegram_discovery_retention"
TELEGRAM_DISCOVERY_MAX_HISTORY_RUNS = 64
TELEGRAM_DISCOVERY_MAX_HISTORY_DAYS = 30
TELEGRAM_DISCOVERY_STAGES = ("registry", "native", "catalog", "paid")
_QUERY_ATTEMPTS = {"COMPLETED", "NO_FIT", "STAGED_UNVERIFIED", "FAILED_RETRYABLE", "DEFERRED_RATE_LIMIT"}
_SEARCH_LANGUAGES = ("ru", "en")
_SEARXNG_QUERY_KINDS = ("CHANNEL", "GROUP", "POSTS", "RELATED", "WEB")
TERMINAL_STATUSES = {
    "COMPLETED", "NO_FIT", "STAGED_UNVERIFIED", "FAILED_RETRYABLE",
    "SKIPPED_DISABLED", "SKIPPED_SUFFICIENT", "SKIPPED_NO_CANDIDATES",
    "SKIPPED_OTHER_SOURCE", "DEFERRED_COOLDOWN", "DEFERRED_RATE_LIMIT",
    "BLOCKED", "BUDGET_EXHAUSTED", "NOT_APPLICABLE",
}

_refresh_rounds: ContextVar[tuple[str, list[str]] | None] = ContextVar(
    "telegram_refresh_rounds", default=None,
)


@contextmanager
def capture_telegram_rounds(product_id: object, rounds: list[str]) -> Iterator[None]:
    """Remember only this worker's calls. The global latest pointer may race another refresh."""
    token = _refresh_rounds.set((str(product_id), rounds))
    try:
        yield
    finally:
        _refresh_rounds.reset(token)


def public_candidate_ref(product_id, peer, handle, url) -> str | None:
    """Bind evidence to an exact public registry entry without copying names or IDs to diagnostics."""
    if (type(peer) is int and peer > 0 and isinstance(handle, str)
            and re.fullmatch("[a-z][a-z0-9_]{4,31}", handle)
            and handle not in {"joinchat", "share", "proxy", "login", "contact", "resolve"}
            and str(url or "").lower().rstrip("/") in {f"https://t.me/{handle}", f"https://telegram.me/{handle}"}):
        return sha256(f"{product_id}:{peer}:{handle}".encode()).hexdigest()
    return None


def searxng_diagnostics(data: object) -> dict | None:
    """Whitelist the free web check independently of Telegram, TGStat and paid search."""
    if not isinstance(data, dict) or type(data.get("attempted")) is not bool:
        return None
    status, attempted = data.get("status"), data["attempted"]
    completed = ("STAGED_UNVERIFIED", "RESERVED", "NO_NEW_COMMUNITIES", "NO_PUBLIC_LINKS")
    allowed = completed + (
        "BLOCKED", "RATE_LIMITED", "TIMEOUT", "UNAVAILABLE", "INVALID_RESPONSE",
        "ENGINE_UNAVAILABLE", "ENGINE_RATE_LIMITED", "ENGINE_BLOCKED", "RESPONSE_TOO_LARGE",
    ) if attempted else (
        "NOT_DUE", "NO_QUERY", "ALREADY_CLAIMED", "RESERVE_FULL", "SUFFICIENT", "WRONG_TURN", "RELEASED",
    )
    if status not in (*allowed, "STALE_SCOPE"):
        return None
    evidence = {"status": status, "attempted": attempted}
    for key in ("recorded_at", "next_attempt_at", "engine_retry_at"):
        if key != "recorded_at" and data.get(key) is None:
            continue
        if key == "engine_retry_at" and (not attempted or not status.startswith("ENGINE_")):
            continue
        try:
            stamp = datetime.fromisoformat(data.get(key))
            if stamp.tzinfo is None:
                return None
            evidence[key] = stamp.astimezone(UTC).isoformat()
        except (TypeError, ValueError, OverflowError):
            return None
    if attempted:
        if (data.get("engine") not in ("duckduckgo", "bing") or data.get("language") not in _SEARCH_LANGUAGES
                or data.get("surface") not in ("CHANNEL", "GROUP")):
            return None
        evidence.update({key: data[key] for key in ("engine", "language", "surface")})
        if "query_kind" in data:
            if data["query_kind"] not in _SEARXNG_QUERY_KINDS:
                return None
            evidence["query_kind"] = data["query_kind"]

    size = data.get("reserve_size")
    if status == "RELEASED":
        staged = data.get("staged_count")
        if (type(staged) is not int or not 1 <= staged <= 3
                or type(size) is not int or not 0 <= size <= SEARXNG_CAPACITY - staged):
            return None
        evidence.update(staged_count=staged, reserve_size=size)
    elif status in completed:
        found = data.get("found_count")
        if type(found) is not int or not 0 <= found <= 20 or (status == "NO_PUBLIC_LINKS") != (found == 0):
            return None
        evidence["found_count"] = found
        if "query_kind" in evidence or status == "RESERVED" or "reserved_count" in data:
            added = data.get("reserved_count")
            if ("query_kind" not in evidence or status == "STAGED_UNVERIFIED"
                    or type(added) is not int or type(size) is not int or not 0 <= added <= found
                    or not added <= size <= SEARXNG_CAPACITY or (status == "RESERVED") != (added > 0)):
                return None
            evidence.update(reserved_count=added, reserve_size=size)
        else:
            # Older runs sent up to three addresses straight to the registry.
            added = data.get("staged_count")
            if (type(added) is not int or not 0 <= added <= min(found, 3)
                    or (status == "STAGED_UNVERIFIED") != (added > 0)):
                return None
            evidence["staged_count"] = added
    return evidence


def searxng_summary(data: dict, now: datetime) -> dict | None:
    """Only counters from the current project. Keep absent types and incomplete evidence absent."""
    result = {}
    size = data.get("reserve_size")
    if type(size) is int and 0 <= size <= SEARXNG_CAPACITY:
        result["reserve_size"] = size
        # The same reserve can receive a separately reviewed Tavily batch.
        # Expose only validated aggregate counters; never its addresses/digest.
        tavily, entries = data.get("tavily_stats"), data.get("reserve")
        if (isinstance(tavily, dict) and isinstance(entries, list) and len(entries) == size
                and all(isinstance(row, dict) for row in entries)):
            reserved, released = tavily.get("reserved"), tavily.get("released")
            balance = sum(row.get("discovery_source") == "TAVILY" for row in entries)
            if (type(reserved) is int and type(released) is int
                    and 0 <= released <= reserved < 2**53 and balance <= reserved - released):
                result["tavily"] = {"reserved": reserved, "released": released, "in_reserve": balance}
    release = searxng_diagnostics(data.get("last_release"))
    if (release and release["status"] == "RELEASED"
            and datetime.fromisoformat(release["recorded_at"]) <= now):
        result["last_release"] = release
    stats = data.get("stats")
    if not isinstance(stats, dict):
        return result or None
    try:
        since = datetime.fromisoformat(data.get("stats_since"))
        if since.tzinfo is None or since > now:
            return result or None
        since = since.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return result or None
    totals = {}
    for kind in _SEARXNG_QUERY_KINDS:
        record = stats.get(kind)
        if not isinstance(record, dict):
            continue
        counts = {key: record.get(key) for key in ("attempts", "completed", "errors", "reserved", "released")}
        if (all(type(n) is int and 0 <= n < 2**53 for n in counts.values())
                and counts["attempts"] == counts["completed"] + counts["errors"]
                and counts["released"] <= counts["reserved"] <= 20 * counts["completed"]):
            totals[kind] = counts
    if totals:
        result.update(stats_since=since.isoformat(), stats=totals)
    return result or None


def inspection_diagnostics(
    stage: str, status: str, query: object, data: object, *, source: str | None = None,
) -> dict:
    """Only bounded counts and catalog status codes. No headers, IDs, messages or invitation URLs."""
    if source == "TELEGRAM_HUB_POST":
        if (stage != "native" or status not in _QUERY_ATTEMPTS or not isinstance(data, dict)
                or type(data.get("hub_requested")) is not bool):
            return {}
        result = {"hub_requested": data["hub_requested"]}
        posts, found, reserved = (data.get(key) for key in ("hub_posts", "hub_found", "hub_reserved"))
        if (result["hub_requested"] and type(posts) is int and type(found) is int
                and 0 <= posts <= 50 and 0 <= found <= 120 and bool(posts) == bool(found)):
            result.update(hub_posts=posts, hub_found=found)
            if status == "STAGED_UNVERIFIED" and type(reserved) is int and 0 < reserved <= found:
                result["hub_reserved"] = reserved
        released = data.get("hub_released")
        if status == "STAGED_UNVERIFIED" and type(released) is int and 1 <= released <= 3:
            result["hub_released"] = released
        return result
    if source == "TELEGRAM_SIMILAR":
        if (stage == "native" and status in _QUERY_ATTEMPTS and isinstance(data, dict)
                and type(data.get("recommendation_requested")) is bool):
            return {"recommendation_requested": data["recommendation_requested"]}
        return {}
    if (stage == "catalog"
            and status in {"DEFERRED_RATE_LIMIT", "DEFERRED_COOLDOWN", "FAILED_RETRYABLE", "BLOCKED"}
            and isinstance(data, dict) and data.get("catalog_wait") in ("PARTIZAN_24H", "RETRY_AFTER")):
        evidence = {"catalog_wait": data["catalog_wait"]}
        prior = data.get("previous_catalog_response")
        if (status == "DEFERRED_COOLDOWN"
                and prior in ("TGSTAT_HTTP_403", "TGSTAT_HTTP_429", "TGSTAT_HTTP_503")):
            evidence["previous_catalog_response"] = prior
        return evidence
    if stage == "registry" and isinstance(data, dict):
        batch = data.get("registry_batch")
        if not isinstance(batch, dict) or set(batch) != {"verified", "unavailable", "retry"}:
            return {}
        if not all(type(n) is int and n >= 0 for n in batch.values()) or not 0 < sum(batch.values()) <= 3:
            return {}
        return {"registry_batch": batch}
    if (stage != "native" or status not in _QUERY_ATTEMPTS
            or not isinstance(query, str) or not query.strip() or not isinstance(data, dict)):
        return {}
    checked, unseen = data.get("inspected_count"), data.get("unseen_count")
    partial = data.get("inspection_partial")
    if (type(checked) is not int or type(unseen) is not int or type(partial) is not bool
            or not 0 <= unseen <= checked < 2**53):
        return {}
    return {"inspected_count": checked, "unseen_count": unseen, "inspection_partial": partial}


def language_diagnostics(
    stage: str, status: str, query: object, query_language: object, language_coverage: object,
) -> dict:
    """Keep the requested language separate from evidence in recently checked saved texts."""
    language = None
    if (
        stage in ("native", "paid") and status in _QUERY_ATTEMPTS
        and isinstance(query, str) and query.strip() and query_language in _SEARCH_LANGUAGES
    ):
        language = query_language
    counts = {}
    if stage == "native" and isinstance(language_coverage, dict):
        for key in _SEARCH_LANGUAGES:
            value = language_coverage.get(key)
            if type(value) is int and 0 <= value < 2**53:
                counts[key] = value
    return {"query_language": language, "language_coverage": counts or None}


class TelegramDiscoveryStageQueue:
    """One deterministic four-stage checkpoint set per product/discovery run."""

    def __init__(
        self,
        store: RuntimeStateStore,
        product_id: object,
        *,
        now: datetime | None = None,
        run_id: str | None = None,
        supplemental: bool = False,
    ) -> None:
        self._store = store
        self.product_id = str(product_id)
        self.run_id = run_id or str(uuid4())
        at = now or datetime.now(UTC)
        self.started_at = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
        self._started = False
        self._supplemental = supplemental

    def _key(self, stage: str) -> str:
        if stage not in TELEGRAM_DISCOVERY_STAGES:
            raise ValueError("Unsupported Telegram discovery stage")
        return f"{self.product_id}:{self.run_id}:{stage}"

    def start(self) -> None:
        if self._started:
            return
        for priority, stage in enumerate(TELEGRAM_DISCOVERY_STAGES):
            self._store.put_if_absent(
                TELEGRAM_DISCOVERY_STAGE_NAMESPACE,
                self._key(stage),
                {
                    "id": self._key(stage),
                    "product_id": self.product_id,
                    "run_id": self.run_id,
                    "stage": stage,
                    "priority": priority,
                    "status": "PENDING",
                    "reason": "NOT_STARTED",
                    "candidate_count": 0,
                    "source": None,
                    "query": None,
                    "gate": None,
                    "started_at": self.started_at.isoformat(),
                    "finished_at": None,
                    "next_attempt_at": None,
                },
            )
        # The latest-run pointer is for convenience only. All individual
        # run checkpoints retain their identity under concurrent workers.
        if not self._supplemental:
            capture = _refresh_rounds.get()
            if capture and self.product_id == capture[0]:
                capture[1].append(self.run_id)
            self._store.put(
                TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE,
                self.product_id,
                {
                    "product_id": self.product_id,
                    "run_id": self.run_id,
                    "started_at": self.started_at.isoformat(),
                },
            )
        self._started = True
        # Once-daily bounded housekeeping, never a new background worker.
        # A cleanup failure cannot prevent discovery or permit publication.
        try:
            self._prune_if_due()
        except Exception:
            pass

    @staticmethod
    def _utc(value: object) -> datetime | None:
        try:
            timestamp = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        return (
            timestamp.replace(tzinfo=UTC)
            if timestamp.tzinfo is None
            else timestamp.astimezone(UTC)
        )

    def _prune_if_due(self) -> None:
        state = self._store.get(TELEGRAM_DISCOVERY_RETENTION_NAMESPACE, self.product_id) or {}
        last = self._utc(state.get("checked_at"))
        if last is not None and last.date() >= self.started_at.date():
            return
        removed = self.prune(now=self.started_at)
        self._store.put(
            TELEGRAM_DISCOVERY_RETENTION_NAMESPACE,
            self.product_id,
            {
                "product_id": self.product_id,
                "checked_at": self.started_at.isoformat(),
                "removed_stage_rows": removed,
                "retention_days": TELEGRAM_DISCOVERY_MAX_HISTORY_DAYS,
                "max_runs": TELEGRAM_DISCOVERY_MAX_HISTORY_RUNS,
            },
        )

    def prune(self, *, now: datetime | None = None) -> int:
        """Prune only old *checkpoint rows*, never the source budgets or registry.

        Keep the latest run even if an old worker is still finishing. The
        previous run data is advisory diagnostics; deleting it does not affect
        any provider or publishing idempotency guarantees.
        """
        checked = now or datetime.now(UTC)
        checked = checked.replace(tzinfo=UTC) if checked.tzinfo is None else checked.astimezone(UTC)
        cutoff = checked - timedelta(days=TELEGRAM_DISCOVERY_MAX_HISTORY_DAYS)
        pointer = self._store.get(TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE, self.product_id) or {}
        prospecting = self._store.get(TELEGRAM_DISCOVERY_PROSPECTING_NAMESPACE, self.product_id) or {}
        retained_runs = {pointer.get("run_id"), prospecting.get("run_id")}
        groups: dict[str, list[dict]] = {}
        for row in self._store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE):
            if str(row.get("product_id")) != self.product_id:
                continue
            run_id = str(row.get("run_id") or "")
            if run_id and row.get("stage") in TELEGRAM_DISCOVERY_STAGES:
                groups.setdefault(run_id, []).append(row)

        ranked = sorted(
            groups,
            key=lambda run_id: max(
                (
                    self._utc(row.get("started_at"))
                    or datetime.min.replace(tzinfo=UTC)
                    for row in groups[run_id]
                ),
                default=datetime.min.replace(tzinfo=UTC),
            ),
            reverse=True,
        )
        removed = 0
        for index, run_id in enumerate(ranked):
            started = max(
                (
                    self._utc(row.get("started_at"))
                    or datetime.min.replace(tzinfo=UTC)
                    for row in groups[run_id]
                ),
                default=datetime.min.replace(tzinfo=UTC),
            )
            if run_id in retained_runs or (index < TELEGRAM_DISCOVERY_MAX_HISTORY_RUNS and started >= cutoff):
                continue
            for row in groups[run_id]:
                expected_id = f"{self.product_id}:{run_id}:{row['stage']}"
                if str(row.get("id") or "") != expected_id:
                    continue
                self._store.delete(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, expected_id)
                removed += 1
        return removed

    def mark(
        self,
        stage: str,
        status: str,
        *,
        reason: str,
        candidate_count: int = 0,
        next_attempt_at: str | None = None,
        error_type: str | None = None,
        source: str | None = None,
        query: str | None = None,
        query_language: str | None = None,
        language_coverage: dict[str, int] | None = None,
        inspection: dict | None = None,
        hypothesis: str | None = None,
        gate: str | None = None,
    ) -> dict:
        if status not in TERMINAL_STATUSES:
            raise ValueError("Unsupported Telegram discovery stage status")
        self.start()
        row = self._store.get(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, self._key(stage))
        if row is None:
            raise RuntimeError("Missing Telegram discovery stage checkpoint")
        if source in {"TELEGRAM_SIMILAR", "TELEGRAM_HUB_POST"}:
            # A seed is never a search phrase. Keep its name and ID out of this ledger.
            query = None
        for key in (
            "inspected_count", "unseen_count", "inspection_partial", "candidate_refs", "registry_batch",
            "catalog_wait", "previous_catalog_response", "recommendation_requested",
            "similar_reserved", "similar_released",
            "hub_requested", "hub_posts", "hub_found", "hub_reserved", "hub_released",
        ):
            row.pop(key, None)
        row.update(
            {
                "status": status,
                "reason": str(reason or "")[:100],
                "candidate_count": max(0, int(candidate_count)),
                "finished_at": datetime.now(UTC).isoformat(),
                "next_attempt_at": next_attempt_at,
                "error_type": error_type,
                "source": str(source or "")[:60] or None,
                "query": str(query or "")[:220] or None,
                **language_diagnostics(stage, status, query, query_language, language_coverage),
                **inspection_diagnostics(stage, status, query, inspection, source=source),
                "hypothesis": hypothesis if query else None,
                "gate": str(gate or "")[:100] or None,
            }
        )
        if stage == "native" and isinstance(inspection, dict):
            released = inspection.get("similar_released")
            if type(released) is int and 1 <= released <= 3:
                row["similar_released"] = released
            reserved = inspection.get("similar_reserved")
            if (row.get("recommendation_requested") and status == "STAGED_UNVERIFIED"
                    and type(reserved) is int and 1 <= reserved <= 21):
                row["similar_reserved"] = reserved
        refs = (inspection or {}).get("candidate_refs") if isinstance(inspection, dict) else None
        if (stage == "native" and status in {"COMPLETED", "STAGED_UNVERIFIED"} and isinstance(refs, list)
                and 0 < len(refs) <= min(10, row.get("unseen_count", 0))
                and all(isinstance(ref, str) and re.fullmatch("[a-f0-9]{64}", ref) for ref in refs)):
            row["candidate_refs"] = list(dict.fromkeys(refs))
        self._store.put(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, self._key(stage), row)
        if self._supplemental and stage == "paid":
            self._record_prospecting()
        return row

    def record_linked_leads(self, count: int, *, diagnostics: dict | None = None) -> None:
        self.start()
        key = self._key("registry")
        row = self._store.get(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, key)
        row["linked_community_count"] = count
        row.pop("link_diagnostics", None)
        if evidence := public_link_diagnostics("registry", count, diagnostics):
            row["link_diagnostics"] = evidence
        self._store.put(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, key, row)

    def record_searxng(self, result: dict) -> None:
        """Attach one sanitized result without adding a fifth mandatory checkpoint."""
        evidence = searxng_diagnostics({"recorded_at": datetime.now(UTC).isoformat(), **result})
        if evidence:
            self.start()
            key = self._key("registry")
            row = self._store.get(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, key)
            self._store.put(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, key, {**row, "searxng": evidence})

    @classmethod
    def last_searxng(
        cls, store: RuntimeStateStore, product_id: object, now: datetime, *, background=None,
    ) -> dict | None:
        """Compare actual worker and discovery attempts. A release from reserve is not a request."""
        rows = store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, match={
            "product_id": str(product_id), "stage": "registry",
        })
        latest, at = None, None
        worker = searxng_diagnostics(background)
        if worker and worker["attempted"]:
            recorded = cls._utc(worker["recorded_at"])
            if recorded and recorded <= now:
                latest, at = worker, recorded
        for row in rows:
            info = searxng_diagnostics(row.get("searxng"))
            if (not info or not info["attempted"]
                    or row.get("id") != f"{product_id}:{row.get('run_id')}:registry"):
                continue
            started, recorded = cls._utc(row.get("started_at")), cls._utc(info["recorded_at"])
            if started and started <= recorded <= now and (at is None or recorded > at):
                latest, at = info, recorded
        return latest

    def _record_prospecting(self) -> None:
        # Keep the last actual source check visible through frequent cooldown-only ticks.
        stages = self.snapshot()["stages"]
        attempted = any(
            stage.get("linked_community_count") or
            (stage.get("query") and stage["status"] in _QUERY_ATTEMPTS)
            or stage.get("recommendation_requested") is True
            or (searxng_diagnostics(stage.get("searxng")) or {}).get("attempted") is True
            or (stage["stage"] == "catalog" and stage.get("reason") == "TGSTAT_HTTP_403")
            for stage in stages
        )
        pointer = {"product_id": self.product_id, "run_id": self.run_id,
                   "started_at": self.started_at.isoformat(), "source_attempted": attempted}
        namespace = TELEGRAM_DISCOVERY_PROSPECTING_NAMESPACE
        while not self._store.put_if_absent(namespace, self.product_id, pointer):
            last = self._store.get(namespace, self.product_id)
            if last is None:
                continue
            if (bool(last.get("source_attempted")), last["started_at"]) >= (attempted, pointer["started_at"]):
                return
            if self._store.compare_and_swap(namespace, self.product_id, last, pointer):
                return

    def snapshot(self) -> dict:
        rows = []
        for stage in TELEGRAM_DISCOVERY_STAGES:
            row = self._store.get(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, self._key(stage))
            if row is not None:
                rows.append(row)
        return {
            "product_id": self.product_id,
            "run_id": self.run_id,
            "started_at": self.started_at.isoformat(),
            "stages": rows,
            "complete": len(rows) == len(TELEGRAM_DISCOVERY_STAGES)
            and all(row["status"] in TERMINAL_STATUSES for row in rows),
        }

    @classmethod
    def last_native_checks(cls, store: RuntimeStateStore, product_id: object, now: datetime) -> dict:
        """Keep each actual source check independently through later cooldowns."""
        rows = store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, match={
            "product_id": str(product_id), "stage": "native",
        })
        latest, at = {}, {}
        for row in rows:
            source = row.get("source")
            if source == "TELETHON_NATIVE":
                if not isinstance(row.get("query"), str) or not row["query"].strip():
                    continue
            elif source == "TELEGRAM_HUB_POST":
                if row.get("hub_requested") is not True:
                    continue
            elif source != "TELEGRAM_SIMILAR" or type(row.get("recommendation_requested")) is not bool:
                continue
            if (str(row.get("status")) not in _QUERY_ATTEMPTS
                    or row.get("id") != f"{product_id}:{row.get('run_id')}:native"):
                continue
            started = cls._utc(row.get("started_at"))
            finished = cls._utc(row.get("finished_at"))
            if (started and finished and started <= finished <= now
                    and (source not in at or started > at[source])):
                latest[source], at[source] = row, started
        return latest

    @classmethod
    def last_telegram_query(cls, store: RuntimeStateStore, product_id: object, now: datetime) -> dict | None:
        return cls.last_native_checks(store, product_id, now).get("TELETHON_NATIVE")

    @classmethod
    def latest(cls, store: RuntimeStateStore, product_id: object, *, supplemental=False) -> dict | None:
        namespace = (
            TELEGRAM_DISCOVERY_PROSPECTING_NAMESPACE if supplemental
            else TELEGRAM_DISCOVERY_LATEST_RUN_NAMESPACE
        )
        pointer = store.get(namespace, str(product_id))
        if supplemental and not pointer:
            # Previous versions retained the stages without writing a supplemental pointer.
            prior = store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE, match={
                "product_id": str(product_id), "stage": "registry", "reason": "PERIODIC_PROSPECTING",
            })
            pointer = max(prior, key=lambda row: row["started_at"], default=None)
        if not pointer:
            return None
        queue = cls(
            store,
            product_id,
            run_id=str(pointer["run_id"]),
            now=datetime.fromisoformat(pointer["started_at"]),
        )
        return queue.snapshot()


def main() -> None:
    """Read-only diagnostic CLI; no new discovery or Telegram account calls."""
    parser = argparse.ArgumentParser(description="Show latest Telegram discovery stage queue")
    parser.add_argument("--product-id", required=True)
    args = parser.parse_args()
    snapshot = TelegramDiscoveryStageQueue.latest(
        get_runtime_store(), args.product_id
    )
    print(json.dumps(snapshot or {"status": "NO_RECORDED_RUN"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
