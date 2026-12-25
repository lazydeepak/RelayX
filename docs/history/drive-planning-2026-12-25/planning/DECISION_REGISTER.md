<!-- Archived Drive copy (dev export 2026-12-25), frozen evidence; repo register docs/progress.yaml governs current state. -->

# Decision Register

## TB-DOC-D02 — Owner-first host planning discussion — 2026-12-13 JST

Owner direction: “you need to talk to me before asking to worker. tell me in very simple first”. For host planning, explain the issue, findings, uncertainties and proposed next action in simple language to the Owner before preparing new Worker requests. Discuss and obtain the Owner’s direction before issuing the next host Worker prompt. The previous Planner delivery clarification prompt is a proposal, not confirmed delivered. This is a host Planner communication practice, not a new runtime approval gate or change to already-authorized normal relay dispatch. No implementation or live intervention authorized.

---

## Shared transport serialization — Owner direction and UI scope convergence — 2026-12-13 JST

TB-MP-D02 — Owner direction: “backend should also maintain queue for transport etc. parallel feed to planner may cause problem to unable to feed or verify. our system needs to focus on , refresh before feed. so that should be done one by one”. Accepted as a required design direction: projects execute concurrently, shared Planner browser transport serialized one transaction at a time. This revises the earlier no-queue assumption only for shared transport resource coordination, not a sequential project scheduler, new authorization gate or change to normal dispatch policy. Planner proposes queue mechanics below in DEVELOPMENT_QUEUE for Worker technical review; exact implementation and rollout not yet authorized. Worker response confirms expanded TB-MP-UI-01 scope, no implementation and requests role/approval clarification. Worker 2 is the proposed UI assignment, Worker 1 proposed backend review; actual session identity/assignment not verified. No push, restart, live intervention or recovery dismissal authorized.

---

## MP-02 — Owner implementation approval — 2026-12-13 JST

**Status: Approved, active.** Source: Owner replied “approved” to the bounded MP-02 implementation proposal. This supersedes the pending-approval status of the convergence entries below, not their technical constraints. Authorized: staged TerminalBot host Worker implementation and isolated verification of the converged parallel-project scope under TB-MP-D01, with Planner review between stages. One current binding per project; independent project starts (including Start Selected), controls, state and auto-resume; reuse existing relay behavior. Global ownership, endpoint exclusivity, shared-write safety and current Master result attribution are mandatory. Existing invocation identity preferred; RESULT format change only if necessary and compatible with canonical rules, prompt/parser coordinated. No new normal dispatch gate or authority change. Unrelated fixes, scheduler, multiple bindings per project, live relay changes, restart/deployment and live acceptance are excluded. Canonical Global Rules still unverified. Planner sequencing decision: MP-02A first; local scoped Git commit after verification if consistent with repository instructions; no push/deployment assumed from this approval. See DEVELOPMENT_QUEUE.

---

## MP-02 final convergence — 2026-12-13 JST

Planner/Worker technical convergence (proposal, not Owner approval) under TB-MP-D01: project-ID registry; one current binding/project; existing global lock retained at host tier with independent project admission; preserve existing persistence/adapter mechanisms unless evidence requires minimal change; explicit targeted controls, multi-start and auto-resume. Master response attribution required; Worker proposes a unique RESULT correlation token, not an approved protocol amendment or normal dispatch authorization token. Prefer existing exact invocation identity where sufficient; if format change necessary, verify canonical rule compatibility and deploy prompt/parser together with currentness checks. No change to approved MW permissions, no live actions or implementation authorization. Owner decision pending. See DEVELOPMENT_QUEUE.

---

## TB-MP-D01 — project start workflows (2026-12-12 JST)

Owner clarification, 2026-12-12 JST (screenshots and accompanying instruction): existing automation works; allow selecting multiple configured projects and starting them, and starting another project while one is running. Retain one current Planner URL and one selected Worker session per project. This clarifies TB-MP-D01; multiple simultaneous bindings per project remain out of scope. The requirement includes both individual Start while another project is active and multi-selection Start of configured projects. The existing project setup remains unchanged. This defines product scope, not implementation or live-control authorization.

---

## Owner clarification to TB-MP-D01 — parallel project execution

Owner clarification (2026-12-12 JST): "we don't start just pair, we start project work binding planner with url and worker session selecting from dropdown. what I need is: we should be able to start multiple projects parallel, not multiple binding/pair per project". TB-MP-D01 is clarified accordingly: the operating unit is a project, with exactly one current Planner URL and one selected Worker session; archived bindings remain history. Parallel project execution is the sole expansion objective. Multiple simultaneous bindings inside one project are explicitly out of scope, not a planned later phase. Existing automation, binding selection and replacement behavior are protected. No implementation or live intervention authorized by this clarification alone. Supersedes earlier language that described multiple pairs per project as a future extension. The technical use of pair/binding identity for evidence remains; this is not approval of a particular internal engine key.

---

## TB-MP-D01 — Preserve existing automation; extend to parallel pairs (2026-12-12 JST)

**Status:** Owner-directed development objective and scope constraint; specific implementation jobs not authorized by this statement alone. **Source:** Owner statement, 2026-12-12 JST: "terminalbot automation is working fine, we are not gonna change easily"; "just what I want is current single pair setup to extent to support multiple pair parallel".

Preserve the working single-pair relay behavior as the baseline. Extend that setup to independent concurrent pairs, not a sequential scheduler or a general automation redesign. Planner disposition: prioritize only changes demonstrably needed for concurrency and preservation of existing guarantees; keep unrelated defect findings and policy questions in their existing registers for separate review. Do not make correction of B-1–B-7 or broad reliability refactoring an automatic prerequisite. For any necessary change, explain dependency, impact, alternative and regression risk with Worker; obtain existing applicable Owner authorization. No change to normal dispatch, Master Worker authority, or live runtime authorized here. Owner's observation of working automation is not an independent or comprehensive live acceptance result. This clarifies the earlier proposed sequence, not historical evidence.

---

## TB-DOC-D01 — Standing Planner record maintenance (2026-12-12 JST)

**Status:** Owner-directed, active for host Planner conduct. **Source:** Owner instruction in TerminalBot conversation: set own rules; update records while talking to Owner or Worker; maintain milestones, jobs, queues and priorities, decisions, authority and permissions, Owner wishes and pending future-development discussions, and bugs/errors. **Disposition:** same-turn material-delta maintenance and readback verification in existing Drive records; standing procedure in `../instructions/PROJECT_INSTRUCTIONS.md`. No change to approved Master Worker permissions, global relay rules, implementation scope, or runtime control. No Owner reminders required. Proposed future work remains distinct from authorization.

---

## 2026-12-12 — Current reconciliation addendum

Source: TB-BASELINE-01 Worker report at `df90d71`, MP-01 and Planner review; no independent source inspection or live acceptance. No implementation authorization.

2026-12-12: Owner requested documentation and ground truth reconciliation before continuing multi-pair planning. Planner/Worker technical alignment on pair-scoped engines and no scheduler; Path B remains proposal, MP-01 preliminary evidence accepted; TB-BASELINE-01 planning baseline received. MP-02 deferred. Proposed Master action correlation (pair + issue/request + execution generation + action/currentness) and Owner Stop All remain pending Owner decision. No rule change; MW-D01–D17 retained. Existing arm-only implementation may differ from delegated urgent-stop policy; resolve using canonical contract, not by interpreting current code as ratification. Stop is not automatic journal archive/reset; preserve evidence and continuity. No implementation authorized.

---

## December 3 baseline (retained historical record; approved decisions and rules remain in force)

**Status:** Owner decisions from 2026-12-03 discussion. IDs assigned for traceability; implementation not verified.

| ID | Decision | Status |
|---|---|---|
| MW-D01 | Master Worker scope restricted to raised relay automation issues; no general maintenance/development | Approved |
| MW-D02 | All code modifications are Worker jobs only; MW may diagnose read-only and report | Approved |
| MW-D03 | MW may register discovered bugs for Planner/Owner review | Approved |
| MW-D04 | MW may communicate with running Planner and Worker to resolve relay issues | Approved |
| MW-D05 | Host issues reported to host Planner; no direct assignment to host Worker | Approved |
| MW-D06 | Encourage running Planner to provide workable jobs or discuss with Worker | Approved |
| MW-D07 | Switch Worker to available free model and trigger continuation | Approved |
| MW-D08 | Manually transport original Planner/Worker messages to restore relay | Approved |
| MW-D09 | Stop and restart affected relay when needed | Approved |
| MW-D10 | Relaunch host `npm run dev` for healthy relay | Approved |
| MW-D11 | Emergency or last-resort Pause/Stop permitted | Approved |
| MW-D12 | Change only relevant operational settings | Approved |
| MW-D13 | No direct edits to persistent runtime files, DBs or relay journals; use existing mechanisms | Approved |
| MW-D14 | Terminate verified stalled relevant processes/restart Chrome or OpenCode after impact assessment | Approved |
| MW-D15 | Restart host with healthy pairs only if unavoidable and preserving continuity | Approved |
| MW-D16 | Maximum three unsuccessful attempts at same intervention before escalation; evidence-justified alternatives permitted | Approved |
| MW-D17 | Auto-resume MW-paused/stopped relay after resolution; never override Owner Pause/Stop | Approved |

The Owner accepted the six final recommended boundaries (MW-D12–D17) explicitly. Earlier proposals allowing MW source changes or direct host Worker assignments are superseded. Operational safeguards in `../instructions/MASTER_WORKER_RULES.md` and procedures in `MASTER_WORKER_GUIDE.md` implement these decisions without expanding development authority. Any new policy requires Owner decision.
