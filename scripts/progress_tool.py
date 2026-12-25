#!/usr/bin/env python3
"""Relay Beacon progress format v1 tooling (check + generated CURRENT view).

Requires PyYAML: python3 -m pip install pyyaml
Usage:
  python3 scripts/progress_tool.py check
  python3 scripts/progress_tool.py generate
"""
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


def promotable(reg):
    by_id = {e["id"]: e for e in (reg.get("milestones") or []) + (reg.get("jobs") or [])}
    out = []
    for job in reg.get("jobs") or []:
        if job.get("status") not in ("proposed", "ready"):
            continue
        auth = job.get("authorization") or {}
        if not (auth.get("ref") or auth.get("text")):
            continue
        ok = True
        for dep in job.get("depends_on") or []:
            target = by_id.get(dep.get("id"))
            if target is None or RANKS.get(target.get("status"), 0) < RANKS.get(dep.get("min_level"), 0):
                ok = False
        if ok:
            out.append(job)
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
        "", "## Promotable now (dependency-satisfied, documented order)", "",
    ]
    promo = promotable(reg)[:10]
    lines += [f"- **{j['id']}** — {str(j.get('title') or '')[:140]}" for j in promo] or ["- (none)"]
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
    return "\n".join(lines)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "check"
    reg = load()
    failures = validate(reg)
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
