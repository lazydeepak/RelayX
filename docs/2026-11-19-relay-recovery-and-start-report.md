# TerminalBot — Relay, Recovery and Start: what you asked for, what was built

**Date:** 2026-11-19
**Scope:** everything shipped in the recent work (`33f285e`…`5127732`), plus the acceptance decisions taken along the way.
**Audience:** reference for the operator (you) and anyone picking this up later.

> **Historical archive:** This report predates schema 6, multi-slot parallel execution, the `300s` Planner response window (`planner_wait_timeout=300.0`), the `600s` `deliver_worker` subprocess timeout (`8081b76`), and `planner_observation` (`832d579`). See `README.md` and `AGENTS.md` for current behavior.

---

## 1. The system in one sentence

TerminalBot relays jobs between a Planner (a ChatGPT conversation, served through Chrome on CDP port 9223) and a Worker (an OpenCode session), so the Planner can drive the Worker and receive its reports — without you pasting anything by hand.

## 2. Reliability and recovery — what you wanted

> "When situations need recovery agents' help, they should be rendered on the UI so the user can handle the situation manually."

**Local recovery first, Recovery Agent as fallback.** When something goes wrong, the engine tries safe local repair before asking anyone:
- Planner side: refresh the tab → reopen the bound conversation → readiness re-check.
- Worker side: immediate retry → one 10-minute retry → only then the Recovery Agent.
- Anything unknown or unrecoverable goes straight to the Recovery Agent (if configured).

**Operator and Recovery Agent share one escalation channel.** Every escalation is now durably recorded in the pair journal and rendered on the dashboard as a **Needs attention** panel with:
- open vs. closed calls, how long ago, the relay phase, and the operation ID;
- the issue text verbatim (the same text the Recovery Agent receives: for example, "Planner reply did not contain a Worker prompt…");
- who is engaged: `Recovery Agent engaged`, `Needs operator`, or `Recovery Agent not configured — handle manually`;
- the Recovery Agent's decision (`RESOLVED` / `UNRESOLVED` / `STOP_AUTOMATION`) when one was given.

From the panel you can:
- **Open planner tab** / **Refresh Planner tab** — same safe endpoints as the main UI;
- **Verify connections** — read-only identity re-check, no dispatch;
- **Mark handled** — closes the call as `OPERATOR_HANDLED`, journaled with actor `operator`.

**Calls are evidence, not authority:**
- `Mark handled` changes no delivery state, no fence, and never bypasses verification.
- Acknowledging a call does **not** make the delivery safe or resend anything.
- Calls survive process restarts (they live in the pair journal), de-duplicated by the underlying issue.

**When calls appear:**
| Situation | Recovery Agent called? | If not configured / fails / UNRESOLVED |
|---|---|---|
| Worker session unreachable after immediate + 10-min retries | yes | open call, `Needs operator` |
| Worker progress unverifiable for 1 hour (or can't be resumed) | yes | open call; closes as `SELF_HEALED` when the Worker moves again |
| Planner keeps answering with no Worker prompt | yes → **no further automatic prompt retries** | open call; automation keeps waiting for a new Planner reply |
| Local Planner recovery failed after refresh/reopen/readiness | yes | open call |
| Unexpected engine exception | yes | open call |
| Recovery Agent returns `UNRESOLVED` / garbage / nothing | — | call stays open, panel shows `Needs operator` |
| Recovery Agent returns `RESOLVED` / `STOP_AUTOMATION` | — | call closes (fan-out to the existing stop-approval flow for `STOP_AUTOMATION`) |

**Stop still requires your explicit click.** A `STOP_AUTOMATION` verdict only arms the "Stop after verified Recovery Agent decision" button; it does not stop anything by itself.

## 3. Start — what you wanted

> "Lets start working for {project}…" — kickoff, pre-flight heal, and the ability to restart from a stopped state without being blocked.

**Kickoff.** Start now sends a one-time kickoff to the Planner after the send-together fence: it names the project (derived from the Planner URL), explains the relay, and requests the next Worker prompt. The wording is fixed and committed (it is not model-authored).

**Idle Start waits indefinitely, no nagging.** When both sides are idle after Start, the engine keeps the Planner turn open forever instead of arming a 10-minute countdown and re-prompting a Planner that has no way to know automation is waiting.

**Pre-flight self-healing (heal, on UI Start only).** Starting from the dashboard now, before the relay turn begins and without dispatching anything:
- the dedicated Chrome on CDP 9223 is launched (via the on-demand launchd job) if it is down;
- a Planner tab is opened if the bound conversation has no tab, and the tab is refreshed;
- if the Worker host (OpenCode.app / its serve daemon) is unreachable, OpenCode.app is launched;
- Worker-side state that is identity-bound (Worker session, model, Model allowlist) is **check-only** — never created or switched;
- pre-flight actions are logged as `preflight` events in the timeline, even on success, and they survive the state reset.

**Planner timeout wording** is now: "Prompt, please. You can resend the prompt if the report is not received by you."

**"Start means Start."** After your complaint that the dashboard refused to Start while a prior unconfirmed delivery existed, Start was made operator-authoritative:
- Start (and auto-resume) always admit a fresh communication session.
- Prior unconfirmed deliveries are never re-sent as a side effect of Start:
  - a read-only receipt check is attempted; a verified receipt is recorded as confirmed;
  - otherwise the record is archived under `superseded_uncertain` in the pair journal — retained forever, never re-sent, never blocking;
  - a prior in-flight Worker delivery is archived likewise under `superseded_awaiting_worker`;
  - legacy unscoped evidence files are moved to the evidence archive (never deleted).
- In-memory-only uncertainty is likewise archived on fresh Start instead of blocking indefinitely.
- What this does **not** do: it does not cancel or inspect an already-running Worker process, and it does not re-deliver an in-flight report after a fresh Start — those are inherent to "start like fresh". The evidence stays in the journal for audit.

**The delivery uncertainty you saw (`TerminalBot → Planner`, no confirmed receipt) is exactly this case**, and the run you started now begins clean: the attempt is archived, never re-sent, and the UI no longer blocks. The last confirmed handoff (`worker_to_planner · 4e818ce2-…`) remains valid, untouched history.

## 4. Reset — removed on your instruction

> "TerminalBot has no hold; it just waits."

- UI: Reset button and its confirmation flow, enable/disable wiring and dead `planner_hold` / `planner_scoped_hold` labels — removed.
- Backend: `/api/refresh`, the `mutate("refresh")` branch, and the evidence-archive helper it owned — removed.
- **There is no longer any path that discards session state or archives uncertain delivery evidence behind your back.** Consequence, deliberately: an uncertain delivery can no longer fence you out of Start — it is preserved for audit instead.
- The internal “duplicate Planner prompt suppressed” event renamed `hold` → `duplicate` so nothing in the UI implies a hold feature that does not exist.

## 5. Delivery safety — what is kept, what changed

Kept (unchanged):
- **At-most-once within a run**: an attempt is journaled *before* a provider call; a missing receipt never becomes an automatic re-send.
- Evidence is written before any provider call and retained across restarts.
- Only an explicit, bound Recovery Agent reply (`RESOLVED` / `UNRESOLVED` / `STOP_AUTOMATION`) or a verified receipt can mark a delivery done.
- Fresh Start never replays a stale prompt it already dispatched (raw-payload hash set is preserved across restarts).

Changed:
- **Across restarts, Start is no longer gated by the journal** (see §3). The fence moved from "blocks the operator" to "evidence you can audit".
- Resume-after-pause is still gated — a *continuation* of a turn is not a fresh Start — as is `resume_after_emergency_stop`; this is deliberate and can be relaxed separately if you want.
- Recovery calls (§2) can close as `SELF_HEALED` when the engine itself observes the situation resolve; that is the only automatic closure besides agent decisions or your `Mark handled`.

## 6. Status display and polling

- `/api/status` shows: phase, expected speaker, pending/unresolved, extraction/delivery labels, Planner countdown, worker observation, recovery-call count, and recovery-call log.
- Latency is now **~0.26 s** per sequential poll and **~0.51 s** for 4 parallel polls (paged essentials + full-export fallback + single-flight dedup on Worker observation reads).
- The Live Run / need attention / legacy cards all read from the same status payload.

## 7. Configuration — resisted feature creep

- **No model wiring, on your explicit instruction.** Approved Worker model allowlist remains something the Recovery Agent is *told about*, never something the engine changes by itself. Nothing switches models, providers, or allowlists.
- **Compliance settings**: `History retention (days)` and the model allowlist textarea, saved immediately, visible in status.
- **Auto-resume**: per-pair toggle, persists immediately, Pause/Stop reset it for the pair like a stop does, restarts only on a clean journal.
- **Connections**: dedicated Chrome on port 9223 for TerminalBot only; the Bot's browser (9224) and Agent's browser are never touched. Pair profiles are stored locally; the selected pair is used by Verify/Start.

## 8. What you still have to do / what is not built

- **Bot re-auth**: the Bot Chrome (9224) is logged out, so the Planner mints no live jobs until you re-authenticate it.
- **Post-delivery watchdog**: when a delivery is confirmed but the Worker goes silent with no new assistant message, there is still no automatic escalation to the Recovery Agent. (Deliberately not built this round.)
- **Resume-after-pause gate**: remains fenced; ask if you want it folded into the fresh-start policy too.
- **Evidence-archive folder** on disk keeps everything archived; nothing removes it.
- All changes are committed and pushed to `origin/main` (`5127732`). The dashboard you run in the terminal must be restarted to pick up any of this.

## 9. Decision log

| You wanted | What was built |
|---|---|
| "Render recovery calls on the UI so the user can handle them manually" | Needs attention panel; open/closed calls, actions, journal persistence |
| "Operator decisions must not bypass verification" | `Mark handled` is acknowledgement-only; no delivery state changes |
| "Agent and I see the same information" | One escalation record feeds both; same RESOLVED/UNRESOLVED/STOP_AUTOMATION vocabulary |
| "Stop after verified Recovery Agent decision" | Arm-only semantics; your click still required |
| "Remove Reset" | End to end removal; no state clearing/archiving behind your back |
| "Idle Start shouldn't wait 10 minutes and nag" | Indefinite wait, no countdown, no Planner re-prompt |
| "Start must not block because the last delivery never confirmed" | Start is operator-authoritative; prior state archived as evidence, never re-sent |
| "No model switching" | Allowlist is informational only; no wiring exists |
| "TerminalBot owns 9223, not the Bot/Agent browsers" | Pre-flight heal touches 9223 and OpenCode only |
| "Kickoff and pre-flight heal on UI Start" | Baked into `/api/start`; auto-resume stays minimal by design |

## 10. Commit index (oldest → newest)

- `83b68e3` — auto-resume toggle persists immediately
- `50e6af8` — toggle-button usable while the pair is running
- `fef049d` — per-pair auto-resume; Pause resets it like Stop
- `33f285e` — auto_resume never reached the client (toggle always showed Off)
- `a1b5566` — fast paged Worker observation read
- `1185024` — single-flight dedup for Worker polls
- `d73f3ba` — recovery calls UI, Reset removal, kickoff, pre-flight heal
- `5127732` — Start is operator-authoritative (fresh start, evidence retained)
