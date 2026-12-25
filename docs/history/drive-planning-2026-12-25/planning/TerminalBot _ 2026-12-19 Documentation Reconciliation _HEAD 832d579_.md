<!-- Converted from Drive docx text extraction 2026-12-25 (source: TerminalBot _ 2026-12-19 Documentation Reconciliation _HEAD 832d579_.docx); formatting/media not preserved. Frozen evidence. -->

# TerminalBot — 2026-12-19 Documentation Reconciliation (HEAD 832d579)

# Executive Summary & Metadata

Date: 2026-12-19 JST

Repository Baseline: HEAD 832d579 ("Expose cached planner_observation and fix concurrent flow states")

Workspace: TerminalBot Drive folder

Purpose: Reconciles the raw .md files in Google Drive (which are read-only via the Google Docs API and frozen at 2026-12-03 through 2026-12-13) against the current repository state and the updated repo docs (README.md, AGENTS.md, docs/single-pair-baseline.md, docs/relay-beacon-watch.md, docs/2026-11-19-relay-recovery-and-start-report.md).

# Repository Documentation Updated on 2026-12-19

File

Change

Status

README.md

Rewritten for multi-project/multi-slot concurrent execution (pair_id-keyed engines, pair_engines in /api/status, automation-<pair_id>.lock), settings.json schema 6, two-rail UI shell and scoped binding drawer, explicit project_id/pair_id pinning (/api/projects/save requires id and selected project), 300s Planner wait timeout, 600s deliver_worker subprocess timeout (worker_wait_timeout=3600.0), ruff rules F, I, S, python3 -m pytest -q, and tailscale serve status instead of hardcoded hostname.

Active Baseline

AGENTS.md

Added planner_observation to the pair_engines field list in the Recovery Operator rules.

Active Baseline

docs/single-pair-baseline.md

Added supersession notice noting multi-slot parallel execution, 600s deliver_worker timeout (8081b76), and planner_observation (832d579).

Superseded / Archived

docs/relay-beacon-watch.md

Recorded TerminalBot UI baseline progression (fccb075, 9170d65, d748765, 09caf8d) through HEAD 832d579; Bot HEAD a8abbaab (2026-12-15) remains the last-reviewed Bot commit.

Active Baseline

docs/2026-11-19-relay-recovery-and-start-report.md

Added historical-archive banner clarifying it predates schema 6, multi-slot execution, 300s Planner window, 600s deliver_worker timeout, and planner_observation.

Historical Archive

# Status of Google Drive Files

Folder / File

Last Modified

Reconciliation Status

Root README.md

2026-12-03

Outdated; says implementation not verified. Superseded by repo README.md and the companion knowledge/ doc TerminalBot — Current Architecture & Feature Inventory (2026-12-19).

knowledge/PROJECT_OVERVIEW.md

2026-12-12

Superseded; says single active relay engine and multi-pair isolation not delivered.

knowledge/FEATURE_INVENTORY.md

2026-12-12

Superseded; snapshot at df90d71 listing concurrent relay as not implemented.

knowledge/ARCHITECTURE.md

2026-12-13

Superseded; stops at MP-02E-CLOSE-01 (2298f08).

instructions/INSTRUCTION_INDEX.md

2026-12-13

Lagging; stops at 2298f08 provenance notes.

instructions/PROJECT_INSTRUCTIONS.md

2026-12-12

Still marked proposed installation text.

instructions/MASTER_WORKER_RULES.md & MASTER_WORKER_GUIDE.md

2026-12-03

Untouched since creation; repo AGENTS.md (d3c4a66) holds the current Recovery Operator and Master Worker mediator rules.

instructions/RELAY_COMMUNICATION_PROTOCOL.md

2026-12-03

Older than the Bot-side updated Google Doc RELAY_COMMUNICATION_PROTOCOL.md.

planning/ raw Markdown files (CURRENT.md, DEVELOPMENT_QUEUE.md, HANDOVER.md, ACCEPTANCE_TRACKER.md, BUG_REGISTER.md, RELAY_ISSUE_REGISTER.md, DECISION_REGISTER.md) and MP-02 convergence review — pending canonical Markdown merge

2026-12-13 (Review: 2026-12-12)

Historical snapshots from the MP-02 / Concern 1 phase.

# Recent Repository Commits Since 2026-12-13

832d579: Expose cached planner_observation and fix concurrent flow states

9b554b9: BE-03: stamp and enforce operation attribution guard

8081b76: BE-02: add bounded timeout to deliver_worker subprocess.run (timeout=600)

cd5f63c: BE-01: guard Worker delivery while session is busy

a73f91e: Fix BE-02 stopped/submitting labels and BE-05 /dev picker noise filter

09caf8d: Finish UI-04A binding drawer, UI-04B Projects/Endpoints polish, and visual fixes

9170d65: Scope the pair drawer to Overview with orthogonal slot states

d3c4a66: Clarify AGENTS.md operations contract and recovery playbook

fccb075 / ad82011 / b402968: Two-rail shell, tests, header separation, armed Stop all

# Verification & Open Housekeeping

Untracked Working Tree Items: Repo hygiene checks confirm untracked items left untouched are .DS_Store and report.txt.

Relay Beacon UI Alignment: The next Relay Beacon alignment pass should re-run the Bot review command documented in docs/relay-beacon-watch.md against Bot HEAD a8abbaab.

Drive API Limitation: Raw .md files residing in Google Drive cannot be edited directly in place via the Google Docs API. Consequently, this native Google Doc serves as the authoritative planning ledger and documentation reconciliation override.
