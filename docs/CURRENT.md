# CURRENT — generated view

<!-- Generated from docs/progress.yaml by scripts/progress_tool.py. Do not edit by hand. -->

Project: RelayX · Schema: relay-beacon/progress@v1

## Current assignment

- **RELAYX-BEACON-ALIGNMENT** — Relay Beacon console alignment (watchlist process)

## Next priority

- **RELAYX-WATCH-CHECKPOINT-CHIPS** — Checkpoint chips (LINKGUARD / WORKER / SUPERVISOR) (claimed)

## Counts (fully accepted = Owner accepted)

- Jobs: 58 · fully_accepted: 0 · claimed: 30 · verified: 4 · technically_accepted: 11 · active: 7 · ready: 0 · proposed: 4 · blocked: 0

## Promotable now (dependency-satisfied, documented order)

- (none)

## Blocked

- (none)

## Awaiting Owner acceptance (not fully accepted)

- **RELAYX-WATCH-FIXED-SLOTS** (technically_accepted) — Fixed pair slots (development/misc/reviewer)
- **RELAYX-WATCH-SLIM-TITLEBAR** (technically_accepted) — Slim titlebar: status, attention bell, activity, stop-all
- **RELAYX-WATCH-NAV-PANE** (technically_accepted) — Collapsible navigation pane
- **RELAYX-WATCH-PROJECT-GROUPED-NAV** (claimed) — Project-grouped nav pane with search + group collapse
- **RELAYX-WATCH-COCKPIT** (technically_accepted) — Coordination cockpit promoted to Overview; fleet board in Projects
- **RELAYX-WATCH-SLOT-TIMERS** (technically_accepted) — Per-slot timers/exchange counters on fleet rows
- **RELAYX-WATCH-CHECKPOINT-CHIPS** (claimed) — Checkpoint chips (LINKGUARD / WORKER / SUPERVISOR)
- **RELAYX-WATCH-RECENT-ACTIVITY** (technically_accepted) — Recent activity card (last 4, direction/outcome labels)
- **RELAYX-WATCH-MOBILE-SELECTOR** (technically_accepted) — Mobile selector (grouped dropdown + active-pair tabs, <=760px)
- **RELAYX-WATCH-MOBILE-NAV** (technically_accepted) — Mobile navigation (<=760px bottom bar + popover menu)
- **RELAYX-WATCH-VERIFIED-RUNNING** (claimed) — Verified-running predicate + snapshot freshness states
- **RELAYX-WATCH-SLOT-CHIP-TOOLTIPS** (technically_accepted) — Slot-chip tooltips for truncated labels
- **RELAYX-WATCH-TOPBAR-SEARCH** (verified) — Global search in the title bar (projects, slots, views)
- **RELAYX-CONFIG-REDESIGN** (verified) — Configuration page redesign and missing settings backend wiring
- **RELAYX-PROMPT-TEMPLATES** (verified) — Prompt templates tab on Configuration
- **RELAYX-DASHBOARD-JS-EXTRACT** (verified) — Mechanical dashboard JavaScript extraction
- **MP-02-PARALLEL-PROJECTS** (technically_accepted) — MP-02 parallel projects implementation (one binding/project, independent starts, auto-resume)
- **TB-MP-TRANSPORT-01** (technically_accepted) — Shared Planner transport serialization (one transaction through receipt)
- **TB-MP-TRANSPORT-SAFEGUARDS** (claimed) — Concern 1 delivery safeguards (foreground before reload, full payload check, actionability diagnostics)
- **TB-LIVE-20261213-SEND-01** (claimed) — Planner Send click timeout incident investigation (15s actionability)
- **TB-LIVE-20261213-COMPOSER** (claimed) — Planner composer-click timeout failures (Worker 2 report, mitigated)
- **TB-MP-UI-OWN-01** (claimed) — Multi-project control ownership presentation concerns (screenshots 2026-12-13)
- **RELAYX-REVIVE-FENCE-01** (claimed) — Revive fenced delivery without Stop (pause-at-fence → receipt-checked deliver → resume)
- **RELAYX-DATABASE-MGMT-01** (claimed) — Database management interface, backup/download, import/export, and setup
- **RELAYX-WORKER-READ-ROBUSTNESS-01** (claimed) — Worker read robustness (truncated paged reads, export fallback, bounded stall wait)
- **RELAYX-PAUSED-STOP-01** (claimed) — Stop from paused actually leaves the paused position
- **RELAYX-STOPPED-FEED-CHOICE-01** (claimed) — Stopped-pair dynamic guidance and feed-last-report start choice
- **RELAYX-TURN-IDENTITY-01** (claimed) — Preserve paused/stopped turn identity and honest first-load state
- **RELAYX-STATUS-LATENCY-01** (claimed) — Parallel worker-observation prefetch for status latency
- **RELAYX-VISUAL-ROUND5-01** (claimed) — Round-5 visual fixes (compact flow, observation TTL, planner-timeout card)
- **RELAYX-VISUAL-ROUND6-01** (claimed) — Round-6 visual fixes (slot-row title flood and dead lifecycle buttons)
- **RELAYX-PLANNER-RETRY-01** (claimed) — SVG planner retry to fetch a newly-ready Planner message
- **RELAYX-WORKER-RETRY-01** (claimed) — SVG worker retry to fetch a newly-ready Worker report
- **RELAYX-FLOW-VISIBILITY-01** (claimed) — Restore relay-flow SVG prominence on narrow screens
- **RELAYX-SEARCH-SLOT-FILTER-01** (claimed) — Search finds the slot (topbar haystack and Projects slot-row filter)
- **RELAYX-RUNTIME-WIRING-01** (claimed) — Runtime auto-resume toggles pin their project and report failures
- **RELAYX-SLOTWISE-AUTORESUME-01** (claimed) — Slotwise auto-resume replaces project-level concept in UI
- **RELAYX-TRANSPORT-TUNING-01** (claimed) — Bounded transport-queue tuning in Submission settings
- **RELAYX-LIVETURN-COMPACT-01** (claimed) — Shorter Live turn strip Last segment
- **RELAYX-TRANSPORT-RUNTIME-01** (claimed) — Transport queue tuning lives in Runtime, not Agents
- **RELAYX-STARTUP-BEHAVIOR-01** (claimed) — Startup behavior wiring (slot opt-out, intent outcome, per-slot toggles)
- **RELAYX-START-FLOW-01** (claimed) — Visible slot start flow with kickstart prompt editing and slot toggle
- **RELAYX-ENGINE-BEHAVIOR-01** (claimed) — Editable engine behavior for start/resume/stop/recovery/retry flows
- **RELAYX-DATABASE-PANEL-REFRESH-01** (claimed) — Load database panel on Data-tab entry
- **RELAYX-RUNTIME-DEFAULTS-01** (claimed) — Save current Runtime setup as the reset default

## Milestones

- **RELAYX-MULTISLOT** (technically_accepted) — Multi-project multi-slot parallel relay over shared serial FIFO browser transport · fully accepted 0/27
- **RELAYX-BEACON-ALIGNMENT** (active) — Relay Beacon console alignment (watchlist process) · fully accepted 0/27

Updated from register updated_at: 2026-12-28. Full record: docs/progress.yaml.
Worker duty: update the register + job history with verification measures before reporting complete.
