from __future__ import annotations

import hashlib
import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlencode
from uuid import UUID

import httpx

from app.config import Settings, get_settings
from app.customer_autopilot import STAGED_META_CONNECTION_KEY, customer_autopilot_service
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import (
    CustomerMetaAdAccountOption,
    CustomerMetaConnectionRequest,
    CustomerMetaOptionsView,
    CustomerMetaPageOption,
)
from app.paid_provider_connections import (
    MetaAccountMode,
    PaidProviderConnectionCreateRequest,
    paid_provider_connection_service,
)
from app.provider_secret_store import ProviderSecretStore, provider_secret_store
from app.runtime_store import RuntimeStateStore, get_runtime_store

CUSTOMER_META_OAUTH_STATE_NAMESPACE = "customer_meta_oauth_state"
CUSTOMER_META_PENDING_NAMESPACE = "customer_meta_pending"
META_OAUTH_RETURN_PATHS = frozenset({"/start", "/workspace"})
META_OAUTH_SCOPES = (
    "ads_management",
    "ads_read",
    "business_management",
    "pages_show_list",
    "pages_read_engagement",
)
META_OAUTH_MAX_BUSINESSES = 5


class CustomerMetaOAuthError(RuntimeError):
    pass


class MetaOAuthClient(Protocol):
    def exchange_code(self, *, code: str, redirect_uri: str) -> str: ...

    def extend_token(self, short_lived_token: str) -> str: ...

    def ad_accounts(self, access_token: str) -> list[dict]: ...

    def promote_pages(self, access_token: str, account_id: str) -> list[dict]: ...


class HttpxMetaOAuthClient:
    def __init__(self, settings: Settings | None = None, timeout_seconds: float = 20.0) -> None:
        self._settings = settings or get_settings()
        self._timeout = timeout_seconds

    def exchange_code(self, *, code: str, redirect_uri: str) -> str:
        payload = self._get(
            "oauth/access_token",
            params={
                "client_id": self._app_id(),
                "client_secret": self._app_secret(),
                "redirect_uri": redirect_uri,
                "code": code,
            },
        )
        token = str(payload.get("access_token") or "")
        if not token:
            raise CustomerMetaOAuthError("Meta did not return an access token")
        return token

    def extend_token(self, short_lived_token: str) -> str:
        payload = self._get(
            "oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": self._app_id(),
                "client_secret": self._app_secret(),
                "fb_exchange_token": short_lived_token,
            },
        )
        token = str(payload.get("access_token") or "")
        if not token:
            raise CustomerMetaOAuthError("Meta did not return a long-lived access token")
        return token

    def ad_accounts(self, access_token: str) -> list[dict]:
        payload = self._get(
            "me/adaccounts",
            params={
                "fields": "id,account_id,name,currency,account_status",
                "limit": "50",
            },
            bearer_token=access_token,
        )
        accounts = [row for row in payload.get("data", []) if isinstance(row, dict)]
        accounts.extend(self._business_ad_accounts(access_token))
        return self._dedupe_ad_accounts(accounts)[:50]

    def promote_pages(self, access_token: str, account_id: str) -> list[dict]:
        normalized = account_id.removeprefix("act_")
        payload = self._get(
            f"act_{normalized}",
            params={"fields": "promote_pages"},
            bearer_token=access_token,
        )
        pages = payload.get("promote_pages") or {}
        if isinstance(pages, dict):
            rows = pages.get("data", [])
        elif isinstance(pages, list):
            rows = pages
        else:
            rows = []
        return [row for row in rows if isinstance(row, dict)]

    def _business_ad_accounts(self, access_token: str) -> list[dict]:
        try:
            payload = self._get(
                "me/businesses",
                params={"fields": "id,name", "limit": str(META_OAUTH_MAX_BUSINESSES)},
                bearer_token=access_token,
            )
        except CustomerMetaOAuthError:
            return []

        rows: list[dict] = []
        businesses = [
            item for item in payload.get("data", []) if isinstance(item, dict)
        ][:META_OAUTH_MAX_BUSINESSES]
        for business in businesses:
            business_id = str(business.get("id") or "")
            if not business_id:
                continue
            for edge in ("owned_ad_accounts", "client_ad_accounts"):
                try:
                    asset_payload = self._get(
                        f"{business_id}/{edge}",
                        params={
                            "fields": "id,account_id,name,currency,account_status",
                            "limit": "50",
                        },
                        bearer_token=access_token,
                    )
                except CustomerMetaOAuthError:
                    continue
                rows.extend(
                    item
                    for item in asset_payload.get("data", [])
                    if isinstance(item, dict)
                )
                if len(rows) >= 50:
                    return rows
        return rows

    @staticmethod
    def _dedupe_ad_accounts(rows: list[dict]) -> list[dict]:
        result: list[dict] = []
        seen: set[str] = set()
        for row in rows:
            account_id = str(row.get("account_id") or row.get("id") or "").removeprefix(
                "act_"
            )
            if not account_id or account_id in seen:
                continue
            seen.add(account_id)
            result.append(row)
        return result

    def _get(
        self,
        path: str,
        *,
        params: dict[str, str],
        bearer_token: str | None = None,
    ) -> dict:
        version = self._settings.meta_oauth_api_version
        if not version:
            raise CustomerMetaOAuthError("META_OAUTH_API_VERSION is not configured")
        url = f"https://graph.facebook.com/{version}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else None
        try:
            response = httpx.get(
                url,
                params=params,
                headers=headers,
                timeout=self._timeout,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CustomerMetaOAuthError("Meta OAuth/API request failed") from exc
        if not isinstance(payload, dict) or payload.get("error"):
            raise CustomerMetaOAuthError("Meta OAuth/API request was rejected")
        return payload

    def _app_id(self) -> str:
        value = self._settings.meta_oauth_app_id
        if not value:
            raise CustomerMetaOAuthError("META_OAUTH_APP_ID is not configured")
        return value

    def _app_secret(self) -> str:
        value = self._settings.meta_oauth_app_secret
        if value is None:
            raise CustomerMetaOAuthError("META_OAUTH_APP_SECRET is not configured")
        return value.get_secret_value()


class CustomerMetaOAuthService:
    def __init__(
        self,
        *,
        store: RuntimeStateStore | None = None,
        settings: Settings | None = None,
        client: MetaOAuthClient | None = None,
        secret_store: ProviderSecretStore | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._settings = settings or get_settings()
        self._client = client or HttpxMetaOAuthClient(self._settings)
        self._secret_store = secret_store or provider_secret_store

    def begin(
        self,
        project_id: UUID,
        customer_token: str,
        *,
        return_path: str = "/start",
    ) -> str:
        customer_funnel_service.get_project_payload(project_id, customer_token)
        if (
            not self._settings.meta_oauth_public_ready
            and str(project_id) not in self._owner_dogfood_project_ids()
        ):
            raise CustomerMetaOAuthError(
                "Facebook & Instagram connection is temporarily unavailable while "
                "Partizan's Meta app is being activated for customer access"
            )
        return_path = self._normalize_return_path(return_path)
        redirect_uri = self._redirect_uri()
        app_id = self._settings.meta_oauth_app_id
        version = self._settings.meta_oauth_api_version
        if not app_id or not version or self._settings.meta_oauth_app_secret is None:
            raise CustomerMetaOAuthError("Meta OAuth is not configured")
        if self._settings.provider_secret_encryption_key is None:
            raise CustomerMetaOAuthError("Encrypted provider secret storage is not configured")

        state = secrets.token_urlsafe(32)
        state_key = self._state_key(state)
        now = datetime.now(UTC)
        self._store.put(
            CUSTOMER_META_OAUTH_STATE_NAMESPACE,
            state_key,
            {
                "project_id": str(project_id),
                "return_path": return_path,
                "created_at": now.isoformat(),
                "expires_at": (now + timedelta(minutes=15)).isoformat(),
                "used": False,
            },
        )
        query = urlencode(
            {
                "client_id": app_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "response_type": "code",
                "scope": ",".join(META_OAUTH_SCOPES),
            }
        )
        return f"https://www.facebook.com/{version}/dialog/oauth?{query}"

    def pending_context(self, state: str) -> tuple[UUID, str] | None:
        record = self._store.get(
            CUSTOMER_META_OAUTH_STATE_NAMESPACE,
            self._state_key(state),
        )
        if record is None:
            return None
        try:
            project_id = UUID(str(record["project_id"]))
            return_path = self._normalize_return_path(
                str(record.get("return_path") or "/start")
            )
        except (KeyError, ValueError, CustomerMetaOAuthError):
            return None
        return project_id, return_path

    def complete(self, *, state: str, code: str) -> UUID:
        project_id, _ = self.complete_with_return(state=state, code=code)
        return project_id

    def complete_with_return(self, *, state: str, code: str) -> tuple[UUID, str]:
        state_key = self._state_key(state)
        record = self._store.get(CUSTOMER_META_OAUTH_STATE_NAMESPACE, state_key)
        if record is None or record.get("used"):
            raise CustomerMetaOAuthError("Meta OAuth state is invalid or already used")
        expires_at = datetime.fromisoformat(str(record["expires_at"]))
        if self._as_utc(expires_at) <= datetime.now(UTC):
            raise CustomerMetaOAuthError("Meta OAuth state has expired")
        project_id = UUID(str(record["project_id"]))
        return_path = self._normalize_return_path(
            str(record.get("return_path") or "/start")
        )
        record["used"] = True
        self._store.put(CUSTOMER_META_OAUTH_STATE_NAMESPACE, state_key, record)

        short_token = self._client.exchange_code(code=code, redirect_uri=self._redirect_uri())
        access_token = self._client.extend_token(short_token)
        secret_reference = self._secret_store.create_reference()
        self._secret_store.put(secret_reference, access_token)

        accounts: list[CustomerMetaAdAccountOption] = []
        pages_by_account: dict[str, list[CustomerMetaPageOption]] = {}
        try:
            raw_accounts = self._client.ad_accounts(access_token)[:20]
            for raw in raw_accounts:
                account_id = str(
                    raw.get("account_id") or raw.get("id") or ""
                ).removeprefix("act_")
                if not account_id:
                    continue
                option = CustomerMetaAdAccountOption(
                    id=str(raw.get("id") or f"act_{account_id}"),
                    account_id=account_id,
                    name=str(raw.get("name") or f"Ad account {account_id}"),
                    currency=str(raw.get("currency")) if raw.get("currency") else None,
                )
                accounts.append(option)
                pages: list[CustomerMetaPageOption] = []
                for page in self._client.promote_pages(access_token, account_id)[:25]:
                    page_id = str(page.get("id") or "")
                    if page_id:
                        pages.append(
                            CustomerMetaPageOption(
                                id=page_id,
                                name=str(page.get("name") or f"Page {page_id}"),
                            )
                        )
                pages_by_account[account_id] = pages
        except CustomerMetaOAuthError:
            self._safe_delete_secret(secret_reference)
            raise

        if not accounts:
            self._safe_delete_secret(secret_reference)
            self._clear_pending(project_id)
            raise CustomerMetaOAuthError(
                "Meta authorized, but no manageable ad accounts were returned. "
                "Reconnect Meta and grant the requested business and advertising access."
            )
        if not any(pages_by_account.values()):
            self._safe_delete_secret(secret_reference)
            self._clear_pending(project_id)
            raise CustomerMetaOAuthError(
                "Meta returned ad accounts, but no Facebook Pages that those accounts can promote. "
                "Reconnect Meta and grant the requested Page and business access."
            )

        previous_pending = self._store.get(CUSTOMER_META_PENDING_NAMESPACE, str(project_id))
        previous_secret_reference = (
            str(previous_pending.get("secret_reference") or "")
            if isinstance(previous_pending, dict)
            else ""
        )
        self._store.put(
            CUSTOMER_META_PENDING_NAMESPACE,
            str(project_id),
            {
                "project_id": str(project_id),
                "secret_reference": secret_reference,
                "ad_accounts": [item.model_dump(mode="json") for item in accounts],
                "pages_by_ad_account": {
                    key: [item.model_dump(mode="json") for item in values]
                    for key, values in pages_by_account.items()
                },
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
        if previous_secret_reference and previous_secret_reference != secret_reference:
            self._safe_delete_secret(previous_secret_reference)
        return project_id, return_path

    def options(self, project_id: UUID, customer_token: str) -> CustomerMetaOptionsView:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        pending = self._store.get(CUSTOMER_META_PENDING_NAMESPACE, str(project_id))
        connection = self._connection_for_project(project_id)
        staged = project.get(STAGED_META_CONNECTION_KEY)
        connected = connection is not None or isinstance(staged, dict)
        if pending is None:
            return CustomerMetaOptionsView(connected_to_meta=connected)
        return CustomerMetaOptionsView(
            connected_to_meta=connected,
            ad_accounts=[
                CustomerMetaAdAccountOption.model_validate(item)
                for item in pending.get("ad_accounts", [])
            ],
            pages_by_ad_account={
                key: [CustomerMetaPageOption.model_validate(item) for item in values]
                for key, values in pending.get("pages_by_ad_account", {}).items()
            },
        )

    def connect(
        self,
        project_id: UUID,
        customer_token: str,
        payload: CustomerMetaConnectionRequest,
    ) -> None:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        if project.get("product_id"):
            existing = paid_provider_connection_service.get_meta(UUID(str(project["product_id"])))
            if existing is not None and existing.account_mode == MetaAccountMode.PARTIZAN_MANAGED:
                raise CustomerMetaOAuthError("Partizan manages the advertising account for this project")
        pending = self._store.get(CUSTOMER_META_PENDING_NAMESPACE, str(project_id))
        if pending is None:
            raise CustomerMetaOAuthError("Connect Meta first to load available ad accounts")
        accounts = {
            str(item.get("account_id")): item
            for item in pending.get("ad_accounts", [])
            if isinstance(item, dict)
        }
        if payload.ad_account_id not in accounts:
            raise CustomerMetaOAuthError("Selected Meta ad account was not returned by OAuth")
        pages = {
            str(item.get("id")): item
            for item in pending.get("pages_by_ad_account", {}).get(payload.ad_account_id, [])
            if isinstance(item, dict)
        }
        if payload.page_id not in pages:
            raise CustomerMetaOAuthError("Selected Facebook Page is not available to this ad account")
        secret_reference = str(pending.get("secret_reference") or "")
        if not secret_reference or self._secret_store.get(secret_reference) is None:
            raise CustomerMetaOAuthError("Meta access token is no longer available")
        version = self._settings.meta_oauth_api_version
        if not version:
            raise CustomerMetaOAuthError("META_OAUTH_API_VERSION is not configured")

        selected_account = accounts[payload.ad_account_id]
        ad_account_name = str(selected_account.get("name") or "").strip()
        if ad_account_name:
            project["meta_ad_account_name"] = ad_account_name

        staged_payload = {
            "ad_account_id": payload.ad_account_id,
            "page_id": payload.page_id,
            "instagram_actor_id": payload.instagram_actor_id,
            "access_token_env": secret_reference,
            "api_version": version,
            "country_codes": list(payload.country_codes),
            "connected_at": datetime.now(UTC).isoformat(),
        }
        product_id_raw = project.get("product_id")
        research_ready = project.get("research_state") == "READY" and bool(product_id_raw)
        previous_staged = project.get(STAGED_META_CONNECTION_KEY)
        previous_staged_ref = (
            str(previous_staged.get("access_token_env") or "")
            if isinstance(previous_staged, dict)
            else ""
        )

        if research_ready:
            product_id = UUID(str(product_id_raw))
            previous = paid_provider_connection_service.get_meta(product_id)
            try:
                paid_provider_connection_service.upsert_customer_meta(
                    product_id,
                    PaidProviderConnectionCreateRequest(
                        ad_account_id=payload.ad_account_id,
                        page_id=payload.page_id,
                        instagram_actor_id=payload.instagram_actor_id,
                        access_token_env=secret_reference,
                        api_version=version,
                        country_codes=payload.country_codes,
                        default_image_url=None,
                    ),
                )
            except ValueError as exc:
                raise CustomerMetaOAuthError(
                    "Meta account setup changed. Refresh the project before connecting."
                ) from exc
            project.pop(STAGED_META_CONNECTION_KEY, None)
            self._persist_project(project)
            if previous is not None and previous.access_token_env != secret_reference:
                self._safe_delete_secret(previous.access_token_env)
        else:
            project[STAGED_META_CONNECTION_KEY] = staged_payload
            self._persist_project(project)

        if previous_staged_ref and previous_staged_ref != secret_reference:
            self._safe_delete_secret(previous_staged_ref)
        self._store.delete(CUSTOMER_META_PENDING_NAMESPACE, str(project_id))
        customer_autopilot_service.meta_connected(project_id, customer_token)

    def resolve_ad_account_name(
        self,
        project_id: UUID,
        customer_token: str,
    ) -> str | None:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        cached = str(project.get("meta_ad_account_name") or "").strip()
        if cached:
            return cached

        connection = self._connection_for_project(project_id)
        if connection is None:
            return None
        secret_reference = str(connection.access_token_env or "")
        access_token = (
            self._secret_store.get(secret_reference) if secret_reference else None
        )
        if not access_token:
            return None

        target_account_id = str(connection.ad_account_id or "").removeprefix("act_")
        if not target_account_id:
            return None
        try:
            rows = self._client.ad_accounts(access_token)
        except CustomerMetaOAuthError:
            return None
        for row in rows:
            account_id = str(
                row.get("account_id") or row.get("id") or ""
            ).removeprefix("act_")
            if account_id != target_account_id:
                continue
            name = str(row.get("name") or "").strip()
            if not name:
                return None
            project["meta_ad_account_name"] = name
            self._persist_project(project)
            return name
        return None

    def _connection_for_project(self, project_id: UUID):
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        if project is None or not project.get("product_id"):
            return None
        if project.get("research_state") != "READY":
            return None
        return paid_provider_connection_service.get_meta(UUID(str(project["product_id"])))

    def _persist_project(self, project: dict) -> None:
        project["updated_at"] = datetime.now(UTC).isoformat()
        self._store.put(CUSTOMER_PROJECT_NAMESPACE, project["id"], project)

    def _clear_pending(self, project_id: UUID) -> None:
        pending = self._store.get(CUSTOMER_META_PENDING_NAMESPACE, str(project_id))
        if isinstance(pending, dict):
            secret_reference = str(pending.get("secret_reference") or "")
            if secret_reference:
                self._safe_delete_secret(secret_reference)
        self._store.delete(CUSTOMER_META_PENDING_NAMESPACE, str(project_id))

    def _safe_delete_secret(self, reference: str) -> None:
        try:
            self._secret_store.delete(reference)
        except Exception:
            pass

    def _redirect_uri(self) -> str:
        origin = self._settings.partizan_public_base_url
        if not origin:
            raise CustomerMetaOAuthError("PARTIZAN_PUBLIC_BASE_URL is required for Meta OAuth")
        return f"{origin}/v1/customer-meta/oauth/callback"

    @staticmethod
    def _owner_dogfood_project_ids() -> set[str]:
        raw = os.getenv("META_OAUTH_DOGFOOD_PROJECT_IDS", "")
        allowed: set[str] = set()
        for item in raw.split(","):
            normalized = item.strip()
            if not normalized:
                continue
            try:
                allowed.add(str(UUID(normalized)))
            except ValueError:
                continue
        return allowed

    @staticmethod
    def _normalize_return_path(return_path: str) -> str:
        if return_path not in META_OAUTH_RETURN_PATHS:
            raise CustomerMetaOAuthError("Unsupported Meta OAuth return path")
        return return_path

    @staticmethod
    def _state_key(state: str) -> str:
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


customer_meta_oauth_service = CustomerMetaOAuthService()
