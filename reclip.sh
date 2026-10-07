#!/bin/bash
set -euo pipefail

ROOT="$(dirname "$0")"
PYTHON="${PYTHON:-python3.12}"

for tool in "$PYTHON" ffmpeg deno; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        printf 'Falta %s. Instala Python 3.12, ffmpeg y Deno antes de continuar.\n' "$tool" >&2
        exit 1
    fi
done

"$PYTHON" -c 'import sys; assert sys.version_info[:2] == (3, 12), "Se requiere Python 3.12"'

if [ ! -d "$ROOT/venv" ]; then
    "$PYTHON" -m venv "$ROOT/venv"
fi

"$ROOT/venv/bin/python" -m pip --isolated install --index-url https://pypi.org/simple --only-binary=:all: --require-hashes -r "$ROOT/requirements.txt"
"$ROOT/venv/bin/python" -m pip check

export PATH="$ROOT/venv/bin:$PATH"
export PORT="${PORT:-8899}"

exec "$ROOT/venv/bin/python" "$ROOT/app.py"
