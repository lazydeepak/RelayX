# RelayX agent instructions

RelayX (formerly TerminalBot) relays a ChatGPT Planner and an OpenCode Worker. Python stdlib
HTTP dashboard + vanilla JS frontend, no build step.

## Documentation gate — no change without its documentation update

Any change must land with its documentation/register update in the same
change (active job evidence in the register, decision records, and
affected docs as applicable). If you cannot identify the documentation
update for a change, the write is not allowed: stop and obtain an
explicit recorded Owner/Planner waiver in the register first. Never
commit, push, or report complete an undocumented change; a self-declared
"no documentation applies" is not a waiver. (Adopted from Relay Beacon
DDD-DEC-06.)

## Commands (run from the repo root)

```sh
npm run dev          # live dashboard on 127.0.0.1:5555 (serve-tailnet.sh defaults to loopback)
npm run dev:local    # same direct entry (python3 relayx.py)
python3 -m pytest -q                     # FULL suite (includes node-driven frontend tests)
python3 -m pytest test_multi_slot.py -q  # one file
python3 -m pytest test_dashboard.py -q -k stop_all  # one test pattern
ruff check . && npm run lint:js && npm run typecheck && python3 -m pytest -q
```

`npm test` runs only three test files — use `python3 -m pytest -q` for the real
full suite. `python3 relayx.py [--host IP] [--port N]` is the direct entry.

Check-chain prerequisites: run `npm install` first (eslint/tsc), and `ruff` is
installed separately (configured in `pyproject.toml` but not a declared
dependency). Automated CI runs the same four checks (`ruff check .`,
`npm run lint:js`, `npm run typecheck`, `python3 -m pytest -q`) in
`.github/workflows/ci.yml` on push/PR to `main`.

## Where things live

- `relayx.py` — entry point; real code in `relayx_dashboard.py`. `terminalbot.py`, `terminalbot_dashboard.py` and `terminalbot_runner.py` are legacy compatibility aliases (one implementation, no duplicate state).
- `relayx_dashboard.py` — `App` (settings/projects registry, HTTP API,
  engine orchestration, Master token pinning), `Handler`, `main()`.
- `relayx_runner.py` — `RelayRunner` (the relay loop/state machine),
  `LiveAdapters` (Planner DOM + OpenCode CLI), `_BrowserTransport` (shared
  FIFO browser transport), pair-journal and cycle-ledger code.
- `index.html` + `dashboard.css` — whole frontend, single file each.
- `send_chatgpt.js` + `chatgpt_composer.mjs` — Playwright browser operations
  for the Planner tab (readiness, submit, verify receipt).
- `docs/` — `single-pair-baseline.md` (accepted baseline; predates multi-slot
  parallel running), `relay-beacon-watch.md`, dated reports.

## Model facts an agent gets wrong

- A project owns three canonical slots (`development`, `misc`, `reviewer`) plus
  any user-added custom slots; `_fixed_pair_slots` always normalizes the
  canonical three in. Engines are keyed by **pair id**, not project id
  (`App.engines`), and every configured slot has its own lock file
  `automation-<pair_id>.lock` under the runtime dir. The process-wide lock
  stays `automation.lock`.
- `/api/status` keeps the legacy per-project `engines` map (active pair only)
  and adds `pair_engines` keyed by pair id. UI aggregates use `pair_engines`.
- Pair-scoped actions (`/api/start`, `/api/stop`, `/api/pause`, `/api/resume`,
  `/api/refresh_planner`, `/api/open_planner`, `/api/emergency_stop`,
  `/api/approve_stop`, `/api/recovery_dismiss`, `/api/projects/pair/activate`,
  stored `/api/verify`) must pin `project_id`; slot operations also pin
  `pair_id`. There is deliberately **no selected-project fallback** for these
  (a Recovery Agent once started Bot while resolving OdareHub). Omitted
  `pair_id` means the project's active pair.
- `/api/projects/save` is different: an existing target is identified with
  `id` (not `project_id`), and it must also be the **selected** project
  (`Only the selected project can be updated`). Select it immediately before
  saving; the save revalidates and fails with
  `Selection changed during save; retry` if selection moved.
- "Make current" (`/api/projects/pair/activate`) is a non-exclusive default
  pointer. It never stops or rebuilds engines. Slots run independently.
- A paused engine reports `status: stopped, phase: paused` with
  `counters.paused: true`; it is not `status: paused`.
- Start = fresh session (kickoff, Cycle reset, Total kept per Planner URL).
  Resume = continue a paused turn only; unavailable after Stop.

## Runtime state and live operations

- Runtime dir: `~/.local/state/terminalbot/standalone` (existing installs).
  The primary store is SQLite `relayx.db` (WAL; `-wal`/`-shm` sidecars) via
  `relayx_store.RelayxStore`: settings (schema 6), pair journals, and cycle
  ledgers are rows there. `settings.json` is a dual-written mirror (newer
  mtime wins load); `pair-<sha256>.json` and `planner-cycles-<sha256>.json`
  files are the frozen pre-migration archive and fallback reads only. All of
  these are evidence: never delete or hand-edit them (or `relayx.db*`) to
  "fix" state. Database management lives in the Configuration page Database
  panel and `python3 -m relayx_store …` (status/setup, verify, backup,
  export, staged import applied at the next boot after a pre-import backup
  under `backups/`, repair-on-restart, gated VACUUM); no management action
  deletes journal rows.
- The `adapters/` directory is **regenerated on every dashboard start** from
  this repo (`send_chatgpt.js`, `chatgpt_composer.mjs`) plus the pinned archive
  in `controller/releases/` (patched by `_patch_*` in
  `relayx_dashboard.py`). Hand edits there vanish on restart; change the
  repo files instead. Backups before touching live copies.
- Live dashboard: `http://127.0.0.1:5555` (process launched detached via
  `npm run dev:local`). Tailnet access is Tailscale Serve (see
  `tailscale serve status` for the current hostname:port), which proxies to
  `127.0.0.1:5555`; never bind the dashboard to the Tailscale IP.
- Restart procedure (FULL dashboard restart only): stop all running pairs
  (`/api/stop_all` is correct here, unlike single-pair incidents; Stop is
  immediate and can fence an in-flight adapter call as uncertain, so Pause
  first if a turn must finish); find the listener with
  `lsof -nP -iTCP:5555 -sTCP:LISTEN` and verify its command line is
  `relayx.py` (or the legacy `terminalbot.py` shim during the rename) before killing it; also stop its launcher parent (the npm
  wrapper when started via npm); relaunch, then verify the port and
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
  erroring or fencing while busy. Do not kill a busy Planner just because it
  is slow.

## Session roles (snapshot 2026-12-19)

`/api/status.master_worker_session` is authoritative for the Recovery id;
verify the Master Worker id before use.

- **Recovery** (`ses_e34da61ecffe4PcKzQQtuYp64P`) receives automatic engine
  escalations; it is the dashboard's configured `master_worker_session`.
- **Master Worker** (`ses_d8316cfbbffeFcYu4jAL2FoGpv`) is the Owner's
  mediator across pairs: it prepares and decides, the Operator executes.
- **Operator** (dashboard session) executes and verifies lifecycle actions.
- The Bot repository is a design source only; do not edit it from here.

## Recovery Operator rules

These rules apply to any Recovery Agent session, whichever pair it is
handling.

### Slot health monitoring and recovery

Every project owns slots (canonical Development / Misc works / Reviewer plus
any custom slots) that run independently. Monitor per slot, never per project
alone.

- **Data source:** `GET /api/status` on the dashboard. Read
  `pair_engines` (keyed by pair id: project_id, status, phase, pending,
  unresolved, error, recovery_open, counters, planner_wait_seconds_remaining,
  planner_observation, worker_observation). The legacy `engines` map is the
  ACTIVE pair only: a healthy active pair does not prove the other slots are
  healthy, and a broken standby slot never appears there.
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
  - Prompt-less or ambiguous Planner reply: the relay re-asks once
    automatically; ordinary prose is otherwise dispatched in full. As
    Recovery, make at most one specific nudge, then stop per the playbook.
  - Worker unavailable: the engine retries; never replace the session or
    terminate shared processes.
  - `waiting_for_planner_ready` with a queued report for a long time: run the
    read-only readiness command first; do not hammer reloads.
- **Allowed actions:** read status/activity, read-only readiness/extract
  probes, one specific Planner nudge (the relay already sent the generic
  re-ask), record evidence, recommend (not perform)
  rotate/rebind/restart/start/stop, and escalate to the Owner with the exact
  decision needed. Lifecycle actions belong to the Operator with owner
  authorization — the only exception is the pinned promptless-loop stop in
  the playbook below, which never uses `/api/stop_all`.
- **Never claim recovered without verification:** re-read `pair_engines`
  and show the changed evidence (new cycle/turn, cleared unresolved, confirmed
  delivery) before reporting a slot as recovered.
- **Report format:** per-slot table (slot, status, phase, pending, unresolved,
  last evidence), then exactly one ACTION line and one RESULT line.

### Playbook for "Planner reply did not contain a Worker prompt"

A reply is dispatchable only when exactly one prompt is found: one non-empty
`writing_blocks` entry, a standalone `Next Worker prompt:` section, or (last
resort, owner decision 2026-12-20) the complete reply text when neither
explicit boundary exists. The relay delivers text verbatim and never
interprets `<WritingBlock>` tag syntax as markup.

The relay handles the first promptless (zero or ambiguous) reply itself: it
sends "Worker prompt not found. Please generate the next Worker prompt." once
and only escalates if the next reply is still promptless. When you receive
that escalation, do not immediately stop; follow this order:

1. **Make at most one specific nudge.** Ask whether there are other workable
   jobs that do not require the pending owner authorization, or ask the
   Planner to re-emit the prompt as the writing-block widget. This often
   surfaces a usable task without waiting for the owner. Exception: a
   load-limited Planner (temporary-limit banner) is not nudged — it is not
   loading at all; back off instead.
2. **If a dispatchable prompt is produced**, let the relay pick it up
   normally.
3. **If the Planner still declines**, stop **this pair's** automation to halt
   the loop: `POST /api/stop` with pinned `project_id` + `pair_id`, never
   `/api/stop_all`. Preserve all evidence before stopping. The Owner decides
   the rest.

### General recovery rules

- Never infer token exhaustion without explicit provider evidence (quota,
  rate limit, HTTP 429, context/token exhaustion).
- An interrupted RelayX/OpenCode subprocess does not prove the Worker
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

## Planner–Worker agreement and authority

Planner and Worker must discuss the goal, implementation, risks and
acceptance criteria until they reach sufficient technical agreement.
Within the Owner's delegated scope, that agreement authorizes
implementation, testing, corrections and documentation without repeated
Owner permission. The delegated scope is the Owner-stated goal and
permission scope for the assignment (see Master Worker rule 1); outside
it, permission is required per task.

### Agreement gate before implementation

A completion claim or one-sided proposal is not an agreement. Planner and
Worker must exchange substantive analysis and explicitly agree before
implementation begins. The discussion must cover:

- the goal, bounded scope, exclusions, constraints, acceptance evidence,
  and stop conditions;
- viable approaches, including the simplest feasible option, with a
  reasoned choice based on impact, feasibility, risk/security,
  dependencies, and maintenance cost as relevant;
- expected user and system effects, failure handling, and how the result
  will be verified.

If material questions or disagreements remain, continue targeted
discussion and analysis until resolved. Either role may challenge the
proposed approach. Record the agreed objective, scope, exclusions,
acceptance evidence, and stop condition in the assignment's native
record before implementation.

After explicit agreement, proceed with implementation, testing, ordinary
in-scope corrections, and documentation without asking the Owner to
authorize each change. Agreement uses only authority already delegated by
the Owner. It never expands that scope or authorizes lifecycle actions,
external communication, or other work that separately requires Owner
authorization. Escalate only the exact unresolved decision that exceeds
delegated authority, materially changes direction, carries significant
risk, or requires such separate authorization.

Escalate to the Owner only decisions that exceed delegated authority,
materially change project direction, introduce significant risk, or
require authorization for external actions. Ordinary technical issues
inside the agreed scope are resolved by Planner and Worker within the
same assignment, not bounced to the Owner.

Before requesting Owner acceptance, verify the complete user goal
through real backend wiring, usable UI/UX, end-to-end behavior and
failure handling. A worker-level (technical) acceptance claim without
that verification is not valid; record the verification evidence in the
register (see docs/progress.yaml).

## Master Worker — mediator operating rules

Applies to the Master Worker session (snapshot id `ses_d8316cfb…`;
session ids rotate — verify the current one before targeting a session). The
Recovery rules above remain in force; these add the mediator role.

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
   pinning (never rely on the selected project as the target) and hand
   the exact payload to the Operator to execute and verify. Remember
   `/api/projects/save` uses `id` and requires the target to be selected
   immediately before the save (see Model facts). Verify the candidate
   first (draft verify targets the entered URL, never the selected
   project). Duplicate URLs/sessions fail closed and name the matched
   slot — never silently retarget. Other pairs are never touched.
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

## Relay Beacon managed development (documentation)

Project state for Beacon-managed development lives in `docs/progress.yaml`
(Relay Beacon progress format v1; adapter map: `.relay-beacon/manifest.yaml`).
`docs/CURRENT.md` is a generated view — regenerate with
`python3 scripts/progress_tool.py generate` after register edits and
validate with `python3 scripts/progress_tool.py check` (requires PyYAML).
This AGENTS.md playbook remains authoritative for runtime/operator rules;
the register tracks milestones/jobs/acceptance state, seeded from
`docs/relay-beacon-watch.md`. Nothing is fully accepted until the Owner
accepts it. Worker-level technical acceptance recorded in the register
(status `technically_accepted` with measured verification evidence) is
not Owner acceptance: keep `acceptance.owner.state` pending and report
the job as technically accepted with Owner acceptance pending
separately; never record or imply `fully_accepted` without explicit
recorded Owner acceptance. Agents fill roles (Planner, Worker, Reviewer, Master, Host,
Recovery/Operator sessions) — role is an assignment, never inferred from
agent type or connection; verify the Master Worker session id via
`/api/status` before use (see Session roles above). Raw conversation
archive: `.relay-beacon/conversations/` (Beacon-owned, bodies gitignored).
Runtime state (`~/.local/state/terminalbot/standalone/`) stays outside the
repo exactly as described below; pair journals/cycle ledgers are evidence
and are never hand-edited.

## Maintaining this file

- Durable rules only: prefer `/api/status` or `docs/` for live state (which
  pair is active, current hostname, current session ids). If a volatile value
  must appear here, mark it as a snapshot with an authority pointer.
- One rule per incident, phrased so compliance is checkable; prune rules
  that no longer apply in the same pass.
- Volatile identifiers get a snapshot marker and an authority pointer.
- Re-audit on every change: links resolve, commands run, claims match code.
