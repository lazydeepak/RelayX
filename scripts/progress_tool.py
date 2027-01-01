#!/usr/bin/env python3
"""Relay Beacon progress format v1 tooling (check + generated CURRENT view).

Requires PyYAML: python3 -m pip install pyyaml
Usage:
  python3 scripts/progress_tool.py check
  python3 scripts/progress_tool.py generate
"""
import re
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    print("progress_tool: PyYAML is required (python3 -m pip install pyyaml)", file=sys.stderr)
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parents[1]
REGISTER = ROOT / "docs" / "progress.yaml"
CURRENT = ROOT / "docs" / "CURRENT.md"
JOB_STATUSES = {"proposed", "ready", "active", "claimed", "verified",
                "technically_accepted", "fully_accepted", "blocked", "deferred"}
MILESTONE_STATUSES = {"proposed", "ready", "active", "blocked",
                      "technically_accepted", "fully_accepted", "deferred"}
LEVELS = {"claimed": 0, "verified": 1, "technically_accepted": 2, "fully_accepted": 3}
RANKS = {**LEVELS, "proposed": 0, "ready": 0, "active": 0, "deferred": 0, "blocked": -1}


def load():
    return yaml.safe_load(REGISTER.read_text(encoding="utf-8"))


def validate(reg):
    failures = []
    if not isinstance(reg, dict):
        return ["register root must be a mapping"]
    if reg.get("schema") != "relay-beacon/progress@v1":
        failures.append("schema must be relay-beacon/progress@v1")
    jobs = reg.get("jobs") or []
    milestones = reg.get("milestones") or []
    ids = set()
    for kind, entries, statuses in (("milestones", milestones, MILESTONE_STATUSES), ("jobs", jobs, JOB_STATUSES)):
        for i, e in enumerate(entries):
            label = f"{kind}[{i}]"
            eid = e.get("id")
            if not eid:
                failures.append(f"{label}.id required")
                continue
            if eid in ids:
                failures.append(f"{label}: duplicate id {eid}")
            ids.add(eid)
            if e.get("status") not in statuses:
                failures.append(f"{label}: invalid status {e.get('status')}")
            if not e.get("title"):
                failures.append(f"{label}.title required")
            prio = e.get("priority")
            if prio is not None:
                if not isinstance(prio, dict):
                    failures.append(f"{label}: priority must be a mapping")
                else:
                    pval = prio.get("value")
                    if pval is not None and (isinstance(pval, bool) or not isinstance(pval, int) or pval < 1):
                        failures.append(f"{label}: priority.value must be a positive integer or null")
                    pset = prio.get("set_by")
                    if pset is not None and pset not in ("user", "owner_direct", "planner",
                                                         "documented_order", "beacon_proposal"):
                        failures.append(f"{label}: priority.set_by is not a known value")
            for dep in e.get("depends_on") or []:
                if not isinstance(dep, dict) or dep.get("min_level") not in LEVELS:
                    failures.append(f"{label}: dependency must be object with valid min_level")
            if kind == "jobs":
                acc = e.get("acceptance") or {}
                if e.get("status") == "fully_accepted" and (acc.get("owner") or {}).get("state") != "accepted":
                    failures.append(f"{label}: fully_accepted requires owner acceptance")
                legacy = acc.get("verification") == "legacy_unmeasured" or (e.get("extensions") or {}).get("migration") == "pre-v1-2026-12-25"
                if not legacy and e.get("status") in {"ready", "active", "claimed", "verified"}:
                    auth = e.get("authorization") or {}
                    if not (auth.get("ref") or auth.get("text")):
                        failures.append(f"{label}: {e.get('status')} requires authorization")
                    if not acc.get("criteria"):
                        failures.append(f"{label}: {e.get('status')} requires acceptance criteria")
                for field in ("record", "history"):
                    v = (e.get("records") or {}).get(field)
                    if v and not (ROOT / v).exists():
                        failures.append(f"{label}.records.{field} does not exist: {v}")
    graph = {e["id"]: [d["id"] for d in (e.get("depends_on") or []) if isinstance(d, dict) and d.get("id")]
             for e in milestones + jobs if e.get("id")}
    for src, deps in graph.items():
        for d in deps:
            if d not in ids:
                failures.append(f"{src}: unknown dependency {d}")
    visiting, visited = set(), set()

    def visit(node, trail):
        if node in visited:
            return
        if node in visiting:
            failures.append(f"dependency cycle: {' -> '.join([*trail, node])}")
            return
        visiting.add(node)
        for nxt in graph.get(node, []):
            visit(nxt, [*trail, node])
        visiting.discard(node)
        visited.add(node)

    for node in graph:
        visit(node, [])
    refs = [
        ((reg.get("current_assignment") or {}).get("id"), "current_assignment"),
        ((reg.get("next_priority") or {}).get("id"), "next_priority"),
    ]
    for ref, label in refs:
        if ref and ref not in ids:
            failures.append(f"{label}.id must be in milestones/jobs: {ref}")
    return failures


def _owner_ranked_value(job):
    """Positive-integer priority value recorded by user/owner_direct, else None."""
    prio = job.get("priority") or {}
    if not isinstance(prio, dict):
        return None
    val = prio.get("value")
    if prio.get("set_by") in ("user", "owner_direct") and isinstance(val, int) \
            and not isinstance(val, bool) and val >= 1:
        return val
    return None


def promotable(reg):
    """Eligible queue candidates in effective selection order.

    Eligibility (structured gates only): status proposed/ready, recorded
    authorization, satisfied dependencies, no blockers, and measurable
    criteria for ready jobs (non-legacy). Free-text conditions in
    next_action/scope_out are not parsed here; they still need Planner
    review at selection time. Ordering: owner-recorded numeric priority
    first, then milestone sequence and documented job order, with
    dependency topology as a tie-break among eligible jobs.
    """
    by_id = {e["id"]: e for e in (reg.get("milestones") or []) + (reg.get("jobs") or [])}
    ms_index = {m.get("id"): i for i, m in enumerate(reg.get("milestones") or [])}
    indexed = []
    for index, job in enumerate(reg.get("jobs") or []):
        if job.get("status") not in ("proposed", "ready"):
            continue
        auth = job.get("authorization") or {}
        if not (auth.get("ref") or auth.get("text")):
            continue
        if job.get("blockers"):
            continue
        acc = job.get("acceptance") or {}
        legacy = acc.get("verification") == "legacy_unmeasured" or \
            (job.get("extensions") or {}).get("migration") == "pre-v1-2026-12-25"
        if job.get("status") == "ready" and not legacy and not acc.get("criteria"):
            continue
        ok = True
        for dep in job.get("depends_on") or []:
            target = by_id.get(dep.get("id"))
            if target is None or RANKS.get(target.get("status"), 0) < RANKS.get(dep.get("min_level"), 0):
                ok = False
        if not ok:
            continue
        ranked = _owner_ranked_value(job)
        if ranked is not None:
            key = (0, ranked, ms_index.get(job.get("milestone"), len(ms_index)), index)
        else:
            key = (1, 0, ms_index.get(job.get("milestone"), len(ms_index)), index)
        indexed.append((key, index, job))
    indexed.sort(key=lambda item: item[0])
    # Dependency topology only breaks ties within an otherwise equal
    # (tier, priority value, milestone) bucket: an edge never moves a
    # prerequisite ahead of a higher-priority or earlier-milestone
    # dependent. Bucket order itself comes from the base sort key above.
    buckets = {}
    bucket_order = []
    for item in indexed:
        bucket = item[0][:3]
        if bucket not in buckets:
            buckets[bucket] = []
            bucket_order.append(bucket)
        buckets[bucket].append(item)
    out = []
    for bucket in bucket_order:
        remaining = list(buckets[bucket])
        bucket_ids = {job.get("id") for _, _, job in remaining}
        emitted = set()
        while remaining:
            progressed = False
            for item in list(remaining):
                job = item[2]
                prereqs = {d.get("id") for d in (job.get("depends_on") or [])
                           if isinstance(d, dict) and d.get("id") in bucket_ids}
                if prereqs <= emitted:
                    out.append(job)
                    emitted.add(job.get("id"))
                    remaining.remove(item)
                    progressed = True
                    break
            if not progressed:  # dependency cycle: validate() reports it separately
                out.extend(job for _, _, job in remaining)
                break
    return out


def generate_current(reg):
    jobs = reg.get("jobs") or []
    by_id = {e["id"]: e for e in (reg.get("milestones") or []) + jobs}
    counts = {}
    for j in jobs:
        counts[j["status"]] = counts.get(j["status"], 0) + 1

    def line_for(entry_id):
        e = by_id.get(entry_id)
        return f"**{e['id']}** — {str(e.get('title') or '')[:160]}" if e else "(none recorded)"

    lines = [
        "# CURRENT — generated view", "",
        "<!-- Generated from docs/progress.yaml by scripts/progress_tool.py. Do not edit by hand. -->", "",
        f"Project: {(reg.get('project') or {}).get('name')} · Schema: {reg.get('schema')}", "",
        "## Current assignment", "", f"- {line_for((reg.get('current_assignment') or {}).get('id'))}",
        "", "## Next priority", "",
        f"- {line_for((reg.get('next_priority') or {}).get('id'))} ({(reg.get('next_priority') or {}).get('state', '')})",
        "", "## Counts (fully accepted = Owner accepted)", "",
        f"- Jobs: {len(jobs)} · fully_accepted: {counts.get('fully_accepted', 0)} · claimed: {counts.get('claimed', 0)} · verified: {counts.get('verified', 0)} · technically_accepted: {counts.get('technically_accepted', 0)} · active: {counts.get('active', 0)} · ready: {counts.get('ready', 0)} · proposed: {counts.get('proposed', 0)} · blocked: {counts.get('blocked', 0)}",
        "", "## Promotable now (effective order; free-text gates still need Planner review)", "",
    ]
    promo = promotable(reg)[:10]
    lines += [f"- **{j['id']}** ({j.get('status')}) — {str(j.get('title') or '')[:140]}" for j in promo] or ["- (none)"]
    lines += ["", "## Blocked", ""]
    blocked = [j for j in jobs if j.get("status") == "blocked"]
    lines += [f"- **{j['id']}** — {str(j.get('next_action') or '')[:160]}" for j in blocked] or ["- (none)"]
    lines += ["", "## Awaiting Owner acceptance (not fully accepted)", ""]
    awaiting = [j for j in jobs if j.get("status") in ("claimed", "verified", "technically_accepted")]
    lines += [f"- **{j['id']}** ({j['status']}) — {str(j.get('title') or '')[:140]}" for j in awaiting] or ["- (none)"]
    lines += ["", "## Milestones", ""]
    for m in reg.get("milestones") or []:
        members = [j for j in jobs if j.get("milestone") == m.get("id")]
        done = sum(1 for j in members if j.get("status") == "fully_accepted")
        suffix = f" · fully accepted {done}/{len(members)}" if members else ""
        lines.append(f"- **{m['id']}** ({m.get('status')}) — {str(m.get('title') or '')[:140]}{suffix}")
    lines += ["", f"Updated from register updated_at: {reg.get('updated_at')}. Full record: docs/progress.yaml.",
              "Worker duty: update the register + job history with verification measures before reporting complete.", ""]
    return "\n".join(line.rstrip() for line in lines)


OWNER_KINDS = {"approval", "standing_permission", "restriction", "decision", "revocation"}
OWNER_CHANNELS = {"planner", "worker", "direct"}
OWNER_PROV_TYPES = {"conversation", "drive_document", "repository_decision"}
OWNER_VERIFICATION = {"owner_direct", "owner_quote_recorded", "repository_decision"}
OWNER_ENTRY_FIELDS = {"schema", "id", "kind", "title", "owner_statement", "owner_channel",
                      "owner_date", "recorded_by", "recorded_at", "provenance", "scope",
                      "constraints", "valid_from", "expires_at", "review_by", "supersedes",
                      "revokes", "reason", "evidence", "runtime_reference"}
OWNER_ID_RE = re.compile(r"^OWNER-[A-Z0-9]+-\d{8}T\d{6}Z-\d{2,3}$")
OWNER_SECRET_RE = re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})")


def validate_owner_register(root):
    """Validate docs/governance/owner-register/entries/*.json if present.
    Mirrors Bot's relay-owner-register-entry/v1 contract (subset):
    structure, enums, scope, secrets, cross-references, cycles."""
    failures = []
    reg_dir = root / "docs" / "governance" / "owner-register" / "entries"
    if not reg_dir.exists():
        return failures
    import json as _json
    entries = {}
    for path in sorted(reg_dir.glob("*.json")):
        label = f"owner-register/{path.name}"
        try:
            e = _json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            failures.append(f"{label}: invalid JSON ({exc})")
            continue
        if not isinstance(e, dict):
            failures.append(f"{label}: must be an object")
            continue
        for key in set(e) - OWNER_ENTRY_FIELDS:
            failures.append(f"{label}: unknown field '{key}'")
        if e.get("schema") != "relay-owner-register-entry/v1":
            failures.append(f"{label}: schema must be relay-owner-register-entry/v1")
        if not OWNER_ID_RE.match(str(e.get("id", ""))):
            failures.append(f"{label}: id must match OWNER-<LABEL>-<UTC timestamp>-<sequence>")
        elif e["id"] in entries:
            failures.append(f"{label}: duplicate entry ID {e['id']}")
        else:
            entries[e["id"]] = e
        if e.get("kind") not in OWNER_KINDS:
            failures.append(f"{label}: kind is invalid")
        if not e.get("title"):
            failures.append(f"{label}: title is required")
        if not e.get("owner_statement"):
            failures.append(f"{label}: owner_statement is required")
        if e.get("owner_channel") not in OWNER_CHANNELS:
            failures.append(f"{label}: owner_channel is invalid")
        prov = e.get("provenance") or {}
        if prov.get("type") not in OWNER_PROV_TYPES or prov.get("verification") not in OWNER_VERIFICATION:
            failures.append(f"{label}: provenance type/verification is invalid")
        if e.get("kind") == "revocation":
            if not e.get("revokes") or not e.get("reason"):
                failures.append(f"{label}: revocation requires revokes + reason")
        else:
            scope = e.get("scope") or {}
            if not scope.get("actions"):
                failures.append(f"{label}: scope.actions must be non-empty")
            for field in ("projects", "pairs", "actions", "paths"):
                for v in scope.get(field) or []:
                    if "*" in str(v):
                        failures.append(f"{label}: wildcard not allowed in scope.{field}: {v}")
        if OWNER_SECRET_RE.search(_json.dumps(e)):
            failures.append(f"{label}: entry appears to contain credential material")
    for eid, e in entries.items():
        for target in (e.get("supersedes") or []) + (e.get("revokes") or []):
            if target not in entries:
                failures.append(f"{eid}: references unknown entry {target}")
    return failures


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "check"
    reg = load()
    failures = validate(reg)
    failures += validate_owner_register(ROOT)
    current_ok = CURRENT.exists() and CURRENT.read_text(encoding="utf-8") == generate_current(reg)
    if cmd == "generate":
        CURRENT.write_text(generate_current(reg), encoding="utf-8")
        print("wrote docs/CURRENT.md")
        current_ok = True
    if not current_ok:
        failures.append("docs/CURRENT.md is stale (regenerate: python3 scripts/progress_tool.py generate)")
    if failures:
        for f in failures:
            print(f"check-progress: {f}", file=sys.stderr)
        return 1
    print("check-progress: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
