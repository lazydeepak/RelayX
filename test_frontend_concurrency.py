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


class FrontendOverviewTests(unittest.TestCase):
    """TB-MP-UI-01: shipped overview/transport helpers against the t2b corpus."""

    @classmethod
    def setUpClass(cls):
        cls.source = HTML.read_text(encoding="utf8")

    def test_transport_helpers_against_corpus(self):
        funcs = extract_functions(self.source, [
            "formatDurationHMS", "projectAttention", "aggregateProjectCounts",
            "activeOverviewProjects", "transportLabel", "acceptTransportSnapshot",
            "transportIsStale", "isHistoricalOutcome", "transportQueueRows",
        ])
        consts = "\n".join([
            extract_const(self.source, "TRANSPORT_OP_LABELS"),
            extract_const(self.source, "TRANSPORT_STAGE_LABELS"),
            extract_const(self.source, "TRANSPORT_OUTCOME_LABELS"),
        ])
        script = consts + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
import fs from "node:fs";
const doc = JSON.parse(fs.readFileSync("./transport_fixtures_rev_t2b.json", "utf8"));
const F = Object.fromEntries(doc.fixtures.map((f) => [f.id, f]));
assert.equal(formatDurationHMS(5050), "01:24:10");
assert.equal(formatDurationHMS(null), "Unknown");
assert.equal(formatDurationHMS(-1), "Unknown");
const counts = aggregateProjectCounts({
  a: { status: "running" }, b: { status: "paused" },
  c: { status: "stopped", error: "x" }, d: { status: "stopped" },
});
assert.deepEqual(counts, { running: 1, paused: 1, stopped: 2, attention: 1, total: 4 });
const overview = activeOverviewProjects(
  [{ id: "a" }, { id: "b" }, { id: "c" }, { id: "d" }],
  { a: { status: "running" }, b: { status: "paused" },
    c: { status: "stopped", recovery_open: 2 }, d: { status: "stopped" } });
assert.deepEqual(overview.map((p) => p.id), ["a", "b", "c"]);
// F15: late seq rejected, next accepted.
let prev = { boot_id: F.F15.accepted.transport.boot_id, seq: 45, acceptedAtMs: 1000 };
assert.equal(acceptTransportSnapshot(prev, F.F15.late_rejected.transport, 2000).accepted, false);
const next = acceptTransportSnapshot(prev, { ...F.F15.accepted.transport, snapshot_seq: 46 }, 2000);
assert.equal(next.accepted, true);
assert.equal(next.prev.seq, 46);
// F19: retired boot replaced by a new baseline.
const rebase = acceptTransportSnapshot(prev, F.F19.accepted.transport, 3000);
assert.equal(rebase.accepted, true);
assert.equal(rebase.prev.boot_id, F.F19.accepted.transport.boot_id);
// Staleness by client receipt time.
assert.equal(transportIsStale({ acceptedAtMs: 1000 }, 5000), false);
assert.equal(transportIsStale({ acceptedAtMs: 1000 }, 7000), true);
assert.equal(transportIsStale({ acceptedAtMs: 0 }, 1000), true);
// F13 historical (gen 2 vs live gen 3), F17 current.
assert.equal(isHistoricalOutcome(F.F13.status.transport.last_outcome,
  F.F13.status.engines["proj-od"]), true);
assert.equal(isHistoricalOutcome(F.F17.status.transport.last_outcome,
  F.F17.status.engines["proj-bot"]), false);
// Queue rows from the corpus.
const byId = { "proj-bot": { name: "Bot" }, "proj-od": { name: "OdareHub" } };
const rows = transportQueueRows(F.F03.status.transport, byId);
assert.equal(rows.owner.name, "Bot");
assert.equal(rows.owner.operationLabel, "Submit");
assert.equal(rows.owner.stageLabel, "Verifying receipt");
assert.ok(Math.abs(rows.owner.elapsedSeconds - 9.6) < 1e-6);
assert.deepEqual(rows.pending.map((p) => [p.position, p.name]),
                 [[1, "OdareHub"], [2, "OdareHub"]]);
assert.ok(rows.pending[0].waitSeconds >= 5);
// F16 unknown enums degrade without losing identity.
const unknown = transportQueueRows(F.F16.status.transport, byId);
assert.equal(unknown.owner.operationLabel, "Unknown");
assert.equal(unknown.owner.stageLabel, "Unknown");
assert.equal(unknown.owner.project_id, "proj-bot");
console.log("transport helpers verified against corpus");
'''
        self.assertIn("transport helpers verified", run_node(script))

    def test_active_overview_and_transport_render_with_fixtures(self):
        funcs = extract_functions(self.source, [
            "formatDurationHMS", "projectAttention", "aggregateProjectCounts",
            "activeOverviewProjects", "transportLabel", "acceptTransportSnapshot",
            "transportIsStale", "isHistoricalOutcome", "transportQueueRows",
            "phaseLabel", "stageLabel", "projectFlowStates", "projectActiveSpeaker",
            "projectConfidence", "cardDefaultExpanded", "currentActivityText",
            "visibleProjectsForNav", "projectLifecycleRank", "sortProjectsForDisplay",
            "applyProjectSearch", "dynamicProjectTabs", "renderProjectNav",
            "connectionAction", "findByDataConfigMount", "sessionStampFor",
            "mountProjectConfig", "loadProjectActivity", "renderActiveOverview",
            "renderTransportPanel",
        ])
        consts = "\n".join([
            extract_const(self.source, "TRANSPORT_OP_LABELS"),
            extract_const(self.source, "TRANSPORT_STAGE_LABELS"),
            extract_const(self.source, "TRANSPORT_OUTCOME_LABELS"),
        ])
        script = r'''
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
    this.className = ""; this.disabled = false; this.title = ""; this.attrs = {}; this.onclick = null; this.style = {}; }
  append(...kids) { for (const k of kids) { if (k.parentEl) { const i = k.parentEl.children.indexOf(k); if (i >= 0) k.parentEl.children.splice(i, 1); } k.parentEl = this; this.children.push(k); } }
  remove() { if (this.parentEl) { const i = this.parentEl.children.indexOf(this); if (i >= 0) this.parentEl.children.splice(i, 1); this.parentEl = null; } }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(k, v) { this.attrs[k] = v; }
  scrollIntoView() {}
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new El("div"); return __els[id]; }
const document = { createElement: (tag) => new El(tag), activeElement: null };
let previewProjects = [
  { id: "proj-bot", name: "Bot" }, { id: "proj-od", name: "OdareHub" },
  { id: "proj-attn", name: "AttnProj" }, { id: "proj-idle", name: "IdleProj" },
];
let selectedProjectId = "proj-od";
let engineState = {
  "proj-bot": { status: "running", phase: "waiting_for_worker", busy: false,
    pending_detail: { direction: "worker_to_planner", stage: "verifying", submission_attempted: true },
    worker_observation: { state: "busy", busy: true, latest_completed_id: "w-9" },
    expected_speaker: "planner", last_planner_id: "p-7", last_worker_id: "w-9",
    last_confirmed_delivery: { direction: "planner_to_worker", destination_message_id: "wd-3" },
    extraction: "Worker response extracted", delivery: "verifying",
    counters: { cycle_count: 12, total_cycle_count: 232, run_elapsed_seconds: 5050, turn_elapsed_seconds: 125 } },
  "proj-od": { status: "running", phase: "waiting_for_planner", busy: false, recovery_open: 1,
    pending_detail: { direction: "worker_to_planner", stage: "waiting_for_planner_ready", submission_attempted: false },
    worker_observation: { state: "idle", busy: false, latest_completed_id: "w-2" },
    expected_speaker: "planner", last_planner_id: "p-5", last_worker_id: "w-2",
    last_confirmed_delivery: null, extraction: "Worker report queued; Planner delivery was not attempted",
    recent_activity: [{ time: "2026-12-13T09:00:00Z", kind: "extract", level: "info", message: "Worker response extracted" }],
    recovery_history: [{ id: "req-od-1", status: "open", assignee: "operator", phase: "waiting_for_planner", time: 1797145700, issue: "OdareHub planner readiness timed out", agent_status: "called", recovery_agent: "ses_master" }],
    master_issues: [{ time: 1797145650, issue: "OdareHub worker stall inspected", resolution: "resolved" }],
    delivery: "waiting_for_planner_ready",
    counters: { cycle_count: 8, total_cycle_count: 41, run_elapsed_seconds: 1938, turn_elapsed_seconds: null } },
  "proj-attn": { status: "stopped", phase: "stopped", error: "boom",
    counters: { cycle_count: 1, total_cycle_count: 9, run_elapsed_seconds: null } },
  "proj-idle": { status: "stopped", phase: "stopped",
    counters: { cycle_count: 0, total_cycle_count: 0, run_elapsed_seconds: null } },
};
let cardBusy = {}; let requestBusy = false; let projectDraft = false;
let transportSnapshot = null; let transportBootId = null;
let transportSnapshotSeq = null; let transportAcceptedAtMs = 0;
let cardExpandedPrefs = {};
let navView = "all"; let displayMode = "grid"; let sortMode = "lifecycle";
let cardSubtabPrefs = {}; let configMountNode = null; let configMountedFor = null; let configMountStamp = ''; let sessionCache = {};
let selectedForStart = new Set(); let multiStarting = false;
function updateStartSelectedBar() {}
let projectActivityCache = {};
function buildFunnel(project) { const el = new El("div"); el.textContent = "funnel:" + project.id; return el; }
let searchText = ""; let pinnedProjects = {};
function persistUi03() {}
function selectActivityTab() {}
async function post() { return { ok: true }; }
function selectProject() {} function startProject() {}
function pauseProject() {} function resumeProject() {} function stopProject() {}
''' + consts + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
import fs from "node:fs";
const doc = JSON.parse(fs.readFileSync("./transport_fixtures_rev_t2b.json", "utf8"));
const F = Object.fromEntries(doc.fixtures.map((f) => [f.id, f]));
transportSnapshot = F.F03.status.transport;
transportAcceptedAtMs = Date.now();
renderActiveOverview();
const list = $("active_overview_list");
assert.equal(list.children.length, 4); // all view: bot, odarehub, attn, idle
const allText = (el) => (el.textContent || "") + " " + (el.children || []).map(allText).join(" ");
const texts = list.children.map(allText);
assert.match(texts.join(" "), /Bot/);
assert.match(texts.join(" "), /Cycle 12/);
assert.match(texts.join(" "), /01:24:10/);
assert.match(texts.join(" "), /Waiting for transport/);
assert.match(texts.join(" "), /Recovery: 1/);
assert.match($("aggregate_status").textContent, /2 running/);
assert.match($("aggregate_status").textContent, /2 attention-required/);
// Start is disabled on the running Bot row; Pause enabled.
const botRow = list.children[0];
const findBtn = (root, label) => { let found = null; const walk = (el) => { if (found) return; if (el.tag === "button" && el.textContent === label) { found = el; return; } (el.children || []).forEach(walk); }; walk(root); return found; };
const startBtn = findBtn(botRow, "Start");
const pauseBtn = findBtn(botRow, "Pause");
assert.equal(startBtn.disabled, true);
assert.equal(pauseBtn.disabled, false);
// Full card interface: flow, readout, evidence, health, connection controls.
assert.match(texts.join(" "), /Executing/);
assert.match(texts.join(" "), /Verifying/);
assert.match(texts.join(" "), /Worker response extracted/);
assert.match(texts.join(" "), /Last receipt: planner_to_worker/);
assert.match(texts.join(" "), /Relay health: Attention required/);
const botButtons = [];
const collectBtns = (el) => { if (el.tag === "button") botButtons.push(el); (el.children || []).forEach(collectBtns); };
collectBtns(botRow);
const labels = botButtons.map((b) => b.textContent);
for (const expected of ["Verify connection", "Open Planner", "Refresh Planner", "Activity", "Recovery (0)", "Configuration"]) {
  assert.ok(labels.includes(expected), `missing control ${expected}: ${labels}`);
}
// Running cards default expanded; manual collapse persists across re-render.
assert.equal(botRow.children[1].style.display, "");
const toggle = botRow.children[0].children.find((el) => el.textContent === "Collapse");
assert.ok(toggle, "collapse toggle present");
toggle.onclick({ stopPropagation() {} });
renderActiveOverview();
const collapsedRow = $("active_overview_list").children[0];
assert.equal(collapsedRow.children[1].style.display, "none");
assert.equal(cardExpandedPrefs["proj-bot"], false);
renderTransportPanel();
assert.match($("transport_owner_line").textContent, /Current owner: Bot/);
assert.match($("transport_owner_line").textContent, /Verifying receipt/);
assert.equal($("transport_queue_list").children.length, 2);
assert.match($("transport_queue_list").children[0].textContent, /Position 1 — OdareHub/);
// Historical outcome labeling (F13 stale generation).
transportSnapshot = F.F13.status.transport;
engineState["proj-od"] = { ...engineState["proj-od"], generation: 3,
  binding_id: F.F13.status.engines["proj-od"].binding_id };
renderTransportPanel();
assert.match($("transport_outcome_line").textContent, /historical/);
assert.match($("transport_outcome_line").textContent, /Cancelled/);
// Stale snapshot renders Unknown, never idle/healthy.
transportAcceptedAtMs = 0;
renderTransportPanel();
assert.equal($("transport_owner_line").textContent, "Unknown");
// Workspace subtabs: Activity shows recent events; Recovery attributes
// the open request to OdareHub; Configuration mounts the shared funnel.
const odRow = list.children[1];
const findBtn2 = (root, label) => { let f = null; const walk = (el) => { if (f) return; if (el.tag === "button" && el.textContent === label) { f = el; return; } (el.children || []).forEach(walk); }; walk(root); return f; };
findBtn2(odRow, "Activity").onclick({ stopPropagation() {} });
assert.match(allText($("active_overview_list")), /Worker response extracted/);
const odRow2 = $("active_overview_list").children[1];
findBtn2(odRow2, "Recovery (1)").onclick({ stopPropagation() {} });
assert.match(allText($("active_overview_list")), /OdareHub planner readiness timed out/);
assert.match(allText($("active_overview_list")), /Master Worker interventions/);
const odRow3 = $("active_overview_list").children[1];
findBtn2(odRow3, "Configuration").onclick({ stopPropagation() {} });
// Selecting the Configuration subtab auto-mounts the funnel (no extra click).
const autoMount = findByDataConfigMount($("active_overview_list"), "proj-od");
assert.ok(autoMount && autoMount.children.some((c) => String(c.textContent || "").startsWith("funnel:proj-od")));
mountProjectConfig("proj-od");
const mountEl = findByDataConfigMount($("active_overview_list"), "proj-od");
assert.ok(mountEl && mountEl.children[0] && mountEl.children[0].textContent.startsWith("funnel:proj-od"));
mountEl.children[0].marker = "keep-me";
renderActiveOverview();
const remounted = findByDataConfigMount($("active_overview_list"), "proj-od");
assert.ok(remounted && remounted.children.some((child) => child.marker === "keep-me"));
console.log("overview + transport render verified");
'''
        self.assertIn("overview + transport render verified", run_node(script))

    def test_no_ambiguous_single_project_labels_remain(self):
        self.assertIn('id="active_overview_list"', self.source)
        self.assertIn('id="transport_panel"', self.source)
        self.assertIn("Not selected", self.source)
        self.assertNotIn("selected ? 'Selected' : 'Inactive'", self.source)
        # UI-02B consolidation: no hero, no global lifecycle duplicates,
        # no ambiguous global shortcuts remain.
        self.assertNotIn('id="live-title"', self.source)
        self.assertNotIn("$('start').onclick", self.source)
        self.assertNotIn("event.key === 'p'", self.source)
        self.assertNotIn("event.key === 's'", self.source)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertNotIn(".mode-compact .active-subtab-panel", css)

    def test_connection_action_targets_captured_project_not_selection(self):
        funcs = extract_functions(self.source, ["connectionAction"])
        script = r'''
let calls = [];
async function post(path, data) { calls.push([path, data]); return { ok: true }; }
function renderProjects() {}
let renderActiveOverview = () => {};
let projectDraft = false; let requestBusy = false;
let cardBusy = {}; let projectNotes = {}; let lastPostError = null;
let selectedProjectId = "proj-a";
''' + "\n" + funcs["connectionAction"] + r'''
import assert from "node:assert/strict";
// Selection says proj-a; the card action was captured for proj-b.
await connectionAction("refresh_planner", "proj-b", "Planner tab refreshed");
assert.equal(calls.length, 1);
assert.equal(calls[0][0], "/api/refresh_planner");
assert.equal(calls[0][1].project_id, "proj-b");
assert.match(projectNotes["proj-b"], /refreshed/);
console.log("connection action targeted captured project");
'''
        self.assertIn("connection action targeted", run_node(script))

    def test_project_navigation_views_and_sorting(self):
        funcs = extract_functions(self.source, [
            "projectAttention", "visibleProjectsForNav", "projectLifecycleRank",
            "sortProjectsForDisplay", "applyProjectSearch", "dynamicProjectTabs",
        ])
        script = "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
const projects = [
  { id: "a", name: "Alpha" }, { id: "b", name: "Beta" },
  { id: "c", name: "Gamma" }, { id: "d", name: "Delta" },
];
const engines = {
  a: { status: "running" }, b: { status: "paused", recovery_open: 1 },
  c: { status: "stopped" }, d: { status: "stopped", error: "boom" },
};
const ids = (list) => list.map((p) => p.id);
assert.deepEqual(ids(visibleProjectsForNav(projects, engines, "running")), ["a"]);
assert.deepEqual(ids(visibleProjectsForNav(projects, engines, "project:b")), ["b"]);
assert.deepEqual(ids(visibleProjectsForNav(projects, engines, "inactive")), ["c", "d"]);
assert.deepEqual(ids(visibleProjectsForNav(projects, engines, "attention")), ["b", "d"]);
assert.deepEqual(ids(visibleProjectsForNav(projects, engines, "all")), ["a", "b", "c", "d"]);
assert.deepEqual(ids(applyProjectSearch(projects, "alp")), ["a"]);
assert.deepEqual(ids(applyProjectSearch(projects, "")), ["a", "b", "c", "d"]);
assert.deepEqual(ids(sortProjectsForDisplay(projects, engines, "lifecycle", {})), ["a", "b", "d", "c"]); // stopped tie broken by name
assert.deepEqual(ids(sortProjectsForDisplay(projects, engines, "attention", {})), ["b", "d", "a", "c"]);
assert.deepEqual(ids(sortProjectsForDisplay(projects, engines, "name", {})), ["a", "b", "d", "c"]);
// Pinning wins over every sort mode.
assert.deepEqual(ids(sortProjectsForDisplay(projects, engines, "name", { d: true })), ["d", "a", "b", "c"]);
// Dynamic tabs: running + paused only; an open stopped workspace is retained.
assert.deepEqual(ids(dynamicProjectTabs(projects, engines, "all")), ["a", "b"]);
assert.deepEqual(ids(dynamicProjectTabs(projects, engines, "project:c")), ["a", "b", "c"]);
console.log("navigation views verified");
'''
        self.assertIn("navigation views verified", run_node(script))
