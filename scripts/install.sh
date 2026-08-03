#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "[ERROR] python3 was not found" >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  HERMES_KEY="$($PYTHON_BIN -c 'import secrets; print(secrets.token_urlsafe(32))')"
  CODEX_KEY="$($PYTHON_BIN -c 'import secrets; print(secrets.token_urlsafe(32))')"
  CLAUDE_CODE_KEY="$($PYTHON_BIN -c 'import secrets; print(secrets.token_urlsafe(32))')"
  OPENCLAW_KEY="$($PYTHON_BIN -c 'import secrets; print(secrets.token_urlsafe(32))')"
  ADMIN_KEY="$($PYTHON_BIN -c 'import secrets; print(secrets.token_urlsafe(40))')"
  STORE_SECRET="$($PYTHON_BIN -c 'import secrets; print(secrets.token_urlsafe(48))')"
  cat > .env <<ENV
AMG_CONFIG=config/models.yaml
AMG_API_KEY=
AMG_API_KEYS={"hermes":"$HERMES_KEY","codex":"$CODEX_KEY","claude-code":"$CLAUDE_CODE_KEY","openclaw":"$OPENCLAW_KEY"}
AMG_ADMIN_API_KEY=$ADMIN_KEY
AMG_HERMES_KEY=$HERMES_KEY
AMG_CODEX_KEY=$CODEX_KEY
AMG_CLAUDE_CODE_KEY=$CLAUDE_CODE_KEY
AMG_OPENCLAW_KEY=$OPENCLAW_KEY
AMG_STORE_SECRET=$STORE_SECRET
AMG_ALLOW_UNAUTHENTICATED=false
AMG_PENDING_DB=data/pending.sqlite3
AMG_MAX_REQUEST_BYTES=33554432
AMG_CONFIG_MAX_BYTES=2097152
AMG_LOG_LEVEL=INFO
PRIMARY_API_KEY=
PRIMARY_API_KEY_2=
PRIMARY_API_KEY_3=
SECONDARY_API_KEY=
SECONDARY_API_KEY_2=
SECONDARY_API_KEY_3=
LOCAL_API_KEY=
ENV
  chmod 600 .env 2>/dev/null || true
  echo "Created .env with separate platform client, admin, and encryption secrets."
else
  echo ".env already exists; it was not overwritten."
fi

[[ -x .venv/bin/python ]] || "$PYTHON_BIN" -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m compileall -q app scripts tests
.venv/bin/python -m ruff check app scripts tests
.venv/bin/python -m bandit -q -r app scripts
.venv/bin/python -m pytest -q
.venv/bin/python scripts/evaluate_router.py
.venv/bin/python -m pip check
.venv/bin/python scripts/doctor.py --allow-no-upstream

echo "Installation and checks completed. Edit .env, then run scripts/start.sh."
