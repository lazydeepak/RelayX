#!/bin/sh
# Serve the TerminalBot dashboard on the Tailnet.
# Usage: ./serve-tailnet.sh [--port 5555]   (extra args pass through to terminalbot.py)
# The Tailnet IP is auto-detected; override with TB_HOST=... to pin one.
set -eu
cd "$(dirname "$0")"
HOST="${TB_HOST:-$(tailscale ip -4 2>/dev/null | head -1)}"
HOST="${HOST:-127.0.0.1}"
echo "Serving TerminalBot on http://${HOST}:5555 (override: TB_HOST=... ./serve-tailnet.sh)"
exec python3 ./terminalbot.py --host "$HOST" "$@"
