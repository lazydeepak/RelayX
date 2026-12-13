"""MP-02E-CLOSE-01 frontend verification: shipped index.html logic under node.

No browser is available, so browser rendering and live-tab behavior are NOT
TESTED here. What IS executed: the actual shipped functions extracted from
index.html (brace-balanced top-level extraction, last definition wins for
duplicates) driven with deterministic fixtures and DOM/network stubs.

Covers: bounded Start Selected fan-out (max in-flight count, order,
mixed outcomes, no rollback of successes), per-call error attribution in
concurrent Start Selected batches (overlapping lastPostError updates),
delayed selection-response ordering, and the status-refresh overlap guard.
"""

import re
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent
HTML = ROOT / "index.html"


def extract_functions(source, names, last_only=True):
    """Extract top-level `function name(` / `async function name(` blocks.

    A top-level block ends at the first line containing exactly `}`.
    Returns {name: code}; with last_only the final definition wins (this
    matches browser semantics for the duplicated helpers in index.html).
    """
    found = {}
    lines = source.splitlines(keepends=True)
    for name in names:
        pattern = re.compile(
            r"^(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
        starts = [i for i, line in enumerate(lines) if pattern.match(line)]
        assert starts, f"function {name} not found in index.html"
        blocks = []
        for start in starts:
            depth = 0
            for end in range(start, len(lines)):
                depth += lines[end].count("{") - lines[end].count("}")
                if end > start and depth == 0 and lines[end].strip() == "}":
                    blocks.append("".join(lines[start:end + 1]))
                    break
            else:
                raise AssertionError(f"unbalanced function {name}")
        found[name] = blocks[-1] if last_only else blocks
    return found


def extract_const(source, name):
    pattern = re.compile(r"^const\s+" + re.escape(name) + r"\s*=\s*(.+?);\s*$",
                         re.MULTILINE)
    matches = pattern.findall(source)
    assert matches, f"const {name} not found in index.html"
    return f"const {name} = {matches[-1]};"


def run_node(script):
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            cwd=ROOT, capture_output=True, text=True,
                            timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    return result.stdout


STUB_PRELUDE = r'''
const __els = {};
function $(id) {
  if (!__els[id]) __els[id] = { textContent: "", disabled: false,
    classList: { toggle() {}, add() {}, remove() {} } };
  return __els[id];
}
let renderCalls = 0;
function renderProjects() { renderCalls++; }
let refreshCalls = 0;
async function refresh() { refreshCalls++; }
let csrf = "test-csrf";
const location = { origin: "http://127.0.0.1:9" };
const document = { hidden: false, addEventListener() {},
  querySelector() { return null; } };
let requestBusy = false;
let lastPostError = null;
let projectDraft = false;
let dirty = false;
let focusAfterPost = null;
let lastEditedProjectId = null;
let refreshing = false;
let selectSeq = 0;
let selectedProjectId = null;
let selectedForStart = new Set();
let previewProjects = [];
let engineState = {};
let cardBusy = {};
let projectNotes = {};
let funnelCollapsed = {};
let projectEditing = false;
let multiStarting = false;
globalThis.fetch = async () => { throw new Error("fetch not stubbed"); };
'''


class FrontendConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = HTML.read_text(encoding="utf8")

    def test_start_selected_fanout_is_bounded(self):
        consts = extract_const(self.source, "START_SELECTED_CONCURRENCY")
        funcs = extract_functions(self.source, ["mapLimit"])
        script = STUB_PRELUDE + consts + "\n" + funcs["mapLimit"] + r'''
import assert from "node:assert/strict";
assert.equal(START_SELECTED_CONCURRENCY, 3);
let active = 0, maxActive = 0;
async function task(id, delay, fail) {
  active++;
  maxActive = Math.max(maxActive, active);
  await new Promise((r) => setTimeout(r, delay));
  active--;
  if (fail) throw new Error("boom-" + id);
  return { ok: true, id };
}
const ids = ["a", "b", "c", "d", "e", "f", "g"];
const outcomes = await mapLimit(ids, START_SELECTED_CONCURRENCY, (id) =>
  task(id, id === "c" ? 20 : 2, id === "b" || id === "e"));
assert.ok(maxActive <= 3, `max in-flight ${maxActive} exceeds bound 3`);
assert.ok(maxActive > 1, "no concurrency at all");
assert.equal(outcomes.length, ids.length);
// Order preserved: results[i] belongs to ids[i] (allSettled shape).
assert.deepEqual(outcomes.map((r) => (r.status === "fulfilled" ? r.value.id : null)),
                ["a", null, "c", "d", null, "f", "g"]);
assert.deepEqual(outcomes.filter((r) => r.status === "rejected").map((r) => String(r.reason)),
                ["Error: boom-b", "Error: boom-e"]);
// Empty input and oversized limit behave.
assert.deepEqual(await mapLimit([], 3, task), []);
const solo = await mapLimit(["x"], 9, async (id) => id);
assert.deepEqual(solo, [{ status: "fulfilled", value: "x" }]);
console.log("mapLimit bound respected, max=" + maxActive);
'''
        self.assertIn("mapLimit bound respected", run_node(script))

    def test_start_selected_batch_uses_bound_with_mixed_outcomes(self):
        funcs = extract_functions(self.source, ["showResult", "post", "startOneProject",
                                                "updateStartSelectedBar", "startSelected"])
        consts = extract_const(self.source, "START_SELECTED_CONCURRENCY")
        map_limit = extract_functions(self.source, ["mapLimit"])["mapLimit"]
        script = STUB_PRELUDE + consts + "\n" + map_limit + "\n" + "\n".join(
            [funcs["showResult"], funcs["post"], funcs["startOneProject"],
             funcs["updateStartSelectedBar"], funcs["startSelected"]]) + r'''
import assert from "node:assert/strict";
previewProjects = ["p1", "p2", "p3", "p4", "p5"].map((id) => ({ id, name: id }));
selectedForStart = new Set(["p1", "p2", "p3", "p4", "p5"]);
let active = 0, maxActive = 0;
const resolvers = {};
globalThis.fetch = (url, opts) => new Promise((resolve) => {
  const { project_id } = JSON.parse(opts.body);
  active++;
  maxActive = Math.max(maxActive, active);
  resolvers[project_id] = resolve;
});
function respond(id, ok, error) {
  active--;
  resolvers[id]({ ok: true, status: ok ? 200 : 409,
    json: async () => (ok ? { ok: true } : { ok: false, error }) });
}
// Hostile resolution order: failures interleaved with successes while
// other requests are still in flight.
const run = startSelected();
await new Promise((r) => setTimeout(r, 5));
respond("p2", false, "engine-p2 busy detail");
await new Promise((r) => setTimeout(r, 5));
respond("p4", false, "engine-p4 busy detail");
await new Promise((r) => setTimeout(r, 5));
respond("p1", true);
respond("p3", true);
respond("p5", true);
await run;
assert.ok(maxActive <= 3, `fan-out exceeded bound: ${maxActive}`);
assert.match(projectNotes["p2"] || "", /engine-p2 busy detail/);
assert.match(projectNotes["p4"] || "", /engine-p4 busy detail/);
assert.equal(projectNotes["p1"], "Started.");
assert.equal(projectNotes["p3"], "Started.");
assert.equal(projectNotes["p5"], "Started.");
assert.equal(multiStarting, false);
const summary = __els["start_selected_note"].textContent;
assert.match(summary, /started 3/);
assert.match(summary, /failed 2/);
console.log("batch bound respected, max=" + maxActive);
'''
        self.assertIn("batch bound respected", run_node(script))

    def test_overlapping_start_errors_attribute_per_project(self):
        funcs = extract_functions(self.source, ["showResult", "post", "startOneProject"])
        script = STUB_PRELUDE + "\n" + "\n".join(
            [funcs["showResult"], funcs["post"], funcs["startOneProject"]]) + r'''
import assert from "node:assert/strict";
// Two concurrent Start Selected posts: A fails, B succeeds. Resolve in
// both orders; per-project notes must be exact either way.
async function scenario(first) {
  for (const k of Object.keys(projectNotes)) delete projectNotes[k];
  for (const k of Object.keys(cardBusy)) delete cardBusy[k];
  lastPostError = null;
  const gates = {};
  globalThis.fetch = (url, opts) => new Promise((resolve) => {
    gates[JSON.parse(opts.body).project_id] = resolve;
  });
  const both = Promise.all([startOneProject("pA"), startOneProject("pB")]);
  await new Promise((r) => setTimeout(r, 5));
  const order = first === "A" ? ["pA", "pB"] : ["pB", "pA"];
  for (const id of order) {
    gates[id]({ ok: true, status: id === "pA" ? 409 : 200,
      json: async () => (id === "pA" ? { ok: false, error: "engine-A busy detail" } : { ok: true }) });
    await new Promise((r) => setTimeout(r, 5));
  }
  const [ra, rb] = await both;
  assert.equal(ra.ok, false);
  assert.match(projectNotes["pA"], /engine-A busy detail/);
  assert.equal(projectNotes["pB"], "Started.");
  assert.equal(rb.ok, true);
}
await scenario("A");
await scenario("B");
console.log("per-project attribution exact in both orders");
'''
        self.assertIn("per-project attribution exact", run_node(script))

    def test_delayed_selection_response_keeps_last_click(self):
        funcs = extract_functions(self.source, ["showResult", "post", "selectProject"])
        script = STUB_PRELUDE + "\n" + "\n".join(
            [funcs["showResult"], funcs["post"], funcs["selectProject"]]) + r'''
import assert from "node:assert/strict";
const gates = {};
globalThis.fetch = (url, opts) => new Promise((resolve) => {
  gates[JSON.parse(opts.body).id] = resolve;
});
const first = selectProject("proj-old");
await new Promise((r) => setTimeout(r, 5));
// The UI serializes selections via requestBusy; exercise the selectSeq
// stale-response guard directly for the overlapping-response case.
requestBusy = false;
const second = selectProject("proj-new");
await new Promise((r) => setTimeout(r, 5));
// Newer response arrives first; the stale one must be ignored.
gates["proj-new"]({ ok: true, status: 200, json: async () => ({ ok: true }) });
await second;
gates["proj-old"]({ ok: true, status: 200, json: async () => ({ ok: true }) });
await first;
assert.equal(selectedProjectId, "proj-new");
assert.ok(refreshCalls >= 1);
console.log("last click wins");
'''
        self.assertIn("last click wins", run_node(script))

    def test_overlapping_status_refresh_is_serialized(self):
        funcs = extract_functions(self.source, ["refresh"])
        prelude = STUB_PRELUDE.replace(
            "async function refresh() { refreshCalls++; }",
            "let rendered = [];\nfunction render(data) { rendered.push(data); }")
        script = prelude + "\n" + funcs["refresh"] + r'''
import assert from "node:assert/strict";
let release;
globalThis.fetch = () => new Promise((resolve) => { release = resolve; });
const a = refresh();
await new Promise((r) => setTimeout(r, 5));
const b = refresh(); // dropped: a refresh is already in flight
await new Promise((r) => setTimeout(r, 5));
release({ ok: true, json: async () => ({ status: "ok" }) });
await a;
await b;
assert.equal(rendered.length, 1);
console.log("refresh serialized");
'''
        self.assertIn("refresh serialized", run_node(script))
