"""Read-only, project-scoped website conversion reports via delegated OAuth."""

import base64
import hashlib
import json
import re
import secrets
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode
from uuid import UUID, uuid4

import httpx
from cryptography.fernet import Fernet
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.config import get_settings
from app.customer_account_routes import _project_access, _session_cookie
from app.customer_funnel import customer_funnel_service
from app.distribution_execution_service import distribution_execution_service
from app.distribution_play_service import distribution_play_service
from app.distribution_types import DistributionPlatform
from app.provider_secret_store import (
    RESULTS_ANALYTICS_SECRET_PREFIX,
    ProviderSecretConfigurationError,
    ProviderSecretStore,
)
from app.runtime_store import get_runtime_store

router = APIRouter(tags=["customer-results"])
BASE = "/customer/workspace/{project_id}/results-connection/analytics"
NAMESPACE = "customer_results_website_analytics"
Provider = Literal["ga4", "metrica"]
Session = Annotated[str | None, Depends(_session_cookie)]
AUTH_URLS = {
    "ga4": "https://accounts.google.com/o/oauth2/v2/auth",
    "metrica": "https://oauth.yandex.com/authorize",
}
TOKEN_URLS = {"ga4": "https://oauth2.googleapis.com/token", "metrica": "https://oauth.yandex.com/token"}
SCOPES = {"ga4": "https://www.googleapis.com/auth/analytics.readonly", "metrica": "metrika:read"}


class Authorization(BaseModel):
    provider: Provider


class Selection(BaseModel):
    property_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    goal: str = Field(min_length=1, max_length=40)


def _credentials(provider: Provider):
    settings = get_settings()
    if provider == "ga4":
        return settings.results_ga4_client_id, settings.results_ga4_client_secret
    return settings.results_metrica_client_id, settings.results_metrica_client_secret


def _available():
    settings = get_settings()
    if not settings.provider_secret_encryption_key or not (
        settings.partizan_public_base_url or ""
    ).startswith("https://"):
        return []
    try:
        Fernet(settings.provider_secret_encryption_key.get_secret_value())
    except (ValueError, TypeError):
        return []
    return [provider for provider in SCOPES if all(_credentials(provider))]


def _callback(provider: Provider):
    return f"{get_settings().partizan_public_base_url}/customer/results-analytics/oauth/{provider}/callback"


def _row(project_id: UUID):
    return get_runtime_store().get(NAMESPACE, str(project_id)) or {}


def _save(project_id: UUID, old: dict, new: dict):
    store = get_runtime_store()
    key = str(project_id)
    ok = store.compare_and_swap(NAMESPACE, key, old, new) if old else store.put_if_absent(NAMESPACE, key, new)
    if not ok:
        raise HTTPException(409, "Settings changed. Reload the page and try again.")


def _view(row: dict):
    return {
        "available_providers": _available(),
        "provider": row.get("provider"),
        "authorized": bool(row.get("token_ref")),
        "property_id": row.get("property_id"),
        "goal": row.get("goal"),
        "report": row.get("report"),
    }


def _api(method: str, url: str, **kwargs):
    try:
        response = httpx.request(method, url, timeout=12, **kwargs)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid response shape")
        return payload
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {400, 401, 403, 404}:
            raise HTTPException(
                422, "Check the account's reporting access, property ID and selected goal."
            ) from exc
        raise HTTPException(502, "The analytics service is temporarily unavailable.") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise HTTPException(502, "The analytics service is temporarily unavailable.") from exc


def _token(provider: Provider, grant: dict, previous_refresh: str | None = None):
    if provider not in _available():
        raise HTTPException(503, "Authorization for this service is temporarily unavailable.")
    client_id, secret = _credentials(provider)
    result = _api(
        "POST",
        TOKEN_URLS[provider],
        data={
            **grant,
            "client_id": client_id,
            "client_secret": secret.get_secret_value(),
        },
    )
    if not result.get("access_token") or (
        result.get("scope") and SCOPES[provider] not in result["scope"].split()
    ):
        raise HTTPException(422, "The analytics service did not grant reporting access.")
    return {
        "access_token": result["access_token"],
        "refresh_token": result.get("refresh_token") or previous_refresh,
        "expires_at": time.time() + int(result.get("expires_in", 3600)),
    }


def _save_token(project_id: UUID, old: dict, new: dict, tokens: dict):
    vault = ProviderSecretStore()
    ref = vault.create_reference(prefix=RESULTS_ANALYTICS_SECRET_PREFIX)
    vault.put(ref, json.dumps(tokens))
    updated = {**new, "token_ref": ref}
    try:
        _save(project_id, old, updated)
    except HTTPException:
        vault.delete(ref)
        raise
    if old.get("token_ref"):
        vault.delete(old["token_ref"])
    return updated


def _access_token(project_id: UUID, row: dict):
    if not row.get("token_ref"):
        raise HTTPException(409, "Connect your analytics account first.")
    try:
        raw = ProviderSecretStore().get(row["token_ref"])
    except ProviderSecretConfigurationError as exc:
        raise HTTPException(503, "Reporting credentials are temporarily unavailable.") from exc
    if not raw:
        raise HTTPException(409, "Reload the page and reconnect your analytics account.")
    tokens = json.loads(raw)
    if tokens["expires_at"] <= time.time() + 60:
        refresh = tokens.get("refresh_token")
        if not refresh:
            raise HTTPException(409, "Reconnect your analytics account to renew access.")
        if row.get("refresh_busy_until", 0) > time.time():
            raise HTTPException(409, "Reporting access is being renewed. Try again in a few seconds.")
        claimed = {**row, "refresh_busy_until": time.time() + 45}
        _save(project_id, row, claimed)
        try:
            tokens = _token(
                row["provider"], {"grant_type": "refresh_token", "refresh_token": refresh}, refresh
            )
        except HTTPException:
            _save(project_id, claimed, row)
            raise
        row = _save_token(project_id, claimed, {**row, "refresh_busy_until": 0}, tokens)
    return row, tokens["access_token"]


@router.get(BASE)
def analytics_status(project_id: UUID, session_token: Session = None):
    _project_access(session_token, project_id)
    return _view(_row(project_id))


@router.post(BASE + "/authorize")
def analytics_authorize(project_id: UUID, body: Authorization, session_token: Session = None):
    account, _ = _project_access(session_token, project_id)
    provider = body.provider
    if provider not in _available():
        raise HTTPException(503, "Authorization for this service is temporarily unavailable.")
    state = f"{project_id}.{secrets.token_urlsafe(24)}"
    verifier = secrets.token_urlsafe(48)
    old = _row(project_id)
    if old.get("refresh_busy_until", 0) > time.time():
        raise HTTPException(409, "Reporting access is being renewed. Try again in a few seconds.")
    _save(
        project_id,
        old,
        {
            **old,
            "pending": {
                "state": state,
                "verifier": verifier,
                "provider": provider,
                "account": str(account.account_id),
                "expires": time.time() + 600,
            },
        },
    )
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {
        "client_id": _credentials(provider)[0],
        "redirect_uri": _callback(provider),
        "response_type": "code",
        "state": state,
        "scope": SCOPES[provider],
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if provider == "ga4":
        params.update(access_type="offline", prompt="consent")
    else:
        params["force_confirm"] = "yes"
    return {"authorization_url": AUTH_URLS[provider] + "?" + urlencode(params)}


@router.get("/customer/results-analytics/oauth/{provider}/callback")
def analytics_callback(
    provider: Provider, state: str, session_token: Session = None, code: str | None = None
):
    try:
        project_id = UUID(state.split(".", 1)[0])
    except ValueError as exc:
        raise HTTPException(400, "Invalid authorization link.") from exc
    account, _ = _project_access(session_token, project_id)
    row = _row(project_id)
    pending = row.get("pending") or {}
    if not (
        state.isascii()
        and secrets.compare_digest(pending.get("state", ""), state)
        and pending.get("provider") == provider
        and pending["expires"] > time.time()
        and pending["account"] == str(account.account_id)
    ):
        raise HTTPException(400, "This link is invalid or expired. Start the connection again.")
    if row.get("refresh_busy_until", 0) > time.time():
        raise HTTPException(409, "Reporting access is being renewed. Retry this page in a few seconds.")
    # Claim the one-time callback before exchanging the code, including declined requests.
    claimed = {**row, "pending": None}
    _save(project_id, row, claimed)
    query = {"project": str(project_id)}
    if code:
        try:
            tokens = _token(
                provider,
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": _callback(provider),
                    "code_verifier": pending["verifier"],
                },
            )
            _save_token(project_id, claimed, {"provider": provider}, tokens)
        except HTTPException:
            query["results_analytics"] = "failed"
    else:
        query["results_analytics"] = "declined"
    return RedirectResponse(
        f"/workspace?{urlencode(query)}#/results/connect",
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _ga_report(token: str, prop: str, goal: str, campaign: str, start: str, end: str, *, selecting: bool):
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
    headers = {"Authorization": f"Bearer {token}"}
    fields = {"sessionManualSource": "partizan", "sessionManualCampaignName": campaign, "eventName": goal}
    expressions = [
        {
            "filter": {
                "fieldName": field,
                "stringFilter": {"matchType": "EXACT", "value": value, "caseSensitive": True},
            }
        }
        for field, value in fields.items()
    ]
    data = _api(
        "POST",
        url,
        headers=headers,
        json={
            "dateRanges": [{"startDate": start, "endDate": end}],
            "metrics": [{"name": "eventCount"}],
            "dimensions": [{"name": "sessionManualAdContent"}, {"name": "sessionManualMedium"}],
            "dimensionFilter": {"andGroup": {"expressions": expressions}},
            "limit": 100000,
        },
    )
    if not data.get("metricHeaders") or not data.get("dimensionHeaders"):
        raise HTTPException(502, "The provider returned an incomplete report.")
    rows = data.get("rows", [])
    if len(rows) < int(data.get("rowCount", 0)):
        raise HTTPException(502, "The provider returned a partial report.")
    if selecting and not rows:
        # A misspelled event also yields a successful empty report. Check only for its
        # existence across the property. Never persist data from non-Partizan sessions.
        existing = _api(
            "POST",
            url,
            headers=headers,
            json={
                "dateRanges": [{"startDate": "89daysAgo", "endDate": "today"}],
                "dimensions": [{"name": "eventName"}],
                "metrics": [{"name": "eventCount"}],
                "dimensionFilter": {
                    "filter": {
                        "fieldName": "eventName",
                        "stringFilter": {
                            "matchType": "EXACT",
                            "value": goal,
                            "caseSensitive": True,
                        },
                    }
                },
                "limit": 1,
            },
        )
        if not existing.get("rows"):
            raise HTTPException(
                422,
                "GA4 has no record of this event in the last 90 days. Check its name or trigger it on your "
                "site and try again after it appears in GA4.",
            )
    return [
        (
            r["dimensionValues"][0].get("value"),
            r["dimensionValues"][1].get("value"),
            int(r["metricValues"][0]["value"]),
        )
        for r in rows
    ]


def _metrica_report(token: str, prop: str, goal: str, campaign: str, start: str, end: str):
    data = _api(
        "GET",
        "https://api-metrika.yandex.net/stat/v1/data",
        headers={"Authorization": f"OAuth {token}"},
        params={
            "ids": prop,
            "date1": start,
            "date2": end,
            "dimensions": "ym:s:lastUTMContent,ym:s:lastUTMMedium",
            "include_undefined": "true",
            "metrics": f"ym:s:goal{goal}reaches",
            "filters": f"ym:s:lastUTMSource=='partizan' AND ym:s:lastUTMCampaign=='{campaign}'",
            "limit": 100000,
            "accuracy": "full",
        },
    )
    if not isinstance(data.get("data"), list):
        raise HTTPException(502, "The provider returned an incomplete report.")
    rows = data["data"]
    if len(rows) < data.get("total_rows", 0):
        raise HTTPException(502, "The provider returned a partial report.")
    return [
        ((r["dimensions"][0] or {}).get("name"), (r["dimensions"][1] or {}).get("name"), int(r["metrics"][0]))
        for r in rows
    ]


def _channel_counts(product_id: UUID, rows: list) -> Counter:
    # Manually generated placement links use a channel as their UTM medium. The
    # distribution engine puts the tactic in medium and the project play ID in content.
    channels = {platform.value.lower() for platform in DistributionPlatform} | {"meta", "other"}
    by_channel = Counter()
    unresolved = Counter()
    for content, medium, count in rows:
        label = (medium or "").lower()
        if label in channels:
            by_channel[label] += count
        else:
            try:
                play_id = UUID(content or "")
            except ValueError:
                by_channel["unknown"] += count
            else:
                unresolved[play_id] += count
    if not unresolved:
        return by_channel

    try:
        plays = distribution_play_service.get(product_id).plays
    except KeyError:
        plays = []
    for play in plays:
        if play.product_id == product_id and play.id in unresolved:
            by_channel[play.platform.value.lower()] += unresolved.pop(play.id)

    if unresolved:
        # Discovery can replace the play list. Historical project experiments retain
        # their exact play-to-action link, and the saved action retains its platform.
        for experiment in distribution_execution_service.list_experiments(product_id):
            if experiment.product_id != product_id or experiment.distribution_play_id not in unresolved:
                continue
            try:
                action = distribution_execution_service.get_action(experiment.action_id)
            except KeyError:
                continue
            if action.experiment_id == experiment.id:
                by_channel[action.platform.value.lower()] += unresolved.pop(experiment.distribution_play_id)
        if unresolved:
            by_channel["unknown"] += sum(unresolved.values())
    return by_channel


def _report(project_id: UUID, session_token: str | None, selection: Selection | None):
    _, customer_token = _project_access(session_token, project_id)
    project = customer_funnel_service.get_project_payload(project_id, customer_token)
    if not project.get("product_id"):
        raise HTTPException(409, "Finish creating your product to see its campaign reports.")
    campaign = str(UUID(str(project["product_id"])))
    row = _row(project_id)
    selecting = selection is not None
    if selection is None:
        if not row.get("property_id"):
            raise HTTPException(409, "Select a goal first.")
        selection = Selection(property_id=row["property_id"], goal=row["goal"])
    row, token = _access_token(project_id, row)
    goal = selection.goal
    now = datetime.now(UTC)
    start, end = (now.date() - timedelta(days=29)).isoformat(), now.date().isoformat()
    if row["provider"] == "ga4":
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", goal):
            raise HTTPException(422, "Enter a valid GA4 event name.")
        counts = _ga_report(token, selection.property_id, goal, campaign, start, end, selecting=selecting)
    else:
        if not re.fullmatch(r"[1-9][0-9]{0,19}", goal):
            raise HTTPException(422, "Enter the numeric ID of your Metrica goal.")
        if selecting:
            _api(
                "GET",
                f"https://api-metrika.yandex.net/management/v1/counter/{selection.property_id}/goal/{goal}",
                headers={"Authorization": f"OAuth {token}"},
            )
        counts = _metrica_report(token, selection.property_id, goal, campaign, start, end)
    channels = _channel_counts(UUID(campaign), counts)
    report = {
        "start_date": start,
        "end_date": end,
        "received_at": datetime.now(UTC).isoformat(),
        "total": sum(channels.values()),
        "by_source": [{"source": source, "count": count} for source, count in channels.most_common()],
    }
    updated = {**row, **selection.model_dump(), "report": report}
    _save(project_id, row, updated)
    return _view(updated)


@router.put(BASE)
def analytics_connect(project_id: UUID, body: Selection, session_token: Session = None):
    return _report(project_id, session_token, body)


@router.post(BASE + "/refresh")
def analytics_refresh(project_id: UUID, session_token: Session = None):
    return _report(project_id, session_token, None)


@router.delete(BASE)
def analytics_disconnect(project_id: UUID, session_token: Session = None):
    _project_access(session_token, project_id)
    row = _row(project_id)
    # A revision prevents an in-flight callback or refresh from resurrecting credentials.
    _save(project_id, row, {"revision": uuid4().hex})
    if row.get("token_ref"):
        ProviderSecretStore().delete(row["token_ref"])
    return _view({})
