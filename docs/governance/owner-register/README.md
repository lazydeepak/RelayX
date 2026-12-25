# Owner Register — RelayX

**Purpose:** one Git-visible, append-only record of Owner approvals, standing
permissions, restrictions and decisions for RelayX, independent of
relay communication. Adopted 2026-12-25 following the Bot pilot pattern
(schema `relay-owner-register-entry/v1`).

**Status:** implemented. This register is a record and an index, not a
runtime authorization engine: an entry records an Owner input; it does not
by itself grant authority. The current Owner/Planner instruction remains
the authorization boundary, and each project's own runtime/approval gates
govern execution; live relay actions additionally require explicit Owner authorization per AGENTS.md (never start/stop/rebind/send Planner messages/restart without it).

## Layout

```
docs/governance/owner-register/
  README.md    this contract
  entries/     immutable entries, one JSON file per entry
```

Entries are never edited or deleted. Revocation/supersession are new
entries referencing the original ID; effective status is derived, never
stored. Kinds: `approval`, `standing_permission`, `restriction`,
`decision`, `revocation`. Required fields per entry: schema, id
(`OWNER-<LABEL>-<YYYYMMDDTHHMMSSZ>-<NN>`), kind, title, owner_statement,
owner_channel (`planner|worker|direct`), owner_date, recorded_by/at,
provenance (type/reference/verification), scope (non-empty actions, no
wildcards), valid_from/expires_at/review_by, supersedes, evidence.
No credentials or secret values in entries.

## Validation

`python3 scripts/progress_tool.py check` validates this directory
(structure, enums, scope, secrets, cross-references) together with
`docs/progress.yaml`. requires PyYAML.

## How the Owner records decisions

Plain Git content: add a file under `entries/` on GitHub, or ask the
Planner/Worker to record it on the Owner's behalf with honest provenance
(`owner_direct` only when the Owner spoke in the recording agent's own
channel; otherwise `owner_quote_recorded` or `repository_decision`).
Never edit a committed entry — corrections are new entries.
