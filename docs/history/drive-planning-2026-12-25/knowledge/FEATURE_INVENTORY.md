<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# TerminalBot Feature Inventory

**As of:** 2026-12-12 JST. Source: Worker TB-BASELINE-01 at df90d71; Planner review.

Classification: source and fake-adapter tests reported (not live acceptance); partially implemented; removed; deferred; unknown.

| Capability | Classification / evidence |
|---|---|
| Single-pair relay, turns, cycle ledger | Source + fake tests reported; runner:1080–1227,1445–1555,703–848 |
| Project CRUD/select/consolidation/fixed names/archive-50, funnel UI/session picker | Source + tests reported; dashboard:102–194,746–805,821–842 |
| Planner claim, readiness, identity, submit, refresh/reopen | Source + tests reported; runner:438–526; send_chatgpt.js:26–107; duplicate-tab finding B-2 |
| Worker chooser, identity, activity observation | Source + tests reported; live behavior unverified |
| Start/Stop/Pause/Resume/live swap | Source + tests reported; runner:1232–1426; dashboard:670–675,925–942; B-3/B-5 |
| Emergency Stop | Runner capability present; dashboard mapping defective per B-1; not accepted end-to-end |
| Exactly-one-writing_block extraction, fallback/rescan | Source + tests reported; canonical contract conformance unknown |
| Receipt matching, ambiguous multi-match, uncertain fence, supersede archives, dedup | Source + tests reported; provider behavior faked |
| Recovery requests, cap 20, dedup, dismiss, escalation ladders | Source + tests reported; operational verification pending |
| Master delegation, decision parsing and approve_stop | Source + tests reported; current arm-only behavior; B-6; permissions prose only |
| Timeline, logs, counters, journals, ledger caps | Source + tests reported; historical/live evidence limited |
| Bind address, CSRF, Host-origin check | Source + tests reported; no auth equivalence or Tailnet security acceptance |
| Settings schema 6, atomic persistence, 0600 journals, 0700 runtime dir | Source + tests reported |
| Opt-in clean-boundary auto-resume, idle ramp/singleflight, evidence classification | Source + tests reported; B-1/B-5; crash continuity unknown |
| Model allowlist | Partial: persisted/surfaced, not enforced |
| History retention days | Partial: persisted, no pruner |
| Master permissions | Partial: prompt prose, no technical boundary; policy conformance pending |
| Reset | Intentionally removed; not a bug merely because absent |
| POST /api/project_name | Reported dead endpoint, B-4; consumer check before removal |
| Worker 1/2 labels | Deferred per README; Owner approval provenance not independently verified |
| Concurrent relay operation | Not implemented/verified at reported baseline; MP-01 feasibility only |
