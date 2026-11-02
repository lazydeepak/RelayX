# TerminalBot Operations Dashboard

Permanent, local-only dashboard and lifecycle gate for the archived TerminalBot
controller. The dashboard runtime is Python standard library only; it does not
import or depend on Relay Beacon source, the Bot checkout, or provider
credentials.

## Start

```sh
cd /Users/lazydeepak/dev/TerminalBot
npm run dev
# or: python3 dashboard.py --open
```

The server binds only to `127.0.0.1` and asks the OS for port `0`, then prints
the allocated URL. Ctrl+C closes the HTTP server cleanly. Runtime, logs,
controller extraction, settings, and state live independently under
`~/.local/state/terminalbot` (or `--runtime PATH`). Nothing starts
automatically.

## Controller archive

The immutable controller input is:

```text
controller/releases/47bb3b7/safeguarded-cli.tar.gz
sha256: 91e1c11dabb812496ae011db9497ee3f2be74c64733d0fe2299344cd01d144f5
```

On dashboard construction, the archive checksum is verified and the package is
extracted into the independent runtime. No checkout is copied or symlinked and
no credentials are read from a checkout. If declared Node dependencies are
missing, they are installed with `npm install` in that independent runtime
only; no Relay Beacon `node_modules` is reused.

## Safety and verification

The dashboard surface is intentionally basic: editable Planner URL and Worker
session fields, Save, read-only Validate session, Start, Stop, current state /
turn, extraction and delivery status, errors, and a chronological activity
timeline. Project location remains internal and read-only. Read-only verification uses
the packaged extractor and OpenCode session metadata to prove the exact Planner
conversation, authenticated/rendered/stable extraction evidence, and the
resolved Worker project directory. That resolved directory is used for the
stopped-only internal binding; it is not an editable authorization field.

All mutation requests require the process CSRF token and exact same-origin
Origin. Start is explicit and always invokes the packaged controller in
`--mode synthetic`; Stop is graceful. Pause/Resume remain disabled. Verify
never sends a provider message and reports `provider_calls: 0`.

## Checks

```sh
python3 -m unittest -v test_dashboard.py test_synthetic_controller.py
python3 -m py_compile dashboard.py test_dashboard.py test_synthetic_controller.py
node --check "$HOME/.local/state/terminalbot/controller/47bb3b7/extract_chatgpt.js"
```
