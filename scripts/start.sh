#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
[[ -x .venv/bin/python ]] || { echo "[ERROR] Run scripts/install.sh first" >&2; exit 1; }
[[ -f .env ]] || { echo "[ERROR] .env is missing" >&2; exit 1; }
.venv/bin/python scripts/doctor.py
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
