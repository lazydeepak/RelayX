<!-- Converted from Drive docx text extraction 2026-12-25 (source: TerminalBot _ Current Instructions Index _ Operations Pointer _2026-12-19_.docx); formatting/media not preserved. Frozen evidence. -->

# TerminalBot — Current Instructions Index & Operations Pointer (2026-12-19)

As of: 2026-12-19 JST

Baseline: TerminalBot repo HEAD 832d579

Purpose: Single current entry point for the instructions/ folder, superseding the older raw Markdown index INSTRUCTION_INDEX.md (last modified 2026-12-13) and pointing to the authoritative documents across the repo and Google Drive.

# Current Source-of-Truth Pointers

Repository operations, Recovery Operator playbook, and Master Worker mediator rules: repo AGENTS.md (updated 2026-12-19 to include planner_observation in pair_engines; consolidated in commit d3c4a66).

Repository setup, concurrency model, timeouts, and check chain: repo README.md (rewritten 2026-12-19 for multi-project/multi-slot execution, schema 6, 300s Planner wait timeout, 600s deliver_worker subprocess timeout, ruff F/I/S rules, and pytest -q).

Drive planning reconciliation ledger: TerminalBot — 2026-12-19 Documentation Reconciliation (HEAD 832d579)

Drive architecture and feature inventory: TerminalBot — Current Architecture & Feature Inventory (2026-12-19)

Relay communication protocol (latest Bot-side edition, 2026-12-18): RELAY_COMMUNICATION_PROTOCOL.md

# Legacy Files Retained in instructions/

INSTRUCTION_INDEX.md (2026-12-13): Historical index stopping at 2298f08 provenance notes.

PROJECT_INSTRUCTIONS.md (2026-12-12): Marked proposed installation text.

MASTER_WORKER_RULES.md and MASTER_WORKER_GUIDE.md (2026-12-03): Retained policy/guide history; check repo AGENTS.md for current operational rules and playbooks.

RELAY_COMMUNICATION_PROTOCOL.md (2026-12-03): Superseded by the 2026-12-18 Bot-side Google Doc linked above.

# Key Operational Reminders

Check live runtime state via GET /api/status (pair_engines, not legacy engines) and tailscale serve status (never hardcode tailnet hostnames).

Pin explicit project_id and pair_id on pair-scoped mutations; /api/projects/save requires id and the project to be selected.

Never delete or hand-edit pair journal or cycle ledger files under ~/.local/state/terminalbot/standalone.

Raw .md files on Drive are preserved as historical snapshots because the Docs API cannot edit text/markdown files in place.
