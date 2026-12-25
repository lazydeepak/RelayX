<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# TerminalBot — Conceptual Architecture

## MP-02E-CLOSE-01 review / controlled live test proposal — 2026-12-13 JST

Worker-reported `2298f08`: `_master_stream_message_ids`, `_master_response_fresh`, per-session shared applied-ID set in coordination entry; OpenCode v2.0.26 local SDK TextPart includes id/sessionID/messageID, public example and binary marker evidence, not verified live stream contract. ID-less fallback preserves attempt-only behavior. Replay of known applied IDs rejected, fresh identical text with distinct IDs allowed; causal ownership/completion and shared-set atomic cross-engine application still unproven. No grammar/authority change. `index.html` START_SELECTED_CONCURRENCY=3 and order-preserving allSettled-shaped mapLimit in both reported copies; optional per-call errSlot passed by startOneProject, old global preserved for single flows; executed isolated Node tests. Both changes accepted for retention, not independent source review or operational acceptance. No new scheduler/storage subsystem.

---

## MP-02E integrated review / focused closeout — 2026-12-13 JST

MP-02E `2ca201e` Worker-reported integrated evidence: two concurrent simulated independent engines with two exchanges each and ledger restore, host lock retained through stop timeout/quiescence and released after final stop; no new subsystem. `terminalbot_runner.py` diagnostic session/timestamp header and per-exception Session detail; shared debug file still last-writer-wins; `terminalbot_dashboard.py` busy reentry errors recorded in `_project_errors` and `last_error`; 13 new `test_parallel_integration.py` tests. Master attempt generation and atomic application reported exercised with actual Pause/Resume and simultaneous duplicate apply; provider stream still no captured message identity, single stale result accepted as current invocation bytes, no full provider provenance. Frontend Promise.allSettled unbounded, not proven safe by backend busy guards. Scoped closeout before readiness disposition; no protocol or authority change, no live evidence.

---

## MP-02D correction review / MP-02E assignment — 2026-12-13 JST

Worker-reported correction `7e8cd2b` removes `_master_transcript_text` and consumed transcript set. Per-session lock; synchronous subprocess result, UUID attempt map keyed by request, completed IDs capped 64, `_master_epoch` bumped on lifecycle/rotation, `_apply_master_attempt` under RLock, prelaunch best-effort freshness. Existing session-bound single RESULT parser and grammar unchanged. Distinct legitimate identical text accepted; no content-based replay. This establishes reported application-side attempt correlation, not independently proven provider message lineage. Provider message IDs reportedly available via existing API/local schema but not consumed by CLI parser; latest-message watermark alone insufficient without causal linkage. E to verify exact provider output contract and caller-side atomicity, no new protocol or authority. Local correction not pushed, no live evidence.

---

## Worker 2 reliability work / shared baseline reconciliation — 2026-12-13 JST

Worker 2 reports `601ae4e`: `chatgpt_composer.mjs` exported focusComposer in-page focus + activeElement verification, bringToFront/bounded 5s click, forced click fallback, throws before typing on failure; fill and clear-if-unchanged use helper. `send_chatgpt.js` submit reloads intended Planner tab, rechecks identity and waits composer attach before feeding. `eb1b5ba`: runner Start admission captures fast readiness streaming probe before slow stability extracts, planner_active = extract_active OR probe_streaming, fallback on probe failure, active branch keeps previous watermark/expected Planner and suppresses kickoff. No new scheduler or multiple bindings. These are Worker-reported code facts, not independent review; actual concurrent Chrome focus/reload, pending delivery and generation attribution require E verification. Current shared main/origin reported `eb1b5ba` with A–D; D invocation correlation remains partial. Owner restart reported; no live concurrent acceptance.

---

## MP-02D review / targeted correction — 2026-12-13 JST

Worker-reported D `409a0ab`: runner per-Master-session `_master_session_state` lock plus consumed transcript set, `_master_transcript_text`, `_attribute_master_decision` context checks before/after lock release; stale path returns None/unverified, no grammar change. Exact stripped transcript duplicates of RESOLVED/STOP_AUTOMATION suppressed in-process; UNRESOLVED not consumed. This is content-based dedup, not proven invocation-level attribution. Worker acknowledges subsumed stale output limitation; Planner notes distinct valid identical text may be rejected. Need exact invocation/message ownership and atomic action currentness, bounded replay evidence; no new scheduler, authority or normal dispatch gate. D partial, local only, no independent source review or live evidence.

---

## MP-02C implementation evidence — 2026-12-13 JST

Worker-reported `d4de0b8`: `index.html` project checkboxes, per-card Start/Stop and engine chips, selected binding-step Pause/Resume/Verify, batch Start Selected via Promise.allSettled, captured project IDs, per-project notes/card busy, selection sequence guard, quiet POST and lastPostError; minimal dashboard.css additions; eight HTTP/static DOM tests and migration-test cleanup. No backend or runner change reported. Selected hero and recovery panel retained. 217 tests and JS syntax pass reported, no independent source inspection or actual browser render. Concurrent error attribution/fan-out/poll and global hero-busy behavior remain integrated verification questions, not proof of defects. D shared Master invocation/result attribution remains unimplemented; protect existing grammar and approved authority, no live rollout.

---

## MP-02B review / MP-02C assignment — 2026-12-13 JST

Worker-reported B `3a78afc`: dashboard `_busy_projects`, `_project_errors`, pinned mutate target (selected fallback retained for legacy callers), registry admission guard, selected mirrors `self.relay`/`self.settings`, explicit stopped-project verify, per-project auto-resume loop and `_engine_summary` / additive engines map, rollback for write failures, `_engine_quiesced` thread-death + flag-clear predicate. Runner and UI unchanged. Binding edits selected-only, in-flight selection change rejects before mutation. 209 isolated tests reported. Debug log shared last-writer-wins; no functional interference reported. C must explicitly target UI requests, preserve selection/checkbox distinction and avoid stale results. Actual concurrent provider operation and recovery correlation still unverified; no deployment.

---

## MP-02A implementation evidence — 2026-12-13 JST

Worker-reported local `f346e04`: `RelayRunner.__init__(lock_path=...)` optional with legacy default, `start`/`resume` use selected path. Dashboard `App.engines` and locked `_engine_for`, `_project_lock_path`, `_make_relay` registry use, `_host_begin_admission`/`_host_end_admission`/`_host_release_if_idle` retain original global flock across active/admitting engines plus per-project flock. Save/select phases and staged detail fetch keep provider waits off App.lock; commit revalidation and duplicate check reported. `settings.json`, per-binding `pair-{sha256}.json` and per-URL `planner-cycles-{sha256}.json` confirmed by Worker in tmp runtime, legacy evidence archive and adapter extraction paths unchanged; shared failure debug log not exercised. 193 isolated tests reported; selected-engine verification/status still pending B. No independent source inspection, live concurrency or actual process/restart proof. Targeted lifecycle/routing and status work next; no Master or UI changes reported in A. Preserve global ownership through real quiescence, not just visible flags.

---

## MP-02 — Approved target, not yet implemented — 2026-12-13 JST

Owner approved the converged target design below, with existing automation protected. First stage MP-02A is registry and runtime ownership/admission groundwork, not completion of parallel project operation. Existing global flock and short project admission/config reservations; per-project runtime isolation; one binding per project. Exact implementation and regression results remain to be verified. Master format compatibility conditional; no new authority or dispatch gate. See DEVELOPMENT_QUEUE and DECISION_REGISTER.

---

## MP-02 final convergence — 2026-12-13 JST

MP-02 proposed design converged in principle: one host App, one existing RelayRunner per stable project ID, one current binding per project; selection is UI-only, explicit project-targeted operations. Existing exclusive global flock retained, reference-counted host ownership through in-flight work, independent per-project locks and short atomic reservations under App.lock. Binding-scoped evidence and existing Start/swap reused. Shared settings synchronization and actual ledger/legacy paths to verify; no new storage model. Shared browser/provider unchanged unless targeted evidence requires change. Shared Master delegation serialized through response attribution and validated against current issue/binding/generation; proposed RESULT correlation token only if needed and compatible with canonical rules. No normal dispatch gates or authority change. Not implemented; Owner review pending.

---

## Owner target scope — not implemented

Owner clarification (2026-12-12 JST): "we don't start just pair, we start project work binding planner with url and worker session selecting from dropdown. what I need is: we should be able to start multiple projects parallel, not multiple binding/pair per project". TB-MP-D01 is clarified accordingly: the operating unit is a project, with exactly one current Planner URL and one selected Worker session; archived bindings remain history. Parallel project execution is the sole expansion objective. Multiple simultaneous bindings inside one project are explicitly out of scope, not a planned later phase. Existing automation, binding selection and replacement behavior are protected. No implementation or live intervention authorized by this clarification alone. Candidate design: one active existing RelayRunner per project, registry keyed by stable project identity with current binding identity retained for journal, delivery and stale-operation correlation. Exact implementation to be reviewed; no schema expansion for multiple live bindings, and no new scheduler.

---

## 2026-12-12 — Current reconciliation addendum

Source: TB-BASELINE-01 Worker report at `df90d71`, MP-01 and Planner review; no independent source inspection or live acceptance. No implementation authorization.

- `terminalbot.py` → `terminalbot_dashboard.main()`; `npm run dev` → `serve-tailnet.sh`; local command `npm run dev:local`. `ThreadingHTTPServer` serves a singleton `App` with settings, adapters, projects, CSRF and one selected `RelayRunner`; daemon relay thread, per-operation Node/OpenCode subprocesses. Dashboard mutation guards are globally scoped. (Worker report §§2,4; MP-01 dashboard:447,513–517.)
- Dedicated Chrome CDP 9223, dedicated profile; OpenCode service loopback. Planner routes by conversation ID with identity echo checks (runner:438–526; send_chatgpt.js:26–107). Existing routing is not a single-tab selector across conversations; foreground focus/keyboard contention and duplicate tabs of the same conversation remain risks. Submitter first-match versus extractor last-match is reported; no live reproduction.
- Pair journal keyed by URL/session binding, atomic writes and binding check (runner:676–701,850–967,2347–2406); conversation-keyed cycle ledger (runner:703–848), global settings, global runtime lock (runner:1107–1114,1340–1348), legacy global evidence files (runner:950–967,1033). Different binding files do not establish exclusive endpoint or same-binding ownership.
- Normal path: Start fresh baseline/supersede → preflight → verify/dual-active refusal → alternating turns and receipt-gated dispatch/counters. Exceptional: uncertain fence; planner refresh/reopen/escalation; worker retry/escalation; recovery request lifecycle; Master STOP arms operator approval; clean-boundary auto-resume. Reported arm-only stop is implementation behavior, not authority for changing approved Master Worker policy. Preserve historical evidence and Owner Pause/Stop.
- Tailnet binding and CSRF/Host-origin controls are reported; these are not user authentication. Exposure/authorized peers and security acceptance are not established.
- Proposed future concurrency: pair-scoped engines; exclusive active endpoint ownership to be assessed, shared resource synchronization, correct receipt correlation. No scheduler or implementation approved. See planning records.

Worker interim B-2 assessment (Dec 12, TB-BASELINE-02): adapter target binding is per-process, not per-turn. Readiness, baseline, submission and receipt can select different tabs showing the same conversation while conversation-ID checks remain green. This is attributed source evidence, not live reproduction. Candidate correction: enumerate and count matching targets, reject ambiguity, pin target per turn, never close operator-owned tabs automatically. Review target disappearance, refresh/reopen evidence continuity, late duplicates, uncertain submit after pinned-target loss, single-pair regressions and whether every adapter operation honors the same target. No blind retry, permanent historical blocking or new semantic approval gates. No fix approved.

---

## December 3 baseline (retained historical record; approved decisions and rules remain in force)

**Status:** Role and communication model, not verified implementation architecture.

Normal path: running Planner → TerminalBot relay → running Worker → TerminalBot relay → running Planner. TerminalBot handles routine prompt/report transport, lifecycle and verification under the approved Global Relay Automation Rules.

Escalation path: raised issue → Master Worker → affected running Planner and/or Worker, existing runtime controls and endpoint recovery → verified restoration or escalation. Master Worker may manually transport existing messages only with identity, receipt and duplicate-dispatch safeguards. Normal automated control resumes when safe.

Host defect path: Master Worker → bug register → host Planner and Owner review → host Planner assigns authorized development work → host Worker changes code/tests and provides evidence. Master Worker may verify resulting operational recovery. No direct Master Worker-to-host Worker job assignment.

Multi-pair boundary: each affected pair must retain its own project, conversation, Worker session, cycle, turn and delivery evidence. Shared runtime restarts are exceptional and require continuity protection. Owner-issued Pause/Stop cannot be overridden.

The actual repository structure, process topology, provider adapters, storage and Master Worker initialization/retrieval mechanism are unverified. Do not infer new components, databases or subsystems from this conceptual model.
