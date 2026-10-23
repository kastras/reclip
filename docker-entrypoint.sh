#!/bin/sh
set -eu

python -m pip check
yt-dlp --version
gallery-dl --version
deno --version

if [ "${1:-}" = "gunicorn" ]; then
    exec python /app/tools/runtime.py "$@"
fi

exec "$@"
