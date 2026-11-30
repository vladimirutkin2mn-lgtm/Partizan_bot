"""Resolve the reviewed FemDom pilot scope without writing data or calling providers."""

from __future__ import annotations

import argparse
import hmac
import json
import re
import sys
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from app.config import get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_NAMESPACE,
    CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,
)
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.workspace_llm_costs import _price_book

# Same reviewed workspace and product as the guarded live-opportunity seed.
_PROJECT_ID = "124cdd70-49b0-48b3-aee0-a037dda4bcd0"
_PRODUCT_ID = "52d7e59e-5ac5-4363-b829-c93e33e48272"
_RATE_CARD = Path(__file__).resolve().parent.parent / "ops/femdom/workspace_llm_cost_tariffs.json"


def resolve_pilot_owner(store: RuntimeStateStore) -> UUID | None:
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, _PROJECT_ID)
    if (
        project is None
        or project.get("deleted_at")
        or str(project.get("id") or "") != _PROJECT_ID
        or str(project.get("product_id") or "") != _PRODUCT_ID
    ):
        return None

    try:
        owner = UUID(str(project.get("customer_account_id") or ""))
    except ValueError:
        return None

    account = store.get(CUSTOMER_ACCOUNT_NAMESPACE, str(owner))
    if (
        account is None
        or account.get("deleted_at")
        or str(account.get("id") or "") != str(owner)
        or _PROJECT_ID not in (account.get("project_ids") or [])
    ):
        return None

    access = store.get(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{owner}:{_PROJECT_ID}")
    if (
        access is None
        or str(access.get("account_id") or "") != str(owner)
        or str(access.get("project_id") or "") != _PROJECT_ID
    ):
        return None
    token = access.get("customer_token")
    token_hash = project.get("customer_token_hash")
    if (
        not isinstance(token, str) or not token
        or not isinstance(token_hash, str) or not re.fullmatch("[a-f0-9]{64}", token_hash)
        or not hmac.compare_digest(sha256(token.encode()).hexdigest(), token_hash)
    ):
        return None
    return owner


def reviewed_tariffs(raw_tariffs: str) -> str:
    tariffs = json.dumps(json.loads(raw_tariffs), separators=(",", ":"), allow_nan=False)
    version, rates = _price_book(tariffs)
    if not version or not rates or "'" in tariffs or "\\" in tariffs:
        raise ValueError("Invalid pilot tariff card")
    return tariffs


def render_env_stanza(owner: UUID, raw_tariffs: str) -> str:
    tariffs = reviewed_tariffs(raw_tariffs)
    # Compose reads single-quoted dotenv values literally. No expansion or escapes.
    return (
        f"WORKSPACE_LLM_COST_PROJECT_ID={_PROJECT_ID}\n"
        f"WORKSPACE_LLM_COST_OPERATOR_ACCOUNT_ID={owner}\n"
        f"WORKSPACE_LLM_COST_TARIFFS_JSON='{tariffs}'\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    try:
        settings = get_settings()
        if (
            settings.app_env.strip().casefold() not in {"prod", "production"}
            or settings.runtime_storage != "database"
            or not re.fullmatch("[a-f0-9]{40}", args.expected_release)
            or settings.partizan_release_sha != args.expected_release
        ):
            raise ValueError("Production release scope is required")
        if not args.verify and any((
            settings.workspace_llm_cost_project_id,
            settings.workspace_llm_cost_operator_account_id,
            settings.workspace_llm_cost_tariffs_json,
        )):
            return 0
        owner = resolve_pilot_owner(get_runtime_store())
        if args.verify:
            if (
                owner is None
                or str(settings.workspace_llm_cost_project_id) != _PROJECT_ID
                or settings.workspace_llm_cost_operator_account_id != owner
                or settings.workspace_llm_cost_tariffs_json
                != reviewed_tariffs(_RATE_CARD.read_text(encoding="utf-8"))
            ):
                raise ValueError("Running service did not load the reviewed pilot")
        elif owner is not None:
            # Consumed privately by the production host helper, never printed in Actions.
            sys.stdout.write(render_env_stanza(owner, _RATE_CARD.read_text(encoding="utf-8")))
    except Exception:
        print("LLM costs pilot: scope or tariff verification failed", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
