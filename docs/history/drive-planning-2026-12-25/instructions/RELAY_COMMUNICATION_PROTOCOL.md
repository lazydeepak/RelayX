<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# Relay Communication Protocol

**Status:** Owner-established transport principles summarized for use by Master Worker and host Planner. Canonical repository contract has not been retrieved; do not treat this summary as a replacement or an independent authorization source.

1. If a Planner reply contains a Worker prompt, relay it immediately under existing identity, lifecycle and delivery safeguards. No semantic approval gates or authorization tokens for prompt delivery.
2. If no Worker prompt is present, ask the Planner once. If the next reply still lacks a prompt, escalate to Master Worker with the exact Planner reply quoted verbatim.
3. Planner prose alone cannot hold or stop automation. Respect explicit Owner Pause/Stop and the Master Worker's delegated urgent/last-resort stop authority.
4. Master Worker may communicate with running Planner/Worker to restore coordination. Do not fabricate project assignments or reports. Manual transport must preserve original content and prevent overlapping automatic dispatch.
5. If delivery is uncertain, verify receipt at the destination rather than replay blindly. Maintain correct pair/cycle/turn/session identity and isolation.
6. Master Worker reports host defects to host Planner; no direct host Worker job assignments or source edits. Host development follows its normal Planner–Worker and Owner workflow.

See `MASTER_WORKER_RULES.md` and `MASTER_WORKER_GUIDE.md`. Retrieve the current canonical Global Relay Automation Rules before relying on detailed transport formats, recovery semantics or implementation-specific behavior. This document does not authorize new subsystems.
