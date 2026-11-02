# TerminalBot — independent conversation relay

TerminalBot is a one-pair, loopback-only ChatGPT Planner ↔ OpenCode Worker relay. It does not call Relay Beacon or its authority service, database, pair registry, or runtime.

## Start

```sh
cd /Users/lazydeepak/dev/TerminalBot
npm run dev
```

The dashboard binds to `127.0.0.1` on an automatically allocated port and prints its URL. It never starts automation automatically. Runtime files, extracted adapters, its pinned Playwright dependency, connection-scoped state, and logs are stored under `~/.local/state/terminalbot/standalone` (or `--runtime PATH`). Existing Relay Beacon state and release archives are left untouched.

## Use

The dashboard exposes only a Planner conversation URL and OpenCode Worker session ID. **Verify Connection** checks the exact Planner conversation and Worker session. **Start Automation** requires current verification and an explicit browser confirmation because it enables real messaging. **Graceful Stop** waits for the in-flight adapter call; uncertain sends remain held.

At startup, the runner records fresh message baselines and never replays historical messages. It forwards only new completed Planner assistant turns, treats a successful `opencode run` as Worker delivery completion, waits for a completed Worker assistant response, then submits that response unchanged to the exact Planner conversation and verifies the unique post-submit user message. It does not inspect or judge the Worker response. Planner user turns, streaming turns, and duplicate identities are not forwarded.

State is isolated by the Planner URL + Worker session identity. Every explicit Start captures a fresh baseline from the current latest messages and clears any prior pending marker without replaying it. An ambiguous delivery is held for the current run; after Stop/restart, old messages are baseline only and the relay waits for a new Planner assistant turn. Activity history is informational and starts fresh with each dashboard process; it never gates startup. Switching connections is allowed only while stopped and never transfers pending state between Workers. This small runner intentionally provides no authority migration or automatic recovery framework.

## Safety and development checks

- The runner and dashboard are independent of Relay Beacon, either Bot checkout, Tailscale, Electron, and mobile hosts.
- `send_chatgpt.js` uses the pinned DOM adapter and verifies exact conversation identity, dedicated browser ownership, and a unique post-submit destination message.
- Worker acceptance is verified against a complete OpenCode session export after the pre-submit boundary.
- No real provider messaging is performed by automated tests.

```sh
python3 -m unittest discover -v
python3 -m py_compile dashboard.py terminalbot_dashboard.py terminalbot_runner.py test_dashboard.py test_terminalbot_runner.py
node --check --input-type=module < send_chatgpt.js
```
