"""First-party redirects and bot-reported starts from paid Meta placements."""

from datetime import date, datetime

from pydantic import BaseModel

from app.customer_results_connection import bot_start_selection
from app.customer_telegram_activity import timestamp
from app.telegram_results_links import telegram_tracking_bot_username
from app.workspace_measurement import observed_acquisition_event


class MetaBotPeriod(BaseModel):
    link_visits: int
    confirmed_bot_starts: int | None


def _username(url):
    try:
        return telegram_tracking_bot_username(str(url or ""))
    except ValueError:
        return None


def _paid_bot_destinations(project_id, experiments, actions) -> dict[str, str]:
    destinations = {}
    for experiment_id, experiment in experiments.items():
        action = actions.get(str(experiment.get("action_id")))
        if not action or action.get("experiment_id") != experiment_id:
            continue
        if action.get("platform") != "INSTAGRAM" or action.get("action_type") != "PAID_CAMPAIGN":
            continue
        metadata = action.get("operational_metadata") or {}
        preview = metadata.get("meta_preview")
        if preview is not None and (not isinstance(preview, dict) or preview.get("project_id") != project_id):
            continue
        bot = _username(metadata.get("destination_url"))
        if bot and experiment.get("status") in {"RUNNING", "FINISHED"}:
            destinations[experiment_id] = bot

    return destinations


def meta_bot_periods(store, project, experiments, actions, events, now, starts):
    destinations = _paid_bot_destinations(str(project["id"]), experiments, actions)
    bot_destinations = set(destinations.values())
    if project.get("meta_ad_preview_enabled"):
        destination = _username(project.get("reference_url") or project.get("product_link"))
        if not destination:
            from app.meta_ad_preview import meta_ad_destination

            destination = _username(meta_ad_destination(project))
        if destination:
            bot_destinations.add(destination)
    if not bot_destinations:
        return {}

    selected, active_key, tested = bot_start_selection(store, project)
    bot = _username((selected or {}).get("bot_url"))
    if bot not in bot_destinations:
        selected, active_key, tested = None, None, False

    visits = []
    first_starts = {}
    connected = tested
    for row in events:
        experiment_id = str(row.get("experiment_id"))
        experiment = experiments.get(experiment_id)
        kind = row.get("event_type")
        if kind not in {"VISIT", "BOT_START"} or not experiment:
            continue
        if experiment.get("status") not in {"RUNNING", "FINISHED"}:
            continue
        if not observed_acquisition_event(row):
            continue
        occurred = timestamp(row.get("occurred_at"))
        if not occurred or occurred > now:
            continue
        if kind == "VISIT":
            if experiment_id in destinations and row.get("partizan_redirect_visit") is True:
                visits.append(occurred)
            continue
        if (not selected or row.get("results_revision") != selected["revision"]
                or not row.get("results_key_at")):
            continue
        if active_key and row["results_key_at"] == active_key:
            connected = True
        if destinations.get(experiment_id) != bot or row.get("results_source") != "INSTAGRAM":
            continue
        identity = (experiment_id, row.get("actor_id") or row.get("event_id"))
        if identity[1] and (identity not in first_starts or occurred < first_starts[identity]):
            first_starts[identity] = occurred
    return {
        days: _period(start, visits, first_starts.values(), connected)
        for days, start in starts.items()
    }


def _period(start: date, visits: list[datetime], starts, connected: bool) -> MetaBotPeriod:
    count = sum(event.date() >= start for event in starts)
    return MetaBotPeriod(
        link_visits=sum(event.date() >= start for event in visits),
        confirmed_bot_starts=count if connected or count else None,
    )
