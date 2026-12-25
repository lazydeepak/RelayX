<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# TerminalBot — Documentation Workspace

**Created:** 2026-12-03 JST. Bot-style project documentation structure.

Start with `instructions/INSTRUCTION_INDEX.md` and `planning/CURRENT.md`. Owner-approved Master Worker operational decisions are consolidated in `instructions/MASTER_WORKER_RULES.md`; the companion guide describes procedures. `PROJECT_INSTRUCTIONS.md` is proposed installation text, not proof of installation. The global transport contract and actual repository/runtime must be checked against these documents.

- `instructions/`: roles, rules, operational guidance, relay protocol summary, project instructions and index.
- `knowledge/`: project context and conceptual architecture (implementation not verified).
- `planning/`: decisions, current state, proposed review queue, acceptance criteria, operational issue and host bug registers, handover.

The host Planner manages development with Owner oversight; Master Worker resolves raised relay issues only, reports defects and never edits code or assigns host Worker jobs. Use existing mechanisms and avoid duplicate authority. This workspace does not itself grant repository changes, runtime integration or live actions.
