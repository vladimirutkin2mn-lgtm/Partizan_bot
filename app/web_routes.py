import hashlib
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from app.config import Settings, get_settings
from app.tracking_routes import router as tracking_router

_WEB_DIR = Path(__file__).resolve().parent / "web"
_OPERATOR_AUTH_SCRIPT = '<script src="/app/assets/operator-auth.v1.js" defer></script>'
_ASSETS = {
    "partizan.v1.css": "text/css; charset=utf-8",
    "partizan.v1.js": "text/javascript; charset=utf-8",
    "operator-auth.v1.css": "text/css; charset=utf-8",
    "account-pool.v1.css": "text/css; charset=utf-8",
    "account-pool.v1.js": "text/javascript; charset=utf-8",
    "operator-auth.v1.js": "text/javascript; charset=utf-8",
    "execution.v1.css": "text/css; charset=utf-8",
    "execution.v1.js": "text/javascript; charset=utf-8",
    "execution.v2.js": "text/javascript; charset=utf-8",
    "paid-control.v1.css": "text/css; charset=utf-8",
    "paid-control.v1.js": "text/javascript; charset=utf-8",
    "results.v1.css": "text/css; charset=utf-8",
    "results.v1.js": "text/javascript; charset=utf-8",
    "integration.v1.css": "text/css; charset=utf-8",
    "integration.v1.js": "text/javascript; charset=utf-8",
    "integration-status.v1.css": "text/css; charset=utf-8",
    "integration-status.v1.js": "text/javascript; charset=utf-8",
    "integration-guide.v1.css": "text/css; charset=utf-8",
    "integration-guide.v1.js": "text/javascript; charset=utf-8",
    "autonomy.v1.css": "text/css; charset=utf-8",
    "autonomy.v1.js": "text/javascript; charset=utf-8",
    "creative.v1.css": "text/css; charset=utf-8",
    "creative.v1.js": "text/javascript; charset=utf-8",
    "publishing.v1.css": "text/css; charset=utf-8",
    "publishing.v1.js": "text/javascript; charset=utf-8",
    "outreach.v1.css": "text/css; charset=utf-8",
    "outreach.v1.js": "text/javascript; charset=utf-8",
    "outreach-autosend.v1.css": "text/css; charset=utf-8",
    "outreach-autosend.v1.js": "text/javascript; charset=utf-8",
}
_LANDING_ASSETS = {
    "customer.v5.css": "text/css; charset=utf-8",
    "inter-400.0819d0b7e9.woff": "font/woff",
    "inter-700.5dc4d4f207.woff": "font/woff",
    "manrope-700.7e9967c034.woff": "font/woff",
    "summit.86cbf1fff8.svg": "image/svg+xml",
    "design.v1.css": "text/css; charset=utf-8",
    "design.native.v1.css": "text/css; charset=utf-8",
    "landing.v1.css": "text/css; charset=utf-8",
    "landing.account.v1.css": "text/css; charset=utf-8",
    "legal.v1.css": "text/css; charset=utf-8",
    "landing.v1.js": "text/javascript; charset=utf-8",
}
_LEGAL_PAGES = {
    "/privacy": "privacy.v1.html",
    "/terms": "terms.v1.html",
    "/security": "security.v1.html",
    "/contact": "contact.v1.html",
}


def _content_revision(*paths: str) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.encode("utf-8"))
        digest.update((_WEB_DIR / path).read_bytes())
    return digest.hexdigest()[:12]


def _release_headers(settings: Settings, *, revision_name: str, revision: str) -> dict[str, str]:
    return {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "Surrogate-Control": "no-store",
        "X-Partizan-Release-SHA": settings.partizan_release_sha,
        revision_name: revision,
    }


_START_ASSETS = {
    "customer.v5.css": "text/css; charset=utf-8",
    "design.v1.css": "text/css; charset=utf-8",
    "design.native.v1.css": "text/css; charset=utf-8",
    "start.design.v1.js": "text/javascript; charset=utf-8",
    "start.v1.css": "text/css; charset=utf-8",
    "start.autopilot.v1.css": "text/css; charset=utf-8",
    "start.v2.css": "text/css; charset=utf-8",
    "start.v2.js": "text/javascript; charset=utf-8",
    "start.channels.v1.js": "text/javascript; charset=utf-8",
    "goal-dropdown.v1.css": "text/css; charset=utf-8",
    "goal-dropdown.v1.js": "text/javascript; charset=utf-8",
    "customer-account.v1.css": "text/css; charset=utf-8",
}

_START_ASSET_REVISION = _content_revision("start.v2.html", *_START_ASSETS)
_CUSTOMER_WORKSPACE_ASSETS = {
    "customer.v5.css": "text/css; charset=utf-8",
    "workspace.locale.v1.js": "text/javascript; charset=utf-8",
    "workspace.locale.v1.css": "text/css; charset=utf-8",
    "workspace.spending-limit.v4.js": "text/javascript; charset=utf-8",
    "workspace.first-launch.v4.js": "text/javascript; charset=utf-8",
    "workspace.first-launch.v4.css": "text/css; charset=utf-8",
    "design.v1.css": "text/css; charset=utf-8",
    "design.native.v1.css": "text/css; charset=utf-8",
    "workspace.design.v1.js": "text/javascript; charset=utf-8",
    "workspace.meta-ad-preview.v1.js": "text/javascript; charset=utf-8",
    "workspace.publication-rating.v1.js": "text/javascript; charset=utf-8",
    "workspace.performance.v1.js": "text/javascript; charset=utf-8",
    "workspace.results-connection.v1.js": "text/javascript; charset=utf-8",
    "workspace.results-connectors.v1.js": "text/javascript; charset=utf-8",
    "workspace.results-connection.v1.css": "text/css; charset=utf-8",
    "workspace.acquisition.v3.js": "text/javascript; charset=utf-8",
    "workspace.audience-audit.v1.js": "text/javascript; charset=utf-8",
    "workspace.audience-audit.v1.css": "text/css; charset=utf-8",
    "workspace.growth-plan.v1.js": "text/javascript; charset=utf-8",
    "workspace.growth-plan.v1.css": "text/css; charset=utf-8",
    "workspace.telegram-pool.v1.js": "text/javascript; charset=utf-8",
    "workspace.telegram-stories.v1.js": "text/javascript; charset=utf-8",
    "workspace.telegram-pool.v1.css": "text/css; charset=utf-8",
    "workspace.tasks.v1.css": "text/css; charset=utf-8",
    "workspace.v1.css": "text/css; charset=utf-8",
    "workspace.v1.js": "text/javascript; charset=utf-8",
    "workspace.live-opportunities.v1.js": "text/javascript; charset=utf-8",
    "workspace.meta-oauth-errors.v1.js": "text/javascript; charset=utf-8",
    "workspace.channels.v1.css": "text/css; charset=utf-8",
    "workspace.channels.v1.js": "text/javascript; charset=utf-8",
    "workspace.projects.v1.css": "text/css; charset=utf-8",
    "workspace.projects.v1.js": "text/javascript; charset=utf-8",
    "workspace.experiments.v1.css": "text/css; charset=utf-8",
    "workspace.experiments.v1.js": "text/javascript; charset=utf-8",
    "workspace.learning.v1.js": "text/javascript; charset=utf-8",
    "workspace.execution-request.v1.js": "text/javascript; charset=utf-8",
    "workspace.jit-funding.v1.js": "text/javascript; charset=utf-8",
}
_WORKSPACE_STYLESHEET_MARKER = '<link rel="stylesheet" href="/workspace/assets/workspace.v1.css">'
_WORKSPACE_CHANNEL_STYLESHEET = (
    '<link rel="stylesheet" href="/workspace/assets/workspace.channels.v1.css">'
)
_WORKSPACE_PROJECT_STYLESHEET = (
    '<link rel="stylesheet" href="/workspace/assets/workspace.projects.v1.css">'
)
_WORKSPACE_EXPERIMENT_STYLESHEET = (
    '<link rel="stylesheet" href="/workspace/assets/workspace.experiments.v1.css">'
)
_WORKSPACE_SCRIPT_MARKER = '<script src="/workspace/assets/workspace.v1.js" defer></script>'
_WORKSPACE_LIVE_OPPORTUNITIES_SCRIPT = (
    '<script src="/workspace/assets/workspace.live-opportunities.v1.js" defer></script>'
)
_WORKSPACE_META_OAUTH_ERROR_SCRIPT = (
    '<script src="/workspace/assets/workspace.meta-oauth-errors.v1.js" defer></script>'
)
_WORKSPACE_CHANNEL_SCRIPT = (
    '<script src="/workspace/assets/workspace.channels.v1.js" defer></script>'
)
_WORKSPACE_PROJECT_SCRIPT = (
    '<script src="/workspace/assets/workspace.projects.v1.js" defer></script>'
)
_WORKSPACE_EXPERIMENT_SCRIPT = (
    '<script src="/workspace/assets/workspace.experiments.v1.js" defer></script>'
)
_WORKSPACE_LEARNING_SCRIPT = (
    '<script src="/workspace/assets/workspace.learning.v1.js" defer></script>'
)
_WORKSPACE_EXECUTION_REQUEST_SCRIPT = (
    '<script src="/workspace/assets/workspace.execution-request.v1.js" defer></script>'
)
_WORKSPACE_JIT_FUNDING_SCRIPT = (
    '<script src="/workspace/assets/workspace.jit-funding.v1.js" defer></script>'
)


_CUSTOMER_WORKSPACE_ASSET_REVISION = _content_revision(
    "workspace.v1.html",
    *_CUSTOMER_WORKSPACE_ASSETS,
)
_LANDING_ASSET_REVISION = _content_revision(
    "customer.v5.css",
    "landing.v1.html",
    "landing.v1.css",
    "landing.account.v1.css",
    "landing.v1.js",
)
_LEGAL_ASSET_REVISION = _content_revision(
    "legal.v1.css",
    "design.v1.css",
    "design.native.v1.css",
    *_LEGAL_PAGES.values(),
)
_APP_ASSET_REVISION = _content_revision("index.v2.html", *_ASSETS)
_LANDING_STYLESHEET_MARKER = '<link rel="stylesheet" href="/site/assets/landing.v1.css">'
_LANDING_SCRIPT_MARKER = '<script src="/site/assets/landing.v1.js" defer></script>'
_LANDING_ACCOUNT_STYLESHEET = (
    '<link rel="stylesheet" href="/site/assets/landing.account.v1.css">'
)
_LANDING_ACCOUNT_MARKER = 'id="nav-account-link"'

router = APIRouter(tags=["web"])
router.include_router(tracking_router)


@router.get("/", include_in_schema=False)
async def marketing_site(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    html = (_WEB_DIR / "landing.v1.html").read_text(encoding="utf-8")
    if (
        _LANDING_STYLESHEET_MARKER not in html
        or _LANDING_SCRIPT_MARKER not in html
        or _LANDING_ACCOUNT_MARKER not in html
    ):
        raise HTTPException(status_code=500, detail="Marketing navigation marker missing")
    landing_stylesheet = _LANDING_STYLESHEET_MARKER.replace(
        "/site/assets/landing.v1.css",
        f"/site/assets/landing.v1.css?v={_LANDING_ASSET_REVISION}",
    )
    account_stylesheet = _LANDING_ACCOUNT_STYLESHEET.replace(
        "/site/assets/landing.account.v1.css",
        f"/site/assets/landing.account.v1.css?v={_LANDING_ASSET_REVISION}",
    )
    landing_script = _LANDING_SCRIPT_MARKER.replace(
        "/site/assets/landing.v1.js",
        f"/site/assets/landing.v1.js?v={_LANDING_ASSET_REVISION}",
    )
    html = html.replace(
        _LANDING_STYLESHEET_MARKER,
        f"{landing_stylesheet}\n  {account_stylesheet}",
        1,
    )
    html = html.replace(_LANDING_SCRIPT_MARKER, landing_script, 1)
    html = html.replace(
        "/site/assets/customer.v5.css",
        f"/site/assets/customer.v5.css?v={_LANDING_ASSET_REVISION}",
    )
    html = html.replace(
        'href="/start"',
        f'href="/start?release={_START_ASSET_REVISION}"',
    )
    html = html.replace(
        'href="/start?mode=describe"',
        f'href="/start?release={_START_ASSET_REVISION}&amp;mode=describe"',
    )
    return HTMLResponse(
        html,
        media_type="text/html; charset=utf-8",
        headers=_release_headers(
            settings,
            revision_name="X-Partizan-Marketing-Revision",
            revision=_LANDING_ASSET_REVISION,
        ),
    )


@router.get("/site/assets/{asset_name}", include_in_schema=False)
async def marketing_asset(asset_name: str) -> FileResponse:
    media_type = _LANDING_ASSETS.get(asset_name)
    if media_type is None:
        raise HTTPException(status_code=404, detail="Marketing asset not found")
    return FileResponse(_WEB_DIR / asset_name, media_type=media_type)


def _legal_page(filename: str, settings: Settings) -> HTMLResponse:
    html = (_WEB_DIR / filename).read_text(encoding="utf-8")
    for asset in ("legal.v1.css", "design.v1.css", "design.native.v1.css"):
        html = html.replace(
            f"/site/assets/{asset}",
            f"/site/assets/{asset}?v={_LEGAL_ASSET_REVISION}",
        )
    return HTMLResponse(
        html,
        media_type="text/html; charset=utf-8",
        headers=_release_headers(
            settings,
            revision_name="X-Partizan-Legal-Revision",
            revision=_LEGAL_ASSET_REVISION,
        ),
    )


@router.get("/privacy", include_in_schema=False)
async def privacy_page(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    return _legal_page(_LEGAL_PAGES["/privacy"], settings)


@router.get("/terms", include_in_schema=False)
async def terms_page(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    return _legal_page(_LEGAL_PAGES["/terms"], settings)


@router.get("/security", include_in_schema=False)
async def security_page(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    return _legal_page(_LEGAL_PAGES["/security"], settings)


@router.get("/contact", include_in_schema=False)
async def contact_page(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    return _legal_page(_LEGAL_PAGES["/contact"], settings)


@router.get("/start", include_in_schema=False)
async def customer_start(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    html = (_WEB_DIR / "start.v2.html").read_text(encoding="utf-8")
    for asset_name in _START_ASSETS:
        asset_url = f"/start/assets/{asset_name}"
        if asset_url in html:
            html = html.replace(
                asset_url,
                f"{asset_url}?v={_START_ASSET_REVISION}",
            )
    return HTMLResponse(
        html,
        media_type="text/html; charset=utf-8",
        headers=_release_headers(
            settings,
            revision_name="X-Partizan-Onboarding-Revision",
            revision=_START_ASSET_REVISION,
        ),
    )


@router.get("/start/assets/{asset_name}", include_in_schema=False)
async def customer_start_asset(asset_name: str) -> FileResponse:
    media_type = _START_ASSETS.get(asset_name)
    if media_type is None:
        raise HTTPException(status_code=404, detail="Customer onboarding asset not found")
    return FileResponse(
        _WEB_DIR / asset_name,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.get("/workspace", include_in_schema=False)
async def customer_workspace(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    html = (_WEB_DIR / "workspace.v1.html").read_text(encoding="utf-8")
    if _WORKSPACE_STYLESHEET_MARKER not in html or _WORKSPACE_SCRIPT_MARKER not in html:
        raise HTTPException(status_code=500, detail="Customer workspace enhancement marker missing")
    html = html.replace(
        _WORKSPACE_STYLESHEET_MARKER,
        (
            f"{_WORKSPACE_STYLESHEET_MARKER}\n  {_WORKSPACE_CHANNEL_STYLESHEET}"
            f"\n  {_WORKSPACE_PROJECT_STYLESHEET}"
            f"\n  {_WORKSPACE_EXPERIMENT_STYLESHEET}"
        ),
        1,
    )
    html = html.replace(
        _WORKSPACE_SCRIPT_MARKER,
        (
            f"{_WORKSPACE_SCRIPT_MARKER}\n  {_WORKSPACE_LIVE_OPPORTUNITIES_SCRIPT}"
            f"\n  {_WORKSPACE_META_OAUTH_ERROR_SCRIPT}"
            f"\n  {_WORKSPACE_CHANNEL_SCRIPT}"
            f"\n  {_WORKSPACE_PROJECT_SCRIPT}"
            f"\n  {_WORKSPACE_EXPERIMENT_SCRIPT}"
            f"\n  {_WORKSPACE_LEARNING_SCRIPT}"
            f"\n  {_WORKSPACE_EXECUTION_REQUEST_SCRIPT}"
            f"\n  {_WORKSPACE_JIT_FUNDING_SCRIPT}"
        ),
        1,
    )
    for asset_name in _CUSTOMER_WORKSPACE_ASSETS:
        asset_url = f"/workspace/assets/{asset_name}"
        versioned_url = f"{asset_url}?v={_CUSTOMER_WORKSPACE_ASSET_REVISION}"
        if asset_url not in html:
            raise HTTPException(status_code=500, detail="Customer workspace asset marker missing")
        html = html.replace(asset_url, versioned_url, 1)
    return HTMLResponse(
        html,
        media_type="text/html; charset=utf-8",
        headers=_release_headers(
            settings,
            revision_name="X-Partizan-Workspace-Revision",
            revision=_CUSTOMER_WORKSPACE_ASSET_REVISION,
        ),
    )


@router.get("/workspace/assets/{asset_name}", include_in_schema=False)
async def customer_workspace_asset(asset_name: str) -> FileResponse:
    media_type = _CUSTOMER_WORKSPACE_ASSETS.get(asset_name)
    if media_type is None:
        raise HTTPException(status_code=404, detail="Customer workspace asset not found")
    return FileResponse(
        _WEB_DIR / asset_name,
        media_type=media_type,
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )


@router.get("/app", include_in_schema=False)
async def workspace(
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    html = (_WEB_DIR / "index.v2.html").read_text(encoding="utf-8")
    if settings.account_pool_enabled:
        html = html.replace(
            '<button id="open-account-pool" hidden',
            '<button id="open-account-pool"',
            1,
        )
    marker = '<script src="/app/assets/partizan.v1.js" defer></script>'
    if marker not in html:
        raise HTTPException(status_code=500, detail="Workspace bootstrap marker missing")
    html = html.replace(marker, f"{_OPERATOR_AUTH_SCRIPT}\n  {marker}", 1)
    for asset_name in _ASSETS:
        asset_url = f"/app/assets/{asset_name}"
        if asset_url in html:
            html = html.replace(asset_url, f"{asset_url}?v={_APP_ASSET_REVISION}")
    return HTMLResponse(
        html,
        media_type="text/html; charset=utf-8",
        headers=_release_headers(
            settings,
            revision_name="X-Partizan-App-Revision",
            revision=_APP_ASSET_REVISION,
        ),
    )


@router.get("/app/assets/{asset_name}", include_in_schema=False)
async def workspace_asset(asset_name: str) -> FileResponse:
    media_type = _ASSETS.get(asset_name)
    if media_type is None:
        raise HTTPException(status_code=404, detail="Workspace asset not found")
    return FileResponse(
        _WEB_DIR / asset_name,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
