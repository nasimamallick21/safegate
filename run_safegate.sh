#!/usr/bin/env bash
# Start SafeGate on the Agent VM. Reads settings from .env next to this script.
set -euo pipefail
cd "$(dirname "$0")"
if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
if [ -z "${CONTROLLER_TOKEN:-}" ]; then
  echo "CONTROLLER_TOKEN is empty: copy .env.example to .env and fill it in" >&2
  exit 1
fi
mkdir -p logs
exec python3 safegate.py "$@"
