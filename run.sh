#!/usr/bin/env bash
# Wrapper di avvio per l'MCP server BookLore (stdio).
# Carica le variabili da .env e lancia server.py nel venv.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -f "$DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$DIR/.env"
  set +a
fi

export PYTHONPATH="$DIR/libs${PYTHONPATH:+:$PYTHONPATH}"
exec python3 "$DIR/server.py"
