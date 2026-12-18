#!/bin/sh
# Serve the TerminalBot dashboard through Tailscale Serve.
# Usage: ./serve-tailnet.sh [--port 5555]   (extra args pass through to terminalbot.py)
# Loopback is the safe default; Tailscale Serve provides tailnet access.
set -eu
cd "$(dirname "$0")"
HOST="${TB_HOST:-127.0.0.1}"
echo "Serving TerminalBot on http://${HOST}:5555 (override: TB_HOST=... ./serve-tailnet.sh)"
exec python3 ./terminalbot.py --host "$HOST" "$@"
