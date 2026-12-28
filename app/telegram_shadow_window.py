"""One reviewed, non-renewable observation. No search, queue or settings writes."""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from uuid import UUID

from pydantic import Field

from app import telegram_search_shadow as shadow
from app import workspace_llm_cost_pilot as scope
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.runtime_store import get_runtime_store
from app.telegram_searxng import _context

CONTROL = "telegram_search_observation_v1"


class Window(shadow._Strict):
    pilot: shadow._Observed
    binding: str = Field(pattern=r"^[a-f0-9]{64}$")
    stopped: bool = False


def _production(settings):
    return (settings.app_env == "production" and settings.runtime_storage == "database"
            and settings.telegram_search_shadow_json is None
            and settings.workspace_llm_cost_project_id == UUID(scope._PROJECT_ID)
            and settings.workspace_llm_cost_operator_account_id is not None)


def _verified_binding(store, settings, pilot, now):
    key, project = scope._PRODUCT_ID, scope._PROJECT_ID
    if (str(pilot.product) != key or str(pilot.project) != project
            or scope.resolve_pilot_owner(store) != settings.workspace_llm_cost_operator_account_id):
        return None
    owner = store.get("customer_acquisition_projects", project) or {}
    sender = store.get("customer_telegram_connection", project) or {}
    connected = timestamp(sender.get("connected_at"))
    if ((owner.get("channel_publisher_modes") or {}).get("TELEGRAM") != "CLIENT_OWNED"
            or sender.get("project_id") != project or sender.get("status") != "ACTIVE"
            or type(sender.get("telegram_user_id")) is not int or sender["telegram_user_id"] <= 0
            or not connected or connected > pilot.start):
        return None
    context = _context(store, key, project, now)
    return shadow._binding(store, pilot, context.scope) if context else None


def load(store, settings, now, *, reading=False, project=None):
    """A separate server config always takes precedence. Never substitute another project."""
    if (not _production(settings) or (project is not None and project != scope._PROJECT_ID)):
        return None
    saved = store.get(CONTROL, scope._PROJECT_ID)
    if saved is None:
        return None
    window = Window.model_validate_json(json.dumps(saved))
    pilot = window.pilot
    if now < pilot.start or (not reading and (
        window.stopped or now >= pilot.start + shadow._WINDOW
        or pilot.release != settings.partizan_release_sha
    )):
        return None
    if _verified_binding(store, settings, pilot, now) != window.binding:
        return None
    return window


def manage(store, settings, *, expected_release, action, now):
    if (not _production(settings) or not re.fullmatch("[a-f0-9]{40}", expected_release)
            or settings.partizan_release_sha != expected_release):
        return "blocked"
    project = scope._PROJECT_ID
    saved = store.get(CONTROL, project)
    if action == "stop":
        # A stop cannot create a grant, discard measurements, or restart the ordinary worker.
        if saved is None or saved.get("stopped") is True:
            return "inactive"
        if saved["pilot"]["release"] != expected_release:
            return "blocked"
        return "stopped" if store.compare_and_swap(
            CONTROL, project, saved, {**saved, "stopped": True},
        ) else "conflict"
    if saved is not None:
        return "existing"
    if action != "start" or not settings.telegram_searxng_enabled:
        return "blocked"

    # Allow one minimum scheduled interval for another pass or verification,
    # and two for collecting then verifying. These estimates only affect B.
    from app.autonomous_opportunity_refresh import MIN_AUTONOMOUS_DISCOVERY_INTERVAL_SECONDS

    step = MIN_AUTONOMOUS_DISCOVERY_INTERVAL_SECONDS // 60
    pilot = shadow._Observed(
        project=UUID(project), product=UUID(scope._PRODUCT_ID), release=expected_release, start=now,
        objective="NEW_COMMUNITIES", adaptive_minutes=step, verify_minutes=step, collect_minutes=2 * step,
    )
    binding = _verified_binding(store, settings, pilot, now)
    if not binding:
        return "blocked"
    control = Window(pilot=pilot, binding=binding).model_dump(mode="json")
    journal = {"binding": binding, "end": (now + shadow._WINDOW).isoformat(), "events": {}}
    # Even a previous empty journal is preserved. One winner across concurrent attempts.
    from app import telegram_search_ab as ab
    from app.database_advisory_lock import runtime_advisory_lock
    from app.telegram_search_requests import SEARCH_LOCK

    with runtime_advisory_lock(store, SEARCH_LOCK, scope._PRODUCT_ID) as held:
        if not held or store.get(ab.CONTROL, project) is not None:
            return "conflict"
        if not store.insert_snapshots([(CONTROL, project, control), (shadow.JOURNAL, project, journal)]):
            return "conflict"
    current = load(store, settings, now)
    return "started" if current and current.binding == binding else "unconfirmed"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--action", required=True, choices=("start", "stop"))
    args = parser.parse_args(argv)
    try:
        result = manage(get_runtime_store(), get_settings(), expected_release=args.expected_release,
                        action=args.action, now=datetime.now(UTC))
    except Exception:
        # A lost acknowledgement must never trigger another write.
        result = "unconfirmed"
    print(result)
    return 0 if result in {"started", "stopped", "existing", "inactive"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
