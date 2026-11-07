#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${1:-.env.example}"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Environment file not found: ${ENV_FILE}" >&2
  exit 1
fi

PARTIZAN_ENV_FILE="${ENV_FILE}" \
  docker compose -f docker-compose.prod.yml --env-file "${ENV_FILE}" config --quiet

if [[ -n "${EXPECTED_TELEGRAM_WRITER_V18_ENABLED:-}" ]]; then
  prod_writer_config_path="$(mktemp)"
  trap 'rm -f "${prod_writer_config_path}"' EXIT
  PARTIZAN_ENV_FILE="${ENV_FILE}" \
    docker compose -f docker-compose.prod.yml --env-file "${ENV_FILE}" \
    config --format json > "${prod_writer_config_path}"
  python - "${prod_writer_config_path}" "${EXPECTED_TELEGRAM_WRITER_V18_ENABLED}" <<'PY'
import json
import sys
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text())
expected = sys.argv[2].lower()
for service in ("api", "paid-control-worker", "autonomous-growth-worker"):
    effective = str(config["services"][service]["environment"]["TELEGRAM_WRITER_V18_ENABLED"]).lower()
    if effective != expected:
        raise SystemExit(f"Unexpected Telegram writer configuration for {service}")
print("production Telegram writer configuration: verified for API and workers")
PY
fi

echo "production compose config: ok"
