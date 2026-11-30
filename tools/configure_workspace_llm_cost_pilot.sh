#!/usr/bin/env bash
# Called only by the normal production deployment, with the exact compose command.
# Never source dotenv: existing unrelated values are bytes to preserve.
set +x
set -euo pipefail
umask 077

env_file=".env.prod"
known_key='^[[:blank:]]*(export[[:blank:]]+)?WORKSPACE_LLM_COST_(PROJECT_ID|OPERATOR_ACCOUNT_ID|TARIFFS_JSON)([[:blank:]]*[:=]|[[:blank:]]*$)'

fail() {
  echo "LLM costs pilot: $1" >&2
  exit 1
}

[[ -f "$env_file" && ! -L "$env_file" && "$(stat -c '%a' "$env_file")" == "600" ]] || \
  fail "expected a regular mode-0600 production environment"

# Normal deploy workflows serialize production mutations. Also serialize this
# operation on the host, without leaving any lock credentials/files behind.
exec 9< .
flock -x 9

if grep -qE "$known_key" "$env_file"; then
  echo "preserved"
  exit 0
fi
env_checksum="$(sha256sum -- "$env_file")"

release="${PARTIZAN_RELEASE_SHA:-}"
[[ "$release" =~ ^[0-9a-f]{40}$ ]] || fail "exact production release is required"
[[ "$#" -gt 0 ]] || fail "existing production Compose command is required"
if ! stanza="$("$@" run --rm --no-deps -T api python -B -m app.workspace_llm_cost_pilot \
    --expected-release "$release" 2>/dev/null)"; then
  fail "could not verify the exact workspace and reviewed tariff card"
fi
if [[ -z "$stanza" ]]; then
  echo "unavailable"
  exit 0
fi

# Do not persist unrelated stdout or any other environment input.
mapfile -t settings <<< "$stanza"
[[ "${#settings[@]}" == "3" ]] || fail "unexpected pilot configuration shape"
[[ "${settings[0]}" == "WORKSPACE_LLM_COST_PROJECT_ID=124cdd70-49b0-48b3-aee0-a037dda4bcd0" ]] || \
  fail "unexpected pilot workspace"
[[ "${settings[1]}" =~ ^WORKSPACE_LLM_COST_OPERATOR_ACCOUNT_ID=[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || \
  fail "unexpected pilot owner"
tariff_assignment="^WORKSPACE_LLM_COST_TARIFFS_JSON='\{[^'\\]*\}'$"
[[ "${settings[2]}" =~ $tariff_assignment ]] || fail "unexpected pilot tariff assignment"

candidate="$(mktemp "./.env.prod.llm-costs.XXXXXX")"
trap 'rm -f -- "$candidate"' EXIT
{
  cat -- "$env_file"
  printf '\n# Private FemDom LLM costs pilot\n'
  printf '%s\n' "${settings[@]}"
} > "$candidate"
chmod 600 "$candidate"
[[ "$(sha256sum -- "$env_file")" == "$env_checksum" && ! -L "$env_file" ]] || \
  fail "production environment changed during setup"
mv -f -- "$candidate" "$env_file"
echo "applied"
