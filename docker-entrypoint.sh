#!/bin/sh
set -eu

python -m pip check
yt-dlp --version
gallery-dl --version
deno --version

exec "$@"
