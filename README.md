# RelayX — independent conversation relay

RelayX (formerly TerminalBot) is a loopback-only ChatGPT Planner ↔ OpenCode Worker relay with multi-project, multi-slot parallel execution over a shared serial FIFO browser transport. It does not call Relay Beacon or its authority service, database, pair registry, or runtime.

## Start

```sh
cd /Users/lazydeepak/dev/RelayX
npm run dev
```

The dashboard binds to `127.0.0.1:5555` by default and prints its URL. Override the port with `--port`; if the selected port is busy, startup reports the bind error rather than silently choosing another port. Tailnet access goes through Tailscale Serve on top of the loopback bind (check `tailscale serve status` for the current hostname and port); never bind the dashboard to the Tailscale IP itself (`RELAYX_HOST` (legacy `TB_HOST`) remains an explicit override only). Never expose it with `tailscale funnel` or to `0.0.0.0` on an untrusted network: the dashboard has no login, and anyone who can reach it can drive the relay. It never starts automation automatically.

State lives in the SQLite database `relayx.db` (WAL mode) under the runtime directory (`~/.local/state/terminalbot/standalone` for existing installs, the canonical RelayX path for fresh ones, or `--runtime PATH`): settings (schema 6 — projects, three fixed slots per project, archived binding history, per-project auto-resume flags, learnt project metadata), pair journals, and cycle ledgers are blob rows in `relayx_store.RelayxStore`. `settings.json` is still dual-written on every save as a mirror (a newer `settings.json` mtime wins on load, so external edits are honoured); the pre-migration `pair-<sha256>.json` / `planner-cycles-<sha256>.json` files remain as a frozen archive, read as fallback only when no store row exists. Adapter dependencies are runtime support, while logs and relay state are memory-only. Existing Relay Beacon data and release archives are left untouched.

## Database management

The Configuration page has a **Database** panel (and `python3 -m relayx_store init|status|verify|vacuum|backup <path>|export <path>|import <path> [--apply-now]` on the CLI) for the SQLite store: read-only status (path, db/wal/shm sizes, journal mode, schema version, row counts, JSON-migration time, staged-import state), Initialize setup for a missing database, `PRAGMA integrity_check`, gated VACUUM, consistent backup creation/download (SQLite backup API, portable single file), and JSON export bundles. Imports (`.db` or export JSON) are validated first, refuse while any pair is running, and are **staged**: they apply at the next dashboard start, after the current database is backed up under `runtime/backups/`; an invalid stage is rejected fail-closed with the live database untouched. Repair similarly stages a re-initialize at the next start, preserving the broken database under `backups/` first — journal rows written after the JSON migration then survive only in that preserved file. Management actions never delete journal rows. Treat every backup/export download as sensitive (it contains all settings, journals, and ledgers) and never hand-edit `relayx.db`, its `-wal`/`-shm` files, or anything under `backups/`.

## Use

Each project maps to a real `/dev` folder and owns three fixed slots — **Development** (`development`), **Misc works** (`misc`), and **Reviewer** (`reviewer`). Engines are keyed by `pair_id` (`App.engines`) with per-slot lock files (`automation-<pair_id>.lock`), so slots and projects can run concurrently over the shared browser transport. `/api/status` keeps the legacy per-project `engines` map (active pair only) and exposes full per-slot state under `pair_engines` (including `planner_observation` and `worker_observation`).

- **Pair-scoped mutations** (`/api/start`, `/api/stop`, `/api/pause`, `/api/resume`, `/api/refresh_planner`, `/api/open_planner`, `/api/emergency_stop`, `/api/approve_stop`, `/api/recovery_dismiss`, `/api/projects/pair/activate`, and stored `/api/verify`) must pin `project_id`; slot operations also pin `pair_id` (there is no selected-project fallback). Omitted `pair_id` targets the project's active pair.
- **Saving project settings** (`/api/projects/save`) uses `id` (not `project_id`) and requires the target to be the currently selected project.
- **Make current** (`/api/projects/pair/activate`) is a non-exclusive default pointer; it never stops or rebuilds engines.

A pair's binding (Planner conversation URL plus Worker session ID) can be rotated at any time without changing the slot's fixed title. Configured Planner URLs and Worker sessions are globally unique across live bindings. Replacing a connection archives the previous binding as read-only history (newest is valid; archived sessions are reusable and never restored). Saving a connection while running re-baselines the relay live without stopping; the new conversation starts at Cycle 0 · Total 0. Each project carries learnt detail — ChatGPT project (GPT) identity parsed from its URL plus the worker session's OpenCode project and working directory — with a verification state; replacements must stay inside the project's GPT, and Verify refreshes the stored detail. Project names are system-owned from real `/dev` folders and are never typed.

Start is operator-authoritative and always begins a fresh communication session. Before a new run is admitted, the pair journal is checked read-only: a prior uncertain send is verified against its bound destination if a receipt can be confirmed, otherwise it (and any prior in-flight Worker delivery or legacy evidence) is archived under `superseded_uncertain` / `superseded_awaiting_worker` in the pair journal — retained as evidence, never re-sent, never blocking. Start is never refused because of a prior delivery. Graceful Pause drains the current Worker turn and its return delivery before another dispatch. Emergency Stop blocks further relay actions, but cannot cancel an already-running external provider process call.

The dashboard uses a **two-rail shell** with an Overview cockpit (identity, flow, endpoint strip, quick actions, and recent activity) above the fleet board, plus a scoped pair/binding drawer for slot configuration (folder picker, Planner URL/title, Worker session picker, auto-resume, binding save/replace, and archived bindings). A shared browser-transport panel shows the current owner, ordered queue, and last outcome from the backend `transport` snapshot. Presentation preferences (display mode, search, sorting, pinning, folding) persist locally; selection never changes automation state. The no-build frontend keeps markup in `index.html`; `dashboard.js` loads shared state, navigation, transport, configuration, cockpit, and app wiring from the ordered `dashboard-*.js` scripts. The server serves these assets with `dashboard.css`. AI model sync reads OpenCode's local `opencode models` list and accepts nested provider/model paths such as `openrouter/aion-labs/aion-3.0`.

### Global rules implementation boundary

RelayX supports **multi-project and multi-slot concurrent execution** over a single shared serial FIFO browser transport. Normal starts remain manual and paused by default after restart. The relay uses the bound OpenCode session API as its Worker state source, retries disconnected Worker access immediately and after ten minutes, refreshes then reopens the bound Planner on recovery, and waits two minutes between ordinary unconfirmed-delivery receipt polls. These are source/fake-adapter behaviors, **not** live verification or permission to resume an uncertain operation.

The following global-rule obligations are **not implemented or not independently verified**:

- Rules 5–7: checking responding Workers across *all* active engines before any shared process restart, a desktop-UI secondary inspection path, and full message/job reconciliation for automatic post-disconnection resume. RelayX does **not** terminate shared OpenCode processes as a fallback. An unresponsive Worker stays visibly unavailable; the original session is retried, but a successful identity check alone is not full missed-event reconciliation.
- Rules 12–13: absence cannot currently be proven reliably from the available UI/API snapshots, so uncertain delivery is fenced instead of automatically resent. Other verification methods may require provider support. Manual delivery outside the pair journal (including UI-32) must be reconciled against the bound sessions.
- Rule 14: the visible watermark and pair journal provide IDs, timestamps, hashes, and receipt evidence for automatic dispatches; manual/historical messages, legacy evidence, and a globally coordinated job registry are outside this journal.
- Rules 15–16: there is an opt-in per-project restart auto-resume setting ("Auto-resume after restart"). On dashboard startup automation starts only when the selected project has the setting enabled AND the journal is at a clean boundary: not emergency-stopped, no pending/unresolved/uncertain delivery, no unreconciled Worker report. Any doubt leaves the relay paused and logs a warning; nothing is re-sent or retried. Stop/Pause continue to reset the setting to off, so a Stop is never silently undone by a restart. Project settings are locked while active, except the connection itself, which may be replaced live. Default is paused; no auto-resume is attempted unless the operator opts in per project. There is still no safe-boundary staging of configuration while a Worker operation runs.
- Rules 18–22 and 24: Emergency Stop cannot preempt an already-running external provider call; no enforceable approved-model allowlist, model/context telemetry and warning thresholds, or configurable history archive/deletion engine exists. Master receives restrictions but prompt text is **not** a technical permission boundary. Operator approval and infrastructure are needed before granting model-switching or engine-source repair authority.

Do not claim full global compliance or resume the live relay until these gaps are addressed and any uncertain/manual handoff has been reconciled against its actual bound sessions.

On Start, the runner records fresh message baselines. If exactly one side is already active, it waits for that side to complete and relays its message; if both sides are idle, Planner is the default next speaker. If both are active, Start refuses to guess turn order. `deliver_worker` uses a bounded `600s` subprocess timeout (`relayx_runner.py`), and `worker_wait_timeout` defaults to `3600s`. Before delivering a Worker report, the runner waits up to `600s` for Planner generation to finish and the exact conversation composer to be ready; it does not paste or click while Planner is busy. After a confirmed Worker → Planner delivery, Planner has a separate `300s` response window (`planner_wait_timeout=300.0`, shortened from `600s` on 2026-12-15).

Each Start begins fresh: prior uncertain evidence is archived in the pair journal (never re-sent, never blocking), and the run baselines existing Planner and Worker messages. The pair-specific journal stores raw Planner prompt hashes, attempted delivery evidence before a provider call, and verified receipts. It does not claim to track manually delivered jobs. A completed Planner response with exactly one structured `writing_block` (or standalone `Next Worker prompt:` section) is sent without a semantic authorization gate; when neither boundary exists, the completed reply is sent in full as the last resort (owner decision 2026-12-20). A reply with no usable text or multiple blocks triggers one request, then escalation with the Planner response text to the configured Recovery Agent (`master_worker_session`). Recovery Agent decisions require that bound session ID and an explicit final response; CLI exit status alone does not resolve a delivery. Unsafe deliveries stay fenced until verified; do not infer safety to resume from an empty dashboard after a process restart.

## Safety and development checks

- The runner and dashboard are independent of Relay Beacon, either Bot checkout, Tailscale, Electron, and mobile hosts.
- `send_chatgpt.js verify` is read-only; `send_chatgpt.js verify-refresh` refreshes the same conversation and reads it again; `send_chatgpt.js submit` clicks once and does not attempt receipt reconciliation. Planner receipt checks poll every five seconds for up to ten minutes, refresh the page, then poll for a second ten-minute window. A single identifiable post-baseline Planner user message confirms receipt; text equality is recorded as diagnostic evidence, not a gate. Multiple post-baseline messages remain ambiguous. Submission is never repeated.
- Worker delivery and completion are identified from the selected OpenCode session export; `deliver_worker` uses a `600s` subprocess timeout.
- No real provider messaging is performed by automated tests.

```sh
python3 -m pytest -q          # full suite (includes node-driven frontend tests)
ruff check .                  # Python lint (F, I, S rules in pyproject.toml)
npm run lint:js               # ESLint on the JS adapters
npm run typecheck             # TypeScript checkJs on chatgpt_composer.mjs
gitleaks detect --source .    # secret scan over git history
npm audit                     # JS dependency vulnerabilities
```

See `AGENTS.md` for agent/operator contracts, runtime state rules, and the Recovery Operator playbook.
