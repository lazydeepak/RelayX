# CURRENT — generated view

<!-- Generated from docs/progress.yaml by scripts/progress_tool.py. Do not edit by hand. -->

Project: RelayX · Schema: relay-beacon/progress@v1

## Current assignment

- **RELAYX-BEACON-ALIGNMENT** — Relay Beacon console alignment (watchlist process)

## Next priority

- **RELAYX-WATCH-CHECKPOINT-CHIPS** — Checkpoint chips (LINKGUARD / WORKER / SUPERVISOR) (ready)

## Counts (fully accepted = Owner accepted)

- Jobs: 78 · fully_accepted: 46 · claimed: 11 · verified: 1 · technically_accepted: 8 · active: 0 · ready: 0 · proposed: 10 · blocked: 0

## Promotable now (dependency-satisfied, documented order)

- (none)

## Blocked

- (none)

## Awaiting Owner acceptance (not fully accepted)

- **RELAYX-WATCH-PROJECT-GROUPED-NAV** (claimed) — Project-grouped nav pane with search + group collapse
- **RELAYX-WATCH-CHECKPOINT-CHIPS** (technically_accepted) — Checkpoint chips (LINKGUARD / WORKER / SUPERVISOR)
- **RELAYX-WATCH-VERIFIED-RUNNING** (claimed) — Verified-running predicate + snapshot freshness states
- **TB-MP-TRANSPORT-SAFEGUARDS** (claimed) — Concern 1 delivery safeguards (foreground before reload, full payload check, actionability diagnostics)
- **TB-LIVE-20261213-SEND-01** (claimed) — Planner Send click timeout incident investigation (15s actionability)
- **TB-LIVE-20261213-COMPOSER** (claimed) — Planner composer-click timeout failures (Worker 2 report, mitigated)
- **TB-MP-UI-OWN-01** (claimed) — Multi-project control ownership presentation concerns (screenshots 2026-12-13)
- **RELAYX-START-FLOW-HONESTY-01** (claimed) — Abort unverified-tab starts before baselines with honest reporting
- **RELAYX-LIVE-REPORTING-01** (claimed) — Live now/next narration on every flow surface
- **RELAYX-LIVE-EVENTS-01** (claimed) — Instant live-events area in the cockpit via SSE push
- **RELAYX-SESSION-GEN-01** (claimed) — Project-aware session generation and slot-aware rename (step 1)
- **RELAYX-LOOP-DETECTOR-01** (technically_accepted) — Loop detector module over relayed messages
- **RELAYX-RELAY-MONITORING-01** (technically_accepted) — Relay Monitoring system (stage 1 — slot health from existing status)
- **RELAYX-BUTTON-AUDIT-REDESIGN-01** (technically_accepted) — Button audit redesign (add/remove/edit/consolidate, wiring and backend hardening)
- **RELAYX-UIUX-FINDINGS-01** (technically_accepted) — RelayX UI/UX findings implementation (Notify disclosure, frozen episodes, context, guidance, binding sequence)
- **RELAYX-UIUX-RECOVERY-GUIDANCE-01** (technically_accepted) — RelayX recovery guidance implementation (auth, awaiting Worker, pending question, Retry labels, feedback surfaces)
- **RELAYX-BUSY-WAIT-RECOVERY-01** (technically_accepted) — Automatic busy-wait recovery (no fence for never-submitted deliveries)
- **RELAYX-WATCH-MOBILE-NAV-CORRECTIVE-01** (verified) — Responsive navigation corrective fixes (visible labels, touch-tablet rail, resize state, focus)
- **RELAYX-UNCONFIGURED-START-GATE-01** (claimed) — Disable Start fresh for slots without Planner/Worker binding
- **RELAYX-WATCH-SIDEBAR-EXCHANGE-VISIBILITY-01** (technically_accepted) — Sidebar exchange count visibility for running slots

## Milestones

- **RELAYX-MULTISLOT** (technically_accepted) — Multi-project multi-slot parallel relay over shared serial FIFO browser transport · fully accepted 25/36
- **RELAYX-BEACON-ALIGNMENT** (active) — Relay Beacon console alignment (watchlist process) · fully accepted 20/30
- **RELAYX-RELAY-RELIABILITY** (active) — Relay delivery and recovery correctness · fully accepted 0/6

Updated from register updated_at: 2026-12-31. Full record: docs/progress.yaml.
Worker duty: update the register + job history with verification measures before reporting complete.
