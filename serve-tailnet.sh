#!/bin/sh
# Serve the RelayX dashboard through Tailscale Serve.
# Usage: ./serve-tailnet.sh [--port 5555]   (extra args pass through to relayx.py)
# Loopback is the safe default; Tailscale Serve provides tailnet access.
set -eu
cd "$(dirname "$0")"
HOST="${RELAYX_HOST:-${TB_HOST:-127.0.0.1}}"
echo "Serving RelayX on http://${HOST}:5555 (override: RELAYX_HOST=... ./serve-tailnet.sh; legacy TB_HOST still honored)"
exec python3 ./relayx.py --host "$HOST" "$@"
