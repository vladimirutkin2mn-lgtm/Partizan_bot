"""Server-only permission for enrolling separate Telegram sessions in the reviewed pilot."""

from __future__ import annotations

import argparse
import re
import sys
from uuid import UUID

from app import workspace_llm_cost_pilot as pilot
from app.account_pool_store import PoolConfigurationError, PoolStore
from app.account_pool_telegram import TelegramApplication, parse_telegram_applications
from app.config import Settings, get_settings
from app.runtime_store import RuntimeStateStore, get_runtime_store

GRANTS = "workspace_telegram_pool_grants_v1"
_APPLICATION = "workspace-client-publish-v1"


def _application(store: RuntimeStateStore, settings: Settings) -> TelegramApplication:
    # This grant explicitly selects the server's client application credentials.
    # Never load a customer session, a research session or an operator key.
    if (
        settings.telegram_client_publish_provider != "telethon"
        or not settings.telegram_client_publish_api_id
        or not settings.telegram_client_publish_api_hash
        or not (settings.partizan_public_base_url or "").startswith("https://")
        or _APPLICATION in parse_telegram_applications(settings.account_pool_telegram_applications)
    ):
        raise PoolConfigurationError("configuration_required")
    PoolStore(store, settings).validate_configuration()
    return TelegramApplication(
        name=_APPLICATION, roles=frozenset({"PUBLISH"}),
        api_id=settings.telegram_client_publish_api_id,
        api_hash=settings.telegram_client_publish_api_hash,
    )


def _binding(owner: UUID, application: TelegramApplication) -> dict:
    return {
        "owner_id": str(owner), "project_id": pilot._PROJECT_ID, "product_id": pilot._PRODUCT_ID,
        "permission": "enroll_publish_only", "application_revision": application.revision,
    }


def granted_application(
    store: RuntimeStateStore, settings: Settings, owner: UUID, project: UUID,
) -> TelegramApplication | None:
    """Only the explicitly granted owner. Project transfers do not transfer this permission."""
    if str(project) != pilot._PROJECT_ID:
        return None
    saved = store.get(GRANTS, str(project))
    if not saved or saved.get("owner_id") != str(owner) or pilot.resolve_pilot_owner(store) != owner:
        return None
    application = _application(store, settings)
    return application if saved == _binding(owner, application) else None


def pool_available(settings: Settings, owner: UUID, project: UUID) -> bool:
    """A UI hint only. An unavailable optional service must not block the workspace."""
    try:
        return granted_application(get_runtime_store(), settings, owner, project) is not None
    except Exception:
        return False


def _manage(store: RuntimeStateStore, settings: Settings, action: str) -> str:
    from app.workspace_pool_allocation import STATE

    key = pilot._PROJECT_ID
    current = store.get(GRANTS, key)
    if action == "revoke":
        # Revocation remains possible after an owner, key or provider change.
        approval = store.get(STATE, key)
        changes = [(ns, key, row, None) for ns, row in ((GRANTS, current), (STATE, approval)) if row]
        if changes and not store.replace_snapshots(changes):
            raise ValueError
        return "disabled"
    if action == "status" and current is None:
        return "disabled"
    owner = pilot.resolve_pilot_owner(store)
    if owner is None:
        raise ValueError
    expected = _binding(owner, _application(store, settings))
    if action == "enable-publish-only" and current is None:
        # A concurrent opt-in could have committed just before an enrollment
        # revocation. Never revive that approval on the next grant.
        stale = store.get(STATE, key)
        changes = [(GRANTS, key, None, expected)]
        if stale is not None:
            changes.append((STATE, key, stale, None))
        if not store.replace_snapshots(changes):
            raise ValueError
        current = store.get(GRANTS, key)
    if current != expected:
        # Require explicit revocation before replacing an obsolete permission.
        raise ValueError
    return "enabled"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--action", required=True, choices=("status", "enable-publish-only", "revoke"))
    args = parser.parse_args()
    try:
        settings = get_settings()
        if (
            settings.app_env.strip().casefold() not in {"prod", "production"}
            or settings.runtime_storage != "database"
            or not re.fullmatch("[a-f0-9]{40}", args.expected_release)
            or settings.partizan_release_sha != args.expected_release
        ):
            raise ValueError
        result = _manage(get_runtime_store(), settings, args.action)
    except Exception:
        # No provider details, configuration, project identifiers or customer data in Actions.
        print("unavailable")
        return 2
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
