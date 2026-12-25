<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# TerminalBot Project Overview

## 2026-12-12 — Current reconciliation addendum

Source: TB-BASELINE-01 Worker report at `df90d71`, MP-01 and Planner review; no independent source inspection or live acceptance. No implementation authorization.

TerminalBot is a standalone Planner–Worker relay host, distinct from Bot/Relay Beacon and projects relayed through it. At the reported baseline it manages multiple registered project bindings but only one active relay engine at a time. Persistent evidence is per binding; concurrent execution is not verified. The Recovery Agent is the current operator-facing name for the same bound Master Worker session (reported commit `0dce003`); implemented permissions and approved policy must be distinguished. Core purposes remain reliable transport, correct identities and turn ownership, continuity, bounded escalation and Owner control. Multi-pair isolation is an objective, not a delivered concurrent feature.

---

## December 3 baseline (retained historical record; approved decisions and rules remain in force)

**Status:** Owner discussion baseline — 2026-12-03; technical inventory pending repository inspection.

TerminalBot automates Planner–Worker communication for running software projects. Its host project is distinct from the projects using relay automation. The Master Worker is the operational intervention role for issues that existing relay mechanisms cannot resolve. Normal automation remains the default path; the Master Worker is not another project Planner, development Worker, or approval gate.

Objectives: reliable prompt/report transfer, continuation of eligible project work, correct session identity and turn ownership, multi-pair isolation, evidence-based recovery and bounded escalation. Preserve Owner control. The Master Worker may apply delegated operational interventions and register defects but must never modify code or assign host Worker jobs.

This workspace stores role rules, operational guidance, owner decisions, issue/bug tracking and continuity. Repository implementation and runtime evidence remain authoritative for technical facts. No verified current repository version, health status, roadmap or delivery milestone is asserted here. Consult the host Planner/Worker and canonical repository documents for those facts.
