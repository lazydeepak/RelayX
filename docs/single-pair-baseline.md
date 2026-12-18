# Accepted baseline — single-pair run (2026-12-15)

> **Superseded snapshot:** Multi-slot parallel running within a project is now
> supported (`AGENTS.md`, `test_multi_slot.py`), `deliver_worker` has a bounded
> `600s` subprocess timeout (`8081b76`), and `pair_engines` exposes cached
> `planner_observation` (`832d579`). Treat this file as the historical
> 2026-12-15 baseline record.

This records the configuration and behaviour accepted as the TerminalBot
single-pair operating baseline. Anything outside it is a deliberate change,
not drift.

## Code baseline

- HEAD `f55426c` ("Keep Planner response deadline after confirmed
  delivery"), pushed to `origin/main` and even with it when this note was
  recorded. The last two engine fixes are part of the baseline:
  - stale Worker `busy` after an aborted turn no longer blocks admission
    (`b682737`)
  - a confirmed Planner delivery keeps its response deadline, so the
    ten-minute Planner timeout and local recovery fire (`f55426c`)

## Runtime baseline (snapshot 2026-12-15 12:22 JST)

- Exactly one pair runs: **OdareHub · Development** (current slot).
  - Planner: OdareHub GPT conversation
    `6b201d90-42e4-83ee-ba1f-87ae20d2ecb5` ("OdareHub development setup"),
    rotated in on 2026-12-15; the previous 232-exchange conversation is
    archived history, never re-sent.
  - Worker: `ses_e205e8673ffemmymyYO5kUG1t5` — deliberately kept across the
    URL rotation; Worker context is managed by OpenCode session compaction.
  - At acceptance: 46 exchanges on the rotated conversation, no unresolved
    deliveries, no errors, no open recovery requests. The ten-minute
    Planner timeout recovery was observed firing successfully live.
- **Bot project stopped** (its Development/Misc bindings remain configured
  standby history; Reviewer unconfigured). OdareHub Misc works and Reviewer
  slots are unconfigured standby.
- One current pair runs per project (phase 1); the shared browser transport
  remains serial. Parallel multi-project running is not part of this
  baseline.

## Semantics in force

- **Start** = fresh session: new Planner kickoff, Cycle resets, Total kept
  per Planner conversation, paused position discarded, unconfirmed
  deliveries archived as evidence and never re-sent.
- **Resume** = continue a paused pair's remembered turn only; no kickoff,
  counters/position kept, refused while a delivery is unresolved.
  After Stop, Resume is unavailable — use Start fresh.

## Rotation trigger

Rotate the Planner URL (manual binding rotation on the current slot) when
exchanges approach roughly 150–200, or earlier if Planner replies visibly
degrade/stall. The cockpit counters show a soft "Planner rotation due"
reminder at ~150 exchanges (2026-12-15). Automatic "max length nears"
monitoring remains a deferred separate story and is not in this baseline.
Worker rotation is not routine. The Planner response window is 300s
(refresh-probe recovery), shortened from 600s on 2026-12-15. ChatGPT's
temporary conversation-load limit is classified separately
(`load_limited`): the relay backs off (300s doubling to an 1800s cap)
instead of refresh-looping, pending reports are preserved, and delivery
resumes only after the conversation loads again. Reloads are coordinated
through a shared per-conversation adapter gate (refresh/reopen/submit
reloads are deferred while load-limited, and a submit right after a fresh
refresh skips its reload), every automated reload is activity-logged with
its initiating mechanism, and operational dashboard mutations must pin
an explicit `project_id` (no selected-project fallback).

## Explicitly out of baseline

- Bounded-read Host projection defect (separate P2 workstream).
- Reviewer (or any second slot) running in parallel within a project.
- Automatic Planner rotation.

## Multi-project addendum (2026-12-15 afternoon)

Multi-project parallel running is now the operating mode; the
within-project rule is unchanged (exactly one current slot per project,
Misc/Reviewer standby — no multi-slot parallel within a project).

- Bot Development and OdareHub Development run concurrently on their
  per-project engines over the shared serial browser transport.
- Bot Development was rotated live to Bot-Dev-1
  (`c/6b201b52-f178-83e8-9bf0-d80efc734f20`, same Worker session) on
  2026-12-15; the previous conversation is archived history. That
  Planner needed one in-conversation guidance message to emit structured
  "Next Worker prompt" writing blocks instead of `NEXT:`/`TASK:` prose;
  after guidance it cycles normally.
- Evidence by ~14:18 JST: Bot completed 4 cycles on the new URL while
  OdareHub advanced 47 -> 52 in parallel, with no unresolved deliveries
  or errors. Long Worker turns (15+ minutes, e.g. Bot verification
  tasks) are normal progress, not stalls.
- The single-pair snapshot above remains the historical record of the
  first accepted baseline.

## Changing the baseline

Switching the running pair/project, rotating a binding, or changing
Start/Resume/transport semantics supersedes this note: record the new
state here (or a dated successor) in the same commit as the change.
