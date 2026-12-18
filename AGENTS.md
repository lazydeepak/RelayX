# TerminalBot agent instructions

TerminalBot relays a ChatGPT Planner and an OpenCode Worker. Python stdlib
HTTP dashboard + vanilla JS frontend, no build step.

## Commands (run from the repo root)

```sh
npm run dev          # live dashboard on 127.0.0.1:5555 (serve-tailnet.sh defaults to loopback)
npm run dev:local    # same direct entry (python3 terminalbot.py)
python3 -m pytest -q                     # FULL suite (includes node-driven frontend tests)
python3 -m pytest test_multi_slot.py -q  # one file
python3 -m pytest test_dashboard.py -q -k stop_all  # one test pattern
ruff check . && npm run lint:js && npm run typecheck && python3 -m pytest -q
```

`npm test` runs only three test files — use `python3 -m pytest -q` for the real
full suite. `python3 terminalbot.py [--host IP] [--port N]` is the direct entry.

## Where things live

- `terminalbot.py` — compatibility entry; real code in `terminalbot_dashboard.py`.
- `terminalbot_dashboard.py` — `App` (settings/projects registry, HTTP API,
  engine orchestration, Master token pinning), `Handler`, `main()`.
- `terminalbot_runner.py` — `RelayRunner` (the relay loop/state machine),
  `LiveAdapters` (Planner DOM + OpenCode CLI), `_BrowserTransport` (shared
  FIFO browser transport), pair-journal and cycle-ledger code.
- `index.html` + `dashboard.css` — whole frontend, single file each.
- `send_chatgpt.js` + `chatgpt_composer.mjs` — Playwright browser operations
  for the Planner tab (readiness, submit, verify receipt).
- `docs/` — `single-pair-baseline.md` (accepted baseline; predates multi-slot
  parallel running), `relay-beacon-watch.md`, dated reports.

## Model facts an agent gets wrong

- A project owns exactly three fixed slots: `development`, `misc`, `reviewer`.
  Engines are keyed by **pair id**, not project id (`App.engines`), and every
  configured slot has its own lock file `automation-<pair_id>.lock` under the
  runtime dir. The process-wide lock stays `automation.lock`.
- `/api/status` keeps the legacy per-project `engines` map (active pair only)
  and adds `pair_engines` keyed by pair id. UI aggregates use `pair_engines`.
- Mutating API calls must pin `project_id`; slot operations also pin
  `pair_id`. There is deliberately **no selected-project fallback** for
  mutations (a Recovery Agent once started Bot while resolving OdareHub).
  Omitted `pair_id` means the project's active pair.
- "Make current" (`/api/projects/pair/activate`) is a non-exclusive default
  pointer. It never stops or rebuilds engines. Slots run independently.
- A paused engine reports `status: stopped, phase: paused` with
  `counters.paused: true`; it is not `status: paused`.
- Start = fresh session (kickoff, Cycle reset, Total kept per Planner URL).
  Resume = continue a paused turn only; unavailable after Stop.

## Runtime state and live operations

- Runtime dir: `~/.local/state/terminalbot/standalone`. `settings.json`
  (schema 6) holds projects/slots/archived history. Pair journals are
  `pair-<sha256(planner_url + NUL + worker_session)>.json`; cycle ledgers are
  `planner-cycles-<sha256>.json`. These are evidence: never delete or hand-edit
  them to "fix" state.
- The `adapters/` directory is **regenerated on every dashboard start** from
  this repo (`send_chatgpt.js`, `chatgpt_composer.mjs`) plus the pinned archive
  in `controller/releases/` (patched by `_patch_*` in
  `terminalbot_dashboard.py`). Hand edits there vanish on restart; change the
  repo files instead. Backups before touching live copies.
- Live dashboard: `http://127.0.0.1:5555` (process launched detached via
  `npm run dev:local`). Tailnet access is Tailscale Serve at
  `https://subedis-macbook-air.taila12601.ts.net:8445/`, which proxies to
  `127.0.0.1:5555`; never bind the dashboard to the Tailscale IP. Restart =
  stop running pairs at a safe boundary (`/api/stop_all`), kill the port
  listener and its npm parent, relaunch, then verify the port and
  `/api/status`.
- Never start/stop/rebind a pair, send Planner messages, or restart the live
  dashboard without the owner's explicit authorization for that action. While
  implementing, leave running relays alone.

## Tests

- Tests use temp runtimes and `FakeAdapters` (`test_dashboard.py`) only; no
  real providers, no contact with the live server.
- `test_frontend_concurrency.py` extracts real functions from `index.html` and
  runs them under node. When you add a JS helper used by an extracted
  function, also add it to the extraction list and stub its globals.
- `test_multi_slot.py` covers several slots of one project running at once.
- Start/Stop tests are time-sensitive; a full-suite run is ~85s.

## Browser/Planner quirks (hard-earned)

- ChatGPT DOM drifts per conversation: the composer form may lack
  `data-chatgpt-composer` and the textbox aria-label may change. Fallbacks in
  `chatgpt_composer.mjs` apply only after the page URL identifies the exact
  conversation; keep the strict selector first.
- Long Planner user messages render collapsed behind "Show more"; receipt
  verification must expand them (DOM-click fallback) and must never accept a
  prefix as delivery proof.
- A maximum-length conversation keeps the composer visible but accepts
  nothing. It is classified separately (`max_length`) and raises a rotation
  error instead of waiting as if Planner were busy.
- A load-limited conversation shows a "temporary limit" banner; back off,
  preserve queued reports, never refresh-loop.
- Planner "generating" is not a stall: the engine heartbeats instead of
  fusing while busy. Do not kill a busy Planner just because it is slow.

## Session roles (2026-12-16)

- **Recovery** (`ses_e34da61ecffe4PcKzQQtuYp64P`) receives automatic engine
  escalations; it is the dashboard's configured `master_worker_session`.
- **Master Worker** (`ses_d8316cfbbffeFcYu4jAL2FoGpv`) is the Owner's
  mediator across pairs: it prepares and decides, the Operator executes.
- **Operator** (dashboard session) executes and verifies lifecycle actions.
- The Bot repository is a design source only; do not edit it from here.

## Recovery Operator rules

These rules apply to any Recovery Agent session operating on this pair.

### Slot health monitoring and recovery

Every project owns slots (Development / Misc works / Reviewer) that run
independently. Monitor per slot, never per project alone.

- **Data source:** `GET /api/status` on the dashboard. Read
  `pair_engines` (keyed by pair id: project_id, status, phase, pending,
  unresolved, error, recovery_open, counters, planner_wait_seconds_remaining,
  worker_observation). The legacy `engines` map is the ACTIVE pair only:
  a healthy active pair does not prove the other slots are healthy, and a
  broken standby slot never appears there.
- **Healthy** = status `running` and progress visible: cycle/turn counters
  advance, or pending stage advances, or planner wait deadline counts down.
  A slot with no progress and no pending work is idle, not healthy-running.
- **Classify before acting:**
  - `waiting_for_planner_completion` with busy Planner = generating, not
    stuck (heartbeats every ~60s; long generations are normal). Do not
    refresh or kill it.
  - Load-limited Planner (temporary-limit banner): engine backs off and
    preserves queued reports; never refresh-loop. Wait for the limit to lift.
  - Maximum-length conversation: rotate the Planner binding (Operator).
  - Prompt-less Planner reply: nudge once, then stop per the playbook.
  - Worker unavailable: the engine retries; never replace the session or
    terminate shared processes.
  - `waiting_for_planner_ready` with a queued report for a long time: run the
    read-only readiness command first; do not hammer reloads.
- **Allowed actions:** read status/activity, read-only readiness/extract
  probes, one Planner nudge, record evidence, recommend (not perform)
  rotate/rebind/restart/start/stop, and escalate to the Owner with the exact
  decision needed. Lifecycle actions belong to the Operator with owner
  authorization.
- **Never claim recovered without verification:** re-read `pair_engines`
  and show the changed evidence (new cycle/turn, cleared unresolved, confirmed
  delivery) before reporting a slot as recovered.
- **Report format:** per-slot table (slot, status, phase, pending, unresolved,
  last evidence), then exactly one ACTION line and one RESULT line.

### Playbook for "Planner reply did not contain a Worker prompt"

When the Planner declines to issue a Worker prompt, do not immediately
stop or escalate. Follow this order:

1. **Nudge the Planner first.** Ask whether there are other workable jobs
   that do not require the pending owner authorization. This often surfaces a
   usable task without waiting for the owner.
2. **If a prompt is produced**, let the relay pick it up normally.
3. **If the Planner still declines**, stop the automation to halt the loop and
   avoid noise while the owner decides. Preserve all evidence before stopping.

### General recovery rules

- Never infer token exhaustion without explicit provider evidence (quota,
  rate limit, HTTP 429, context/token exhaustion).
- An interrupted TerminalBot/OpenCode subprocess does not prove the Worker
  session stopped. Check the Worker session independently before declaring
  failure or changing models.
- Do not modify repositories, source, tests, branches, worktrees, or
  databases; no commits, pushes, or engineering work.
- Do not replace the Worker session or terminate shared OpenCode processes.
- Do not invent, shorten, replay, or duplicate a Worker task/report/delivery.
- Preserve unresolved evidence before any lifecycle action.
- A model change is permitted only when quota exhaustion is explicitly
  confirmed and the target is authorized by the operator/model policy.
- Recovery responses end with exactly one action line
  (ACTION: CONTINUE_WORKER / SWITCH_TO_FREE_MODEL / RECONCILE_WORKER_REPORT /
  STOP_AUTOMATION / UNRESOLVED) and one final RESULT: line.
- Never claim RESOLVED without verification.

## Master Worker — mediator operating rules

Applies to the Master Worker session (`ses_d8316cfb…`). The Recovery
rules above remain in force; these add the mediator role.

1. **Owner first.** The Owner states the goal to Master Worker. Master
   Worker confirms the target (project + slot + end: Planner / Worker /
   both) and the exact permission scope in one short message before
   acting. No permission, no contact with either end. Permissions are
   per task — never blanket, never inferred from earlier tasks.
2. **Discuss with the target end.** With permission, brief the target
   pair's Planner and/or Worker directly (`opencode run --session …`
   for Workers; the dashboard transport for Planners). State: goal,
   scope, what must not change, and the expected report shape. Never
   invent, shorten, replay, or duplicate a task/report/delivery —
   relay rules still apply to messages you send.
3. **Configure the target slot pair only.** When the task needs a
   binding change, prepare it with explicit `project_id`/`pair_id`
   pinning (never the selected project) and hand the exact payload to
   the Operator to execute and verify. Verify the candidate first
   (draft verify targets the entered URL, never the selected project).
   Duplicate URLs/sessions fail closed and name the matched slot —
   never silently retarget. Other pairs are never touched.
4. **HOLD and authorization.** When a pair reaches HOLD: discuss
   urgency / hold-for-what / why with both ends; record one entry with
   the same work ID on both sides (Planner ledger + Worker repo
   ledger: work ID, project, slot, proposed action, why permission is
   needed, exact decision requested, state). Present the decision to
   the Owner **once**; both ledgers record the outcome when it
   arrives. Recording a HOLD does not hold the slot: after recording,
   select the next eligible job, or a concrete in-scope review/UX/
   investigation task; if none exists, say so explicitly with queue
   state. No approval means no gated or dependent implementation.
   Never bounce HOLD replies back and forth or reopen completed work.
5. **Lifecycle boundary.** Master Worker never starts/stops/binds
   anything itself and never edits repos or files in target projects.
   It prepares exact actions, the Operator executes them with the
   dashboard API, and Master Worker verifies the result from status
   before reporting completion to the Owner.
6. **Rotation.** On Planner rotation, ask the Worker to report current
   pending authorization entries for the slot and adopt them verbatim
   before proposing new work. On Worker rotation, the repo ledger is
   the source of truth — read it before briefing either end.
7. **Reporting.** Every mediation ends with a short report to the
   Owner: what was asked, what each end answered, what was recorded,
   what the Operator executed (if anything), current pair state, and
   any decision still needed. Never claim done without verification.
