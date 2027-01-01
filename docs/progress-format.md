<!-- Adopted for RelayX on 2026-12-25 from the Bot pilot spec (Bot docs/progress-format.md, DDD-DEC-05). Project adoption record: docs/beacon-progress-adoption-2026-12-25.md. Bot-specific examples in the text are pilot references, not RelayX state. -->

# Relay Beacon Progress Format v1 — Specification

**Decision:** DDD-DEC-05 (Bot decision record)
**Applies to:** every Relay Beacon managed project. Bot is the pilot
(migrated 2026-12-25, see
`history/BOT-PROGRESS-V1-PILOT-01.md` (Bot pilot record)).

This document is the complete reference for the format: layout, schema,
lifecycle, gates, roles, generated files, tooling, and operating procedures.
If this spec and the code disagree, the code/tests are what run — fix the
spec in the same change.

## 1. Purpose and principles

Relay Beacon manages project development end to end: it reads the documented
plan, sends execution prompts to the Worker, receives recorded payloads and
evidence, sends follow-up/review prompts, and marks progress, state, and
acceptance — step by step as documented, unless the Owner sets different
priorities. The documentation format exists to support that loop. Prompt
menus are one consumer of the format, not its driver.

Principles:

- **One canonical register.** `docs/progress.yaml` is the only hand-maintained
  state. Everything else is a generated view or an evidence record.
- **Repository is the single source.** The register, decisions, and history
  live in Git. Runtime/operational state (dispatches, journals, raw
  conversation bodies) stays in the host store / machine-local archive.
- **Worker maintains, Planner verifies, Owner accepts.** Documentation
  maintenance is Worker work (DDD-DEC-04). Nothing is fully accepted until
  the Owner accepts it.
- **Evidence over claims.** A Worker "complete" report moves a job only to
  `claimed`. State advances on verification with measures.
- **Stable core, volatile edges.** Core fields/enums are frozen at v1
  (additive-only evolution). Prompt templates, views, adapters, and agent
  bindings may change without touching project records (see §9).

## 2. Per-project layout

```text
<project>/
  AGENTS.md                  Entry point; managed block points here.
  docs/
    progress.yaml            Canonical register (schema relay-beacon/progress@v1).
    CURRENT.md               GENERATED view. Never hand-edit.
    progress-format.md       This spec (copy, or link to the Beacon copy).
    decisions/<ID>-<slug>.md Decision records.
    history/<JOB-ID>.md      Per-job evidence incl. verification measures.
  .relay-beacon/
    manifest.yaml            Adapter map: native docs -> core pointers.
    conversations/
      index.yaml             Committed job<->segment index (hashes).
      <slot>/<session>.jsonl Raw archive, as-is, append-only. Gitignored.
```

Bot additionally keeps `docs/project-progress.yaml`, a **generated legacy
projection**. The bot-manager origin/main reader now prefers the canonical
v1 register and falls back to this projection for pre-v1 checkouts; the
projection is retired by step 2 of job `BOT-PROGRESS-V1-READER-01`.

## 3. Register schema (`docs/progress.yaml`)

Top level:

| Field | Meaning |
|---|---|
| `schema` | Must be `relay-beacon/progress@v1`. |
| `project` | `{id, name}` — stable project identity used by Beacon. |
| `updated_at` | ISO date of last register update. |
| `current_assignment` | `{id, title}` — the one overall active assignment. |
| `next_priority` | `{id, state, reason}` — next item after current. |
| `slot_assignments` | Per-slot `{current_assignment, next_priority}` views (Bot: DEV/MISC/REV). Mirrors only; grants no authority. |
| `autonomy` | `{planner_participation: on_demand\|continuous, standing_authorization: <ref\|null>, acceptance_backlog_limit: <int\|null>}`. |
| `milestones[]` | Milestone definitions (§3.2). |
| `jobs[]` | Job records (§3.3). |
| `blockers[]` | Project-level blockers `{id, owner, reason, next_action}`. |
| `pending_owner_decisions[]` / `resolved_owner_decisions[]` | Owner decision queue, preserved verbatim. |
| `decisions[]` | Paths to decision records. |
| `canonical_view`, `legacy_projection` | Generated file paths (Bot only for the latter). |
| `migrated_from` | Provenance for migrated registers. |
| `extensions` | Host-preserved, project-specific data (e.g. `legacy_v3`). Never interpreted by the core. |

### 3.1 Identifiers

- Job/milestone IDs are stable, unique across both lists, never renamed
  (renaming breaks history links, prompts, and audits). Reuse the project's
  existing scheme (Bot: `BOT-...-01`).
- Decision files: `docs/decisions/<ID>-<slug>.md`.
- History files: `docs/history/<JOB-ID>.md`.

### 3.2 Milestone

```yaml
- id: M1
  title: Stable single-pair relay
  outcome: One pair runs a full qualification cycle unattended
  status: active            # proposed|ready|active|blocked|fully_accepted|deferred
  priority: { value: 1, set_by: user }
  depends_on: [{ id: M0, min_level: fully_accepted, kind: hard }]
  authorization: { ref: null, text: "...", scope_in: [], scope_out: [] }
  next_action: "..."
  records: { record: docs/history/M1.md, history: docs/history/M1.md, decisions: [] }
  extensions: {}
```

Milestone state in views is **derived**: a milestone is fully accepted only
when all its jobs are `fully_accepted`. The stored `status` is the managed
state; progress counts are always computed from jobs.

### 3.3 Job

```yaml
- id: PROJ-XXX-01
  milestone: M1               # or null for legacy/unassigned
  title: Short imperative title
  objective: What done looks like, in one or two sentences
  status: active              # see lifecycle §4
  priority: { value: 1, set_by: user }   # set_by: user|owner_direct|planner|documented_order|beacon_proposal; value is a positive integer or null
  role_owner: worker          # planner|worker|reviewer|verifier|master|host|owner|null
  slot: DEV                   # optional project slot tag
  depends_on:
    - { id: PROJ-XXX-00, min_level: verified, kind: soft }
  authorization:
    ref: OWNER-...            # owner-register entry id, or null
    text: Free-text authorization summary (legacy) or null
    scope_in: [paths/modules in scope]
    scope_out: [explicit exclusions]
  acceptance:
    criteria:                 # required for ready+ (non-legacy): measurable per criterion
      - { text: Tests pass, measure: "node suite counts", expected: "0 fail" }
    technical:                # technical acceptance (provisional, not full)
      mode: auto_on_verify    # auto_on_verify|planner_required|reviewer_required|owner_required
      state: pending          # pending|accepted|rejected
      by: null                # planner|reviewer|host|legacy_inherited
    verification: null        # or legacy_unmeasured for grandfathered migrated jobs
    owner:                    # FULL acceptance — Owner only
      state: pending          # pending|accepted|changes_requested
      by: null
  verify_commands: ["npm run check:docs"]
  records:
    record: docs/history/PROJ-XXX-01.md
    history: docs/history/PROJ-XXX-01.md
    decisions: []
  conversation: null          # {session, turns} link into .relay-beacon/conversations/
  blockers: [{ reason: "...", owner: user, release_condition: "..." }]
  next_action: Single next step, imperative
  provenance: { derived_from: [] }   # for Beacon-generated proposals
  extensions: {}
```

## 4. Lifecycle and gates

```text
proposed → ready → active → claimed → verified → technically_accepted → fully_accepted
                                      ↘ blocked (any stage, with reason+owner) / deferred
```

| Status | Meaning | Entry gate |
|---|---|---|
| `proposed` | Idea/proposal only. Beacon may derive proposals from docs; they are not work yet. | `provenance.derived_from` recorded when Beacon-generated. |
| `ready` | Authorized, deps satisfied at `min_level`, criteria measurable. | Authorization (`ref` or `text`) + ≥1 acceptance criterion (non-legacy). |
| `active` | Worker is executing. | Same as ready. |
| `claimed` | Worker reports complete. **Not complete.** | History record with verification packet (§6) started. |
| `verified` | Host re-ran `verify_commands`; measures match expected. | Host-measured results recorded. |
| `technically_accepted` | Planner/Reviewer (or host auto-verify for routine tier) accepted the evidence. Provisional. | Per `acceptance.technical.mode`. |
| `fully_accepted` | **Owner checked and accepted.** Only now is a job complete. | `acceptance.owner.state == accepted` (validator-enforced). |
| `blocked` | Cannot proceed. | `blockers[]` with reason, owner, release condition. |
| `deferred` | Intentionally parked. | Reason in `next_action` or job blockers. |

Rejection at any review point returns the job to the Worker with findings
(`changes_requested` / technical `rejected`) and a follow-up prompt; loops
are bounded (five-exchange rule), then escalate to the Owner/Planner.

### 4.1 Acceptance tiers

- `auto_on_verify` — routine jobs: host-run measures passing is sufficient
  for *technical* acceptance. Never available for high-risk work (Core,
  security, scope changes): those use `planner_required`/`reviewer_required`.
- `planner_required` / `reviewer_required` — Beacon invokes that role on
  demand with a review packet (summary, measures table, diff/commit, risks,
  conversation links).
- **Owner acceptance is always separate and final.** Until the Owner
  accepts, work is provisional however it was verified, and every view must
  say so. Migration/inheritance must never manufacture acceptance: legacy
  completed jobs migrate to `technically_accepted` with Owner state
  `pending` (Owner instruction 2026-12-25: keep every job unaccepted by
  the Owner until checked). Milestone gates additionally require on-demand Planner/Reviewer
  review of the auto-accepted batch before the next milestone's dependent
  jobs are promoted.

### 4.2 Priority and promotion

- Effective order: **user-set priority first**, then documented order
  (milestone sequence → job priority → dependencies). When the user has not
  set priorities, Beacon proceeds step by step exactly as documented.
  Concretely (agreed 2027-01-01): eligibility gates come before ordering —
  status `proposed`/`ready`, recorded authorization, dependencies at
  `min_level`, empty `blockers[]`, and for `ready` at least one measurable
  criterion (non-legacy, enforced by the validator). Ordering among eligible
  jobs is: non-null positive-integer `priority.value` recorded
  `set_by: user|owner_direct` ascending first; then documented order by
  milestone sequence (milestones-array order) and job order, with dependency
  topology only as a tie-break among eligible jobs. `set_by: owner_direct`
  with a null value is provenance only and ranks in documented order;
  Planner-set values are proposals and do not rank until the Owner records
  them as user/owner_direct. Priority values must be positive integers or
  null (booleans/strings rejected); uniqueness is not required.
- A job is *promotable* when authorized and every dependency has reached
  its `min_level` (§5). `proposed` promotable jobs are planning candidates
  (criteria/conditions are added at promotion to `ready`); `ready`
  promotable jobs are startable. Free-text gates in `next_action`/
  `scope_out` are not parsed by tooling — Planner/Worker must verify and
  cite them at selection time, and the generated view says so. If the next
  documented job waits on Owner acceptance, Beacon promotes the
  highest-priority promotable independent job and records the promotion in
  the transition audit. Dependent jobs wait; nothing is skipped or
  cancelled, and documented order in the register is never rewritten by
  promotion. `next_priority` records the selection result only; it never
  creates authorization or rank.
- If nothing is promotable, Beacon generates a blocker/planning prompt —
  it never invents unauthorized work.

## 5. Dependencies

```yaml
depends_on:
  - { id: <job-or-milestone-id>, min_level: verified, kind: soft }
```

- `min_level`: `claimed` < `verified` < `technically_accepted` < `fully_accepted`
  — the acceptance level the predecessor must reach first.
- `kind: soft` — provisional progression allowed at `min_level`; if the
  predecessor is later rejected by the Owner, the dependent job reopens.
- `kind: hard` — default for cross-milestone dependencies; use
  `min_level: fully_accepted` when the dependent must not build on
  unaccepted foundations.
- The graph must be acyclic; the validator enforces this.
- Legacy migrated dependencies default to `{min_level: verified, kind: soft}`
  (DDD-DEC-05) and are reviewed when the job is next touched.

## 6. Verification packet (in each job's history record)

Worker claims are never measures. Every job reaching `claimed` needs, in
`docs/history/<JOB-ID>.md`:

| Criterion | Measure | Expected | Actual | Result |
|---|---|---|---|---|
| e.g. Tests pass | suite run, exit code + counts | 0 fail | 0 fail (2792 pass) | pass |

Rules:

- One row per `acceptance.criteria` item; every row measured. Unmeasured
  criteria = incomplete packet → Beacon follow-up naming the gaps.
- `verify_commands` are re-run by the host for `auto_on_verify`; mismatch
  between Worker-reported and host-measured results returns the job.
- Record exact commands, exit codes, counts, commit ids, and limitations.
  Anything unverified is labeled unverified — never smoothed over.
- Grandfather: jobs migrated from the legacy register carry
  `verification: legacy_unmeasured`. Measures become required when the job
  is next touched after migration.

## 7. Roles and write authority

| Actor | Writes | Never |
|---|---|---|
| Owner | Priorities (`priority.set_by: user`), authorizations, final acceptance (`fully_accepted`) | — |
| Beacon (host) | Derived state, queue/promotion decisions, transition audit, `CURRENT.md`, legacy projection, prompt drafts, conversation index | Accept its own prompts' results; invent unauthorized scope |
| Worker | Execution records, payloads, register fields for its job, history/verification packet, all documentation maintenance (DDD-DEC-04) | Self-accept; mark `fully_accepted` |
| Planner | On demand: technical acceptance, milestone gates, decisions, priority proposals | Hand-maintain trackers (DDD-DEC-04) |
| Reviewer | On demand: independent technical acceptance for high-risk/gated work | — |

One writer per update. Worker delivery and acceptance are separate records,
by separate actors.

**Discussion → agreement → implementation** (full loop: Discussion →
Investigation → Evaluation → Agreement → Implementation → Verification →
Review → Continued Development): any change not already agreed in the
register follows discussion (necessity, root cause, alternatives,
feasibility, dependencies, impact, security, verification) → genuine
Planner–Worker mutual agreement (plus Owner authorization where required)
→ implementation. Read-only investigation may precede agreement.
Beacon's step-by-step execution of already-agreed, authorized jobs is
implementation of that prior agreement, not a bypass of this rule; new
scope always re-enters at discussion.

**Agents fill roles; roles are not agents.** In Bot-managed projects any
connected Agent (ChatGPT, OpenCode, Gemini, or another integration) may be
assigned any role — Planner, Worker, Reviewer, Verifier, Master, or Host —
including multiple independent sessions of the same Agent in different
roles simultaneously (Owner decision 2026-12-23). Role is never inferred
from agent type, provider, or connection method. The register stores only
the role (`role_owner`, slot assignments); concrete actor identity
(`<issuer>:<stable-id>`, e.g. `opencode:worker-1`, `master:planner-1`)
lives in host runtime bindings — for bot-manager dispatch it rides in
`extensions.bot_manager` (`author_actor_id`/`author_role`,
`reviewer_actor_id`/`reviewer_role`) and is validated by that reader.
Author and reviewer must be different actors. Load the SOP for the role
you are assigned (`docs/agents/<role>.md`), not for your agent type.

## 8. Conversation archive

Beacon creates `.relay-beacon/conversations/` per project at setup:

- Raw messages stored **as-is**, append-only JSONL per session
  (`<slot>/<session-id>.jsonl`): timestamp, role/slot, job id, exact payload,
  payload hash, delivery state. Sealed at session end; corrections are new
  records, never edits.
- `.relay-beacon/conversations/index.yaml` (committed) links jobs to
  segments (`session`, turn ranges, hashes). Job records reference segments
  via `conversation:`.
- Raw bodies are machine-local and gitignored (secrets pasted into chats
  must never enter Git). Prompts/handover briefs inject only bounded,
  job-linked slices — never the whole archive. This is also the recovery
  path when a Planner conversation exhausts: re-brief from slices, not
  memory.
- Bot pilot note: the archive starts 2026-12-25; pre-pilot conversations
  are not backfilled (the Drive export contained documentation only).

## 9. Generated files and tooling

| File | Generator | Rule |
|---|---|---|
| `docs/CURRENT.md` | `node scripts/generate-progress-views.mjs` | Never hand-edit; freshness checked. |
| `docs/project-progress.yaml` (Bot) | Same generator | Legacy v3 projection; bot-manager reader prefers v1 (fallback for pre-v1 checkouts); retire via `BOT-PROGRESS-V1-READER-01` step 2. |
| `docs/progress.yaml` | Worker (hand/authored via tooling) | Canonical. After editing, regenerate views. |

Commands:

```sh
node scripts/generate-progress-views.mjs          # rewrite CURRENT.md + legacy projection
node scripts/generate-progress-views.mjs --check  # freshness only
node scripts/check-progress.mjs                   # schema/gates/graph + freshness
npm run check:docs                                # everything, incl. owner register + links
node scripts/migrate-progress-v1.mjs              # dry-run inventory for a v3 -> v1 migration
node scripts/migrate-progress-v1.mjs --write      # perform migration (see DDD-DEC-05 mapping)
```

The validator (`scripts/progress-format.mjs`) enforces: schema version,
unique ids, valid statuses/enums, dependency existence + acyclicity,
status gates (authorization/criteria for non-legacy `ready`+, Owner
acceptance for `fully_accepted`), record link existence, current/next/slot
references, and generated-view freshness.

## 10. Native documentation adoption

Existing projects keep their native system; Beacon points at it:

1. Inventory native docs; classify archetype (register-based Bot;
   layered-Markdown OdareHub; playbook RelayX; minimal website).
2. Write `.relay-beacon/manifest.yaml` mapping native `CURRENT`/`BACKLOG`/
   active briefs/etc. to core pointers. No native file is moved, deleted,
   or duplicated.
3. Seed `progress.yaml` from native sources (Worker extraction, Planner/
   Owner confirmation; existing IDs preserved).
4. Add the managed block to the project's entry instructions (`AGENTS.md`
   or equivalent): read CURRENT + job record; update register + history
   with measures before reporting complete.
5. Freeze superseded duplicate trackers with redirect pointers.

## 11. Versioning and extensions (anti-churn)

- `schema: relay-beacon/progress@v1` is frozen for v1.x: changes are
  additive-only (new optional fields with defaults). Renames/removals
  require a major version, a migrator script, and a new decision record.
- Project-specific data goes in `extensions:` (host-preserved round-trip,
  never interpreted by the core).
- Prompt templates/menus, CURRENT/dashboard presentation, agent bindings,
  conversation storage internals, and native adapters are volatile layers —
  they may change every release without touching project records.
- Hosts must read any v1.x register, and refuse to *write* an unknown
  major version rather than silently rewriting it.

## 12. Migration record (Bot pilot)

See `history/BOT-PROGRESS-V1-PILOT-01.md` (Bot pilot record)
for the full pilot inventory: source register conversion counts, Drive
import list, converted documents, verification measures, and known gaps
(legacy-unmeasured jobs, unassigned milestones, deferred items).
