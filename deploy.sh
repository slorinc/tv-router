#!/bin/bash
# Push this folder to the Pi and (re)install. Usage: ./deploy.sh [user@host]
set -euo pipefail
cd "$(dirname "$0")"
HOST="${1:-${TVROUTER_HOST:-}}"
if [ -z "$HOST" ] && [ -f deploy.local ]; then
  HOST="$(cat deploy.local)"
  [ -n "$HOST" ] || { echo "deploy.local is empty; set a host or remove the file" >&2; exit 1; }
fi
HOST="${HOST:-pi@tvrouter}"

rsync -a --delete --exclude __pycache__ --exclude .git ./ "$HOST:tv-router/"
if [ -t 0 ]; then
  ssh -t "$HOST" 'cd tv-router && sudo ./install.sh'
else
  ssh "$HOST" 'cd tv-router && sudo ./install.sh'
fi
