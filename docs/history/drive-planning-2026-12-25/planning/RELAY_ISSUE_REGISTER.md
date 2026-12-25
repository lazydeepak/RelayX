<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# Relay Issue Register

## Concern 1 — Worker 1 source review and Planner recommendations — 2026-12-13 JST

TB-LIVE-20261213-SEND-01 remains INVESTIGATING. W1 Concern 1 read-only source review identifies possible shared foreground churn/CDP contention, DOM readiness vs Send actionability gap and prefix-only fill check; did not inspect live logs. No causal link to this 15s timeout established, exact occurrence/attempt/retry receipt unresolved, no operational intervention or restoration verified. Linked TB-MP-TRANSPORT-01 / MP-02-W2-DELIVERY-01; retain separate from earlier composer focus incident.

---

## Owner evidence — Planner Send click timeout — 2026-12-13 JST

TB-LIVE-20261213-SEND-01 — INVESTIGATING, Owner log supplied Dec 13 JST, medium provisional operational impact (delivery delayed; outcome unknown). Owner supplies recent log: `locator.click: Timeout 15000ms exceeded`; conversation-scoped form for `chatgpt:6b1e1e16-f090-83ee-9fd7-96061fa74109` resolves a `button type="submit" aria-label="Send"`, then logs attempting click action / waiting for element to be visible, enabled and stable; `Retrying in 16s.` Actual occurrence timestamp, loaded revision, operation/cycle, retry result and receipt unknown. Conversation matches prior reported Bot binding; current binding not independently verified. Log confirms actionability timeout, not missing button, exact failed predicate, completed click, lost payload, refresh race or cross-project causation. No intervention or resolution verified. Linked MP-02-W2-DELIVERY-01 / TB-MP-TRANSPORT-01; keep distinct from earlier composer-click incident, unless correlation establishes same event. Preserve original delivery evidence; no blind resend.

---

## Worker 2 reliability work / shared baseline reconciliation — 2026-12-13 JST

TB-LIVE-20261213-COMPOSER — Owner-supplied Worker 2 report of four Planner composer-click timeout failures 13:54–13:56 JST, later confirmed delivery with no loss or duplication reported. Project/binding/cycle/receipt IDs and raw log not supplied; do not infer exact identity. Provisional status MITIGATED on attributed recovery evidence, fix effectiveness not independently verified. Linked host defect MP-02-W2-DELIVERY-01 (`601ae4e`). Worker 2 synced updated JS into runtime adapters; read-only readiness probe reported, one typoed URL created stray automation-browser tab subsequently closed, returned to four tabs. Worker 2 reports no synthetic messages and no relay restart by Worker 2. Owner reportedly restarted npm run dev; post-restart status shows engines fan-out, Bot started 15:15:22 then waiting_for_worker with Worker session preserved, OdareHub stopped, nothing unresolved at observation. These are attributed historical runtime observations, not independent live verification or multi-project acceptance; no separate live action requested. Keep operational report separate from host code defect closure.

---

**Status:** Initial record template. No live incidents imported or asserted.

Use existing issue-management mechanisms when available; this Drive record is a documentation aid, not a new runtime subsystem. Link existing issue IDs rather than duplicate records. Master Worker may record raised operational issues and interventions through available authorized access; otherwise report to host Planner for recording.

| Issue ID | Raised at | Project / pair / cycle | Symptom and evidence | Priority | Status | Bug ID / report |
|---|---|---|---|---|---|---|

## Record details

Include exact identities, turn, last confirmed delivery, original failure, diagnosis confidence, attempts and results, operational actions and changes, manual receipt evidence, effect on other pairs, Owner Pause/Stop check, verification, unresolved risks, and restoration status. Keep secrets out of records. Status: INVESTIGATING, RESOLVED, MITIGATED, BLOCKED, OWNER ACTION REQUIRED. Do not mark RESOLVED without verified restoration.
