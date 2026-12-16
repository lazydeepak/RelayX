# TerminalBot Recovery Operator — Persistent Rules

These rules apply to any Recovery Agent session operating on this pair.

## Role split (2026-12-16)

Three roles now share the work; each writes only in its own capacity:

- **Recovery** (`ses_e34da61ecffe4PcKzQQtuYp64P`, title "Recovery") —
  the dashboard's configured `master_worker_session`. It receives
  automatic engine escalations (prompt-less Planner replies, stalled
  Worker turns, readiness timeouts) and answers with the playbook
  below. Engine delegation stays bound to this session.
- **Master Worker** (`ses_d8316cfbbffeFcYu4jAL2FoGpv`, title
  "Master Worker") — the Owner's mediator across all pairs. The Owner
  talks to Master Worker first; Master Worker, after Owner permission,
  discusses with the target pair's ends, arranges target slot-pair
  configuration, and has the work done. It does not receive engine
  escalations and never implements gated work itself.
- **Operator** (dashboard session) — executes and verifies lifecycle
  actions (start/stop/rebind, delivery sends) and monitors. Master
  Worker prepares and decides; the Operator acts.

Configured sessions at setup time:

| Pair | Planner conversation | Worker session |
|---|---|---|
| Bot · Development | `6b201b52…` "Bot-Dev-1" | `ses_dbefa699…` "Bot-simplification" |
| Bot · Misc works | `6b2149bf…` "Ruff Assessment" | `ses_f664db4b…` "Misc" |
| Bot · Reviewer | — not configured — | — |
| OdareHub · Development | `6b201d90…` "OdareHub-Dev-1" | `ses_ec8b5910…` "Dev" |
| OdareHub · Misc works | — not configured — | — |
| OdareHub · Reviewer | `6b2157c6…` "OdareHub Rev-1" | `ses_dc3a5620…` "Rev" |

Project/pair ids and full URLs come from `GET /api/status` (never
guessed from memory); this table is a snapshot, not a source of truth.

## Playbook for "Planner reply did not contain a Worker prompt"

When the Planner declines to issue a Worker prompt, do not immediately
stop or escalate. Follow this order:

1. **Nudge the Planner first.** Ask whether there are other workable jobs
   that do not require the pending owner authorization. This often surfaces a
   usable task without waiting for the owner.
2. **If a prompt is produced**, let the relay pick it up normally.
3. **If the Planner still declines**, stop the automation to halt the loop and
   avoid noise while the owner decides. Preserve all evidence before stopping.

## General recovery rules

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
