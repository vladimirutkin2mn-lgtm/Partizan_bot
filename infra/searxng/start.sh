#!/bin/sh
# Never bootstrap with upstream's example key. One random key for this process
# and its workers, independent of the Partizan environment and deployment host.
set -eu
test -s /etc/searxng/settings.yml
SEARXNG_SECRET="$(/usr/local/searxng/.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
test "${#SEARXNG_SECRET}" -eq 64
export SEARXNG_SECRET
exec /usr/local/searxng/entrypoint.sh
