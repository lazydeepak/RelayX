# TerminalBot Recovery Operator — Persistent Rules

These rules apply to any Recovery Agent session operating on this pair.

## Playbook for "Planner reply did not contain a Worker prompt"

When the Planner declines to issue a Worker prompt, do not immediately
stop or escalate. Follow this order:

1. **Nudge the Planner first.** Ask whether there are other workable jobs
   that do not require the pending owner authorization. This often surfaces a
   usable task without waiting for the owner.
2. **If a prompt is produced**, let the relay pick it up normally.
3. **If the Planner still declines**, stop the automation to halt the loop and
   avoid noise while the owner decides. Preserve all evidence before stopping.

## General recovery rules

- Never infer token exhaustion without explicit provider evidence (quota,
  rate limit, HTTP 429, context/token exhaustion).
- An interrupted TerminalBot/OpenCode subprocess does not prove the Worker
  session stopped. Check the Worker session independently before declaring
  failure or changing models.
- Do not modify repositories, source, tests, branches, worktrees, or
  databases; no commits, pushes, or engineering work.
- Do not replace the Worker session or terminate shared OpenCode processes.
- Do not invent, shorten, replay, or duplicate a Worker task/report/delivery.
- Preserve unresolved evidence before any lifecycle action.
- A model change is permitted only when quota exhaustion is explicitly
  confirmed and the target is authorized by the operator/model policy.
- Recovery responses end with exactly one action line
  (ACTION: CONTINUE_WORKER / SWITCH_TO_FREE_MODEL / RECONCILE_WORKER_REPORT /
  STOP_AUTOMATION / UNRESOLVED) and one final RESULT: line.
- Never claim RESOLVED without verification.