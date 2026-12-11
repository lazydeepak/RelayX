# TerminalBot — independent conversation relay

TerminalBot is a one-pair, loopback-only ChatGPT Planner ↔ OpenCode Worker relay. It does not call Relay Beacon or its authority service, database, pair registry, or runtime.

## Start

```sh
cd /Users/lazydeepak/dev/TerminalBot
npm run dev
```

The dashboard binds to `127.0.0.1:5555` by default and prints its URL. Override the port with `--port`; if the selected port is busy, startup reports the bind error rather than silently choosing another port. It never starts automation automatically. Only Planner URL and Worker session ID are saved as configuration under `~/.local/state/terminalbot/standalone` (or `--runtime PATH`); adapter dependencies are runtime support, while logs and relay state are memory-only. Existing Relay Beacon data and release archives are left untouched.

## Use

The dashboard exposes projects as one card per real project, each holding one connection (Planner conversation URL plus Worker session ID, both replaceable live or stopped). Selecting a card expands its setup funnel in dependency order — /dev folder first (picked, never typed), then Planner conversation, then a Worker session picked title-first from recent OpenCode sessions scoped to that folder, then Save. Each card shows its pair data (GPT, Planner title, Worker, directory, verification state, archived count); Start acts on the selected card and the top Start button names it. Verify checks the funnel without starting automation. Saving a connection while running re-baselines the relay live without stopping; the new conversation starts at Cycle 0 · Total 0. Each project carries learnt detail — ChatGPT project (GPT) identity parsed from its URL plus the worker session's OpenCode project and working directory — with a verification state; replacements must stay inside the project's GPT, and Verify refreshes the stored detail. Project names are system-owned from real /dev folders (derived from the working directory or ChatGPT project, or picked from the folder list) and are never typed. Replacing a connection archives the previous binding as read-only history (newest is valid; archived sessions are reusable and never restored); the active pair takes the conversation title when readable. The operator chooses the worker for a new session — type a session ID or pick from recent sessions. Worker 1/2 labels arrive later. Start is operator-authoritative and always begins a fresh communication session. Before a new run is admitted, the pair journal is checked read-only: a prior uncertain send is verified against its bound destination if a receipt can be confirmed, otherwise it (and any prior in-flight Worker delivery or legacy evidence) is archived under `superseded_uncertain` / `superseded_awaiting_worker` in the pair journal — retained as evidence, never re-sent, never blocking. Legacy unscoped evidence is moved to the evidence archive. Start is never refused because of a prior delivery. Graceful Pause drains the current Worker turn and its return delivery before another dispatch. Emergency Stop blocks further relay actions, but cannot cancel an already-running provider process call.

### Global rules implementation boundary

TerminalBot remains a **single-active-connection** engine. Projects are not run concurrently. Normal starts remain manual and paused by default after restart. The relay uses the bound OpenCode session API as its Worker state source, retries disconnected Worker access immediately and after ten minutes, refreshes then reopens the bound Planner on recovery, and waits two minutes between ordinary unconfirmed-delivery receipt polls. These are source/fake-adapter behaviors, **not** live verification or permission to resume an uncertain operation.

The following global-rule obligations are **not implemented or not independently verified**:

- Rule 3 and Rules 5–7: concurrent pair execution, checking responding Workers across *all* active engines before any shared process restart, a desktop-UI secondary inspection path, and full message/job reconciliation for automatic post-disconnection resume. TerminalBot does **not** terminate shared OpenCode processes as a fallback. An unresponsive Worker stays visibly unavailable; the original session is retried, but a successful identity check alone is not full missed-event reconciliation.
- Rules 12–13: absence cannot currently be proven reliably from the available UI/API snapshots, so uncertain delivery is fenced instead of automatically resent. Other verification methods may require provider support. Manual delivery outside the pair journal (including UI-32) must be reconciled against the bound sessions.
- Rule 14: the visible watermark and pair journal provide IDs, timestamps, hashes, and receipt evidence for automatic dispatches; manual/historical messages, legacy evidence, and a globally coordinated job registry are outside this journal.
- Rules 15–16: there is an opt-in per-project restart auto-resume setting ("Auto-resume after restart"). On dashboard startup automation starts only when the selected project has the setting enabled AND the journal is at a clean boundary: not emergency-stopped, no pending/unresolved/uncertain delivery, no unreconciled Worker report. Any doubt leaves the relay paused and logs a warning; nothing is re-sent or retried. Stop/Pause continue to reset the setting to off, so a Stop is never silently undone by a restart. Project settings are locked while active, except the connection itself, which may be replaced live. Default is paused; no auto-resume is attempted unless the operator opts in per project. There is still no safe-boundary staging of configuration while a Worker operation runs.
- Rules 18–22 and 24: Emergency Stop cannot preempt an already-running external provider call; enforceable approved-model allowlist, model/context telemetry and warning thresholds, or configurable history archive/deletion engine exists. Master receives restrictions but prompt text is **not** a technical permission boundary. Operator approval and infrastructure are needed before granting model-switching or engine-source repair authority.

Do not claim full global compliance or resume the live relay until these gaps are addressed and any uncertain/manual handoff has been reconciled against its actual bound sessions.

On Start, the runner records fresh message baselines. If exactly one side is already active, it waits for that side to complete and relays its message; if both sides are idle, Planner is the default next speaker. If both are active, Start refuses to guess turn order. Worker execution has no arbitrary timeout. Before delivering a Worker report, the runner waits up to ten minutes for Planner generation to finish and the exact conversation composer to be ready; it does not paste or click while Planner is busy. After a confirmed Worker → Planner delivery, Planner has a separate ten-minute response window.

Each Start begins fresh: prior uncertain evidence is archived in the pair journal (never re-sent, never blocking), and the run baselines existing Planner and Worker messages. The pair-specific journal stores raw Planner prompt hashes, attempted delivery evidence before a provider call, and verified receipts. It does not claim to track manually delivered jobs. A completed Planner response with exactly one structured `writing_block` is sent without a semantic authorization gate; zero or multiple blocks trigger one request, then escalation with the Planner response text to the configured Recovery Agent (the existing Master Worker session binding). Recovery Agent decisions require that bound session ID and an explicit final response; CLI exit status alone does not resolve a delivery. Unsafe deliveries stay fenced until verified; do not infer safety to resume from an empty dashboard after a process restart. Only one runner may own the transient process lock at a time.

## Safety and development checks

- The runner and dashboard are independent of Relay Beacon, either Bot checkout, Tailscale, Electron, and mobile hosts.
- `send_chatgpt.js verify` is read-only; `send_chatgpt.js verify-refresh` refreshes the same conversation and reads it again; `send_chatgpt.js submit` clicks once and does not attempt receipt reconciliation. Planner receipt checks poll every five seconds for up to ten minutes, refresh the page, then poll for a second ten-minute window. A single identifiable post-baseline Planner user message confirms receipt; text equality is recorded as diagnostic evidence, not a gate. Multiple post-baseline messages remain ambiguous. Submission is never repeated.
- Worker delivery and completion are identified from the selected OpenCode session export; `opencode run` has no fixed timeout.
- No real provider messaging is performed by automated tests.

```sh
python3 -m unittest discover -v
python3 -m py_compile terminalbot.py terminalbot_dashboard.py terminalbot_runner.py test_dashboard.py test_terminalbot_runner.py
node --check send_chatgpt.js
```
