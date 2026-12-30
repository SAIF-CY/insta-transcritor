#!/usr/bin/env bash
# Sobe o Insta Transcritor em http://127.0.0.1:8000 (ou na porta definida em PORT).
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/uvicorn ]; then
  echo "Criando ambiente virtual e instalando dependências (só na primeira vez)..."
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

exec .venv/bin/uvicorn app:app --host "${HOST:-127.0.0.1}" --port "${PORT:-8000}" "$@"
