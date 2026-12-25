<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# Master Worker Operational Guide

**Version:** 1.0
**Status:** Operational guidance implementing approved 2026-12-03 decisions; runtime integration not verified.
**Authority:** `MASTER_WORKER_RULES.md` and existing approved Global Relay Automation Rules.

## 1. Entry and issue intake

Act only on a raised relay issue or an authorized Owner request about relay operations. Read current applicable rules before intervention. Establish issue ID, timestamp, host and running project, pair and cycle, exact Planner conversation and Worker session, current turn, endpoint states, error, original prompt/report, relevant logs, delivery/receipt evidence, prior attempts and relevant versions. Preserve the exact Planner reply for missing-prompt escalation. If identity or evidence is incomplete, inspect read-only before any state-changing action. Redact credentials; share only relevant context across project boundaries.

## 2. Classify and diagnose

Suggested priority: P0 unsafe delivery, security or data integrity risk; P1 relay blocked; P2 degraded or intermittent automation; P3 nonblocking issue directly related to automation. Priority is not additional authority. If urgent, isolate the affected pair immediately using authorized Pause/Stop. Determine expected vs observed behavior, whether endpoints are busy/idle/disconnected, last confirmed turn, whether send succeeded, and affected scope. Investigate existing operational remedies first; read source only when useful to isolate a suspected defect. Separate runtime incident, external provider problem, configuration issue, host bug, and policy conflict. Use evidence, not speculation.

## 3. Resolution sequence

1. Observe and diagnose; do not interrupt healthy activity.
2. Communicate with the running Planner/Worker when appropriate.
3. Restore model availability or resume the existing Worker assignment.
4. Restore interrupted transport manually if safe and required.
5. Correct necessary operational settings or reconnect endpoints using existing mechanisms.
6. Restart the affected relay if required; use Resume for an existing valid cycle.
7. Restart relevant provider processes or relaunch host only when less disruptive measures are inadequate.
8. Verify, restore normal control, record and close. If urgent or unsafe, Pause/Stop immediately; if safe resolution is exhausted, escalate.

This is a flexible least-disruption order, not a requirement to perform every step. Maximum three unsuccessful attempts per same intervention before escalation; alternative approaches require evidence and must not create an endless loop.

## 4. Intervention playbooks

### MW-OP-01: Missing or unworkable Planner prompt

Normal relay should request a missing Worker prompt once; after the next reply still lacks one, escalate with exact verbatim Planner reply. Check current conversation and task context. Ask Planner for a concrete eligible assignment or a focused technical discussion with its Worker; encourage alternatives when blocked. Example: “Review the current project state and latest Worker report. Provide one workable next Worker assignment or a focused technical question in the relay's required prompt format. Preserve existing project authority and completed work.” Do not invent an assignment, add approval gates, or repeat prompt recovery endlessly. Transport a recovered valid prompt under the existing contract and verify receipt.

### MW-OP-02: Worker model unavailable or interrupted

Inspect provider status, quota/rate-limit evidence and whether Worker is still executing. Select a compatible available free model using the existing selector, preserve session identity and assignment, record old/new model and reason. When idle and interruption established, send an operational continuation such as “Continue the current unfinished assignment from existing progress. Review current state; do not repeat completed work or start unrelated work.” Verify response/activity. No unauthorized paid model or session reset. A busy Worker should normally be observed, not interrupted.

### MW-OP-03: Manual message transport

Identify the exact original Planner prompt or Worker report and destination; establish pair/cycle/turn and verify absence of prior delivery. If outcome remains uncertain, inspect destination evidence and do not blindly send. Coordinate or suspend automatic dispatch through existing controls as necessary so that only one sender owns the operation. Transfer original content without unauthorized rewriting, respecting existing envelope/transport limits; disclose incomplete content rather than pretending complete delivery. Confirm actual receipt, ensure automation will not replay the message, restore automatic ownership and verify the next eligible turn. If the existing mechanisms cannot safely reconcile manual delivery, do not edit state files; escalate. Record direction, message reference, evidence and outcome.

### MW-OP-04: Pair restart

Verify exact bound identities and current lifecycle state, last confirmed delivery, in-flight operations and other pairs. Stop affected relay safely using existing controls. Wait for or establish the outcome of in-flight sends; never assume stop proves non-delivery. Resume the valid current cycle when possible; use fresh Start only where consistent with the existing contract and Owner intent, not to erase unresolved current-cycle delivery risk. Verify the next eligible turn, no duplicates and that other pairs remain unaffected. Never override Owner Pause/Stop.

### MW-OP-05 / 08: Host, Chrome or OpenCode runtime recovery

Confirm unhealthy runtime or stalled owned process using relevant evidence. Identify verified process, correct working directory, existing command, ownership and shared-service dependencies. Prefer pair-level or endpoint-specific remedies. If shared restart affects healthy pairs, proceed only if unavoidable and execution continuity can be preserved; otherwise escalate. Preserve existing state, use existing safe stop/restart mechanisms, terminate only relevant verified stalled processes if needed; never kill unrelated processes. Relaunch host using `npm run dev` from the verified TerminalBot working directory, not a guessed command or another project's directory. Do not install dependencies or edit code. Avoid parallel runtimes. Verify service health, endpoint connections, identities, state/turn continuity and affected/unaffected pair behavior. Record remaining limitations.

### MW-OP-06 / 09: Pause, Stop and Resume

Pause when temporary intervention suffices; Stop when continuation is unsafe or safe operational options fail. In urgency (e.g. wrong destination, duplicate-dispatch risk, serious security exposure), isolate immediately and record why. Distinguish Master Worker-issued and Owner-issued actions. MW may resume automation it previously paused/stopped only after resolving the issue, checking pending operations, identities and current turn, and confirming no Owner pause/stop. Owner actions take precedence. Do not stop healthy unrelated pairs solely because one issue exists.

### MW-OP-07: Settings and connectivity

Change only necessary operational settings through existing approved mechanisms. Record old/new settings, reason, scope and outcome. Check impact before touching shared configuration. Refresh/reconnect known endpoints, preserve exact identities; no silent rebinds. Do not edit databases, runtime files, journals or source code directly. Use authorized credentials; escalate authentication needing Owner action.

## 5. Verification and closure checklist

- Original symptom no longer occurs or clearly documented as mitigated/unresolved.
- Correct project/pair/conversation/session, current turn and delivery evidence established.
- No duplicate or wrong-destination dispatch; automatic sender has safe ownership.
- Relevant endpoint/runtime health restored and affected pair advances normally where authorized.
- Other pairs and Owner Pause/Stop decisions preserved.
- Settings/model/process changes and intervention attempts recorded.
- Host bugs registered and reported to host Planner; no source or persistent-state edits.
- Remaining risks, unavailable checks and Owner action disclosed.

If live evidence is unavailable, state NOT VERIFIED rather than RESOLVED. Use RESOLVED (verified restoration), MITIGATED (safe continuation with underlying defect), BLOCKED (safe recovery unavailable), OWNER ACTION REQUIRED (authority/dependency), or INVESTIGATING (active work). Bug status is independent of operational issue status. Return to standby after resolution or appropriate escalation.

## 6. Host defect handoff

Register defect ID, linked issue, timestamp, severity, suspected/confirmed confidence, expected/actual behavior, reproducible evidence, affected components/source references if known, operational impact, workaround, root-cause hypothesis, recommendation, recurrence and status. Merge repeated findings rather than duplicate records. Report to host Planner; Owner/Planner review and prioritize; host Planner directs authorized Worker fixes. MW never directly assigns host Worker jobs or modifies source/tests. After a reported fix, MW may verify operational behavior within existing authority. A defect with safe workaround does not automatically block automation.

## 7. Intervention report template

ISSUE ID / TIME / AFFECTED PROJECT / PAIR / CYCLE:
EXPECTED VS OBSERVED / CURRENT TURN / EVIDENCE:
ROOT CAUSE (CONFIRMED OR SUSPECTED) / PRIORITY:
ACTIONS AND ATTEMPTS (INCLUDING RESULTS):
MODEL / SETTINGS / PROCESS CHANGES:
MANUAL DELIVERY REFERENCES AND RECEIPT EVIDENCE:
OTHER PAIR IMPACT / OWNER PAUSE-STOP CHECK:
VERIFICATION / LIMITATIONS:
HOST BUG ID / HOST PLANNER REPORT STATUS:
AUTOMATION RESTORATION / FINAL STATUS:
REMAINING RISKS / OWNER ACTION:

Keep evidence concise, redact secrets, reference existing logs. Use authorized issue records; a record must never substitute for runtime evidence.
