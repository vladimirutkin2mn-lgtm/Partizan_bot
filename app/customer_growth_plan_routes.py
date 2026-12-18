"""Owner-scoped, non-authorizing planning preview and explicit version save."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.customer_account import (
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CustomerAccountAuthenticationError,
    customer_account_service,
)
from app.customer_funnel import CustomerProjectAccessError, CustomerProjectNotFoundError
from app.project_growth_plan_store import GrowthPlanConflictError, GrowthPlanVersionStore, fingerprint
from app.project_growth_planner import PlanningRequest, plan
from app.project_growth_progress import normalize_settled_progress
from app.project_growth_snapshot import ProjectGrowthSnapshot, ProjectGrowthSnapshotService
from app.runtime_store import RuntimeStateStore, get_runtime_store

router = APIRouter(tags=["customer-growth-plan"])
PREVIEW_TTL = timedelta(minutes=15)
NO_STORE = {"Cache-Control": "no-store"}

# Bound work and numeric precision at the public API, without changing the
# planner's exact arithmetic or establishing a production price or daily cap.
Amount = Annotated[str, Field(strict=True, pattern=r"^\d{1,9}(?:\.\d{1,6})?$")]
Days = Annotated[int, Field(strict=True, ge=1, le=366)]


class GrowthPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: Days = 30
    budget_usd: Amount | None = None
    target_customers: Annotated[int, Field(strict=True, ge=1, le=1_000_000_000)] | None = None
    max_cac_usd: Amount | None = None


class GrowthPlanSaveInput(GrowthPlanInput):
    snapshot_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    as_of: AwareDatetime
    expected_revision: Annotated[int, Field(strict=True, ge=0, lt=2**63 - 1)]
    idempotency_key: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


def _session_cookie(
    session_token: Annotated[str | None, Cookie(alias=CUSTOMER_ACCOUNT_SESSION_COOKIE)] = None,
) -> str | None:
    return session_token


def _conflict(reason: str, current_revision: int | None = None) -> HTTPException:
    detail = {"reason": reason}
    if current_revision is not None:
        detail["current_revision"] = current_revision
    return HTTPException(status_code=409, detail=detail, headers=NO_STORE)


def _owned_project(project_id: UUID, session_token: str | None) -> dict:
    try:
        return customer_account_service.read_project_for_session(
            session_token=session_token, project_id=project_id,
        )
    except CustomerAccountAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc), headers=NO_STORE) from exc
    except CustomerProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Customer project not found", headers=NO_STORE) from exc
    except CustomerProjectAccessError as exc:
        raise HTTPException(status_code=403, detail="This project does not belong to this account",
                            headers=NO_STORE) from exc


def _product_id(project: dict) -> UUID | None:
    if not project.get("product_id"):
        return None
    try:
        return UUID(str(project["product_id"]))
    except ValueError as exc:
        raise _conflict("product_required") from exc


def _json_value(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def _capture(store: RuntimeStateStore, project: dict, days: int, now: datetime) -> ProjectGrowthSnapshot:
    return ProjectGrowthSnapshotService(store).capture(project, days=days, now=now)


def _default_request(snapshot: ProjectGrowthSnapshot, days: int) -> GrowthPlanInput:
    # Stored legacy budgets may be out of public API bounds. Preserve the
    # observation separately and invite the owner to enter a valid scenario.
    fields = {"days": days}
    for key, value in (
        ("budget_usd", snapshot.configured_budget_usd),
        ("max_cac_usd", snapshot.configured_max_cac_usd),
    ):
        if value is None:
            continue
        candidate = format(value, "f")
        try:
            GrowthPlanInput(**{key: candidate})
        except ValueError:
            continue
        fields[key] = candidate
    return GrowthPlanInput(**fields)


def _input_fields(snapshot: ProjectGrowthSnapshot, request: GrowthPlanInput) -> dict:
    values = _json_value(snapshot.version_input())
    # The fingerprint binds product, goal/key, channels, all sanitized evidence,
    # capacity, wallet and the owner's scenario. No raw record or token is stored.
    return {"snapshot": values, "request": request.model_dump(mode="json")}


def _input_digest(snapshot: ProjectGrowthSnapshot, request: GrowthPlanInput) -> str:
    return fingerprint(_input_fields(snapshot, request))


def _issued_digest(inputs: str, as_of: datetime) -> str:
    return fingerprint({"inputs": inputs, "as_of": _json_value(as_of)})


def _calculate(snapshot: ProjectGrowthSnapshot, request: GrowthPlanInput) -> tuple[dict | None, list[str]]:
    diagnostics = list(snapshot.diagnostics)
    scenario = PlanningRequest(
        days=request.days, goal_event=snapshot.goal_event, budget_usd=request.budget_usd,
        target_customers=request.target_customers, max_cac_usd=request.max_cac_usd,
    )
    missing = [code for code in diagnostics if code in {
        "project_paused", "goal_selection_invalid", "configured_max_cac_invalid",
    }]
    if not snapshot.product_id or not snapshot.product_revision:
        missing.append("product_required")
    # A confirmed product's explicit CAC ceiling still binds when the caller
    # clears the field in the form or bypasses the form entirely.
    ceiling = snapshot.configured_max_cac_usd
    if ceiling is not None and (request.max_cac_usd is None or Decimal(request.max_cac_usd) > ceiling):
        missing.append("configured_max_cac_required")
    if not snapshot.goal_event or not snapshot.goal_revision:
        if (
            scenario.budget_only and ceiling is None
            and snapshot.goal_event is None and snapshot.goal_revision is None
        ):
            diagnostics = [code for code in diagnostics if code != "goal_selection_required"]
        else:
            missing.append("goal_required")
    if not snapshot.mechanism_supported:
        missing.append("mechanism_unsupported")
    if request.budget_usd is None and request.target_customers is None:
        missing.append("target_or_budget_required")
    if missing:
        return None, list(dict.fromkeys(diagnostics + missing))

    planning = snapshot.planning
    if snapshot.prior_placements and scenario.budget_usd is not None:
        # Same conservative estimate as P5. Settlement still requires original receipts.
        price = snapshot.planning.price_per_action_usd
        if price is None:
            return None, [*diagnostics, "price_required"]
        remaining = max(Decimal(0), Decimal(scenario.budget_usd) - Decimal(price) * snapshot.prior_placements)
        scenario = replace(scenario, budget_usd=remaining)
        diagnostics.append("prior_placements_reserved")
        if "managed_forecast_only" not in diagnostics and planning.profile_capacities is not None:
            # A fixed customer calendar is gross. The managed pool has already
            # removed occupied slots and targets when building its curves.
            planning = replace(planning, profile_capacities=tuple(
                max(0, count - snapshot.prior_placements) for count in planning.profile_capacities
            ))
    quote = plan(scenario, planning)
    if quote.selected is not None and quote.selected.spend_usd is not None:
        proposed = quote.selected.spend_usd
        if snapshot.wallet.spendable_usd is not None and proposed > snapshot.wallet.spendable_usd:
            diagnostics.append("wallet_spendable_shortfall")
        if (snapshot.wallet.launch_limit_remaining_usd is not None
                and proposed > snapshot.wallet.launch_limit_remaining_usd):
            diagnostics.append("wallet_launch_limit_shortfall")
    return _json_value(asdict(quote)), list(dict.fromkeys(diagnostics + list(quote.reasons)))


def _current_view(
    version: dict | None,
    *,
    snapshot: ProjectGrowthSnapshot,
    request: GrowthPlanInput,
    store: RuntimeStateStore,
    project: dict,
    now: datetime,
) -> dict | None:
    if version is None:
        return None
    payload = version["payload"]
    saved_request = GrowthPlanInput.model_validate(payload["request"])
    # A different period requires a fresh fact projection for the old period.
    old_period_snapshot = (
        snapshot if request.days == saved_request.days else _capture(store, project, saved_request.days, now)
    )
    inputs = _input_fields(old_period_snapshot, saved_request)
    normalize_settled_progress(store, version, old_period_snapshot, inputs["snapshot"], [])
    return {
        "id": version["id"], "revision": version["revision"],
        "saved_at": version["created_at"], "snapshot_hash": payload["snapshot_hash"],
        "goal_event": payload["goal_event"], "request": payload["request"], "quote": payload["quote"],
        "stale": payload["input_digest"] != fingerprint(inputs),
    }


def _preview(
    snapshot: ProjectGrowthSnapshot,
    request: GrowthPlanInput,
    *,
    version: dict | None,
    store: RuntimeStateStore,
    project: dict,
    now: datetime,
) -> dict:
    quote, diagnostics = _calculate(snapshot, request)
    expires_at = now + PREVIEW_TTL
    if snapshot.next_slot_at:
        expires_at = min(expires_at, datetime.fromisoformat(snapshot.next_slot_at))
    if snapshot.planning_evidence_valid_until is not None:
        expires_at = min(expires_at, datetime.fromisoformat(snapshot.planning_evidence_valid_until))
    return {
        "project_id": snapshot.project_id, "product_id": snapshot.product_id,
        "goal_event": snapshot.goal_event, "goal_revision": snapshot.goal_revision,
        "goal_selected_at": snapshot.goal_selected_at,
        "allowed_channels": list(snapshot.allowed_channels),
        "mechanism_supported": snapshot.mechanism_supported,
        "wallet": _json_value(asdict(snapshot.wallet)), "facts": _json_value(asdict(snapshot.facts)),
        "diagnostics": diagnostics, "request": request.model_dump(mode="json"), "quote": quote,
        "current_version": _current_view(
            version, snapshot=snapshot, request=request, store=store, project=project, now=now,
        ),
        "snapshot_hash": _issued_digest(_input_digest(snapshot, request), now),
        "as_of": _json_value(now), "expires_at": _json_value(expires_at),
        "can_save": quote is not None,
        "execution_authorized": False,
    }


def _current(store: RuntimeStateStore, project_id: UUID, product_id: UUID | None) -> dict | None:
    return GrowthPlanVersionStore(store).get_current(project_id, product_id) if product_id else None


@router.get("/customer/workspace/{project_id}/growth-plan")
def get_customer_growth_plan(
    project_id: UUID,
    response: Response,
    days: Annotated[int | None, Query(ge=1, le=366)] = None,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> dict:
    project = _owned_project(project_id, session_token)
    store = get_runtime_store()
    version = _current(store, project_id, _product_id(project))
    now = datetime.now(UTC)
    request = GrowthPlanInput.model_validate(version["payload"]["request"]) if version else None
    period = days if days is not None else request.days if request else 30
    snapshot = _capture(store, project, period, now)
    request = request.model_copy(update={"days": period}) if request else _default_request(snapshot, period)
    response.headers.update(NO_STORE)
    return _preview(snapshot, request, version=version, store=store, project=project, now=now)


@router.post("/customer/workspace/{project_id}/growth-plan/preview")
def preview_customer_growth_plan(
    project_id: UUID,
    payload: GrowthPlanInput,
    response: Response,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> dict:
    project = _owned_project(project_id, session_token)
    store = get_runtime_store()
    now = datetime.now(UTC)
    snapshot = _capture(store, project, payload.days, now)
    response.headers.update(NO_STORE)
    return _preview(
        snapshot, payload, version=_current(store, project_id, _product_id(project)),
        store=store, project=project, now=now,
    )


@router.post("/customer/workspace/{project_id}/growth-plans")
def save_customer_growth_plan(
    project_id: UUID,
    payload: GrowthPlanSaveInput,
    response: Response,
    session_token: Annotated[str | None, Depends(_session_cookie)] = None,
) -> dict:
    project = _owned_project(project_id, session_token)
    product_id = _product_id(project)
    if product_id is None:
        raise _conflict("product_required")
    store = get_runtime_store()
    versions = GrowthPlanVersionStore(store)
    request = GrowthPlanInput.model_validate(payload.model_dump(include=set(GrowthPlanInput.model_fields)))
    intent_hash = fingerprint(payload.model_dump(mode="json"))
    now = datetime.now(UTC)
    try:
        version = versions.find_idempotent(
            project_id, product_id, idempotency_key=payload.idempotency_key, request_hash=intent_hash,
        )
        if version is None:
            if not now - PREVIEW_TTL <= payload.as_of <= now:
                raise _conflict("preview_expired")
            snapshot = _capture(store, project, request.days, now)
            digest = _input_digest(snapshot, request)
            if _issued_digest(digest, payload.as_of) != payload.snapshot_hash:
                raise _conflict("snapshot_changed")
            quote, _ = _calculate(snapshot, request)
            if quote is None:
                raise _conflict("plan_requirements_missing")

            # Recheck access and the planning inputs immediately before committing
            # a historical version. This is not an execution permit, and subsequent
            # input changes mark it stale even after a successful version save.
            project = _owned_project(project_id, session_token)
            if _product_id(project) != product_id:
                raise _conflict("snapshot_changed")
            checked = _capture(store, project, request.days, now)
            if digest != _input_digest(checked, request):
                raise _conflict("snapshot_changed")
            version = versions.save(
                project_id, product_id, expected_revision=payload.expected_revision,
                idempotency_key=payload.idempotency_key, request_hash=intent_hash,
                payload={
                    **_input_fields(snapshot, request),
                    "snapshot_hash": payload.snapshot_hash, "input_digest": digest,
                    "quote": quote, "goal_event": snapshot.goal_event,
                },
                now=now,
            )
    except GrowthPlanConflictError as exc:
        raise _conflict(exc.reason, exc.current_revision) from exc

    # A retry resolves the original immutable version even if its inputs have
    # changed. The surrounding fresh preview explicitly marks it stale.
    project = _owned_project(project_id, session_token)
    if _product_id(project) != product_id:
        raise _conflict("snapshot_changed")
    now = datetime.now(UTC)
    snapshot = _capture(store, project, request.days, now)
    response.headers.update(NO_STORE)
    return _preview(snapshot, request, version=version, store=store, project=project, now=now)
