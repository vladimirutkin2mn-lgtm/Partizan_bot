from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict

from app.paid_provider_connections import (
    MetaAccountMode,
    PaidProviderConnectionService,
    PaidProviderConnectionStatus,
    PaidProviderConnectionView,
)
from app.provider_secret_store import (
    ProviderSecretConfigurationError,
    ProviderSecretResolver,
    ProviderSecretStore,
)
from app.runtime_store import RuntimeStateStore, get_runtime_store

META_DIRECT_BILLING_NAMESPACE = "meta_direct_billing_verification"
META_DIRECT_BILLING_EXECUTION_BLOCKER = "PARTIZAN_DIRECT_BILLING_LAUNCH_PREFLIGHT_PENDING"
VERIFICATION_TTL = timedelta(hours=24)


class MetaDirectBillingVerificationRequest(BaseModel):
    # Confirmation is entered by an authenticated operator after checking Meta billing.
    # The request contains no card details, token, or caller-supplied readiness result.
    model_config = ConfigDict(extra="forbid")

    payment_setup_confirmed: Literal[True]
    confirmation_source: Literal["META_BILLING_UI", "META_PAYMENT_RECEIPT"]


class MetaDirectBillingSetupView(BaseModel):
    account_mode: MetaAccountMode
    payment_setup_ready: bool = False
    status: Literal["NEEDS_VERIFICATION", "VERIFIED", "BLOCKED", "STALE"]
    blocker: str | None = None
    checked_at: datetime | None = None
    expires_at: datetime | None = None
    account_currency: str | None = None
    account_country: str | None = None
    execution_ready: Literal[False] = False
    execution_blocker: str = "Paid advertising is being prepared. Research and planning remain available."


@dataclass(frozen=True)
class MetaAccountProbe:
    account_id: str
    active: bool
    can_advertise: bool
    currency: str
    country: str
    payment_method_present: bool
    page_access: bool
    instagram_access: bool


class MetaAccountProbeError(RuntimeError):
    pass


class ManagedMetaAccountClient(Protocol):
    def probe(self, connection: PaidProviderConnectionView, token: str) -> MetaAccountProbe: ...


class HttpxManagedMetaAccountClient:
    """Read-only probe. Never return or persist provider billing/card payloads."""

    def probe(self, connection: PaidProviderConnectionView, token: str) -> MetaAccountProbe:
        account_id = connection.ad_account_id.removeprefix("act_")
        if not account_id.isdecimal():
            raise MetaAccountProbeError("Meta ad account identifier is invalid")
        path = f"act_{account_id}"
        account = self._get(
            connection,
            token,
            path,
            {"fields": "account_id,account_status,currency,business_country_code,user_tasks,funding_source"},
        )
        tasks = account.get("user_tasks")
        return MetaAccountProbe(
            account_id=str(account.get("account_id") or ""),
            active=type(account.get("account_status")) is int and account["account_status"] == 1,
            can_advertise=(
                isinstance(tasks, list)
                and all(isinstance(task, str) for task in tasks)
                and bool({"ADVERTISE", "MANAGE"}.intersection(tasks))
            ),
            currency=str(account.get("currency") or "").upper(),
            country=str(account.get("business_country_code") or "").upper(),
            payment_method_present=(
                type(account.get("funding_source")) in (str, int)
                and str(account["funding_source"]).strip() not in {"", "0"}
            ),
            page_access=self._contains(connection, token, f"{path}/promote_pages", connection.page_id),
            instagram_access=(
                not connection.instagram_actor_id
                or self._contains(
                    connection,
                    token,
                    f"{path}/instagram_accounts",
                    connection.instagram_actor_id,
                )
            ),
        )

    def _contains(self, connection: PaidProviderConnectionView, token: str, path: str, target: str) -> bool:
        params = {"fields": "id", "limit": "100"}
        seen: set[str] = set()
        for _ in range(10):
            payload = self._get(connection, token, path, params)
            rows = payload.get("data")
            if not isinstance(rows, list):
                raise MetaAccountProbeError("Meta returned invalid account assets")
            if any(isinstance(row, dict) and str(row.get("id")) == target for row in rows):
                return True
            paging = payload.get("paging") or {}
            if not isinstance(paging, dict) or not paging.get("next"):
                return False
            cursors = paging.get("cursors") or {}
            after = cursors.get("after") if isinstance(cursors, dict) else None
            if not isinstance(after, str) or not after or after in seen:
                raise MetaAccountProbeError("Meta asset pagination could not be verified")
            seen.add(after)
            params = {**params, "after": after}
        raise MetaAccountProbeError("Meta asset verification exceeded its page limit")

    @staticmethod
    def _get(connection: PaidProviderConnectionView, token: str, path: str, params: dict) -> dict:
        try:
            response = httpx.get(
                f"https://graph.facebook.com/{connection.api_version}/{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=20.0,
            )
            if response.status_code >= 400:
                raise MetaAccountProbeError("Meta account verification was rejected")
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MetaAccountProbeError("Meta account verification is unavailable") from exc
        if not isinstance(payload, dict) or "error" in payload:
            raise MetaAccountProbeError("Meta returned an invalid account verification")
        return payload


class MetaDirectBillingService:
    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        *,
        client: ManagedMetaAccountClient | None = None,
        secret_resolver: ProviderSecretResolver | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._connections = PaidProviderConnectionService(self._store)
        self._client = client or HttpxManagedMetaAccountClient()
        self._secrets = secret_resolver or ProviderSecretResolver(ProviderSecretStore(store=self._store))
        self._now = now or (lambda: datetime.now(UTC))

    def _connection(self, product_id: UUID) -> PaidProviderConnectionView:
        connection = self._connections.get_meta(product_id)
        if connection is None:
            raise KeyError(product_id)
        if connection.account_mode != MetaAccountMode.PARTIZAN_MANAGED:
            raise ValueError("Direct billing verification requires a Partizan-managed Meta account")
        return connection

    @staticmethod
    def _fingerprint(connection: PaidProviderConnectionView, token: str) -> str:
        payload = connection.model_dump(mode="json")
        payload["credential_hash"] = hashlib.sha256(token.encode()).hexdigest()
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def view(self, product_id: UUID) -> MetaDirectBillingSetupView:
        connection = self._connection(product_id)
        view = MetaDirectBillingSetupView(
            account_mode=connection.account_mode,
            status="NEEDS_VERIFICATION",
            blocker="Partizan needs to verify its Meta account and payment setup.",
        )
        if connection.status != PaidProviderConnectionStatus.ACTIVE:
            return view.model_copy(
                update={"status": "BLOCKED", "blocker": "Partizan's Meta account is paused."}
            )
        try:
            token = self._secrets.resolve(connection.access_token_env)
        except ProviderSecretConfigurationError:
            token = None
        if not token:
            return view.model_copy(
                update={"status": "BLOCKED", "blocker": "Partizan's Meta access is unavailable."}
            )
        record = self._store.get(META_DIRECT_BILLING_NAMESPACE, str(product_id))
        if not record:
            return view
        if record.get("fingerprint") != self._fingerprint(connection, token):
            return view
        try:
            checked_at = datetime.fromisoformat(record["checked_at"])
            if checked_at.tzinfo is None or not isinstance(record["blocker"], str | type(None)):
                return view
        except (KeyError, ValueError, TypeError):
            return view
        expires_at = checked_at + VERIFICATION_TTL
        if not checked_at <= self._now() < expires_at:
            return view.model_copy(
                update={"status": "STALE", "blocker": "Partizan's Meta setup needs a new check."}
            )
        return MetaDirectBillingSetupView(
            account_mode=connection.account_mode,
            payment_setup_ready=record["blocker"] is None,
            status="VERIFIED" if record["blocker"] is None else "BLOCKED",
            blocker=record["blocker"],
            checked_at=checked_at,
            expires_at=expires_at,
            account_currency=record.get("currency"),
            account_country=record.get("country"),
        )

    def verify(
        self,
        product_id: UUID,
        confirmation: MetaDirectBillingVerificationRequest,
    ) -> MetaDirectBillingSetupView:
        connection = self._connection(product_id)
        token = self._secrets.resolve(connection.access_token_env)
        if not token or connection.status != PaidProviderConnectionStatus.ACTIVE:
            return self.view(product_id)
        blocker: str | None = None
        currency = country = None
        try:
            probe = self._client.probe(connection, token)
            currency, country = probe.currency, probe.country
            checks = [
                (
                    probe.account_id == connection.ad_account_id,
                    "Meta returned a different advertising account.",
                ),
                (probe.active, "Partizan's Meta advertising account is not active."),
                (probe.can_advertise, "Partizan's Meta access cannot manage advertising."),
                (probe.currency == "USD", "Direct billing currently requires a USD advertising account."),
                (
                    len(probe.country) == 2 and probe.country.isalpha(),
                    "Meta account country could not be verified.",
                ),
                (probe.page_access, "Partizan's Facebook Page is not available to the advertising account."),
                (
                    probe.instagram_access,
                    "Partizan's Instagram identity is not available to the advertising account.",
                ),
                (probe.payment_method_present, "Meta did not confirm an attached payment method."),
            ]
            blocker = next((reason for passed, reason in checks if not passed), None)
        except MetaAccountProbeError:
            blocker = "Partizan's Meta account check is unavailable. A new check is required."
        self._store.put(
            META_DIRECT_BILLING_NAMESPACE,
            str(product_id),
            {
                "fingerprint": self._fingerprint(connection, token),
                "checked_at": self._now().isoformat(),
                "confirmation_source": confirmation.confirmation_source,
                "currency": currency,
                "country": country,
                "blocker": blocker,
            },
        )
        # Re-read the binding so an in-flight check cannot verify a replaced connection.
        return self.view(product_id)
