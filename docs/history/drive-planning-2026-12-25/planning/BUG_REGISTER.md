<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# Host Bug Register

## Concern 1 — Worker 1 source review and Planner recommendations — 2026-12-13 JST

TB-MP-TRANSPORT-01 / MP-02-W2-DELIVERY-01: W1 source review reports DOMContentLoaded reload with downstream readiness checks, no guaranteed explicit foreground before reload, and 80-character prefix poll rather than full explicit pre-click payload check; callback readiness/draft matcher may provide additional coverage but exact semantics not independently established. Expected full intended text in correct current composer at send boundary. Candidate reliability gaps: partial content sent before detection, post-focus race, shared browser activation/resource contention, readiness/actionability mismatch. Provisional medium-high impact if incomplete report actually sent; no reproduced truncation, source claims attributed. Existing Send timeout incident remains separate, cause not proven. Recommend narrowly enforce full-text comparison, explicit foreground and shared transport exclusion, targeted readiness/diagnostics and receipt-aware retry, audit watermark fallback for exact receipt content. No implementation approval.

---

## Owner evidence — Planner Send click timeout — 2026-12-13 JST

MP-02-W2-DELIVERY-01 supplemental evidence; linked TB-MP-TRANSPORT-01 and TB-LIVE-20261213-SEND-01. Owner supplies recent log: `locator.click: Timeout 15000ms exceeded`; conversation-scoped form for `chatgpt:6b1e1e16-f090-83ee-9fd7-96061fa74109` resolves a `button type="submit" aria-label="Send"`, then logs attempting click action / waiting for element to be visible, enabled and stable; `Retrying in 16s.` Actual occurrence timestamp, loaded revision, operation/cycle, retry result and receipt unknown. Conversation matches prior reported Bot binding; current binding not independently verified. Log confirms actionability timeout, not missing button, exact failed predicate, completed click, lost payload, refresh race or cross-project causation. Earlier mitigation was composer-focus related; current failure concerns Send actionability. Root cause open; medium provisional reliability risk; not proof earlier fix regressed or same defect. Assess refresh/app readiness, composer text and Send state/stability, actual tab foreground and competing operations, and exact retry/receipt behavior. Do not simply extend timeout or force click without evidence. No implementation authorized.

---

## Shared Planner transport — Worker 1 assessment and Planner design review — 2026-12-13 JST

TB-MP-TRANSPORT-01 (linked TB-MP-D02, B-2 and MP-02-W2-DELIVERY-01): Worker reports shared LiveAdapters with unsynchronized separate Chrome CDP subprocesses for submit (resolve/reload/focus/feed/click), open (bringToFront), verify-refresh/reopen and refresh. Expected exclusive shared transport transaction through focus/refresh/feed/bounded receipt evidence; actual potential interleaving, no established causal connection to prior failures or 11 recovery actions. Provisional high reliability risk for parallel browser transport, source-reported only, no reproduced live incident. Proposed narrow adapter queue, Planner requires broader logical transaction than single mutating call, identity/lifecycle and bounded quiescence as in DEVELOPMENT_QUEUE. Pending Owner implementation decision; no code/test or runtime change, no incident entry. Existing duplicate-tab and composer issues remain separate; correlation of journal signatures alone not proof of causation.

---

## Multi-project UI readiness — Owner screenshot review — 2026-12-13 JST

TB-MP-UI-OWN-01 updated from Owner screenshots 17:07:47/54 JST: persistent generic Pause/Resume/Stop and single hero still ambiguous; project list now visibly Running · 2, Bot Inactive + Running, OdareHub Selected + Running. Selection label misleading in concurrent mode; Start displayed for both running projects (whether enabled/clickable not proven from still image), duplicate selected label, aggregate header absent, recovery summary 11 actions required / 4 retained in audit lacks visible project attribution, hero Healthy means no current runtime error and does not establish no unresolved recovery. Consolidate these presentation/control-state concerns under TB-MP-UI-01 / TB-MP-UI-OWN-01, provisional medium operator risk, no wrong-project action or backend defect established. Owner rejects UI readiness; correction proposal pending approval. No runtime incident confirmed solely by recovery count; inspect actual records separately.

---

## Multi-project control ownership — feasibility review — 2026-12-13 JST

TB-MP-UI-OWN-01 — Worker read-only code review and Owner screenshot (16:58:08 JST) indicate generic hero Pause/Stop target selected project without persistent project identity in header. Expected explicit visible project ownership matched to captured action ID. Actual ambiguous label is an operator-control hazard, not evidence of backend misrouting or an actual wrong-project stop. Provisional medium severity; source/screenshot evidence attributed, no reproduced live incident. Proposed TB-MP-UI-01 frontend-only correction: persistent named hero/controls, consistent target and display during asynchronous selection, existing selection/lifecycle paths unchanged; test actual target and stale selection guards, no backend expansion. Owner approval pending, open; no implementation or new test evidence.

---

## MP-02E-CLOSE-01 review / controlled live test proposal — 2026-12-13 JST

MP-02D-CORR-01: `2298f08` reportedly extracts part.messageID and gates known applied IDs via shared session set, retains attempt/currentness checks, +3 replay tests. Improved; remains open for ID-less single RESULT fallback, unknown old IDs, actual causal completed-response provenance and cross-engine atomic check/consume (Worker says impossible based on unique provider IDs but replay duplicates the same ID; not proven). No live incident asserted. No further broad correction assigned; separate Master verification, no grammar/authority change. MP-02E-FANOUT-01 fixed on reported isolated evidence (cap 3, mixed outcome Node tests); browser behavior pending. MP-02E-UI-01 busy error fix retained; confirmed separate frontend shared lastPostError race corrected via per-call errSlot in both resolution-order tests, actual rendering pending. MP-02B-DIAG-01 mitigation retained, no subsystem. Other issues unchanged.

---

## MP-02E integrated review / focused closeout — 2026-12-13 JST

MP-02D-CORR-01 remains open high provisional: E `2ca201e` reports actual Pause→Resume invalidation and concurrent duplicate apply once; application-side lifecycle evidence improved. E matrix 3.4 PASS contradicted by §9 single stale RESULT acceptance and §4 missing causal provider lineage. Not a reproduced live incident; do not assert all stale output fails closed. Closeout within existing scope, exact message lineage or precise blocker/minimal compatible remedy; no newest-message-only heuristic. MP-02B-DIAG-01: E reports session/timestamp header in shared debug file and session-specific exception detail verified by concurrent fake failures; accept scoped mitigation for attribution, file remains last-writer-wins, no further retention subsystem required absent material need. MP-02E-UI-01: reported busy-slot rejection previously omitted per-project/global errors; fixed `2ca201e`, fake concurrent status test, frontend error race unverified. MP-02E-FANOUT-01: report confirms unbounded client Promise.allSettled despite approved bounded fan-out; medium provisional load/availability risk, not live incident. Focused bounded request fix and evidence assigned. Other issues unchanged.

---

## MP-02D correction review / MP-02E assignment — 2026-12-13 JST

MP-02D-CORR-01 update: Worker reports `7e8cd2b` removes content equality heuristic, adds per-attempt UUID/currentness/epoch, bounded completed IDs and atomic apply, 240 tests green (19 Master tests). Original false-rejection defect reportedly corrected; stale changed/multi-result handling improved. Status partial correction accepted for progression, provider provenance residual remains open for E: process return is not necessarily completed assistant response causally linked to request; single stale decision in stream accepted per report; actual caller action locking and real Pause/Resume transitions to verify. No confirmed live incident. Do not mark closed until evidence supports; retain existing grammar and authority, no speculative new subsystem.

---

## Worker 2 reliability work / shared baseline reconciliation — 2026-12-13 JST

MP-02-W2-DELIVERY-01 — Planner composer click timeout (Worker 2 report, Dec 13 JST, four failures 13:54–13:56; delivery later confirmed, no loss/duplicate reported). Expected bounded correct-target composer focus and submit. Reported cause bare composer.click waiting ~30s rAF stability; `601ae4e` committed/pushed bounded focus fallback and refresh-before-feed. Status fix reported, isolated test pass, live fix effectiveness/concurrent receipt behavior unverified; provisional medium reliability issue, linked operational incident TB-LIVE-20261213-COMPOSER. B-2 duplicate-tab issue remains separate.

MP-02-W2-START-01 — Start can miss in-flight Planner response and send kickoff during stability extraction (~10–20s window), Worker 2 report. Expected preserve generating Planner turn and consume after completion without duplicate kickoff. `eb1b5ba` reported committed/pushed fix early streaming probe OR extract-active, fallback on probe failure, explicit expected Planner; three new tests and negative regression check reported. Provisional high continuity impact, fixed in reported source, integrated/live verification pending. No separate live incident identity/receipt supplied; do not infer duplicate delivery.

MP-02-W2-UI-01 — Node diagram Expected label absent in waiting_for_planner_completion phase (`index.html:462` per Worker 2), hero and API/state correct expected=planner. Provisional low display defect, Worker-reported inspection, open/deferred, not assigned. Preserve separate from actual turn ownership.

MP-02D-CORR-01 remains open despite publication of `409a0ab`; no new correction accepted. Existing MP-02B-DIAG-01 and B-1–B-7 dispositions unchanged.

---

## MP-02D review / targeted correction — 2026-12-13 JST

MP-02D-CORR-01 — Master result attribution gap, Worker report `409a0ab` (2026-12-13 JST), Planner review. Expected: each actionable result proven current to exact invocation/project/binding/issue/attempt; independent fresh results allowed even with identical text. Actual reported mechanism compares whole stripped transcript against session-wide consumed set; Worker acknowledges old results embedded in changed output not detectable. Potential false acceptance of stale changed output and false rejection of fresh identical responses, plus application-time race/attempt identity not evidenced. Severity provisional high for wrong-project recovery action; source/report-derived risk, no reproduced live incident. Status open, focused D correction assigned within existing approved concurrency scope, not new protocol/authority. Preserve current grammar; exact provider message/invocation evidence preferred, report blocker if unavailable. See DEVELOPMENT_QUEUE/ACCEPTANCE_TRACKER.

---

## MP-02B review / MP-02C assignment — 2026-12-13 JST

MP-02B-DIAG-01 — Shared OpenCode diagnostic log collision (reported at `3a78afc`, Dec 13 JST). Expected: concurrent failure diagnostics attributable and retained as needed for diagnosis. Actual: `terminalbot-opencode-debug.log` is shared, last writer wins during concurrent simulated failures; per-call session evidence retained and no functional engine interference reported. Confidence: Worker-reported isolated test, not independently reproduced; provisional low diagnostic/observability severity, not a dispatch defect or live incident. Keep original evidence; assess whether diagnostic preservation is needed in MP-02E. Per-session filenames suggested, not assigned; no unrelated redesign. Also retain B-5 review: clean-boundary auto-resume alone does not establish Owner Pause/Stop preservation; targeted integrated tests required, no policy amendment.

---

## 2026-12-12 — Current reconciliation addendum

Source: TB-BASELINE-01 Worker report at `df90d71`, MP-01 and Planner review; no independent source inspection or live acceptance. No implementation authorization.

| ID | Finding | Evidence | Review / proposed priority |
|---|---|---|---|
| B-1 | UI Emergency Stop calls stop rather than emergency_stop; durable emergency hold unreachable via that path | dashboard:1063–1066 vs runner:1410–1426 | High; establish intended distinction, direct/HTTP caller behavior and restart tests before scoped correction |
| B-2 | Duplicate conversation tabs selected inconsistently by submitter/extractor | MP-01 §2B.6; TB-BASELINE-01 §7 | High; single-pair correctness; prefer deterministic pin or fail closed, no closing operator tabs |
| B-3 | Stopped swap stores unverified binding until Start | runner:1246–1255 | Contract question; may be valid staged configuration if Start verifies; check existing intended UI promise |
| B-4 | POST /api/project_name references missing method; reported always 409 | TB-BASELINE-01 §§3,7 | Low; verify route/clients before deletion |
| B-5 | Auto-resume reset dashboard-only; direct runner path may not reset | TB-BASELINE-01 §7 | Assess reachable callers, owner intent durability; group review with B-1 if same lifecycle boundary |
| B-6 | ACTION/RESULT prose/parser asymmetry | TB-BASELINE-01 §7 | Contract review; exact grammar and examples needed, no blanket parser change |
| B-7 | Guide says report not forwarded vs fence/reconcile behavior | TB-BASELINE-01 §7 | Documentation mismatch; reconcile with canonical rules |

All open, Worker source evidence only, severity provisional, no reproduced live incident or authorized fix. Retain existing bug IDs if collisions; cross-reference report IDs instead of duplication. Separate concurrency debt (settings lost-update, conversation ledger RMW, same-binding ownership, legacy evidence files, shared debug log, thread naming, allowlist/retention) from verified current operational defects. Do not add incident entries without incident evidence.

Worker interim B-2 assessment (Dec 12, TB-BASELINE-02): adapter target binding is per-process, not per-turn. Readiness, baseline, submission and receipt can select different tabs showing the same conversation while conversation-ID checks remain green. This is attributed source evidence, not live reproduction. Candidate correction: enumerate and count matching targets, reject ambiguity, pin target per turn, never close operator-owned tabs automatically. Review target disappearance, refresh/reopen evidence continuity, late duplicates, uncertain submit after pinned-target loss, single-pair regressions and whether every adapter operation honors the same target. No blind retry, permanent historical blocking or new semantic approval gates. No fix approved.

---

## December 3 baseline (retained historical record; approved decisions and rules remain in force)

**Status:** Initial record template. No confirmed live defects imported or asserted.

Master Worker registers suspected or confirmed host defects arising from relay issues and reports them to the host Planner. Owner/Planner review and prioritize; host Worker implements authorized code changes. This register is a documentation aid and does not authorize a new runtime subsystem or direct assignments. Reuse existing bug IDs if present; consolidate recurring evidence.

| Bug ID | Linked issue | Summary | Severity | Confidence | Operational impact / workaround | Host Planner review status |
|---|---|---|---|---|---|---|

## Record details

Timestamp; expected vs actual behavior; source/log references; reproduction evidence; suspected or confirmed root cause; affected components; dependencies/impact; workaround; recurrence; recommended correction; Planner/Owner decision; linked authorized development job; fix and verification evidence when available. Distinguish bug review status from relay operational status. A registered bug does not automatically block a safe relay.
