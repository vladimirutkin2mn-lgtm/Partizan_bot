"""Private, read-only review of the pilot's actual SearXNG results, outside Activity."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.runtime_store import RuntimeStateStore
from app.telegram_searxng_history import (
    ATTEMPTS,
    history_binding,
    scoped_attempts,
    validated_attempt,
)
from app.telegram_searxng_preview import saved_preview

PAGES = "telegram_searxng_operator_pages"
RUN_ID = re.compile("[1-9][0-9]{0,19}")


def _authorized(store, owner):
    """HTTP reads require the configured operator. Server checks use the reviewed pilot binding."""
    settings = get_settings()
    current = pilot.resolve_pilot_owner(store)
    if not current:
        return False
    operator = settings.workspace_llm_cost_operator_account_id
    project = settings.workspace_llm_cost_project_id
    if owner is not None and (current != owner or operator != owner or str(project) != pilot._PROJECT_ID):
        return False
    if operator not in (None, current) or project not in (None, UUID(pilot._PROJECT_ID)):
        return False
    projects = store.list_namespace(
        "customer_acquisition_projects", match={"product_id": pilot._PRODUCT_ID},
    )
    return (
        len(projects) == 1 and projects[0].get("id") == pilot._PROJECT_ID
        and not projects[0].get("archived_at") and projects[0].get("status") not in ("ARCHIVED", "DELETED")
    )


def capture_allowed(store, ctx):
    if ctx.key != pilot._PRODUCT_ID or ctx.project != pilot._PROJECT_ID:
        return False
    try:
        return _authorized(store, None)
    except Exception:
        # Optional evidence must not change the worker's scheduling or eligibility.
        return False


def operator_change(store, ctx, entry, previews, *, started, completed, scheduled, run_id):
    """Include a scoped copy in the same transaction as the final link decisions."""
    if not entry or (not scheduled and not RUN_ID.fullmatch(run_id or "")):
        return None
    previous = store.get(PAGES, ctx.key)
    current = {**entry, "mode": "scheduled" if scheduled else "manual"}
    if not scheduled:
        current["run_id"] = run_id
    if "rows" in entry and len(previews) == min(100, entry["result_count"]):
        current["previews"] = previews
    history = [
        old for old in _attempts(previous, ctx, completed)
        if datetime.fromisoformat(old["started_at"]) < started
    ]
    # Discovery can remain enabled after private access was revoked while waiting for HTTP.
    if not capture_allowed(store, ctx):
        return None
    snapshot = {**history_binding(ctx), "attempts": [current, *history[:ATTEMPTS - 1]]}
    return PAGES, ctx.key, previous, snapshot


def _previews(raw, evidence):
    previews = raw.get("previews")
    if not isinstance(previews, list) or len(previews) != min(100, evidence["result_count"]):
        return None
    items = []
    for rank, row in enumerate(previews, 1):
        if not isinstance(row, dict) or type(row.get("rank")) is not int or row["rank"] != rank:
            return None
        items.append(saved_preview(row, rank))
    return items


def _attempts(snapshot, ctx, now):
    """Never forward unvalidated fields, even when retaining an older entry."""
    phrases = {}
    for raw in scoped_attempts(snapshot, ctx):
        entry = validated_attempt(raw, ctx, now, phrases)
        if not entry or raw.get("mode") not in ("manual", "scheduled"):
            continue
        entry["mode"] = raw["mode"]
        if raw["mode"] == "manual":
            run_id = raw.get("run_id")
            if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
                continue
            entry["run_id"] = run_id
        if "rows" in entry and (previews := _previews(raw, entry)) is not None:
            entry["previews"] = previews
        yield entry


def read_attempts(store: RuntimeStateStore, *, owner: UUID | None = None) -> list[dict]:
    """No requests or writes. Rebuild each report from validated fields in the current scope."""
    from app.telegram_searxng import saved_context

    if not _authorized(store, owner):
        return []
    ctx = saved_context(store, pilot._PRODUCT_ID, pilot._PROJECT_ID)
    if not ctx:
        return []
    reports = []
    for entry in _attempts(store.get(PAGES, ctx.key), ctx, datetime.now(UTC)):
        # A WEB result can cite several addresses, each with its own final decision.
        if "previews" in entry:
            decisions = defaultdict(list)
            for row in entry["rows"]:
                decisions[row["rank"]].append({k: v for k, v in row.items() if k != "rank"})
            entry["results"] = [
                {**item, "decisions": decisions[item["rank"]]} for item in entry.pop("previews")
            ]
        reports.append(entry)
    return reports
