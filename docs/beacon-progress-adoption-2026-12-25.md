# Beacon Progress Format v1 Adoption — RelayX (2026-12-25)

Documentation correction adopting Relay Beacon progress format v1
(`docs/progress.yaml`, generated `docs/CURRENT.md`). RelayX remains an
independent relay: this adoption maps documentation/state only and adds no
Relay Beacon runtime dependency (adapter map: `.relay-beacon/manifest.yaml`).

## Seed inventory

- Milestones (2): `RELAYX-MULTISLOT` (technically_accepted),
  `RELAYX-BEACON-ALIGNMENT` (active; watchlist last reviewed Bot `a8abbaab`
  on 2026-12-15 — flagged `stale_review`, Bot has moved since).
- Jobs (16): all 13 `docs/relay-beacon-watch.md` feature-mapping rows
  (adopted/adapted → `technically_accepted`, partial → `claimed`, not
  adopted → `deferred`) plus 3 README global-rules gap jobs (`proposed`).
  Every job: Owner acceptance `pending` (0 fully accepted at adoption);
  legacy-verification grandfathered until touched.
- Top blocker: `RELAYX-LIVE-AUTHORIZATION` — live pair actions require
  explicit Owner authorization (existing AGENTS.md rule, recorded).
- Runtime boundary preserved: `~/.local/state/terminalbot/standalone/`
  (settings schema 6, pair journals, cycle ledgers) stays outside the repo;
  journals are evidence, never hand-edited. Legacy `prompts/` folder mapped
  in the manifest.
- Tooling: `scripts/progress_tool.py` (check/generate; requires PyYAML —
  not yet a declared RelayX dependency). Conversation archive seeded empty.

## Verification

| Criterion | Measure | Actual |
|---|---|---|
| Register valid | `python3 scripts/progress_tool.py check` | `check-progress: ok` |
| Generated view fresh | tool `check` | fresh after generate |
| Counts | register census | 16 jobs: 9 technically_accepted, 3 claimed, 1 deferred, 3 proposed; 2 milestones |

## Known gaps

- Watchlist statuses are as of the 2026-12-15 Bot review; re-run the
  watch review command before acting on any watch job.
- Session-role ids in AGENTS.md are a 2026-12-19 snapshot; `/api/status`
  remains authoritative (unchanged rule).
- Runtime enforcement (host prompting/promotion, conversation recording)
  is Relay Beacon product work; this adoption is documentation + validation only.
