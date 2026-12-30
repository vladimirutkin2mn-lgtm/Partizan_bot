#!/bin/sh
# Never bootstrap with upstream's example key. One random key for this process
# and its workers, independent of the Partizan environment and deployment host.
set -eu
test -s /etc/searxng/settings.yml
SEARXNG_SECRET="$(/usr/local/searxng/.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
test "${#SEARXNG_SECRET}" -eq 64
export SEARXNG_SECRET
# Pinned image, read-only configuration and unprivileged user. Run the same
# Granian server with a wrapper around the stock searx.webapp:app.
export PYTHONPATH="/etc/searxng:/usr/local/searxng${PYTHONPATH:+:$PYTHONPATH}"
exec /usr/local/searxng/.venv/bin/granian partizan_wsgi:app
