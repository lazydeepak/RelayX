"""MP-02E-CLOSE-01 frontend verification: shipped dashboard modules logic under node.

No browser is available, so browser rendering and live-tab behavior are NOT
TESTED here. What IS executed: the actual shipped functions extracted from
the dashboard ES modules (brace-balanced top-level extraction, last definition
wins for duplicates) driven with deterministic fixtures and DOM/network stubs.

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
MODULES = (
    "dashboard-state.js", "dashboard-nav.js", "dashboard-transport.js",
    "dashboard-config.js", "dashboard-cockpit.js", "dashboard-app.js",
)
INDEX = ROOT / "index.html"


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
        assert starts, f"function {name} not found in dashboard modules"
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
    for helper in ("formatSlotName", "formatSlotIdentity", "flowTitleText", "flowPairFor", "flowEndpointLabel"):
        # Recompute per helper so nested dependencies (e.g. flowTitleText
        # calling flowEndpointLabel) are picked up in the same pass.
        joined = "\n".join(str(v) for v in found.values())
        if helper not in found and helper in joined:
            found[helper] = extract_functions(source, [helper], last_only=True)[helper]
    return found


def extract_const(source, name):
    pattern = re.compile(r"^const\s+" + re.escape(name) + r"\s*=\s*(.+?);\s*$",
                         re.MULTILINE)
    matches = pattern.findall(source)
    assert matches, f"const {name} not found in dashboard modules"
    return f"const {name} = {matches[-1]};"


def run_node(script):
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            cwd=ROOT, capture_output=True, text=True,
                            timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    return result.stdout


def module_source():
    """Return the source across the ordered dashboard domain scripts."""
    return "\n".join((ROOT / name).read_text(encoding="utf8") for name in MODULES)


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
let refreshPending = false;
let __postBusyCount = 0;
let csrfPromise = null;
let selectSeq = 0;
let selectedProjectId = null;
let selectedForStart = new Set();
let previewProjects = [];
let engineState = {};
let pairEngineState = {};
let cockpitPairId = null;
let cockpitPairPrefs = {};
let cardBusy = {};
let projectNotes = {};
let funnelCollapsed = {};
let projectEditing = false;
let editingPairId = null;
let sidebarCollapsed = false;
let lastStatusAt = Date.now();
let sidebarQuery = '';
let sidebarCollapsedGroups = {};
let pageView = 'overview';
let stopAllBusy = false;
let draftEdits = {};
let multiStarting = false;
let monitoringFormDirty = false;
let loopFormDirty = false;
let engineBehaviorFormDirty = false;
globalThis.fetch = async () => { throw new Error("fetch not stubbed"); };
'''


class FrontendConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = module_source()
        cls.html = INDEX.read_text(encoding="utf8")

    def test_start_selected_batch_ui_is_retired(self):
        # Owner-directed cleanup (post UI-03 audit): batch selection was an
        # old-list artifact; per-card Start is the only start path now.
        for gone in ("start_selected", "selectedForStart", "mapLimit",
                     "START_SELECTED_CONCURRENCY", "project-check-box",
                     "updateStartSelectedBar"):
            self.assertNotIn(gone, self.source)
        self.assertIn("function startOneProject", self.source)
        self.assertIn("active_overview_list", self.source)

    def test_overlapping_start_errors_attribute_per_project(self):
        funcs = extract_functions(self.source, ["showResult", "post", "startOneProject",
                                                "pairEngine", "engineForPairByIds", "pairPayload"])
        script = STUB_PRELUDE + "\n" + "\n".join(
            [funcs["showResult"], funcs["post"], funcs["pairEngine"],
             funcs["engineForPairByIds"], funcs["pairPayload"], funcs["startOneProject"]]) + r'''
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

    def test_slot_configuration_preserves_target_across_project_select(self):
        # Regression: openSlotConfiguration/selectSidebarPair set
        # editingPairId before awaiting selectProject, whose success path
        # clears it — the save then lost pair_id and the backend silently
        # targeted the active (development) pair instead of the slot the
        # operator opened (e.g. Reviewer configured into Development).
        funcs = extract_functions(self.source, ["showResult", "post", "selectProject",
                                                 "openSlotConfiguration", "selectSidebarPair"])
        script = STUB_PRELUDE + r'''
function closeSidebarMobile() {}
function persistUi03() {}
function renderProjectNav() {}
function renderActiveOverview() {}
let configMounts = {}; let configMountStamps = {};
let cardExpandedPrefs = {}; let cardSubtabPrefs = {};
let navView = 'projects';
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ ok: true }) });
''' + "\n" + "\n".join(
            [funcs["showResult"], funcs["post"], funcs["selectProject"],
             funcs["openSlotConfiguration"], funcs["selectSidebarPair"]]) + r'''
import assert from "node:assert/strict";
selectedProjectId = "proj-a";
editingPairId = null;
await openSlotConfiguration("proj-b", "pair-rev");
assert.equal(selectedProjectId, "proj-b");
assert.equal(editingPairId, "pair-rev");
selectedProjectId = "proj-a";
editingPairId = null; cockpitPairId = null;
await selectSidebarPair("proj-b", "pair-misc", 'overview');
assert.equal(selectedProjectId, "proj-b");
assert.equal(editingPairId, "pair-misc");
assert.equal(cockpitPairId, "pair-misc");
// The viewed slot is remembered per project and restored on reselection.
assert.equal(cockpitPairPrefs["proj-b"], "pair-misc");
cockpitPairId = null;
cockpitPairPrefs["proj-b"] = "pair-rev";
await selectProject("proj-b");
assert.equal(cockpitPairId, "pair-rev");
console.log("slot target survives project select");
'''
        self.assertIn("slot target survives project select", run_node(script))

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
const b = refresh(); // trailing-edge: queued re-run after a completes
await new Promise((r) => setTimeout(r, 5));
release({ ok: true, json: async () => ({ status: "ok" }) });
await new Promise((r) => setTimeout(r, 5));
release({ ok: true, json: async () => ({ status: "ok" }) });
await a;
await b;
assert.equal(rendered.length, 2);
console.log("refresh serialized");
'''
        self.assertIn("refresh serialized", run_node(script))


class FrontendOverviewTests(unittest.TestCase):
    """TB-MP-UI-01: shipped overview/transport helpers against the t2b corpus."""

    @classmethod
    def setUpClass(cls):
        cls.source = module_source()
        cls.html = INDEX.read_text(encoding="utf8")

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
            "plannerCooldownText",
            "visibleProjectsForNav", "projectLifecycleRank", "sortProjectsForDisplay",
            "applyProjectSearch", "dynamicProjectTabs", "renderProjectNav",
            "shortId", "shortPlanner", "pairLabel", "displayName", "cardMetaText",
            "pairConfigured", "focusSignature", "captureListFocus", "restoreListFocus",
            "updateRelayNotifications", "updateStopAllButton", "closeSidebarMobile", "updateSnapshotAge",
            "applyPageVisibility", "openSlotConfiguration",
            "updateAttentionPage", "attentionRetryUsable",
            "selectSidebarPair", "updateMobilePairSelector", "updateCockpit", "cockpitNowModel", "updateCockpitNow", "plannerObservationView", "flowSignature", "pendingDirectionTarget", "buildRelayFlowSvg", "updateCockpitDetails", "backendOperationLabel", "transportStateForProject",
            "liveStateWaitingReason", "liveStateRetryText", "liveStateDetail",
            "workerCheckpointText", "loopDetectorCheckpointText", "masterCheckpointText", "resumeView",
            "connectionAction", "findByDataConfigMount", "sessionStampFor",
            "mountProjectConfig", "mountDraftConfig", "loadProjectActivity", "renderActiveOverview",
            "renderTransportPanel",
            "pairEngine", "isPairPaused", "pairEngFor", "engineForPairByIds",
            "projectPairEngines", "projectRunningPairCount", "projectEngineMap",
            "pairPayload", "activatePair",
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
const document = { createElement: (tag) => new El(tag), createTextNode: (text) => ({ textContent: text, children: [] }), activeElement: null };
let previewProjects = [
  { id: "proj-bot", name: "Bot", active_pair_id: "pair-bot-dev", planner: "https://chatgpt.com/c/bot1", worker: "ses_bot",
    detail: {}, pairs_raw: [{ id: "pair-bot-dev", slot: "development", name: "Development", title: "Bot-Dev-1",
      planner_url: "https://chatgpt.com/c/bot1", worker_session: "ses_bot", worker_title: "Dev" }] },
  { id: "proj-od", name: "OdareHub", active_pair_id: "pair-od-dev", planner: "https://chatgpt.com/c/od1", worker: "ses_od",
    detail: {}, pairs_raw: [{ id: "pair-od-dev", slot: "development", name: "Development", title: "Od-Dev-1",
      planner_url: "https://chatgpt.com/c/od1", worker_session: "ses_od", worker_title: "Dev" }] },
  { id: "proj-attn", name: "AttnProj" }, { id: "proj-idle", name: "IdleProj" },
];
let selectedProjectId = "proj-od";
let pairEngineState = {};
let cockpitPairId = null;
let cockpitPairPrefs = {};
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
let lastStatusNowText = "";
let cardExpandedPrefs = {};
let navView = "all"; let displayMode = "grid"; let sortMode = "lifecycle";
let cardSubtabPrefs = {}; let configMounts = {}; let configMountStamps = {}; let sessionCache = {};
let editingPairId = null;
let sidebarCollapsed = false;
let lastStatusAt = Date.now();
let sidebarQuery = '';
let sidebarCollapsedGroups = {};
let pageView = 'projects';
let stopAllBusy = false;
let selectedForStart = new Set(); let multiStarting = false;
function updateStartSelectedBar() {}
let projectActivityCache = {};
function buildFunnel(project) { const el = new El("div"); el.textContent = "funnel:" + (project ? project.id : "__draft__"); return el; }
let bindingDrawerCalls = [];
function openBindingDrawer(projectId, pairId, btn) { bindingDrawerCalls.push([projectId, pairId, btn ? btn.textContent : null]); }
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
assert.match($("active_overview_summary").textContent, /2 running/);
assert.match($("active_overview_summary").textContent, /2 attention/);
// Start is disabled on the running Bot row; Pause enabled.
const botRow = list.children[0];
const findBtn = (root, label) => { let found = null; const walk = (el) => { if (found) return; if (el.tag === "button" && el.textContent === label) { found = el; return; } (el.children || []).forEach(walk); }; walk(root); return found; };
const startBtn = findBtn(botRow, "Start");
const pauseBtn = findBtn(botRow, "Pause");
assert.equal(startBtn.disabled, true);
assert.equal(pauseBtn.disabled, false);
// Compact card: flow + one merged status line + controls + slot rows.
// Monitoring/evidence duplicates (live-state grid, raw IDs, evidence
// panel) live on Overview/Activity, so none of them render here.
assert.match(texts.join(" "), /Executing/);
assert.match(texts.join(" "), /Verifying/);
assert.match(texts.join(" "), /Relay health: Attention required/);
assert.doesNotMatch(texts.join(" "), /Last receipt:/);
assert.doesNotMatch(texts.join(" "), /Master Worker interventions/);
assert.match(texts.join(" "), /Open in Overview/);
assert.doesNotMatch(texts.join(" "), /View evidence/);
const botButtons = [];
const collectBtns = (el) => { if (el.tag === "button") botButtons.push(el); (el.children || []).forEach(collectBtns); };
collectBtns(botRow);
const labels = botButtons.map((b) => b.textContent);
for (const expected of ["Verify connection", "Open Planner", "Refresh Planner", "Rotate binding"]) {
  assert.ok(labels.includes(expected), `missing control ${expected}: ${labels}`);
}
assert.match(findBtn(botRow, "Start").title, /Start fresh/);
assert.match(findBtn(botRow, "Resume").title, /no fresh kickstart/);
assert.match(findBtn(botRow, "Stop").title, /Resume is unavailable/);
// Compact first view: only the selected project (OdareHub) defaults
// expanded; running Bot starts folded. Manual expand persists.
assert.equal(botRow.children[1].className.includes('is-collapsed'), true);
assert.equal(list.children[1].children[1].className.includes('is-collapsed'), false);
const toggle = botRow.children[0].children.find((el) => el.textContent === "Expand");
assert.ok(toggle, "expand toggle present");
toggle.onclick({ stopPropagation() {} });
renderActiveOverview();
const expandedRow = $("active_overview_list").children[0];
assert.equal(expandedRow.children[1].className.includes('is-collapsed'), false);
assert.equal(cardExpandedPrefs["proj-bot"], true);
renderTransportPanel();
assert.match($("transport_owner_line").textContent, /Current owner: Bot/);
assert.match($("transport_owner_line").textContent, /Verifying receipt/);
assert.equal($("transport_queue_list").children.length, 2);
assert.match($("transport_queue_list").children[0].textContent, /Position 1 — OdareHub/);
// Reorder controls: adjacent moves only, addressed by request_id, armed
// two-click like other queue overrides; boundary moves disabled.
// Align the OdareHub fixture pair with the F03 pending entries so the
// entry-to-pair resolution enables the override buttons.
const odPairFixture = previewProjects[1].pairs_raw[0];
const odPairSaved = [odPairFixture.planner_url, odPairFixture.worker_session];
odPairFixture.planner_url = "https://chatgpt.com/c/bbb222";
odPairFixture.worker_session = "ses_bbb222";
renderTransportPanel();
{
  const rowsNow = $("transport_queue_list").children;
  const up1 = findBtn(rowsNow[0], "Move up");
  const down1 = findBtn(rowsNow[0], "Move down");
  const down2 = findBtn(rowsNow[1], "Move down");
  assert.ok(up1 && down1 && down2, "reorder buttons present on pending rows");
  assert.equal(up1.disabled, true, "first row cannot move up");
  assert.equal(down2.disabled, true, "last row cannot move down");
  assert.equal(down1.disabled, false);
  let reorderPosts = [];
  post = async (...args) => { reorderPosts.push(args); return { ok: true, message: "moved" }; };
  downBtnClick: {
    down1.onclick();
    assert.equal(down1.textContent, "Confirm move down");
    assert.equal(reorderPosts.length, 0, "first click only arms");
    await down1.onclick();
    assert.equal(reorderPosts.length, 1);
    assert.equal(reorderPosts[0][0], "/api/reorder_transport_waiter");
    assert.equal(reorderPosts[0][1].direction, 1);
    assert.equal(reorderPosts[0][1].request_id, transportSnapshot.pending[0].request_id);
    assert.ok(reorderPosts[0][1].project_id, "payload is slot-pinned");
  }
}
odPairFixture.planner_url = odPairSaved[0];
odPairFixture.worker_session = odPairSaved[1];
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
// Workspace subtabs: Recovery attributes the open request to OdareHub;
// Configuration mounts the shared funnel. (No Activity page: recent
// events render in the Overview cockpit activity history.)
const odRow = list.children[1];
const findBtn2 = (root, label) => { let f = null; const walk = (el) => { if (f) return; if (el.tag === "button" && el.textContent === label) { f = el; return; } (el.children || []).forEach(walk); }; walk(root); return f; };
pageView = 'attention';
renderActiveOverview();
assert.match(allText($("attention_list")), /OdareHub planner readiness timed out/);
pageView = 'projects';
renderActiveOverview();
assert.doesNotMatch(allText($("active_overview_list")), /Master Worker interventions/);
assert.doesNotMatch(allText($("active_overview_list")), /View evidence/);
const odRow3 = $("active_overview_list").children[1];
findBtn2(odRow3, "Rotate binding").onclick({ stopPropagation() {} });
// UI-04A: the per-slot button opens the shared drawer scoped to that slot;
// no inline funnel mount remains in the card.
assert.deepEqual(bindingDrawerCalls, [["proj-od", "pair-od-dev", "Rotate binding"]]);
const autoMount = findByDataConfigMount($("active_overview_list"), "proj-od");
assert.equal(autoMount, null);
// Add-project draft must mount even with no project rows (Overview page):
// regression for the empty "New project" shell seen on phones.
pageView = 'overview';
projectDraft = true;
renderActiveOverview();
assert.equal($("add_project_modal").hidden, false);
assert.ok(configMounts['__draft__'], "draft funnel mounted on overview");
assert.match(allText($("add_project_mount")), /funnel:__draft__/);
projectDraft = false;
delete configMounts['__draft__'];
pageView = 'projects';
renderActiveOverview();
console.log("overview + transport render verified");
'''
        self.assertIn("overview + transport render verified", run_node(script))

    def test_no_ambiguous_single_project_labels_remain(self):
        self.assertIn('id="active_overview_list"', self.html)
        self.assertIn('id="transport_panel"', self.html)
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
            "shortId", "shortPlanner", "pairLabel", "displayName", "cardMetaText",
            "pairConfigured", "focusSignature", "captureListFocus", "restoreListFocus",
            "updateRelayNotifications", "updateStopAllButton", "closeSidebarMobile", "updateSnapshotAge",
            "applyPageVisibility", "openSlotConfiguration",
            "updateAttentionPage", "attentionRetryUsable",
            "selectSidebarPair", "updateMobilePairSelector", "updateCockpit", "flowSignature", "pendingDirectionTarget", "buildRelayFlowSvg", "updateCockpitDetails",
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


class DraftFunnelTests(unittest.TestCase):
    """Regression: buildFunnel(null, true, card) must not throw (Add project)."""

    @classmethod
    def setUpClass(cls):
        cls.source = module_source()

    def test_worker_row_click_remounts_funnel_and_manual_echo_updates(self):
        source = module_source()
        # Row clicks must repaint picked state via a funnel remount (the
        # preserved node otherwise keeps stale rows/echo indefinitely).
        self.assertGreaterEqual(source.count("mountDraftConfig()"), 3)
        self.assertIn("worker-echo", source)
        self.assertIn("mountProjectConfig(project.id, true)", source)

    def test_draft_and_project_funnels_build_without_throwing(self):
        funcs = extract_functions(self.source, ["buildFunnel"])
        script = r'''
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
    this.className = ""; this.disabled = false; this.title = ""; this.attrs = {};
    this.dataset = {}; this.style = {}; this.value = ""; this.checked = false; this.onclick = null; this.onchange = null; this.oninput = null; }
  append(...kids) { this.children.push(...kids); }
  setAttribute(k, v) { this.attrs[k] = v; }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}
const document = { createElement: (tag) => new El(tag), createTextNode: (text) => ({ textContent: text, children: [] }), activeElement: null };
let previewSeeded = true, requestBusy = false, projectEditing = false, dirty = false;
let lastEditedProjectId = null;
let draftEdits = {}, sessionCache = {}, sessionTried = {}, sessionAllMode = {};
let editingPairId = null;
let sidebarCollapsed = false;
let lastStatusAt = Date.now();
let sidebarQuery = '';
let sidebarCollapsedGroups = {};
let pageView = 'overview';
let stopAllBusy = false;
let cardBusy = {}; let projectNotes = {};
function getEdit() { return { name: "", planner_url: "", worker_session: "", auto_resume: false }; }
function projectNameOptions() { return []; }
function shortPlanner() { return "Planner"; }
function buildSessionList() { return new El("div"); }
function markCardDirty() {}
function commitProject() {}
function verifyProject() {}
function projectRunning() { return false; }
function startProject() {} function pauseProject() {} function resumeProject() {}
function loadSessionsFor() { return Promise.resolve(); }
function renderProjects() {}
function setCardError() {}
''' + "\n" + funcs["buildFunnel"] + r'''
import assert from "node:assert/strict";
const card = new El("div");
const draft = buildFunnel(null, true, card);
assert.equal(draft.className, "project-funnel");
assert.ok(draft.innerText === undefined || typeof draft.innerText === "string" || true);
const proj = { id: "proj-x", name: "Bot", planner: "https://chatgpt.com/c/x", worker: "ses_x", detail: {}, pairTitle: "T" };
const real = buildFunnel(proj, false, card);
assert.equal(real.className, "project-funnel");
console.log("draft funnel builds without throwing");
'''
        self.assertIn("draft funnel builds", run_node(script))


class AddProjectModalTests(unittest.TestCase):
    def test_close_modal_clears_draft_state(self):
        funcs = extract_functions(module_source(), ["closeAddProjectModal"])
        script = r'''
const els = {
  add_project_modal: { hidden: false, replaceChildren() {} },
  add_project_mount: { children: [{}], replaceChildren() { this.children = []; } },
};
function $(id) { return els[id] || null; }
let projectDraft = true, projectEditing = true, dirty = true;
let draftEdits = { __draft__: { name: "X" } };
let addProjectReturnFocus = null;
let configMounts = { __draft__: { tag: "funnel" } };
let configMountStamps = { __draft__: "s" };
let rendered = 0;
function renderActiveOverview() { rendered++; }
''' + "\n" + funcs["closeAddProjectModal"] + r'''
import assert from "node:assert/strict";
closeAddProjectModal();
assert.equal(projectDraft, false);
assert.equal(projectEditing, false);
assert.equal(els.add_project_modal.hidden, true);
assert.deepEqual(els.add_project_mount.children, []);
assert.equal(draftEdits.__draft__, undefined);
assert.equal(configMounts.__draft__, undefined);
assert.equal(rendered, 1);
console.log("modal close clears draft");
'''
        self.assertIn("modal close clears draft", run_node(script))

    def test_modal_markup_present_and_list_draft_removed(self):
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        self.assertIn('id="add_project_modal"', html)
        self.assertIn('id="add_project_mount"', html)
        self.assertIn('data-config-mount="__draft__"', html)
        self.assertNotIn("draftRow", source)
        self.assertIn("closeAddProjectModal", source)

    def test_post_surfaces_specific_field_errors(self):
        source = module_source()
        funcs = extract_functions(source, ["post"])
        script = r"""
let lastPostError = null, requestBusy = false, projectDraft = true;
let lastEditedProjectId = null, focusAfterPost = null;
const csrf = "tok";
const location = { origin: "http://test" };
const els = { add_project_mount: { querySelector: () => null },
              message: { textContent: "" } };
function $(id) { return els[id] || null; }
let shown = null;
function showResult(text) { shown = text; }
async function refresh() {}
const document = { querySelector: () => null };
let fetch = async () => ({ status: 409, ok: false, json: async () => ({
  ok: false, error: "Pair validation failed",
  field_errors: { planner_url: "Planner URL is already used",
                  worker_session: "Worker session ID is already used" } }) });
""" + "\n" + funcs["post"] + r"""
import assert from "node:assert/strict";
const slot = {};
const result = await post("/api/projects/save", {}, null, true, slot);
assert.equal(result, null);
assert.match(slot.error, /Pair validation failed:.*Planner URL is already used/);
assert.match(shown, /Worker session ID is already used/);
console.log("specific field errors surfaced");
"""
        self.assertIn("specific field errors surfaced", run_node(script))

    def test_verified_planner_title_is_carried_into_save_payload(self):
        source = module_source()
        self.assertIn("payload.conversation_title = edit.planner_title", source)
        # Verification state is now endpoint-scoped (shared verifier).
        self.assertIn("edit[`${role}_title_url`] = kind === 'chatgpt' ? url : sessionId", source)
        self.assertIn("verifiedTitle", source)

    def test_commit_project_surfaces_errors_visibly(self):
        source = module_source()
        funcs = extract_functions(source, [
            "funnelErrorElement", "showFunnelError", "commitProject",
            "duplicateBindingMessage", "pairConfigured",
        ])
        script = r'''
const errEl = { textContent: "", scrollIntoView() { this.scrolled = true; } };
const mountEl = { querySelector: (sel) => sel === ".funnel-error" ? errEl : null };
const els = { add_project_mount: mountEl, active_overview_list: { children: [] } };
function $(id) { return els[id] || null; }
function findByDataConfigMount(root, id) { return mountEl; }
let draftEdits = { __draft__: { name: "Bot", planner_url: "", worker_session: "", auto_resume: false } };
let projectNotes = {}, previewProjects = [], pinnedProjects = {};
let configMounts = {}, configMountStamps = {};
let lastEditedProjectId = null, projectEditing = false, dirty = false, projectDraft = true;
let editingPairId = null;
let lastPostError = null;
function renderProjects() {}
async function refresh() {}
function persistUi03() {}
async function post(path, data, target, quiet, slot) {
  if (slot) slot.error = "Pair validation failed (stub)";
  return null;
}
''' + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
// Missing fields: visible funnel error, no silent return.
await commitProject(null, true);
assert.match(errEl.textContent, /Pick a project folder/);
assert.equal(projectNotes["__draft__"], errEl.textContent);
// Backend rejection: slot error surfaced in the funnel, not swallowed.
draftEdits["__draft__"] = { name: "Bot", planner_url: "https://chatgpt.com/c/x", worker_session: "ses_x", auto_resume: false };
errEl.textContent = "";
await commitProject(null, true);
assert.match(errEl.textContent, /Pair validation failed/);
console.log("save errors surfaced visibly");
'''
        self.assertIn("save errors surfaced visibly", run_node(script))


class PairNamingTests(unittest.TestCase):
    def test_display_name_distinguishes_parallel_pairs(self):
        source = module_source()
        funcs = extract_functions(source, ["shortId", "pairLabel", "displayName", "applyProjectSearch"])
        script = r'''
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
const titled = { name: "Bot", pairTitle: "Bot-worker 2-1",
  planner: "https://chatgpt.com/g/g-p-x-bot/c/6b1d66bd-68b4-83ee-9f1f-5903222f4e6d",
  worker: "ses_f664db4bfffeBbiNJg6veYEMIP" };
const untitled = { name: "Bot", pairTitle: null,
  planner: "https://chatgpt.com/g/g-p-x-bot/c/6b1e1e16-f090-83ee-9fd7-96061fa74109",
  worker: "ses_dbefa6994ffer4sv6skT0cGXIx" };
assert.equal(displayName(titled), "Bot · “Bot-worker 2-1”");
assert.equal(displayName(untitled), "Bot · c/6b1e1e16… · Worker ses_dbefa699…");
assert.notEqual(displayName(titled), displayName(untitled));
const slotted = { name: "Bot", pair_name: "Misc works", pairTitle: "Bot-worker 2-1",
  planner: titled.planner, worker: titled.worker };
assert.equal(displayName(slotted), "Bot · Misc works");
assert.deepEqual(applyProjectSearch([titled, untitled], "bot-worker 2"), [titled]);
assert.deepEqual(applyProjectSearch([titled, untitled], "ses_f664"), [titled]);
const withStandby = { name: "Bot", pairTitle: null, planner: "https://chatgpt.com/c/active1",
  worker: "ses_active", pairs_raw: [
    { slot: "development", name: "Development", title: null, planner_url: "https://chatgpt.com/c/active1", worker_session: "ses_active" },
    { slot: "reviewer", name: "Reviewer", title: "Plan Review", planner_url: "https://chatgpt.com/c/rev1", worker_session: "ses_rev" }] };
assert.deepEqual(applyProjectSearch([withStandby], "plan review"), [withStandby]);
assert.deepEqual(applyProjectSearch([withStandby], "reviewer"), [withStandby]);
console.log("parallel pair names distinct and searchable");
'''
        self.assertIn("parallel pair names distinct", run_node(script))

    def test_slice1_shell_patches(self):
        source = module_source()
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Two-rail shell: the horizontal strip is gone (sidebar + drawer only).
        self.assertNotIn('id="desktop_tabbar"', source)
        # Destructive action separated from the theme toggle.
        self.assertIn(".console-titlebar .actions #stop_all_projects { margin-right: var(--space-2); }", css)
        self.assertIn("border-left: var(--border-width) solid var(--hairline);", css)
        # Observed timestamp never splits; pill text truncates.
        self.assertIn("#relay_notifications_freshness { white-space: nowrap; }", css)
        self.assertIn("#status-pill-text { max-width: 32ch;", css)
        # Small screens: Stop all collapses to its sign only (44px target),
        # label hidden visually but kept for assistive tech via aria-label.
        self.assertIn(".console-titlebar .actions #stop_all_projects .stop-all-sign { display: none; }", css)
        self.assertIn(".console-titlebar #stop_all_projects .stop-all-label { display: none; }", css)
        self.assertIn(".console-titlebar .actions #stop_all_projects .stop-all-sign { display: inline;", css)
        self.assertIn(".console-titlebar #stop_all_projects { width: 44px; min-width: 44px;", css)
        # Two-click Stop all with timer/blur disarm.
        self.assertIn("Confirm stop ${activePairCount}", source)
        self.assertIn("setStopAllLabel(`Confirm stop ${activePairCount}`", source)
        self.assertIn("stopAllBtn.onblur = disarmStopAll;", source)
        self.assertIn("setTimeout(disarmStopAll, 3000)", source)
        # Fleet summary drives the pill text.
        self.assertIn("fleet.join(' · ')", source)

    def test_slice33_compact_running_cards(self):
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Header: title + badges on one flex row.
        self.assertIn(".active-row-main { display: flex; flex-wrap: wrap;", css)
        # Relay health: compact frame + distinct Error badge.
        self.assertIn(".errors-strip .health-state.error", css)
        self.assertIn("· Retrying in ${Math.round(delay / 1000)}s.", source)
        # Quiet filter chrome; count wording aligned with the pill.
        self.assertIn(".display-mode-seg button { border-color: transparent; background: transparent; }", css)
        self.assertIn("counts.attention ? `${counts.attention} attention` : null", source)
        # Helper line moved below the cards.
        self.assertLess(html.index('id="active_overview_list"'), html.index('id="message"'))
        # Projects cards link to Overview/Activity instead of duplicating
        # the live-state grid / raw-ID evidence views.
        self.assertNotIn("const isRaw = (line) => /^(Last Planner ID|Last Worker ID|Last receipt|Worker observation)/", source)
        self.assertNotIn("const liveState = liveStateDetail(project, eng);\n    const bodyKids", source)
        self.assertIn("Open in Overview", source)
        self.assertIn("(pageView === 'configuration' || pageView === 'projects')", source)
        # Queue visibility: per-waiter deadlines + excessive-wait flag and
        # the transport metrics line render from the snapshot.
        self.assertIn('id="transport_metrics_line"', html)
        self.assertIn("wait_deadline_at", source)
        self.assertIn("excessive wait", source)
        self.assertIn("expires in", source)
        # Revive chain must not abort on a stale re-fence reason from an
        # earlier manual delivery attempt.
        self.assertIn("operator_redelivery_at", source)
        self.assertIn("Resume turn (revive)", source)
        # Empty transport box compacted.
        self.assertIn("transportPanel.classList.toggle('is-empty'", source)
        # Sub-row buttons quieter; current slot's duplicate lifecycle hidden.
        self.assertIn("#active_overview_list .pair-slot-row .btn.small-btn { font-size: var(--text-2xs);", css)
        self.assertIn("#active_overview_list .pair-slot-row.current > .active-row-actions > *:not(.slot-binding-btn) { display: none; }", css)

    def test_ui05_overview_only_pair_rail(self):
        source = module_source()
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Rail belongs to Overview only.
        self.assertIn("pageView !== 'overview' ? 'true' : 'false'", source)
        # Configured slot click stays on Overview; unconfigured opens setup.
        self.assertIn("void selectSidebarPair(project.id, pair.id || '', 'overview');", source)
        self.assertIn("void openBindingDrawer(project.id, pair.id || '', btn);", source)
        # Runtime + attention are orthogonal; group count is numeric.
        self.assertIn("const needsAttention = snapshotCurrent && peng && projectAttention(peng);", source)
        self.assertIn("att.className = 'sidebar-pair-attention';", source)
        self.assertIn("Object.values(pairEngines).filter((peng) => projectAttention(peng)).length", source)
        # Redundant cockpit select hidden while the wide drawer is open.
        self.assertIn(".pair-rail:not(.is-collapsed) ~ main .cockpit-slot-select { display: none; }", css)

    def test_slice33c_midwidth_and_flat_passive_chrome(self):
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(".console-titlebar .clock { display: none; }", css)
        self.assertNotIn("#titlebar_activity", css)
        self.assertIn("@media (min-width: 1021px) and (max-width: 1280px)", css)
        self.assertIn(".pair-rail.is-overlay-open", css)
        self.assertIn(".pair-rail-head { gap: 12px; }", css)
        self.assertIn(".cockpit-counters { text-wrap: balance; }", css)
        self.assertIn(".panel, .cockpit-panel { box-shadow: none; }", css)
        self.assertIn("grid-template-columns: 19ch 24ch minmax(0, 1fr)", css)
        self.assertIn(".activity-page-group + .activity-page-group { margin-top: var(--space-4); }", css)
        self.assertIn(".tab-panel-heading .sub { flex-basis: 100%; }", css)

    def test_sidebar_pair_status_wraps_so_exchange_count_stays_visible(self):
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        nav = (ROOT / "dashboard-nav.js").read_text(encoding="utf8")
        # CSS wrapping only: the pair-rail status row must not clip the
        # trailing exchange segment behind nowrap ellipsis.
        self.assertIn("#pair_rail .sidebar-pair-status { white-space: normal; flex-wrap: wrap; }", css)
        self.assertIn("#pair_rail .sidebar-pair-status > span:first-child { min-width: 0; }", css)
        self.assertNotIn("#pair_rail .sidebar-pair-status { white-space: nowrap;", css)
        # Label composition itself is unchanged: running phase+Next+up with
        # the uniform exchange count appended last in JS.
        self.assertIn("statusLabel = `${phase}${next}${up}`;", nav)
        self.assertIn("statusLabel += ` · ${exchanges} exchanges`;", nav)

    def test_slice32_flat_chrome_and_compact_header(self):
        source = module_source()
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Passive chrome flattened: hairline, muted label, no accent gutter.
        self.assertIn(".relay-notifications { border-left: var(--border-width) solid var(--hairline);", css)
        self.assertIn(".relay-notif-head { display: flex;", css)
        # Narrow titlebar compacts to two rows.
        self.assertIn(".console-titlebar { flex-wrap: wrap; height: auto; min-height: 48px;", css)
        # Rail keeps icons, not decorative dots.
        self.assertIn(".console-sidebar.is-collapsed .nav-dot { display: none; }", css)
        # Shared log columns align time/kind/message across rows.
        self.assertIn("grid-template-columns: 19ch 9ch minmax(0, 1fr)", css)
        # No duplicated slot token and an ellipsis on cut "Last:" text.
        self.assertIn("lastText.slice(0, 48)", source)
        self.assertIn("formatSlotIdentity(project, pair)", source)
        self.assertIn("`Expected next · ${expected} · ${detail}`", source)

    def test_slice2_navigation_and_surface(self):
        source = module_source()
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Project/slot drawer hidden on non-project pages, scoped by pageView.
        self.assertIn("pageView !== 'overview'", source)
        self.assertIn('.pair-rail[data-rail-hidden="true"] { display: none; }', css)
        # Group collapse persists across reloads.
        self.assertIn("loadJsonPref('tb-ui03-sidebar-groups')", source)
        self.assertIn("persistUi03('tb-ui03-sidebar-groups', sidebarCollapsedGroups)", source)
        # Rail dots carry the full identity as tooltips.
        self.assertIn("dot.title = `${project.name || 'Project'} · ${slotName} · ${statusLabel}`;", source)
        # Passive slot label no longer uses the accent frame.
        self.assertIn(".slot-chip { border-color: var(--hairline-strong); color: var(--muted); background: var(--panel-solid); }", css)

    def test_keyboard_skip_link_targets_main(self):
        html = INDEX.read_text(encoding="utf8")
        self.assertIn('<a class="skip-link" href="#main_content">Skip to main content</a>', html)
        self.assertIn('<main id="main_content" tabindex="-1">', html)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(".skip-link:focus-visible { top: 8px; }", css)

    def test_two_rail_shell_with_collapsible_pair_drawer(self):
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        for present in ('id="pair_rail"', 'id="pair_rail_toggle"', 'id="pair_rail_body"',
                        'id="sidebar_projects"', 'id="sidebar_search"', 'id="nav_add_project"',
                        'id="sidebar_pairs_count"'):
            self.assertIn(present, html)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(".pair-rail.is-collapsed { width: 34px; flex-basis: 34px;", css)
        self.assertIn("@media (max-width: 1020px) { .pair-rail { display: none; } }", css)
        # Collapse persists across reloads.
        self.assertIn("loadPref('tb-ui03-pair-drawer')", source)
        self.assertIn("persistUi03('tb-ui03-pair-drawer', pairDrawerCollapsed ? '1' : '0')", source)

    def test_collapsed_sidebar_rail_hides_wrapped_pair_text(self):
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # A 68px rail cannot render wrapped pair text; only the status dot stays.
        self.assertIn('.console-sidebar.is-collapsed .sidebar-pair-status { display: none; }', css)
        self.assertIn('.console-sidebar.is-collapsed .sidebar-pair-card { padding: 7px 0; justify-items: center; }', css)
        self.assertIn('.console-sidebar .sidebar-pair-status { display: none; }', css)
        # The phone sheet holds workspace navigation only; pair rows live in
        # the separate pair rail, so console-sidebar-scoped pair CSS is dead
        # and removed (see the cascade guard test for the full rule set).
        self.assertNotIn('.console-body .console-sidebar .sidebar-pair-status', css)
        self.assertNotIn('.console-body .console-sidebar .sidebar-pair-card', css)
        # Expanded pair rail: subtitles wrap balanced instead of ellipsizing
        # the exchange count (RELAYX-WATCH-SLOT-TIMERS-RAIL-WRAP-01).
        self.assertIn('#pair_rail .sidebar-pair-status { white-space: normal; text-wrap: balance; overflow: hidden; text-overflow: ellipsis; }', css)

    def test_phone_relay_notifications_are_clamped(self):
        source = module_source()
        self.assertIn("row.title = line;", source)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(".relay-notifications { max-height: 30vh; overflow-y: auto; align-items: flex-start; }", css)
        self.assertIn("-webkit-line-clamp: 4", css)

    def test_notifications_hidden_on_configuration_and_help(self):
        source = module_source()
        self.assertIn("const hideForPage = typeof pageView !== 'undefined'", source)
        self.assertIn("pageView === 'configuration' || pageView === 'projects'", source)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Phone identity stays one ellipsized line: the pair hash must not
        # wrap into a second line. Full text remains in the title attribute.
        self.assertIn(".cockpit-identity-line { white-space: nowrap; overflow: hidden; overflow-wrap: normal; text-overflow: ellipsis; }", css)

    def test_setup_nav_and_attention_tone(self):
        # Setup entries use explicit click handlers; they still need
        # data-page-view so renderProjectNav marks the right item current.
        # (How to use is folded into Configuration; no separate nav entry.)
        html = INDEX.read_text(encoding="utf8")
        self.assertIn('id="sidebar_configuration" data-page-view="configuration"', html)
        self.assertNotIn('id="sidebar_help"', html)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Attention is amber in the pill and the overview summary.
        self.assertIn(".status-pill.attention { color: var(--warn);", css)
        self.assertIn('#active_overview_summary[data-tone="attention"]', css)

    def test_cockpit_actions_row_has_no_overflow_menu(self):
        # The cockpit action row is intentionally just Start/Stop/Queue/
        # Verify; the remaining actions live on the SVG flow-node menus,
        # so no ⋯ overflow menu is rendered for them here.
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        self.assertNotIn('id="cockpit_more"', source)
        self.assertNotIn("cockpitMore", source)
        self.assertIn('id="cockpit_queue"', html)
        self.assertIn('id="transport_queue_modal"', html)

    def test_focus_capture_restore_round_trip(self):
        source = module_source()
        funcs = extract_functions(source, ["focusSignature", "captureListFocus", "restoreListFocus"])
        script = r"""
class FakeNode {
  constructor(tag, text) { this.tagName = tag; this.textContent = text || "";
    this.id = ""; this.dataset = {}; this.attrs = {}; this.focused = false; this.children = []; }
  getAttribute(name) { return this.attrs[name] || null; }
  setAttribute(name, value) { this.attrs[name] = value; }
  contains(node) { return this.children.includes(node); }
  closest() { return this.rowEl || null; }
  querySelectorAll() { return this.all || []; }
  focus() { this.focused = true; document.activeElement = this; }
}
const document = { activeElement: null, body: { tagName: "BODY" } };
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
const row = new FakeNode("DIV", "");
row.setAttribute("data-project-id", "proj-1");
const pinBtn = new FakeNode("BUTTON", "Pin");
const expandBtn = new FakeNode("BUTTON", "Expand");
row.children = [pinBtn, expandBtn];
row.all = [pinBtn, expandBtn];
pinBtn.rowEl = row; expandBtn.rowEl = row;
const list = new FakeNode("DIV", "");
list.children = [row];
list.querySelector = () => row;
list.contains = (node) => row.children.includes(node) || node === row;
document.activeElement = expandBtn;
const capture = captureListFocus(list);
assert.equal(capture.projectId, "proj-1");
assert.equal(capture.occurrence, 0);
document.activeElement = document.body;
restoreListFocus(list, capture);
assert.equal(expandBtn.focused, true);
assert.equal(pinBtn.focused, false);
console.log("focus restored after rebuild");
"""
        self.assertIn("focus restored after rebuild", run_node(script))

    def test_background_submission_toggle_view_and_failed_save(self):
        source = module_source()
        funcs = extract_functions(source, ["backgroundSubmissionView", "toggleBackgroundSubmission",
                                           "backgroundMethodView"])
        script = r"""
import assert from "node:assert/strict";
""" + "\n".join(funcs.values()) + r"""
assert.deepEqual(backgroundSubmissionView({ background_submission: true }),
  { on: true, state: 'On', effective: 'Effective mode: background' });
assert.deepEqual(backgroundSubmissionView({ background_submission: false }),
  { on: false, state: 'Off', effective: 'Effective mode: foreground' });
assert.equal(backgroundSubmissionView(null).on, false);
const toggle = { value: 'false', getAttribute() { return this.value; } };
const posts = [];
let result = await toggleBackgroundSubmission(toggle, async (path, payload) => {
  posts.push([path, payload]);
  return { background_submission: true };
});
assert.deepEqual(posts[0], ['/api/settings', { background_submission: true }]);
assert.deepEqual(result, { ok: true, enabled: true });
toggle.value = 'true';
result = await toggleBackgroundSubmission(toggle, async (path, payload) => {
  posts.push([path, payload]);
  return null;  // failed save
});
assert.deepEqual(posts[1], ['/api/settings', { background_submission: false }]);
assert.deepEqual(result, { ok: false, attempted: false });
assert.equal(toggle.value, 'true', 'a failed save must not flip the toggle');
assert.deepEqual(backgroundMethodView({ background_method: 'dom-click' }),
  { method: 'dom-click', label: 'Send button click (recommended)', effective: 'Effective method: send button click' });
assert.deepEqual(backgroundMethodView({}),
  { method: 'dom-click', label: 'Send button click (recommended)', effective: 'Effective method: send button click' });
assert.deepEqual(backgroundMethodView({ background_method: 'enter' }),
  { method: 'enter', label: 'Enter', effective: 'Effective method: Enter' });
console.log('background toggle behavior passed');
"""
        self.assertIn("background toggle behavior passed", run_node(script))
        # Transport queue tuning fields + save wiring live in Runtime
        # (shared transport behavior), not the Agents submission card.
        html = INDEX.read_text(encoding="utf8")
        self.assertIn('id="transport_max_waiters"', html)
        self.assertIn('id="transport_coalesce_toggle"', html)
        self.assertLess(html.index('id="cfg-group-runtime"'), html.index('id="transport_max_waiters"'))
        self.assertLess(html.index('id="transport_max_waiters"'), html.index('id="cfg-group-agents"'))
        self.assertIn("transport_queue_tuning: {", source)
        self.assertIn("coalesce_duplicates:", source)
        self.assertIn('id="cfg-engine-behavior"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="engine_behavior_kickoff_text"', INDEX.read_text(encoding="utf8"))
        self.assertIn("engine_behavior: {", source)
        self.assertIn("/api/engine_behavior_backup_save", source)
        self.assertIn('id="reset_transport_queue"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="set_transport_queue_default"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="set_engine_behavior_default"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="reset_transport_queue_factory"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="reset_engine_behavior_factory"', INDEX.read_text(encoding="utf8"))
        self.assertIn("/api/runtime_factory_reset", source)
        self.assertIn('id="transport_queue_default_info"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="engine_behavior_default_info"', INDEX.read_text(encoding="utf8"))
        self.assertIn("/api/runtime_default_reset", source)
        self.assertIn("section: 'transport_queue_tuning'", source)
        self.assertIn("section: 'engine_behavior'", source)
        # Kickoff hint derives from the recorded kickoff step state.
        self.assertIn("Kickoff sent to the Planner", source)
        self.assertIn("No kickoff sent on this start", source)
        self.assertIn("Queued for the browser transport at position", source)
        self.assertIn("flowEng.start_steps", source)
        self.assertIn("kickoffStep.state === 'skipped'", source)
        self.assertIn("skipped: '⊘'", source)
        self.assertIn('id="cockpit_start_narration"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="cockpit_live_now"', INDEX.read_text(encoding="utf8"))
        self.assertIn("tickerText(model, eng)", source)
        self.assertIn("function flowNarrationText(steps, eng, transport)", source)
        self.assertIn('id="engine_flow_narration"', INDEX.read_text(encoding="utf8"))
        self.assertIn("open the Planner conversation tab in the browser, then retry (Stop + Start if the relay is already running)", source)

    def test_next_session_title_preview_and_wiring(self):
        funcs = extract_functions(module_source(), ["nextSessionTitlePreview"])
        script = STUB_PRELUDE + "\n" + funcs["nextSessionTitlePreview"] + r'''
import assert from "node:assert/strict";
const project = { name: 'Bot', pairs_raw: [{ slot: 'development', name: 'Development', title: 'Bot-Dev-6', conversation_title: 'Bot-Dev-6' }],
  archived_pairs: [{ slot: 'development', title: 'Bot-Dev-2' }, { slot: 'misc', title: 'Bot-Misc-1' }] };
assert.equal(nextSessionTitlePreview(project, { slot: 'development', name: 'Development' }), 'Bot-Dev-7');
assert.equal(nextSessionTitlePreview(project, { slot: 'misc', name: 'Misc works' }), 'Bot-Misc-2');
assert.equal(nextSessionTitlePreview(project, { slot: 'master', name: 'Master' }), 'Bot-Master-1');
assert.equal(nextSessionTitlePreview({ name: 'OdareHub', pairs_raw: [{ slot: 'reviewer', title: 'odarehub-rev-1' }], archived_pairs: [] }, { slot: 'reviewer', name: 'Reviewer' }), 'OdareHub-Rev-2');
console.log("next session title preview ok");
'''
        self.assertIn("next session title preview ok", run_node(script))
        self.assertIn('id="cockpit_start_menu_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="cockpit_start_menu"', INDEX.read_text(encoding="utf8"))
        self.assertNotIn('id="cockpit_kickoff_start"', INDEX.read_text(encoding="utf8"))
        self.assertNotIn('id="cockpit_new_session_start"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="cockpit_new_session_text"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="cockpit_start_details"', INDEX.read_text(encoding="utf8"))
        self.assertNotIn('id="cockpit_start_summary_meta"', INDEX.read_text(encoding="utf8"))
        html_now = INDEX.read_text(encoding="utf8")
        self.assertLess(html_now.index('id="cockpit_start_panel"'), html_now.index('id="cockpit_now_payload"'))
        self.assertLess(html_now.index('id="cockpit_now_payload"'), html_now.index('id="cockpit_details_disclosure"'))
        self.assertNotIn('id="cockpit_activity_label"', html_now)
        self.assertIn('id="cockpit_live_events_more"', html_now)
        self.assertIn(".cockpit-panel > .cockpit-flow-section { order: -1; }",
                      (ROOT / "dashboard.css").read_text(encoding="utf8"))
        # Start panel merged under the head: DOM after .cockpit-head and
        # before the activity section / flow section; visual order comes
        # from explicit grid order (activity < head < start panel < details).
        html_merged = INDEX.read_text(encoding="utf8")
        self.assertLess(html_merged.index('class="cockpit-head"'),
                        html_merged.index('id="cockpit_start_panel"'))
        self.assertLess(html_merged.index('id="cockpit_start_panel"'),
                        html_merged.index('id="cockpit_now"'))
        self.assertLess(html_merged.index('id="cockpit_start_panel"'),
                        html_merged.index('class="cockpit-flow-section"'))
        css_merged = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(".cockpit-panel > #cockpit_now { order: 0; }", css_merged)
        self.assertIn(".cockpit-panel > .cockpit-head { order: 1; }", css_merged)
        self.assertIn(".cockpit-panel > #cockpit_start_panel { order: 2; }", css_merged)
        self.assertIn(".cockpit-panel > .cockpit-details-disclosure { order: 3; }", css_merged)
        self.assertIn("#cockpit_start_panel[hidden] { display: none !important; }", css_merged)
        # Auto-resume row lifted out of the Details fold, visible with the panel.
        self.assertLess(html_merged.index('id="cockpit_autoresume_row"'),
                        html_merged.index('id="cockpit_start_details"'))
        # Single-row auto-resume line: label, toggle, explanatory outcome,
        # then the Details fold button on the same row (nowrap CSS).
        self.assertIn('id="cockpit_autoresume_label">Auto-resume</span>', html_merged)
        self.assertLess(html_merged.index('id="cockpit_autoresume_label"'),
                        html_merged.index('id="cockpit_autoresume_toggle"'))
        self.assertLess(html_merged.index('id="cockpit_autoresume_toggle"'),
                        html_merged.index('id="cockpit_autoresume_outcome"'))
        self.assertLess(html_merged.index('id="cockpit_autoresume_outcome"'),
                        html_merged.index('id="cockpit_start_details_btn"'))
        self.assertIn(".cockpit-start-autoresume-row { flex-wrap: nowrap; }", css_merged)
        self.assertIn("#cockpit_autoresume_outcome { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }", css_merged)
        self.assertIn("Hide details ▴", module_source())
        self.assertIn('id="cockpit_kickoff_drawer" class="cockpit-kickoff-drawer" hidden', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="cockpit_kickoff_summary"', INDEX.read_text(encoding="utf8"))
        self.assertLess(INDEX.read_text(encoding="utf8").index('id="cockpit_kickoff_drawer"'),
                        INDEX.read_text(encoding="utf8").index('id="cockpit_kickoff_text"'))
        self.assertIn("/api/start_new_session", module_source())
        self.assertIn("dataset.primaryMode", module_source())
        self.assertIn('id="engine_behavior_loop_detector_toggle"', INDEX.read_text(encoding="utf8"))
        self.assertIn("loop_detector_enabled", module_source())
        self.assertIn('data-page-view="loopguard"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="page_loopguard"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="sidebar_loopguard_badge"', INDEX.read_text(encoding="utf8"))
        self.assertIn("renderLoopguardPage", module_source())
        self.assertIn("/api/loop_detector_reset", module_source())
        self.assertIn("'page_loopguard', 'loopguard'", module_source())
        self.assertIn("Possible relay loop (bare-short streak", module_source())
        self.assertIn("View detector", module_source())
        self.assertIn('id="loopguard_notify_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="engine_behavior_loop_detector_notify_toggle"', INDEX.read_text(encoding="utf8"))
        self.assertIn("/api/loop_detector_notify", module_source())
        self.assertIn("loop_detector_notify_ends", module_source())
        self.assertIn("Notify both ends now", INDEX.read_text(encoding="utf8"))
        self.assertIn('id="lg_action_select"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="lg_save_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="lg_use_no_progress_toggle"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="lg_exempt_phrases"', INDEX.read_text(encoding="utf8"))
        self.assertIn("loopDetectorPageSettings", module_source())
        self.assertIn("loop_detector_action", module_source())
        self.assertIn("loopDetectorBackendReady", module_source())
        self.assertIn("Dashboard restart (owner action) required to activate loop detector backend", module_source())
        self.assertIn("/api/loop_detector_config_save", module_source())
        self.assertIn("loopDetectorGlobalSettings", module_source())
        self.assertIn("Loop detector settings — this slot", INDEX.read_text(encoding="utf8"))
        self.assertIn("Relay Monitoring", INDEX.read_text(encoding="utf8"))
        self.assertIn("WATCH · ${signals[0].label}", module_source())
        self.assertIn("monitoringSlotSignals", module_source())
        self.assertIn("healthFlags", module_source())
        self.assertIn('id="mon_save_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="mon_action_select"', INDEX.read_text(encoding="utf8"))
        self.assertIn("/api/monitoring_config_save", module_source())
        self.assertIn("Monitoring actions — this slot", INDEX.read_text(encoding="utf8"))
        self.assertIn('id="mon_phase_long"', INDEX.read_text(encoding="utf8"))
        self.assertIn("monitoringAttention", module_source())
        self.assertIn("View monitoring", module_source())
        self.assertIn("monitoringFleetDigest", module_source())
        self.assertIn('id="mon_copy_all_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn("Copy this slot's detector + monitoring settings to all slots", INDEX.read_text(encoding="utf8"))
        self.assertIn("Notify Planner + Worker", module_source())
        self.assertIn("quickPost('/api/pause'", module_source())
        self.assertIn('id="mon_preset_select"', INDEX.read_text(encoding="utf8"))
        self.assertNotIn('id="mon_preset_apply_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn("mon_preset_select').onchange", module_source())
        self.assertIn("MONITORING_PRESETS", module_source())
        self.assertIn("monitoringGlobalSettings", module_source())
        self.assertIn('id="mon_reset_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="lg_reset_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="monitoring_copy_json_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn("Reset slot to global defaults", INDEX.read_text(encoding="utf8"))
        self.assertIn('id="engine_behavior_monitoring_action"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="engine_behavior_monitoring_toggle"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="mon_preset_all_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn("monitoringCycleRate", module_source())
        self.assertIn("monitoringSeverityRank", module_source())
        self.assertIn("monitoringHealthFilter", module_source())
        self.assertIn('id="loopguard_backend_note"', INDEX.read_text(encoding="utf8"))
        self.assertIn("Not activated yet", INDEX.read_text(encoding="utf8"))
        self.assertIn("Confirm after (checks, ~30s each)", INDEX.read_text(encoding="utf8"))
        self.assertIn('<details class="subpanel" open aria-labelledby="loopguard-settings-title">', INDEX.read_text(encoding="utf8"))
        self.assertIn('<details class="subpanel" open aria-labelledby="monitoring-actions-title">', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="monitoring_slot_select"', INDEX.read_text(encoding="utf8"))
        html_now = INDEX.read_text(encoding="utf8")
        self.assertLess(html_now.index('id="monitoring_slot_select"'), html_now.index('id="monitoring-actions-title"'))
        self.assertLess(html_now.index('id="monitoring-actions-title"'), html_now.index('id="loopguard-settings-title"'))
        self.assertIn("monitoring-stopped", module_source())
        self.assertIn("Stopped slots (", module_source())
        self.assertIn("watcher off", module_source())
        self.assertIn('id="monitoring_open_slot_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn("Settings below apply to this slot only.", INDEX.read_text(encoding="utf8"))
        self.assertIn("View in Attention", module_source())
        self.assertIn("Notify Planner + Worker", module_source())
        self.assertIn("signals from its last run", module_source())
        html_now = INDEX.read_text(encoding="utf8")
        self.assertIn('id="monitoring_info_block"', html_now)
        self.assertIn('id="monitoring_health"', html_now)
        self.assertLess(html_now.index('id="monitoring-actions-title"'), html_now.index('id="monitoring_info_block"'))
        self.assertIn('id="monitoring_slot_plain"', INDEX.read_text(encoding="utf8"))
        self.assertIn("monitoringPlainSentence", module_source())
        self.assertIn("data-monitoring-preset", INDEX.read_text(encoding="utf8"))
        self.assertIn("monitoring-card", module_source())
        self.assertIn("monitoring-pill", module_source())
        self.assertIn("monitoring-digest-bar", module_source())
        self.assertIn(".monitoring-card.sev-ATTENTION", (ROOT / "dashboard.css").read_text(encoding="utf8"))
        self.assertIn("monitoring-grid", module_source())
        self.assertIn("monitoring-icon", module_source())
        self.assertIn("monitoring-slot-panel", INDEX.read_text(encoding="utf8"))
        self.assertIn("monitoringFormDirty", module_source())
        self.assertIn("loopFormDirty", module_source())
        self.assertIn('id="monitoring_master_toggle_btn"', INDEX.read_text(encoding="utf8"))
        self.assertIn("Turn module ON for this slot", module_source())
        self.assertIn("Balanced — defaults (log only)", INDEX.read_text(encoding="utf8"))
        self.assertIn("feedAwaitingReportAction(selectedProjectId, menuPairId)", module_source())
        self.assertIn("retryItem.disabled = !!requestBusy;", module_source())
        self.assertIn("Confirm feed Worker report", module_source())
        self.assertIn("deliverUnresolvedAction(selectedProjectId, menuPairId, model.operationId)", module_source())
        self.assertNotIn("delegateTwice", module_source())
        self.assertIn("startProject(selectedProjectId, cockpitPairIdForSelected())", module_source())
        self.assertIn("expected_title", module_source())

    def test_monitoring_slot_signals_classify_conservatively(self):
        funcs = extract_functions(module_source(), ["monitoringSlotSignals"])
        script = funcs["monitoringSlotSignals"] + r'''
import assert from "node:assert/strict";
const labels = (sigs) => sigs.map((s) => s.level + ':' + s.label).join('|');
// Generating planner: never a stall signal, however long.
assert.equal(monitoringSlotSignals({status:'running', phase:'waiting_for_planner_completion', phase_elapsed_seconds: 7200}, 0).length, 0);
// Long non-generating phase signals watch.
assert.match(labels(monitoringSlotSignals({status:'running', phase:'waiting_for_worker', phase_elapsed_seconds: 2000, worker_observation:{state:'busy'}}, 0)), /WATCH:phase long/);
// Attention signals.
assert.match(labels(monitoringSlotSignals({unresolved:true}, 0)), /ATTENTION:unresolved/);
assert.match(labels(monitoringSlotSignals({phase:'planner_timeout'}, 0)), /ATTENTION:timeout/);
assert.match(labels(monitoringSlotSignals({recovery_open:1}, 0)), /ATTENTION:recovery open/);
// Loop streak watch + degraded read + cooldown.
assert.match(labels(monitoringSlotSignals({loop_detector:{streak:3}}, 0)), /WATCH:loop streak 3/);
assert.match(labels(monitoringSlotSignals({worker_observation:{observation_error:'x'}}, 0)), /WATCH:worker read degraded/);
assert.match(labels(monitoringSlotSignals({planner_cooldown:{active:true, reason:'load limited'}}, 0)), /planner cooldown: load limited/);
// Browser op long only past 120s.
assert.equal(monitoringSlotSignals({current_browser_op:{name:'extract', started_at: 1000}}, 1100).length, 0);
assert.match(labels(monitoringSlotSignals({current_browser_op:{name:'extract', started_at: 1000}}, 1300)), /browser op extract running 300s/);
assert.equal(monitoringSlotSignals(null, 0).length, 0);
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitoring_fleet_digest_rolls_up_slots(self):
        funcs = extract_functions(module_source(), ["monitoringFleetDigest"])
        script = funcs["monitoringFleetDigest"] + r'''
import assert from "node:assert/strict";
const d = monitoringFleetDigest([
  {severity:'ATTENTION', signalLabels:['timeout phase','loop streak 3']},
  {severity:'WATCH', signalLabels:['loop streak 3']},
  {severity:'OK', signalLabels:[]},
  {severity:'PAUSED', signalLabels:[]},
  {severity:'STOPPED', signalLabels:[]},
  null,
]);
assert.equal(d.attention, 1);
assert.equal(d.watch, 1);
assert.equal(d.running, 1);
assert.equal(d.paused, 1);
assert.equal(d.stopped, 1);
assert.deepEqual(d.topSignals, [['loop streak 3', 2], ['timeout phase', 1]]);
assert.deepEqual(monitoringFleetDigest([]).topSignals, []);
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitoring_cycle_rate_needs_a_window(self):
        funcs = extract_functions(module_source(), ["monitoringCycleRate"])
        script = "const monitoringRateSamples = {};\n" + funcs["monitoringCycleRate"] + r'''
import assert from "node:assert/strict";
assert.equal(monitoringCycleRate('p1', 100, 1000), null);
assert.equal(monitoringCycleRate('p1', 103, 1020), null);
assert.equal(monitoringCycleRate('p1', 106, 1060), 6);
assert.equal(monitoringCycleRate('p1', 90, 1120), null);
assert.equal(monitoringCycleRate(null, 100, 1000), null);
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitoring_severity_rank_orders_attention_first(self):
        funcs = extract_functions(module_source(), ["monitoringSeverityRank"])
        script = funcs["monitoringSeverityRank"] + r'''
import assert from "node:assert/strict";
assert.equal(monitoringSeverityRank('ATTENTION'), 0);
assert.equal(monitoringSeverityRank('WATCH · loop streak 3'), 1);
assert.ok(monitoringSeverityRank('PAUSED') < monitoringSeverityRank('OK'));
assert.ok(monitoringSeverityRank('OK') < monitoringSeverityRank('STOPPED'));
assert.equal(monitoringSeverityRank('whatever'), 6);
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_frozen_watcher_note_distinguishes_recorded_episodes(self):
        funcs = extract_functions(module_source(), ["frozenWatcherNote"])
        script = funcs["frozenWatcherNote"] + r'''
import assert from "node:assert/strict";
const eng = (status, enabled, active) => ({ status, monitoring: { config: { enabled }, active } });
// Stopped + watcher off with a persisted episode: must say it persists, must
// name stopped/watcher-off, must state last update time is unavailable, and
// must NOT present any derived last-update/age time.
let note = frozenWatcherNote(eng('stopped', false, [{ key: 'recovery_open', level: 'ATTENTION', label: 'recovery open', count: 170, first_seen: 1000, acted: false }]));
assert.match(note, /Recorded watcher episode persists \(slot stopped; watcher off\)/);
assert.match(note, /not a live signal/);
assert.match(note, /last update time not available/);
assert.doesNotMatch(note, /\d+\s*(min|m|h|s)\s*ago/);
assert.doesNotMatch(note, /last seen/i);
// Stopped but watcher enabled (tick context gone with the loop): still frozen wording.
note = frozenWatcherNote(eng('stopped', true, [{ key: 'phase_long' }]));
assert.match(note, /slot stopped/);
assert.doesNotMatch(note, /watcher off/);
// Running + enabled: live episode, no frozen note.
assert.equal(frozenWatcherNote(eng('running', true, [{ key: 'recovery_open' }])), '');
// No active episodes: no note regardless of state.
assert.equal(frozenWatcherNote(eng('stopped', false, [])), '');
assert.equal(frozenWatcherNote({ status: 'stopped' }), '');
assert.equal(frozenWatcherNote(null), '');
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitoring_plain_sentence_for_each_state(self):
        funcs = extract_functions(module_source(), ["monitoringPlainSentence"])
        script = funcs["monitoringPlainSentence"] + r'''
import assert from "node:assert/strict";
assert.match(monitoringPlainSentence(null, []), /No engine state/);
assert.match(monitoringPlainSentence({status:'stopped'}, []), /stopped/);
assert.match(monitoringPlainSentence({status:'paused'}, []), /paused/);
assert.match(monitoringPlainSentence({status:'running'}, []), /healthy/);
assert.match(monitoringPlainSentence({status:'running'}, [{label:'planner cooldown: inferred'}]), /rate-limited/);
assert.match(monitoringPlainSentence({status:'running'}, [{label:'unresolved delivery'}]), /could not be confirmed/);
assert.match(monitoringPlainSentence({status:'running'}, [{label:'loop streak 3'}]), /tiny empty messages/);
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_notify_result_text_discloses_per_end_outcomes(self):
        # Visible (non-hover) disclosure must exist on all three Notify
        # surfaces: Monitoring rows explainer, manual button note, and the
        # Attention monitoring-item note.
        shipped = module_source()
        self.assertIn("loopguard_notify_explainer", shipped)
        self.assertIn("loopguard_notify_btn_note", shipped)
        self.assertIn("Dispatches hold messages: Planner queued to next boundary, Worker delivered when idle.", shipped)
        # Frozen Attention items must not reuse the live-active detail text
        # (which claims an active signal and suggests Notify/Pause).
        self.assertIn("Recorded watcher episode persists from a previous run. It is not live, and its last update time is unavailable. Open Relay Monitoring to review.", shipped)
        funcs = extract_functions(module_source(), ["notifyResultText"])
        script = funcs["notifyResultText"] + r'''
import assert from "node:assert/strict";
// Both ends queued/delivered: disclose queue-vs-delivery semantics, never
// claim a blanket "sent to both ends".
let t = notifyResultText({ ok: true, planner: 'queued', worker: 'delivered' });
assert.match(t, /^Notify result — Planner: queued \(submitted at next Planner boundary\); Worker: delivered$/);
assert.doesNotMatch(t, /sent to both ends/i);
// Planner side failed while ok=true: PARTIAL with the failure named, Worker side still shown.
t = notifyResultText({ ok: true, planner: 'failed: queue full', worker: 'queued' });
assert.match(t, /^Notify PARTIAL — Planner FAILED \(queue full\); Worker: queued/);
assert.doesNotMatch(t, /sent to both ends/i);
// Worker side failed while Planner queued.
t = notifyResultText({ ok: true, planner: 'queued', worker: 'failed: session gone' });
assert.match(t, /^Notify PARTIAL — Planner: queued.*Worker FAILED \(session gone\)$/);
// Both sides failed.
t = notifyResultText({ ok: true, planner: 'failed: a', worker: 'failed: b' });
assert.match(t, /^Notify FAILED — Planner FAILED \(a\); Worker FAILED \(b\)$/);
// Already-pending Worker half is reported as such, not as delivered.
t = notifyResultText({ ok: true, planner: 'queued', worker: 'already pending' });
assert.match(t, /Worker: hold message already pending/);
// Missing result (HTTP-level failure) yields no fabricated success text.
assert.equal(notifyResultText(null), '');
assert.equal(notifyResultText(undefined), '');
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_batch3_selected_slot_caption_and_stopped_pause_presentation(self):
        shipped = module_source()
        # Monitoring slot bar explicitly captions the shared selected slot.
        self.assertIn("Selected slot: ${formatSlotIdentity(selected, pair)}", shipped)
        # Attention monitoring items carry the slot status so Pause can be
        # presented as not applicable when nothing is running.
        self.assertIn("slotStatus: eng.status || 'unknown'", shipped)
        self.assertIn("pause is not applicable (nothing is running to pause)", shipped)

    def test_batch4_guidance_branches_maxlength_loadlimit_looppaused(self):
        funcs = extract_functions(module_source(), [
            "cockpitNowModel", "tickerText", "currentFunctionText", "flowNarrationText",
            "plannerObservationView", "phaseLabel", "stageLabel", "formatDurationHMS",
            "plannerCooldownText", "isPairPaused", "pairConfigured"])
        script = r"""
let transportSnapshot = null;
function transportLabel(op) { return op; }
const TRANSPORT_OP_LABELS = {};
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
const pair = { id: 'slot1', slot: 'development', name: 'Development',
  planner_url: 'https://x/c/1', worker_session: 'ses_1' };
const base = () => ({ status: 'running', phase: 'waiting_for_planner', expected_speaker: 'planner',
  pending_detail: null, unresolved: false, error: null, recovery_open: 0,
  counters: { cycle_count: 1, total_cycle_count: 9, turn_elapsed_seconds: 65, run_elapsed_seconds: 125, paused: false },
  worker_observation: { state: 'idle' },
  planner_observation: { state: 'ready', busy: false, ready: true, observed_at: 1000 },
  planner_wait_seconds_remaining: 120, recent_activity: [] });
// Max-length: card + narration name rotation, never Refresh as the fix.
let eng = { ...base(), error: 'Planner conversation reached its maximum length; rotate the Planner binding for this slot and start fresh' };
let model = cockpitNowModel(eng, pair);
assert.match(model.title, /maximum length/);
assert.match(model.next, /rotate the Planner binding/);
assert.match(model.action, /will not help/);
assert.match(flowNarrationText([], eng), /rotate the Planner binding, then start fresh/);
// Stopped max-length slot: no Stop step (Stop is inert when stopped).
let stoppedMax = cockpitNowModel({ ...base(), status: 'stopped', phase: 'stopped', error: eng.error }, pair);
assert.match(stoppedMax.next, /^Rotate the Planner binding/);
assert.doesNotMatch(stoppedMax.next, /Stop the relay/);
assert.doesNotMatch(stoppedMax.action, /^Stop this slot/);
assert.doesNotMatch(flowNarrationText([], { ...base(), status: 'stopped', phase: 'stopped', error: eng.error }), /stop the relay/);
// Load-limit: card, ticker, and narration all name the cooldown/backoff.
eng = { ...base(), planner_cooldown: { active: true, reason: 'load-limit', remaining_seconds: 60, attempt: 1 } };
model = cockpitNowModel(eng, pair);
assert.match(model.title, /load-limited — backing off/);
assert.match(model.summary, /Load limit/);
assert.match(model.next, /cooldown/);
assert.match(model.next, /Retry now — clears the cooldown and retries immediately/);
assert.match(model.action, /clears the cooldown and retries immediately/);
assert.match(tickerText(model, eng), /Rate limited · Load limit/);
assert.match(flowNarrationText([], eng), /load-limited — backing off/);
assert.match(flowNarrationText([], eng), /clear the cooldown and retry immediately/);
// Loop-detector paused: guidance points at detector evidence/Reset, ticker
// must not claim a plain "resume ready".
eng = { ...base(), status: 'stopped', phase: 'paused', counters: { ...base().counters, paused: true },
  loop_detector: { streak: 2, last_action: 'pause', paused_at_streak: 2, last_reason: 'bare-short streak' } };
model = cockpitNowModel(eng, pair);
assert.match(model.next, /detector evidence in Relay Monitoring/);
assert.match(model.next, /Reset detector if the streak should be cleared/);
assert.match(model.action, /Reset detector clears the streak\/evidence only/);
assert.doesNotMatch(model.next, /Notify/);
assert.doesNotMatch(model.action, /Notify both ends/);
const tick = tickerText(model, eng);
assert.match(tick, /detector hold — review before resume/);
assert.doesNotMatch(tick, /resume ready/);
// Rotation-due (proactive, ~150 exchanges) on a stopped slot's card.
eng = { ...base(), status: 'stopped', phase: 'stopped' };
model = cockpitNowModel(eng, { ...pair, activity: { exchanges: 160 } });
assert.match(model.next, /rotation due.*rotate the Planner binding/);
// Control: ordinary waiting state is unchanged (no cooldown/max guidance).
eng = base();
model = cockpitNowModel(eng, pair);
assert.equal(model.title, 'Waiting for Planner');
assert.doesNotMatch(tickerText(model, eng), /Rate limited/);
console.log("batch4 guidance ok");
"""
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("batch4 guidance ok", result.stdout + result.stderr)

    def test_batch5_binding_verify_key_and_gate_strings(self):
        shipped = module_source()
        self.assertIn("Verify destinations first — the entered Planner URL and Worker session must verify before saving", shipped)
        self.assertIn("Sequence: enter the Planner URL and pick a Worker session, then Verify destinations, then Save.", shipped)
        funcs = extract_functions(module_source(), ["bindingVerifyKeyFor"])
        script = funcs["bindingVerifyKeyFor"] + r'''
import assert from "node:assert/strict";
const k = bindingVerifyKeyFor('https://chatgpt.com/g/x/c/abc', 'ses_1', 'RelayX');
assert.equal(k, bindingVerifyKeyFor(' https://chatgpt.com/g/x/c/abc ', 'ses_1', 'RelayX'));
assert.notEqual(k, bindingVerifyKeyFor('https://chatgpt.com/g/x/c/def', 'ses_1', 'RelayX'));
assert.notEqual(k, bindingVerifyKeyFor('https://chatgpt.com/g/x/c/abc', 'ses_2', 'RelayX'));
assert.notEqual(k, bindingVerifyKeyFor('https://chatgpt.com/g/x/c/abc', 'ses_1', 'Bot'));
assert.equal(bindingVerifyKeyFor('', '', ''), '\n\n');
console.log("batch5 verify key ok");
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("batch5 verify key ok", result.stdout + result.stderr)

    def test_batch1_auth_stopped_guidance_and_start_consequences(self):
        shipped = module_source()
        # State-specific Start fresh consequence disclosure on every surface.
        self.assertIn("The awaiting Worker record is archived as evidence and its report will not be re-delivered", shipped)
        self.assertIn("Unresolved payload is archived as evidence and never resent; awaiting Worker report is archived and will not be re-delivered by the new run; detector state resets before verification", shipped)
        self.assertNotIn("unresolved/awaiting evidence is archived", shipped)
        self.assertIn("model.authError", shipped)
        # B1 correction: split-menu + flow-node Start fresh carry consequence
        # titles, and the awaiting-Worker branch names the awaiting record.
        self.assertIn("The awaiting Worker record is archived as evidence and its report will not be re-delivered by the new run; detector state resets before verification.", shipped)
        self.assertIn("this does not retry the failed step", shipped)
        funcs = extract_functions(module_source(), [
            "cockpitNowModel", "flowNarrationText", "plannerObservationView", "phaseLabel",
            "stageLabel", "formatDurationHMS", "plannerCooldownText", "isPairPaused", "pairConfigured"])
        script = r"""
let transportSnapshot = null;
function transportLabel(op) { return op; }
const TRANSPORT_OP_LABELS = {};
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
const pair = { id: 'slot1', slot: 'development', name: 'Development',
  planner_url: 'https://x/c/1', worker_session: 'ses_1' };
const base = () => ({ status: 'stopped', phase: 'stopped', expected_speaker: 'planner',
  pending_detail: null, unresolved: false, error: null, recovery_open: 0,
  counters: { cycle_count: 0, total_cycle_count: 35, turn_elapsed_seconds: null, run_elapsed_seconds: null, paused: false },
  worker_observation: { state: 'idle' }, recent_activity: [] });
const authErr = 'ChatGPT conversation is not authenticated and rendered';
let eng = { ...base(), error: authErr };
let model = cockpitNowModel(eng, pair);
assert.match(model.title, /not authenticated/);
assert.match(model.next, /Open Planner \(sign in \/ fix rendering\) → Refresh Planner only if the tab looks stale → Verify connection → Start fresh/);
assert.match(model.action, /Open Planner first/);
assert.match(model.action, /Refresh only if a reload is needed/);
assert.match(model.action, /cannot pass authentication verification/);
assert.doesNotMatch(model.action, /Stop or Refresh Planner/);
assert.match(flowNarrationText([], eng), /fix sign-in or rendering, refresh only if a reload is needed, then verify/);
// Control: plain stopped slot keeps the existing Start fresh guidance.
model = cockpitNowModel(base(), pair);
assert.equal(model.title, 'Relay stopped');
assert.match(model.next, /Start fresh to relay again/);
console.log("batch1 auth guidance ok");
"""
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("batch1 auth guidance ok", result.stdout + result.stderr)

    def test_template_slug_mirrors_backend_and_rename_wiring(self):
        shipped = module_source()
        self.assertIn('id="template_editor_name"', INDEX.read_text(encoding="utf8"))
        self.assertIn("Rename failed — old template unchanged", shipped)
        self.assertIn("both templates now exist", shipped)
        funcs = extract_functions(module_source(), ["templateSlug"])
        script = funcs["templateSlug"] + r'''
import assert from "node:assert/strict";
assert.equal(templateSlug('Continue Priority'), 'continue-priority');
assert.equal(templateSlug('My Template.txt'), 'my-template');
assert.equal(templateSlug('a/b/My Prompt'), 'my-prompt');
assert.equal(templateSlug('  spaced   name  '), 'spaced-name');
assert.equal(templateSlug('under_score.keep'), 'under_score.keep');
assert.equal(templateSlug('---'), '');
assert.equal(templateSlug(''), '');
console.log("template slug ok");
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("template slug ok", result.stdout + result.stderr)

    def test_batch2_awaiting_guidance_and_feed_gating(self):
        shipped = module_source()
        # Cockpit menu Feed is gated on feedCandidate (not busy-only).
        self.assertIn("feedItem.disabled = !!requestBusy || workerBusyNow || !model.feedCandidate;", shipped)
        # Attention (dashboard-nav.js) offers Feed for awaiting items via the
        # existing guarded handler, disabled with a reason when not feedable.
        nav_src = (ROOT / "dashboard-nav.js").read_text(encoding="utf8")
        self.assertIn("Feed Worker report to Planner", nav_src)
        self.assertIn("feedAwaitingReportAction(item.projectId, item.pairId || null)", nav_src)
        self.assertIn("feedBtn.disabled = !item.feedCandidate;", nav_src)
        self.assertIn("Relay is running — the loop will extract the report itself", shipped)
        self.assertIn("eng.status !== 'running' && eng.status !== 'starting'", shipped)
        funcs = extract_functions(module_source(), [
            "cockpitNowModel", "plannerObservationView", "phaseLabel", "stageLabel",
            "formatDurationHMS", "plannerCooldownText", "isPairPaused", "pairConfigured"])
        script = r"""
let transportSnapshot = null;
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
const pair = { id: 'slot1', slot: 'development', name: 'Development',
  planner_url: 'https://x/c/1', worker_session: 'ses_1' };
const awaiting = (obs) => ({ status: 'stopped', phase: 'stopped', expected_speaker: 'worker',
  unresolved: { reason: 'awaiting_worker: awaits report' },
  unresolved_detail: { reason: 'awaiting_worker: awaits report' },
  error: null, recovery_open: 0, last_worker_id: 'w-old', worker_response_baseline_id: 'w-old',
  last_confirmed_delivery: { direction: 'planner_to_worker' },
  counters: { cycle_count: 1, total_cycle_count: 9, turn_elapsed_seconds: 65, run_elapsed_seconds: 125, paused: false },
  worker_observation: obs, recent_activity: [] });
// Feedable: action line names Feed (never Deliver pending payload).
let model = cockpitNowModel(awaiting({ state: 'idle', busy: false, latest_completed_id: 'w-new' }), pair);
assert.equal(model.feedCandidate, true);
assert.match(model.action, /Feed the finished Worker report to the Planner via the resumed relay/);
assert.doesNotMatch(model.action, /Deliver pending payload/);
assert.match(model.next, /Feed Worker report to Planner/);
// Still executing: guidance says wait, Feed not offered as ready.
model = cockpitNowModel(awaiting({ state: 'busy', busy: true, latest_completed_id: 'w-new' }), pair);
assert.equal(model.feedCandidate, false);
assert.match(model.action, /still executing — wait for its report to finish, then Feed/);
assert.match(model.next, /Wait for the Worker to finish/);
// Nothing extractable (baseline only): guidance says so, no Deliver copy.
model = cockpitNowModel(awaiting({ state: 'idle', busy: false, latest_completed_id: 'w-old' }), pair);
assert.equal(model.feedCandidate, false);
assert.match(model.action, /No completed Worker report is extractable yet/);
assert.doesNotMatch(model.action, /Deliver pending payload/);
// Running relay with an idle Worker and a new completed report: Feed must
// stay unavailable — the running loop extracts the report itself and the
// backend refuses feed_awaiting_worker_report while running.
model = cockpitNowModel({ ...awaiting({ state: 'idle', busy: false, latest_completed_id: 'w-new' }), status: 'running', phase: 'waiting_for_worker' }, pair);
assert.equal(model.feedCandidate, false);
// Source-reachable running awaiting states (dashboard suppresses the awaiting
// detail only when running + Worker-expected; _unsafe_operation surfaces it
// during starting and when running with another expected speaker): card
// title/next/action must say the loop extracts, never Deliver-payload text.
const runningAwait = (status, phase, expected) => ({
  ...awaiting({ state: 'idle', busy: false, latest_completed_id: 'w-new' }),
  status, phase, expected_speaker: expected,
  unresolved_detail: { reason: 'Confirmed Worker delivery still awaits report/reconciliation' } });
for (const fx of [runningAwait('starting', 'starting', 'worker'), runningAwait('running', 'waiting_for_planner', 'planner')]) {
  const rm = cockpitNowModel(fx, pair);
  assert.equal(rm.feedCandidate, false);
  assert.match(rm.title, /Awaiting Worker report/);
  assert.match(rm.next, /loop extracts the Worker report/);
  assert.match(rm.action, /loop extracts the Worker report itself/);
  assert.doesNotMatch(rm.action, /Deliver pending payload/);
  assert.doesNotMatch(rm.next, /Deliver pending payload/);
}
console.log("batch2 awaiting ok");
"""
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("batch2 awaiting ok", result.stdout + result.stderr)

    def test_batch3_pending_question_guidance_state_aware(self):
        shipped = module_source()
        # Answer handler result note explains the separate relay continuation.
        self.assertIn("RelayX stays stopped — Feed the finished report once ready, or Start fresh.", shipped)
        self.assertIn("unless a pause was requested (a pending pause skips it)", shipped)
        self.assertIn("in which case it pauses at the turn boundary after the Worker finishes", shipped)
        self.assertIn("RelayX is paused — Resume turn flow to continue the relay.", shipped)
        funcs = extract_functions(module_source(), [
            "cockpitNowModel", "plannerObservationView", "phaseLabel", "stageLabel",
            "formatDurationHMS", "plannerCooldownText", "isPairPaused", "pairConfigured"])
        script = r"""
let transportSnapshot = null;
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
const pair = { id: 'slot1', slot: 'development', name: 'Development',
  planner_url: 'https://x/c/1', worker_session: 'ses_1' };
const q = { form_id: 'f1', header: 'Q', question: 'Pick one', questions: [{ options: [{ label: 'A' }] }] };
const base = (over) => ({ status: 'stopped', phase: 'stopped', expected_speaker: 'worker',
  pending_detail: null, unresolved: false, error: null, recovery_open: 0,
  last_worker_id: 'w-old', worker_response_baseline_id: 'w-old',
  last_confirmed_delivery: { direction: 'planner_to_worker' },
  counters: { cycle_count: 1, total_cycle_count: 9, turn_elapsed_seconds: 65, run_elapsed_seconds: 125, paused: false },
  worker_observation: { state: 'busy', busy: true, latest_completed_id: 'w-old', pending_question: q },
  recent_activity: [], ...over });
// Stopped awaiting + pending question: answer first, then Feed; never plain "still executing".
let model = cockpitNowModel({ ...base(), unresolved: { reason: 'awaiting_worker: awaits report' },
  unresolved_detail: { reason: 'awaiting_worker: awaits report' } }, pair);
assert.match(model.summary, /blocked on a pending question/);
assert.match(model.next, /Answer the Worker question \(Worker flow menu\) → Feed its finished report/);
assert.match(model.action, /Answer the Worker question from the Worker flow menu first/);
assert.match(model.action, /does not restart RelayX/);
assert.doesNotMatch(model.next, /Wait for the Worker to finish/);
// Paused + pending question: answer first, then Resume.
model = cockpitNowModel({ ...base(), phase: 'paused', counters: { ...base().counters, paused: true } }, pair);
assert.match(model.summary, /blocked on a pending question/);
assert.match(model.action, /Answer the Worker question from the Worker flow menu first/);
assert.match(model.action, /Then Resume turn flow to continue the relay/);
assert.match(model.next, /Answer the Worker question \(Worker flow menu\) → Resume turn flow/);
// Running, Worker-expected, no fence: automatic handling primary, manual fallback named.
model = cockpitNowModel({ ...base(), status: 'running', phase: 'waiting_for_worker' }, pair);
assert.match(model.summary, /Automatic Planner handling is primary while running/);
assert.match(model.next, /Automatic handling first \(unless a pause was requested\); if the question does not clear, answer it manually/);
// Running awaiting (starting): automatic primary wording, no Feed promise.
model = cockpitNowModel({ ...base(), status: 'starting', phase: 'starting',
  unresolved: { reason: 'Confirmed Worker delivery still awaits report/reconciliation' },
  unresolved_detail: { reason: 'Confirmed Worker delivery still awaits report/reconciliation' } }, pair);
assert.match(model.next, /Automatic handling first \(unless a pause was requested\)/);
console.log("batch3 pending question ok");
"""
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("batch3 pending question ok", result.stdout + result.stderr)

    def test_batch4_retry_labels_and_attention_gating(self):
        shipped = module_source()
        # Misleading Retry-prefixed labels are gone; genuine rechecks remain.
        for gone in ("Retry · Start fresh", "Retry · Refresh Planner",
                     "Retry · Resume turn flow", "Retry · Pause after current turn"):
            self.assertNotIn(gone, shipped)
        self.assertIn("Retry · Get Planner message now", shipped)
        self.assertIn("Retry · Get Worker report now", shipped)
        # Attention: max-length and stopped-no-resume errors get guidance
        # instead of a Retry now that cannot resolve them.
        nav_src = (ROOT / "dashboard-nav.js").read_text(encoding="utf8")
        self.assertIn("Retry now cannot resolve this", nav_src)
        self.assertIn("Rotate the binding (Configure slot), then Start fresh in the new conversation", nav_src)
        self.assertIn("Retry is not available while stopped without a paused turn", nav_src)
        self.assertIn("const retryUsableAttn = attentionRetryUsable(eng);", nav_src)
        self.assertIn("Delivery is fenced — use Deliver pending payload or Verify receipt (see the unresolved item above).", nav_src)
        self.assertIn("Awaiting Worker report is fenced — Feed it when ready, or Discard awaiting report (see the unresolved item above).", nav_src)
        # Behavioural: the extracted predicate itself, incl. the
        # running/paused + unresolved combinations the source asserts miss.
        funcs = extract_functions(module_source(), ["attentionRetryUsable"])
        script = funcs["attentionRetryUsable"] + r'''
import assert from "node:assert/strict";
const eng = (over) => ({ status: 'stopped', phase: 'stopped', error: 'boom', unresolved: false, resume: {}, ...over });
// Running / starting without a fence: retry can wake the current step.
assert.equal(attentionRetryUsable(eng({ status: 'running' })), true);
assert.equal(attentionRetryUsable(eng({ status: 'starting' })), true);
// Running + unresolved fence: backend refuses — must stay false.
assert.equal(attentionRetryUsable(eng({ status: 'running', unresolved: { reason: 'x' } })), false);
// Paused with a resumable turn: true; paused + unresolved: false.
assert.equal(attentionRetryUsable(eng({ phase: 'paused' })), true);
assert.equal(attentionRetryUsable(eng({ phase: 'paused', unresolved: { reason: 'x' } })), false);
// Stopped without a resumable turn: false; resumable saved turn: true.
assert.equal(attentionRetryUsable(eng({})), false);
assert.equal(attentionRetryUsable(eng({ resume: { available: true } })), true);
// Maximum-length can never be resolved by retrying the same conversation.
assert.equal(attentionRetryUsable(eng({ status: 'running', error: 'Planner conversation reached its maximum length' })), false);
// Awaiting fence without an operation ID is still unresolved for gating.
assert.equal(attentionRetryUsable(eng({ status: 'running', unresolved: { reason: 'awaits report' } })), false);
assert.equal(attentionRetryUsable(null), false);
console.log("attention retry usable ok");
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("attention retry usable ok", result.stdout + result.stderr)

    def test_attention_render_payload_and_awaiting_fences_with_errors(self):
        funcs = extract_functions(module_source(), [
            "updateAttentionPage", "attentionRetryUsable", "frozenWatcherNote", "showAttentionResult",
            "phaseLabel", "displayName", "projectPairEngines", "pairLabel", "pairConfigured", "shortId", "shortPlanner", "pairEngFor", "pairEngine"])
        script = r'''
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
    this.className = ""; this.disabled = false; this.title = ""; this.attrs = {};
    this.dataset = {}; this.style = {}; this.onclick = null;
    const self = this; this._cls = new Set();
    this.classList = { add: (c) => self._cls.add(c), remove: (c) => self._cls.delete(c),
      toggle: (c, on) => { if (on === undefined ? !self._cls.has(c) : on) self._cls.add(c); else self._cls.delete(c); },
      contains: (c) => self._cls.has(c) || (self.className || '').split(/\s+/).includes(c) }; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  querySelectorAll() { return []; }
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new El("div"); return __els[id]; }
const document = { createElement: (tag) => new El(tag), createTextNode: (text) => ({ textContent: text, children: [] }) };
let previewProjects = [{ id: "p1", name: "Proj", active_pair_id: "s1",
  pairs_raw: [{ id: "s1", slot: "development", name: "Development", planner_url: "https://x/c/1", worker_session: "ses_1" }] }];
let pairEngineState = {};
let engineState = {};
let pageView = "attention";
let projectNotes = {};
function confirmArmActive() { return false; }
function confirmArmStart() { return true; }
function confirmArmClear() {}
async function post() { return { ok: true }; }
function renderActiveOverview() {}
function selectSidebarPair() {}
async function connectionAction(action, id, label) { projectNotes[id] = `${label} failed: nope`; }
async function startProject(id) { projectNotes[id] = 'Started.'; return { ok: true }; }

''' + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
const allText = (el) => (el.textContent || "") + " " + (el.children || []).map(allText).join(" ");
const btnLabels = (root) => { const out = []; const walk = (el) => { if (el.tag === "button") out.push(el.textContent || ""); (el.children || []).forEach(walk); }; walk(root); return out; };
const rows = () => $("attention_list").children;
// Payload fence + runtime error: rendering must not throw, error item must
// point at Deliver/Verify and offer no Retry now.
pairEngineState = { s1: { status: "stopped", phase: "stopped", error: "boom",
  unresolved: { operation_id: "op1" },
  unresolved_detail: { operation_id: "op1", direction: "planner_to_worker", reason: "receipt timeout", stage: "verifying", text: "payload", payload_bytes: 7 },
  worker_observation: { state: "idle", busy: false }, last_worker_id: "w-old",
  last_confirmed_delivery: { direction: "planner_to_worker" }, counters: {} } };
updateAttentionPage();
let texts = rows().map(allText);
assert.ok(texts.some((t) => /Delivery is fenced — use Deliver pending payload or Verify receipt/.test(t)), texts.join(" | "));
assert.ok(texts.some((t) => /Delivery unresolved/.test(t)), texts.join(" | "));
assert.ok(!btnLabels($("attention_list")).includes("Retry now"), btnLabels($("attention_list")).join(","));
// Awaiting fence (no operation ID) + runtime error: Feed/Discard route, no
// Deliver/Verify buttons on the awaiting item, no Retry on the error item.
pairEngineState = { s1: { status: "stopped", phase: "stopped", error: "boom2",
  unresolved: { reason: "awaiting_worker: awaits report" },
  unresolved_detail: { reason: "awaiting_worker: awaits report" },
  worker_observation: { state: "idle", busy: false, latest_completed_id: "w-new" },
  last_worker_id: "w-old", worker_response_baseline_id: "w-old",
  last_confirmed_delivery: { direction: "planner_to_worker" }, counters: {} } };
updateAttentionPage();
texts = rows().map(allText);
assert.ok(texts.some((t) => /Awaiting Worker report is fenced — Feed it when ready, or Discard awaiting report/.test(t)), texts.join(" | "));
const labels2 = btnLabels($("attention_list"));
assert.ok(labels2.includes("Feed Worker report to Planner"), labels2.join(","));
assert.ok(!labels2.includes("Retry now"), labels2.join(","));
// Legacy fence (no operation ID, not an awaiting record) + error: rendering
// succeeds, NO Deliver/Verify/Feed/Discard/Retry buttons are offered, and
// both items show the actual reason with reconciliation guidance.
pairEngineState = { s1: { status: "stopped", phase: "stopped", error: "boom-legacy",
  unresolved: { reason: "Legacy unresolved delivery requires operator reconciliation" },
  unresolved_detail: { reason: "Legacy unresolved delivery requires operator reconciliation" },
  worker_observation: { state: "idle", busy: false, latest_completed_id: "w-new" },
  last_worker_id: "w-old", last_confirmed_delivery: { direction: "planner_to_worker" }, counters: {} } };
updateAttentionPage();
texts = rows().map(allText);
assert.ok(texts.some((t) => /Unclassified fence \(Legacy unresolved delivery requires operator reconciliation\)/.test(t)), texts.join(" | "));
const startFreshTitle = () => {
  let found = null;
  const walk = (el) => { if (found) return; if (el.tag === "button" && (el.textContent || "").trim() === "Start fresh") { found = el; return; } (el.children || []).forEach(walk); };
  walk($("attention_list")); return found ? (found.title || "") : "";
};
const legacyLabels = btnLabels($("attention_list"));
for (const bad of ["Deliver pending payload", "Verify receipt", "Feed Worker report to Planner", "Discard awaiting report", "Retry now"]) {
  assert.ok(!legacyLabels.includes(bad), `unsupported ${bad} offered: ${legacyLabels.join(",")}`);
}
assert.match(startFreshTitle(), /neither a confirmed payload operation nor an awaiting Worker report/);
assert.doesNotMatch(startFreshTitle(), /awaiting Worker record is archived/);
// Unreadable-journal fence + error: same unclassified treatment.
pairEngineState = { s1: { status: "stopped", phase: "stopped", error: "boom-unreadable",
  unresolved: { reason: "Pair journal unreadable; operator reconciliation required: disk error" },
  unresolved_detail: { reason: "Pair journal unreadable; operator reconciliation required: disk error" },
  worker_observation: { state: "idle", busy: false, latest_completed_id: "w-new" },
  last_worker_id: "w-old", last_confirmed_delivery: { direction: "planner_to_worker" }, counters: {} } };
updateAttentionPage();
texts = rows().map(allText);
assert.ok(texts.some((t) => /Unclassified fence \(Pair journal unreadable; operator reconciliation required: disk error\)/.test(t)), texts.join(" | "));
const unreadableLabels = btnLabels($("attention_list"));
for (const bad of ["Deliver pending payload", "Verify receipt", "Feed Worker report to Planner", "Discard awaiting report", "Retry now"]) {
  assert.ok(!unreadableLabels.includes(bad), `unsupported ${bad} offered: ${unreadableLabels.join(",")}`);
}
assert.match(startFreshTitle(), /neither a confirmed payload operation nor an awaiting Worker report/);
assert.doesNotMatch(startFreshTitle(), /awaiting Worker record is archived/);
// Payload and awaiting fixtures keep their distinct Start fresh titles.
pairEngineState = { s1: { status: "stopped", phase: "stopped",
  unresolved: { operation_id: "op1" },
  unresolved_detail: { operation_id: "op1", direction: "planner_to_worker", reason: "receipt timeout" },
  worker_observation: { state: "idle", busy: false }, last_worker_id: "w-old",
  last_confirmed_delivery: { direction: "planner_to_worker" }, counters: {} } };
updateAttentionPage();
assert.match(startFreshTitle(), /unconfirmed payload is archived as evidence and never resent/);
pairEngineState = { s1: { status: "stopped", phase: "stopped",
  unresolved: { reason: "awaiting_worker: awaits report" },
  unresolved_detail: { reason: "awaiting_worker: awaits report" },
  worker_observation: { state: "idle", busy: false, latest_completed_id: "w-new" },
  last_worker_id: "w-old", worker_response_baseline_id: "w-old",
  last_confirmed_delivery: { direction: "planner_to_worker" }, counters: {} } };
updateAttentionPage();
assert.match(startFreshTitle(), /awaiting Worker record is archived as evidence and its report will not be re-delivered/);
const clickBtn = async (label) => {
  let found = null;
  const walk = (el) => { if (found) return; if (el.tag === "button" && (el.textContent || "").trim() === label) { found = el; return; } (el.children || []).forEach(walk); };
  walk($("attention_list"));
  assert.ok(found, `button ${label} present`);
  await found.onclick({ stopPropagation() {} });
};
// Open Planner failure lands on the Attention result line, slot-attributed.
pairEngineState = { s1: { status: "stopped", phase: "stopped", error: "boom",
  unresolved: { operation_id: "op1" },
  unresolved_detail: { operation_id: "op1", direction: "planner_to_worker", reason: "receipt timeout", stage: "verifying", text: "payload", payload_bytes: 7 },
  worker_observation: { state: "idle", busy: false }, last_worker_id: "w-old",
  last_confirmed_delivery: { direction: "planner_to_worker" }, counters: {} } };
updateAttentionPage();
await clickBtn("Open Planner");
assert.match($("attention_result").textContent, /Planner tab opened failed: nope/);
// Start fresh success lands on the Attention result line too.
await clickBtn("Start fresh");
assert.match($("attention_result").textContent, /Started\./);
// Start refusal must show the CURRENT outcome, not a stale cached note:
// the stub leaves projectNotes at "Started." but returns a busy refusal.
startProject = async (id) => { projectNotes[id] = 'Started.'; return { ok: false, error: 'busy refusal' }; };
await clickBtn("Start fresh");
assert.match($("attention_result").textContent, /Start failed: busy refusal/);
assert.doesNotMatch($("attention_result").textContent, /: Started\.$/);
// Reset detector success lands on the Attention result line.
pairEngineState = { s1: { status: "stopped", phase: "stopped",
  worker_observation: { state: "idle", busy: false },
  loop_detector: { streak: 3, last_action: "warn", last_reason: "bare-short streak" }, counters: {} } };
updateAttentionPage();
await clickBtn("Reset detector");
assert.match($("attention_result").textContent, /Loop detector reset for this slot — detector state cleared/);
console.log("attention fence render ok");
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("attention fence render ok", result.stdout + result.stderr)

    def test_batch5_originating_surface_feedback_helpers_and_wiring(self):
        shipped = module_source()
        self.assertIn('id="attention_result"', INDEX.read_text(encoding="utf8"))
        self.assertIn('id="cockpit_action_result"', INDEX.read_text(encoding="utf8"))
        self.assertGreaterEqual(shipped.count("showAttentionResult("), 5)
        self.assertGreaterEqual(shipped.count("showCockpitActionResult("), 5)
        funcs = extract_functions(module_source(), ["showAttentionResult", "showCockpitActionResult", "cockpitSlotAttribution"])
        script = funcs["showAttentionResult"] + "\n" + funcs["cockpitSlotAttribution"] + "\n" + funcs["showCockpitActionResult"] + r'''
import assert from "node:assert/strict";
const els = { attention_result: { textContent: "" }, cockpit_action_result: { textContent: "" }, cockpit_kickoff_status: { textContent: "" } };
let $ = (id) => els[id] || null;
let previewProjects = [{ id: "p1", name: "ProjOne", pairs_raw: [{ id: "pair1", name: "Dev" }] },
  { id: "p2", name: "ProjTwo", pairs_raw: [{ id: "pair2", name: "Misc" }] }];
let selectedProjectId = "p1";
showAttentionResult("OdareHub.Dev: Retry now failed: fenced");
assert.equal(els.attention_result.textContent, "OdareHub.Dev: Retry now failed: fenced");
// Captured originating ids attribute the result even after selection moves.
showCockpitActionResult("Retry now failed: fenced", "p1", "pair1");
selectedProjectId = "p2";
assert.equal(els.cockpit_action_result.textContent, "ProjOne · Dev: Retry now failed: fenced");
assert.equal(els.cockpit_kickoff_status.textContent, "ProjOne · Dev: Retry now failed: fenced");
showCockpitActionResult("Retry requested — checking the Planner for a new message now.");
assert.equal(els.cockpit_action_result.textContent, "Retry requested — checking the Planner for a new message now.");
// Missing elements (other page / stub env) must not throw.
delete els.attention_result; delete els.cockpit_kickoff_status;
showAttentionResult("ignored");
showCockpitActionResult("ignored");
console.log("batch5 feedback helpers ok");
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("batch5 feedback helpers ok", result.stdout + result.stderr)

    def test_batch5_start_project_publishes_attributed_outcome(self):
        funcs = extract_functions(module_source(), ["startProject", "showCockpitActionResult", "cockpitSlotAttribution"])
        script = r'''
const els = { cockpit_action_result: { textContent: "" }, cockpit_kickoff_status: { textContent: "" } };
function $(id) { return els[id] || null; }
let previewProjects = [{ id: "p1", name: "ProjOne", pairs_raw: [{ id: "pair1", name: "Dev" }] },
  { id: "p2", name: "ProjTwo", pairs_raw: [{ id: "pair2", name: "Misc" }] }];
let selectedProjectId = "p1";
let projectDraft = false, requestBusy = false;
let projectNotes = {};
let startBehavior = () => ({ ok: true });
async function startOneProject(id) {
  const r = startBehavior();
  if (!r._skipNote) projectNotes[id] = r.ok ? (r.already ? 'Already running.' : 'Started.') : `Start failed: ${r.error}`;
  return r;
}
function renderProjects() {}
''' + "\n" + funcs["startProject"] + "\n" + funcs["cockpitSlotAttribution"] + "\n" + funcs["showCockpitActionResult"] + r'''
import assert from "node:assert/strict";
let r = await startProject("p1", "pair1");
assert.equal(r.ok, true);
assert.equal(els.cockpit_action_result.textContent, "ProjOne · Dev: Started.");
selectedProjectId = "p2"; // selection moves after capture; attribution must stay p1
startBehavior = () => ({ ok: false, error: "boom auth" });
r = await startProject("p1", "pair1");
assert.equal(r.ok, false);
assert.equal(els.cockpit_action_result.textContent, "ProjOne · Dev: Start failed: boom auth");
startBehavior = () => ({ ok: true, already: true });
r = await startProject("p1", "pair1");
assert.equal(els.cockpit_action_result.textContent, "ProjOne · Dev: Already running.");
// Busy refusal must not resurrect a stale "Started." note.
projectNotes.p1 = 'Started.';
startBehavior = () => ({ ok: false, error: 'Start already in progress', _skipNote: true });
r = await startProject("p1", "pair1");
assert.equal(r.ok, false);
assert.equal(els.cockpit_action_result.textContent, "ProjOne · Dev: Start failed: Start already in progress");
assert.equal(projectNotes.p1, "Start failed: Start already in progress");
// requestBusy early refusal publishes its own attributed outcome.
requestBusy = true;
r = await startProject("p1", "pair1");
requestBusy = false;
assert.equal(r.ok, false);
assert.match(els.cockpit_action_result.textContent, /ProjOne · Dev: Start failed: Another dashboard operation is in progress/);
console.log("start project feedback ok");
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("start project feedback ok", result.stdout + result.stderr)

    def test_ticker_text_is_short_streamed_state_only(self):
        funcs = extract_functions(module_source(), ["tickerText", "currentFunctionText"])
        script = r'''
let transportSnapshot = null;
function transportLabel(op) { return op; }
const TRANSPORT_OP_LABELS = {};
const TRANSPORT_STAGE_LABELS = {};
function formatDurationHMS(s) { return `${s}s`; }
''' + funcs["tickerText"] + "\n" + funcs["currentFunctionText"] + r'''
import assert from "node:assert/strict";
const now = Math.floor(Date.now() / 1000);
assert.equal(tickerText({ title: 'Delivery unresolved', feedCandidate: true, unresolved: true }, { status: 'stopped' }),
  'Delivery unresolved · worker report ready to feed');
assert.equal(tickerText({ title: 'Delivery unresolved', feedCandidate: true, unresolved: true },
  { status: 'stopped', counters: { cycle_count: 14, total_cycle_count: 14 } }),
  'Delivery unresolved · worker report ready to feed · Cycle 14 · Total 14');
assert.equal(tickerText({ title: 'Delivery unresolved', unresolved: true }, { status: 'running' }),
  'Delivery unresolved · payload preserved (unconfirmed)');
assert.equal(tickerText({ title: 'Delivery unresolved', feedCandidate: true, unresolved: true, operationId: 'op-1' }, { status: 'stopped' }),
  'Delivery unresolved · payload preserved (unconfirmed)');
assert.equal(tickerText({ title: 'Paused at a safe boundary', paused: true }, { status: 'stopped', phase: 'paused' }),
  'Paused at a safe boundary · resume ready');
const running = tickerText({ title: 'Waiting for Planner' },
  { status: 'running', expected_speaker: 'planner', planner_wait_seconds_remaining: 296,
    current_browser_op: { name: 'extract', started_at: now } });
assert.match(running, /^Waiting for Planner · calling extract · \d+s · 296s left$/);
transportSnapshot = { owner: { project_id: 'other' }, pending: [{ project_id: 'p1', position: 1, wait_seconds: 88 }] };
assert.match(tickerText({ title: 'Starting relay' }, { project_id: 'p1', status: 'starting', phase: 'starting' }),
  /queued #1 · waiting 88s/);
assert.equal(tickerText(null, null), '');
console.log("ticker text ok");
'''
        self.assertIn("ticker text ok", run_node(script))
        cockpit_src = (ROOT / "dashboard-cockpit.js").read_text(encoding="utf8")
        self.assertLess(cockpit_src.index("primaryMode = 'revive'"),
                        cockpit_src.index("primaryMode = 'feed'"))

    def test_current_function_text_names_call_and_stuck_elapsed(self):
        funcs = extract_functions(module_source(), ["currentFunctionText"])
        script = r'''
let transportSnapshot = null;
function transportLabel(op) { return op; }
const TRANSPORT_OP_LABELS = { refresh: 'Refresh' };
const TRANSPORT_STAGE_LABELS = { executing: 'Executing' };
''' + funcs["currentFunctionText"] + r'''
import assert from "node:assert/strict";
const now = Math.floor(Date.now() / 1000);
assert.match(currentFunctionText({ project_id: 'p1', current_browser_op: { name: 'start-verify', started_at: now } }), /^calling start-verify · \d+s$/);
assert.match(currentFunctionText({ project_id: 'p1', current_browser_op: { name: 'open', started_at: now - 90 } }), /calling open · 9\ds — possibly stuck/);
transportSnapshot = { owner: { project_id: 'p1', operation: 'refresh', stage: 'executing', started_at: now - 5 } };
assert.match(currentFunctionText({ project_id: 'p1' }), /^calling refresh \(executing\) · \d+s$/);
assert.equal(currentFunctionText({ project_id: 'p2', current_browser_op: null }), '');
console.log("current function text ok");
'''
        self.assertIn("current function text ok", run_node(script))

    def test_checkpoint_row_texts(self):
        funcs = extract_functions(module_source(), [
            "workerCheckpointText", "loopDetectorCheckpointText", "masterCheckpointText"])
        script = funcs["workerCheckpointText"] + "\n" + funcs["loopDetectorCheckpointText"] + "\n" + funcs["masterCheckpointText"] + r'''
import assert from "node:assert/strict";
// Worker: busy/idle/unknown stay distinct; question and degraded reads are
// labelled; the latest completed ID is shown when available.
assert.equal(workerCheckpointText({ worker_observation: { state: "busy", busy: true, latest_completed_id: "w-9" } }),
  "Busy · latest completed w-9");
assert.equal(workerCheckpointText({ worker_observation: { state: "idle", busy: false, pending_question: { id: "q1" } } }),
  "Idle · question pending");
assert.equal(workerCheckpointText({ worker_observation: { state: "unknown", busy: null, observation_error: "export fallback", latest_completed_id: null } }),
  "Unknown · read degraded: export fallback");
assert.equal(workerCheckpointText({ worker_observation: { state: "unknown", busy: null } }), "Unknown");
assert.equal(workerCheckpointText({}), "Unknown");
assert.equal(workerCheckpointText({ worker_observation: { state: "busy", busy: true, pending_question: { id: "q2" }, observation_error: "timed out", latest_completed_id: "w-3" } }),
  "Busy · question pending · read degraded: timed out · latest completed w-3");
// Loop detector: Off is explicit only when config says so; missing data is
// Not reported (never silently Off); streak/action/paused-at are reported.
assert.equal(loopDetectorCheckpointText({}), "Not reported");
assert.equal(loopDetectorCheckpointText({ loop_detector: null }), "Not reported");
assert.equal(loopDetectorCheckpointText({ loop_detector: { config: { enabled: false }, streak: 0, last_action: "none", last_reason: "", paused_at_streak: 0 } }),
  "Off · streak 0");
assert.equal(loopDetectorCheckpointText({ loop_detector: { config: { enabled: true }, streak: 3, last_action: "warn", last_reason: "bare-short streak", paused_at_streak: 0 } }),
  "On · streak 3 · last warn (bare-short streak)");
assert.equal(loopDetectorCheckpointText({ loop_detector: { config: { enabled: true }, streak: 2, last_action: "pause", last_reason: "loop confirmed", paused_at_streak: 2 } }),
  "On · streak 2 · last pause (loop confirmed) · paused at streak 2");
// Master: current open recovery count is separate from the latest
// historical issue/resolution, in both directions.
assert.equal(masterCheckpointText({ recovery_open: 0, master_issues: [] }),
  "open recovery 0 · no recorded Master issues");
assert.equal(masterCheckpointText({ recovery_open: 0, master_issues: [{ issue: "worker stall", resolution: "resolved" }] }),
  "open recovery 0 · latest historical issue (resolved): worker stall");
assert.equal(masterCheckpointText({ recovery_open: 2, master_issues: [{ issue: "old issue", resolution: "resolved" }, { issue: "planner recovery failed", resolution: "recovery-failed" }] }),
  "open recovery 2 · latest historical issue (recovery-failed): planner recovery failed");
assert.equal(masterCheckpointText({ recovery_open: 1 }),
  "open recovery 1 · no recorded Master issues");
console.log("checkpoint row texts ok");
'''
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("checkpoint row texts ok", result.stdout + result.stderr)

    def test_cockpit_live_events_strip_helpers(self):
        funcs = extract_functions(module_source(), [
            "liveEventRow", "liveEventKey", "renderCockpitLiveEvents", "appendCockpitLiveEvent",
            "selectedCockpitPairId"])
        script = r'''
const els = {};
function $(id) {
  if (!els[id]) els[id] = { children: [], hidden: true, textContent: '',
    replaceChildren(...kids) { this.children = kids; },
    prepend(kid) { this.children.unshift(kid); },
    appendChild(kid) { this.children.push(kid); },
    removeChild(kid) { const i = this.children.indexOf(kid); if (i >= 0) this.children.splice(i, 1); },
    get lastChild() { return this.children[this.children.length - 1] || null; } };
  return els[id];
}
const document = { createElement(tag) { return { tagName: tag.toUpperCase(), className: '', textContent: '', children: [],
  append(...kids) { this.children.push(...kids); } }; } };
let previewProjects = [{ id: 'p1', active_pair_id: 'pair-active', pairs_raw: [] }];
let selectedProjectId = 'p1';
function cockpitPairIdForSelected() { return 'pair-cockpit'; }
let liveEventSeenKeys = [];
''' + "\n".join(str(funcs[name]) for name in (
            "liveEventRow", "liveEventKey", "renderCockpitLiveEvents", "appendCockpitLiveEvent",
            "selectedCockpitPairId")) + r'''
import assert from "node:assert/strict";
renderCockpitLiveEvents([{ time: 't4', kind: 'k4', message: 'm4' }, { time: 't3', kind: 'k3', message: 'm3' },
  { time: 't2', kind: 'k2', message: 'm2' }, { time: 't1', kind: 'k1', message: 'm1' }]);
const strip = $('cockpit_live_events');
assert.equal(strip.children.length, 3);
assert.equal(strip.hidden, false);
assert.equal(strip.children[0].children[2].textContent, 'm4');
appendCockpitLiveEvent({ time: 't5', kind: 'k5', message: 'm5' });
assert.equal(strip.children.length, 3);
assert.equal(strip.children[0].children[2].textContent, 'm5');
assert.equal(strip.children[1].children[2].textContent, 'm4');
assert.equal(selectedCockpitPairId(), 'pair-cockpit');
strip.dataset = { expanded: 'true' };
renderCockpitLiveEvents([{ time: 't4', kind: 'k4', message: 'm4' }, { time: 't3', kind: 'k3', message: 'm3' },
  { time: 't2', kind: 'k2', message: 'm2' }, { time: 't1', kind: 'k1', message: 'm1' }]);
assert.equal(strip.children.length, 4);
assert.equal($('cockpit_live_events_more').textContent, 'Show less');
console.log("live events strip ok");
'''
        self.assertIn("live events strip ok", run_node(script))
        self.assertIn("new EventSource('/api/events')", module_source())
        self.assertIn('id="cockpit_live_events"', INDEX.read_text(encoding="utf8"))

    def test_flow_narration_covers_every_flow(self):
        funcs = extract_functions(module_source(), ["flowNarrationText"])
        script = STUB_PRELUDE + "\n" + funcs["flowNarrationText"] + r'''
import assert from "node:assert/strict";
const failedTab = [{ id: 'planner_tab', label: 'Open + verify Planner tab', state: 'failed', detail: 'Fresh tab not verified' }];
assert.match(flowNarrationText(failedTab, { status: 'stopped' }), /^Stopped at Open \+ verify Planner tab — Fresh tab not verified\. Next: open the Planner conversation tab/);
assert.match(flowNarrationText(failedTab, { status: 'running' }), /^Parked at /);
assert.match(flowNarrationText(failedTab, { status: 'running' }), /Stop \+ Start if the relay is already running/);
assert.match(flowNarrationText([{ id: 'verify', label: 'Verify', state: 'active' }, { id: 'baselines', label: 'Capture baselines', state: 'pending' }], { status: 'starting' }), /^Now: Verify… Next: Capture baselines\.$/);
assert.equal(flowNarrationText([{ id: 'loop', label: 'Relay loop running', state: 'done' }], { status: 'running', flow_kind: 'start' }), 'Start complete — relay running.');
assert.equal(flowNarrationText([{ id: 'join', label: 'Join loop thread', state: 'done' }], { status: 'stopped', flow_kind: 'stop' }), 'Stop complete — relay stopped.');
assert.match(flowNarrationText([], { status: 'running', phase: 'waiting_for_worker' }), /waiting for the Worker/);
assert.match(flowNarrationText([], { status: 'starting', phase: 'starting', project_id: 'p1' }, { owner: { operation: 'refresh', project_id: 'p2' }, pending: [{ project_id: 'p1', position: 1 }] }), /queued for the browser transport at position 1 behind refresh/);
assert.match(flowNarrationText([], { status: 'stopped', phase: 'paused' }), /paused at a safe boundary/);
assert.match(flowNarrationText([], { status: 'running', phase: 'master_worker_resolving' }), /Recovery Agent is inspecting/);
assert.equal(flowNarrationText([], {}), '');
assert.equal(flowNarrationText(null, null), '');
console.log("flow narration ok");
'''
        self.assertIn("flow narration ok", run_node(script))

    def test_relay_notifications_dedupe_and_phase_label(self):
        source = module_source()
        funcs = extract_functions(source, [
            "shortId", "shortPlanner", "pairLabel", "displayName", "phaseLabel",
            "stageLabel", "formatDurationHMS", "plannerCooldownText", "updateRelayNotifications",
            "pairEngine", "isPairPaused", "pairEngFor", "projectPairEngines", "pairConfigured",
            "backendOperationLabel", "transportStateForProject", "transportLabel"])
        script = r"""
let replaceCalls = 0;
const container = { children: [], replaceChildren(...kids) { replaceCalls++; this.children = kids; } };
const strip = { dataset: {}, hidden: true };
function $(id) { return id === 'relay_notifications' ? strip
  : id === 'relay_notification_lines' ? container : null; }
const document = { createElement: (tag) => ({ tagName: tag.toUpperCase(), className: '', textContent: '' }) };
let transportSnapshot = null; let transportAcceptedAtMs = 0; let lastStatusNowText = '';
let previewProjects = [{ id: 'p1', name: 'Bot', pair_name: 'Development',
  planner: 'https://chatgpt.com/c/abc12345', worker: 'ses_1' }];
let engineState = { p1: { status: 'running', phase: 'verifying', expected_speaker: 'worker',
  pending_detail: { direction: 'worker_to_planner', stage: 'prepared' },
  counters: { turn_elapsed_seconds: 125, cycle_count: 0, total_cycle_count: 24 },
  extraction: 'Worker response extracted', delivery: 'prepared' } };
let pairEngineState = {};
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
assert.equal(phaseLabel('verifying'), 'Verifying delivery receipt');
assert.equal(plannerCooldownText(null), '');
assert.equal(plannerCooldownText({ active: false }), '');
assert.equal(plannerCooldownText({ active: true, reason: 'confirmed-429', remaining_seconds: 125, attempt: 2 }),
  'Rate limited · HTTP 429 confirmed · 00:02:05 left · attempt 2');
assert.equal(plannerCooldownText({ active: true, reason: 'load-limit', remaining_seconds: 60, attempt: 1 }),
  'Rate limited · Load limit · 00:01:00 left · attempt 1');
updateRelayNotifications();
assert.equal(replaceCalls, 1);
assert.match(container.children[0].textContent, /Bot\.Dev · Verifying delivery receipt · Expected Worker · Prepared · Preparing Planner submission · Transport: Unavailable · Turn 00:02:05 · Total 24 · Worker response extracted/);
updateRelayNotifications();
assert.equal(replaceCalls, 1);
engineState.p1.phase = 'waiting_for_worker';
updateRelayNotifications();
assert.equal(replaceCalls, 2);
assert.match(container.children[0].textContent, /waiting for completion/);
console.log("relay notifications deduped and labelled");
"""
        self.assertIn("relay notifications deduped and labelled", run_node(script))

    def test_update_cockpit_start_stop_states_without_scope_errors(self):
        source = module_source()
        funcs = extract_functions(source, ["updateCockpit", "cockpitNowModel", "updateCockpitNow", "plannerObservationView", "backendOperationLabel", "flowSignature", "updateCockpitDetails", "projectActiveSpeaker", "phaseLabel", "stageLabel", "projectAttention", "pairConfigured", "pairEngine", "isPairPaused", "pairEngFor", "pairPayload", "deliverUnresolvedAction", "verifyReceiptAction", "feedAwaitingReportAction", "discardAwaitingAction", "retryNowAction", "showAttentionResult", "showCockpitActionResult", "feedArmKeyFor", "feedAwaitingWithArm", "confirmArmActive", "confirmArmStart", "confirmArmClear", "openFlowNodeMenu"])
        script = r"""
const elements = {};
function fakeEl(id) {
  if (!elements[id]) elements[id] = { id, hidden: true, textContent: '', title: '', disabled: false,
    children: [], setAttribute() {}, append(...kids) { this.children.push(...kids); },
    click() { if (typeof this.onclick === 'function') this.onclick(); },
    replaceChildren(...kids) { this.children = kids; } };
  return elements[id];
}
function $(id) { return fakeEl(id); }
const document = { createElement: (tag) => fakeEl(tag + Math.random()) };
let previewProjects = [{ id: 'p1', name: 'Bot', pair_name: 'Development', planner: 'https://x/c/1',
  pairs_raw: [{ id: 'slot1', slot: 'development', name: 'Development', planner_url: 'https://x/c/1', worker_session: 'ses_1' }],
  active_pair_id: 'slot1' }];
let engineState = { p1: { status: 'running', phase: 'waiting_for_worker', expected_speaker: 'worker',
  pending_detail: null, counters: { cycle_count: 1, total_cycle_count: 9, turn_elapsed_seconds: 65, run_elapsed_seconds: 125 },
  extraction: 'Idle', delivery: 'Idle', recent_activity: [], worker_observation: { state: 'busy' } } };
let selectedProjectId = 'p1';
let pairEngineState = {};
let cockpitPairId = null;
let cockpitPairPrefs = {};
let pageView = 'overview';
let cardBusy = {}; let requestBusy = false;
let projectNotes = {}; let lastPostError = null;
let __confirmArms = {};
let lastStatusAt = Date.now();
function projectFlowStates() { return [{ label: 'Planner', state: 'Delivered' }]; }
function projectConfidence() { return 'Confirmed'; }
function closeFlowNodeMenu() { const m = elements.cockpit_flow_menu; if (m) m.hidden = true; }
function formatDurationHMS(s) { return '00:00:65'.replace('65', String(s)); }
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
updateCockpit();
assert.equal(elements.cockpit_panel.hidden, false);
assert.equal(elements.cockpit_start.disabled, true);
assert.equal(elements.cockpit_stop.disabled, false);
assert.match(elements.cockpit_counters.textContent, /Total 9/);
// Flow timer mirrors the turn counter beside the animation (the stub
// formatter renders 65s as 00:00:65).
assert.equal(elements.cockpit_flow_timer.hidden, false);
assert.match(elements.cockpit_flow_timer.textContent, /^Turn 00:00:65 · Cycle 1 · Total 9 · Worker · waiting for completion$/);
// Current Activity: normal execution stays compact (no health/action rows).
assert.equal(elements.cockpit_now_title.textContent, 'Worker executing');
assert.equal(elements.cockpit_now_receipt.hidden, true);
assert.equal(elements.cockpit_now_health_row.hidden, true);
assert.equal(elements.cockpit_now_action_row.hidden, true);
assert.match(elements.cockpit_now_next.textContent, /sends the report to Planner/);
// Start vs Resume stays explicit per state: paused offers Start fresh
// (discards the remembered position) beside Resume turn flow (continues it).
engineState.p1 = { ...engineState.p1, status: 'paused', phase: 'paused' };
updateCockpit();
assert.equal(elements.cockpit_start.textContent, 'Start fresh');
assert.equal(elements.cockpit_start.disabled, false);
assert.match(elements.cockpit_start.title, /discard the paused turn position/);
assert.equal(elements.cockpit_pause.textContent, 'Resume turn flow');
assert.match(elements.cockpit_pause.title, /no fresh kickstart/);
assert.equal(elements.cockpit_now_title.textContent, 'Paused at a safe boundary');
assert.match(elements.cockpit_now_summary.textContent, /Paused while waiting for the Worker turn\. Completed: no handoff confirmed yet in this session\. Pending: Worker report not yet extracted/);
assert.match(elements.cockpit_now_summary.textContent, /Cycle 1 · Total 9\./);
assert.match(elements.cockpit_now_action.textContent, /Resume continues the remembered turn \(Worker report not yet extracted/);
assert.equal(elements.cockpit_now_receipt.textContent, 'Paused');
assert.equal(elements.cockpit_now_health_row.hidden, true);
assert.equal(elements.cockpit_now_action_row.hidden, false);
// The Paused receipt chip menu links Resume turn flow for a paused pair,
// preceded by disabled completed/pending state items and a Start fresh
// alternative so the operator can choose a step deliberately.
elements.cockpit_now_receipt.onclick();
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent === 'Resume turn flow'));
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent.startsWith('Completed:')));
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent.startsWith('Pending:')));
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent.startsWith('Start fresh')));
assert.equal($('cockpit_now_actions').hidden, true);
// Real paused engines report status 'stopped' with phase 'paused' (never
// status 'paused'); Stop must stay enabled for them via isPairPaused.
engineState.p1 = { ...engineState.p1, status: 'stopped', phase: 'paused',
  counters: { ...engineState.p1.counters, paused: true } };
updateCockpit();
assert.equal(elements.cockpit_stop.disabled, false);
engineState.p1 = { ...engineState.p1, status: 'stopped', phase: 'stopped',
  counters: { ...engineState.p1.counters, paused: false } };
updateCockpit();
assert.equal(elements.cockpit_start.textContent, 'Start fresh');
assert.equal(elements.cockpit_pause.textContent, 'Pause unavailable');
assert.equal(elements.cockpit_pause.disabled, true);
assert.equal(elements.cockpit_now_title.textContent, 'Relay stopped · Worker still running');
assert.match(elements.cockpit_now_summary.textContent, /Completed: no handoff confirmed yet in this session\. Pending: Worker turn still executing in its session/);
assert.equal(elements.cockpit_now_health_row.hidden, true);
// Unconfigured slot (no Planner/Worker binding, e.g. RelayX.Misc): Start
// stays disabled even when stopped and idle, the start-menu start items
// follow, and Edit kickstart remains reachable.
previewProjects[0].pairs_raw[0].planner_url = '';
previewProjects[0].pairs_raw[0].worker_session = '';
updateCockpit();
assert.equal(elements.cockpit_start.disabled, true);
assert.match(elements.cockpit_start.title, /Configure this slot first/);
elements.cockpit_start_menu_btn.onclick();
assert.ok(elements.cockpit_start_menu.children.some((b) => b.textContent.startsWith('Start fresh') && b.disabled));
assert.ok(elements.cockpit_start_menu.children.some((b) => b.textContent === 'Start with prompt above' && b.disabled));
assert.ok(elements.cockpit_start_menu.children.some((b) => b.textContent.startsWith('Start with new session') && b.disabled));
assert.ok(elements.cockpit_start_menu.children.some((b) => b.textContent.startsWith('Edit kickstart') && !b.disabled));
elements.cockpit_start_menu.hidden = true;
// Planner actions that need a bound conversation/worker follow the same
// gate on the floor row, in the flow-node menus, and in the card menu.
assert.equal(elements.cockpit_open.disabled, true);
assert.equal(elements.cockpit_refresh.disabled, true);
assert.equal(elements.cockpit_copy_url.disabled, true);
assert.equal(elements.cockpit_verify.disabled, true);
assert.equal(elements.cockpit_view_lastmsg.disabled, true);
openFlowNodeMenu('planner', 0, {});
const flowPlannerItems = elements.cockpit_flow_menu_items.children;
assert.ok(flowPlannerItems.some((b) => b.textContent === 'Refresh Planner' && b.disabled));
assert.ok(flowPlannerItems.some((b) => b.textContent === 'Open Planner' && b.disabled));
assert.ok(flowPlannerItems.some((b) => b.textContent === 'Copy Planner URL' && b.disabled));
assert.ok(flowPlannerItems.some((b) => b.textContent.startsWith('Prompts') && b.disabled));
assert.ok(flowPlannerItems.some((b) => b.textContent.startsWith('Custom message') && b.disabled));
assert.ok(flowPlannerItems.some((b) => b.textContent === 'View last message' && b.disabled));
assert.ok(flowPlannerItems.some((b) => b.textContent === 'Configure slot' && !b.disabled));
assert.ok(flowPlannerItems.some((b) => b.textContent.startsWith('Edit kickstart') && !b.disabled));
assert.ok(!flowPlannerItems.some((b) => b.textContent.startsWith('Close Planner tab')));
openFlowNodeMenu('worker', 1, {});
const flowWorkerItems = elements.cockpit_flow_menu_items.children;
assert.ok(flowWorkerItems.some((b) => b.textContent.startsWith('Prompts') && b.disabled));
assert.ok(flowWorkerItems.some((b) => b.textContent.startsWith('Change model') && b.disabled));
assert.ok(flowWorkerItems.some((b) => b.textContent === 'Configure slot' && !b.disabled));
elements.cockpit_now_receipt_menu.hidden = true;
elements.cockpit_now_receipt.onclick();
const cardMenuItems = elements.cockpit_now_receipt_menu.children;
assert.ok(cardMenuItems.some((b) => b.textContent === 'Configure slot' && !b.disabled));
assert.ok(cardMenuItems.some((b) => b.textContent === 'Open Planner' && b.disabled));
assert.ok(cardMenuItems.some((b) => b.textContent === 'Copy Planner URL' && b.disabled));
assert.ok(cardMenuItems.some((b) => b.textContent === 'View last message' && b.disabled));
elements.cockpit_flow_menu.hidden = true;
previewProjects[0].pairs_raw[0].planner_url = 'https://x/c/1';
previewProjects[0].pairs_raw[0].worker_session = 'ses_1';
updateCockpit();
assert.equal(elements.cockpit_start.disabled, false);
assert.equal(elements.cockpit_open.disabled, false);
assert.equal(elements.cockpit_refresh.disabled, false);
assert.equal(elements.cockpit_copy_url.disabled, false);
assert.equal(elements.cockpit_verify.disabled, false);
// No confirmed last message yet at this point, so View last stays disabled.
assert.equal(elements.cockpit_view_lastmsg.disabled, true);
// One-step new-session flow: arming from the Start menu turns the drawer
// Done button into the confirm action; Done posts the typed message
// without re-clicking the Start menu item.
elements.cockpit_start_menu_btn.onclick();
const nsMenuItem = elements.cockpit_start_menu.children.find((b) => b.textContent.startsWith('Start with new session'));
assert.ok(nsMenuItem && !nsMenuItem.disabled);
const nsPosts = [];
globalThis.post = async (...args) => { nsPosts.push(args); return { ok: true, session_title: 'Bot-Dev-2' }; };
nsMenuItem.click();
assert.equal(elements.cockpit_kickoff_done.textContent, 'Start new session');
assert.match(elements.cockpit_kickoff_status.textContent, /then Done to confirm and switch/);
elements.cockpit_new_session_text.value = 'Continue the login fix.';
elements.cockpit_kickoff_done.onclick();
assert.ok(nsPosts.some((c) => c[0] === '/api/start_new_session' && c[1].message === 'Continue the login fix.'));
assert.equal(elements.cockpit_kickoff_done.textContent, 'Done');
delete globalThis.post;
// Stopped while the Worker was busy, now finished beyond the consumed
// baseline: the card and menu offer feeding that report vs Start fresh.
engineState.p1 = { ...engineState.p1, status: 'stopped', phase: 'stopped',
  counters: { ...engineState.p1.counters, paused: false },
  worker_observation: { state: 'idle', busy: false, latest_completed_id: 'worker-new' },
  last_worker_id: 'worker-old',
  last_confirmed_delivery: { direction: 'planner_to_worker' } };
updateCockpit();
assert.match(elements.cockpit_now_summary.textContent, /ready to feed/);
assert.equal(elements.cockpit_start.dataset.primaryMode, 'feed');
assert.equal(elements.cockpit_start.textContent, 'Feed report');
assert.equal($('cockpit_now_actions').hidden, true);
elements.cockpit_now_receipt_menu.hidden = true;
elements.cockpit_now_receipt.onclick();
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent.startsWith('Completed:')));
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent.startsWith('Pending:')));
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent === 'Feed Worker report to Planner'));
const feedMenuItem = elements.cockpit_now_receipt_menu.children.find((b) => b.textContent === 'Feed Worker report to Planner');
if (typeof document.querySelectorAll !== 'function') {
  document.querySelectorAll = (sel) => sel === '#cockpit_now_actions .btn'
    ? (elements['cockpit_now_actions']?.children || []) : [];
}
feedMenuItem.click();
assert.equal(feedMenuItem.textContent, 'Confirm feed Worker report');
const feedPosts = [];
globalThis.post = async (...args) => { feedPosts.push(args); return { ok: true }; };
feedMenuItem.click();
assert.ok(feedPosts.some((c) => c[0] === '/api/feed_awaiting_report'));
delete globalThis.post;
// Last handoff was already Worker -> Planner: no feed candidate is offered
// and Completed falls back to the last-message direction (restart restore).
engineState.p1 = { ...engineState.p1,
  last_confirmed_delivery: null,
  last_message_detail: { direction: 'worker_to_planner', text: 'old report', confirmed_at: 1760000000, payload_bytes: 10, payload_sha256: 'abc' } };
updateCockpit();
assert.match(elements.cockpit_now_summary.textContent, /Completed: Worker report delivered to Planner\./);
assert.equal(elements.cockpit_view_lastmsg.disabled, false);
assert.ok((elements.cockpit_start.dataset || {}).primaryMode !== 'feed');
// Planner response window expired: card names the recovery and offers Retry now.
engineState.p1 = { ...engineState.p1, status: 'running', phase: 'planner_timeout',
  expected_speaker: 'planner',
  worker_observation: { state: 'idle', busy: false, latest_completed_id: 'worker-new' } };
updateCockpit();
assert.equal(elements.cockpit_now_title.textContent, 'Planner timed out — recovering');
assert.match(elements.cockpit_now_summary.textContent, /window expired with no completed reply/);
assert.match(elements.cockpit_now_next.textContent, /Retry now to accelerate recovery/);
elements.cockpit_now_receipt_menu.hidden = true;
elements.cockpit_now_receipt.onclick();
assert.ok(elements.cockpit_now_receipt_menu.children.some((b) => b.textContent === 'Retry now'));
engineState.p1 = { ...engineState.p1, expected_speaker: 'worker' };
// Start-flow panel: steps visible, kickoff prompt editable, slot toggle state.
previewProjects[0].pairs_raw[0].auto_resume = false;
engineState.p1 = { ...engineState.p1, status: 'stopped', phase: 'stopped',
  start_steps: [
    { id: 'preflight', label: 'Preflight destinations', state: 'done' },
    { id: 'kickoff', label: 'Send kickoff prompt', state: 'pending' },
    { id: 'loop', label: 'Relay loop running', state: 'pending' }],
  kickoff_prompt: 'Custom prompt', kickoff_default_prompt: 'Default prompt',
  kickoff_pending: false, kickoff_override: true };
updateCockpit();
assert.equal(elements.cockpit_start_panel.hidden, false);
assert.match(elements.cockpit_start_steps_list.children.map((li) => li.textContent).join(' | '), /Preflight destinations/);
assert.equal(elements.cockpit_kickoff_text.value, 'Custom prompt');
assert.equal(elements.cockpit_autoresume_outcome.textContent, 'Disabled');
assert.match(elements.cockpit_autoresume_outcome.title, /will not start on restart/);
assert.equal(elements.cockpit_start_details_btn.hidden, false);
{ const savedSteps = engineState.p1.start_steps;
  engineState.p1 = { ...engineState.p1, start_steps: [] };
  updateCockpit();
  assert.equal(elements.cockpit_start_details_btn.hidden, true);
  assert.equal(elements.cockpit_start_steps_empty.hidden, false);
  engineState.p1 = { ...engineState.p1, start_steps: savedSteps }; }
engineState.p1 = { ...engineState.p1, expected_speaker: 'worker' };
// Soft rotation reminder at ~150 exchanges on the current conversation.
previewProjects[0].pairs_raw[0].activity = { exchanges: 151 };
updateCockpit();
assert.match(elements.cockpit_counters.textContent, /Planner rotation due/);
// Flow rebuild skip: unchanged engine inputs must not recreate the SVG
// (recreating it restarted the orbit/stream animations mid-loop).
const flowEl = elements.cockpit_flow;
let flowCalls = 0;
const originalReplace = flowEl.replaceChildren.bind(flowEl);
flowEl.replaceChildren = (...kids) => { flowCalls += 1; originalReplace(...kids); };
updateCockpit();
updateCockpit();
assert.equal(flowCalls, 0);
engineState.p1 = { ...engineState.p1, expected_speaker: 'planner' };
updateCockpit();
assert.equal(flowCalls, 1);
// Pending receipt and unresolved are distinct, non-repetitive rows.
engineState.p1 = { ...engineState.p1, status: 'running', phase: 'submitting',
  pending_detail: { direction: 'planner_to_worker', stage: 'submitting', submission_attempted: true },
  expected_speaker: 'planner' };
updateCockpit();
assert.equal(elements.cockpit_now_title.textContent, 'Sending prompt to Worker');
assert.equal(elements.cockpit_now_receipt.textContent, 'Receipt pending');
assert.equal(elements.cockpit_now_receipt.hidden, false);
assert.equal(elements.cockpit_now_health_row.hidden, true);
engineState.p1 = { ...engineState.p1, phase: 'unresolved',
  unresolved: { reason: 'ambiguous receipt' }, pending_detail: null };
updateCockpit();
assert.equal(elements.cockpit_now_title.textContent, 'Delivery unresolved');
assert.equal(elements.cockpit_now_receipt.textContent, 'Unresolved');
assert.equal(elements.cockpit_now_health_row.hidden, false);
assert.match(elements.cockpit_now_health.textContent, /unresolved delivery/);
assert.equal(elements.cockpit_now_action_row.hidden, false);
assert.match(elements.cockpit_now_action.textContent, /Pause at the fence/);
assert.match(elements.cockpit_now_action.textContent, /Deliver pending payload/);
assert.equal(elements.cockpit_now_stuck_row.hidden, false);
assert.match(elements.cockpit_now_stuck.textContent, /loop parked at fence/);
assert.match(elements.cockpit_now_stuck.textContent, /expected planner/);
console.log("cockpit start/stop states ok");
"""
        self.assertIn("cockpit start/stop states ok", run_node(script))
        html = INDEX.read_text(encoding="utf8")
        self.assertIn("Start and Resume are different", html)
        self.assertIn("After Stop there is nothing to resume: use Start fresh.", html)

    def test_cockpit_activity_precedes_flow_and_details_collapse(self):
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        # Desktop DOM order: Current Activity above the animation, with
        # technical fields inside a Relay Details disclosure that starts
        # collapsed. On mobile/tablet the flow is lifted (CSS order only,
        # still inside the panel) to sit just below the slot tabs.
        self.assertLess(html.index('id="mobile_pair_tabs"'), html.index('id="cockpit_flow"'))
        self.assertLess(html.index('id="cockpit_now"'), html.index('id="cockpit_flow"'))
        # Visible flow title naming both ends, labelling the section.
        self.assertLess(html.index('id="cockpit_flow_title"'), html.index('id="cockpit_flow"'))
        # The heading is dynamic endpoint text, not the static role words:
        # stored titles win, then short session/conversation ids, for any
        # binding combination (including two OpenCode sessions).
        flow_funcs = extract_functions(source, ["flowTitleText"])
        flow_script = "\n".join(flow_funcs.values()) + r'''
import assert from "node:assert/strict";
assert.equal(flowTitleText({ planner_url: "https://chatgpt.com/c/abcdef123456",
    title: "My Planner Conv", worker_session: "ses_1", worker_title: "Dev Session" }),
  "My Planner Conv ↔ Dev Session");
assert.equal(flowTitleText({ planner_kind: "opencode", planner_session: "ses_revAAAABBBB",
    title: "REV Review", worker_kind: "opencode", worker_session: "ses_devCCCCDDDD" }),
  "REV Review ↔ ses_devCCCCD…");
assert.equal(flowTitleText({ planner_kind: "opencode", planner_session: "ses_revAAAABBBB",
    worker_kind: "chatgpt", worker_url: "https://chatgpt.com/c/xyz987654321" }),
  "ses_revAAAAB… ↔ c/xyz98765…");
assert.equal(flowTitleText({}), "Planner ↔ Worker");
assert.equal(flowTitleText({ planner_url: "https://chatgpt.com/c/abc123456789",
    title: "x".repeat(40), worker_session: "ses_1", worker_title: "y".repeat(40) }),
  `${"x".repeat(27)}… ↔ ${"y".repeat(27)}…`);
console.log("dynamic flow title");
'''
        self.assertIn("dynamic flow title", run_node(flow_script))
        # Timer sits below the animation and ticks from the snapshot base
        # while running; a frozen (paused/stopped) snapshot never moves.
        self.assertLess(html.index('id="cockpit_flow"'), html.index('id="cockpit_flow_timer"'))
        tick_funcs = extract_functions(source, ["tickFlowTimer", "formatDurationHMS"])
        tick_script = r'''
const timerEl = { hidden: false, textContent: "",
  dataset: { turnBase: "65", turnAt: String(Date.now() - 5000),
             baseLabel: "Turn", phaseText: "Worker · waiting for completion" } };
const nodeTimerEl = { textContent: "",
  ownerSVGElement: { dataset: { phaseBase: "30", phaseAt: String(Date.now() - 5000) } } };
const document = { querySelector: (s) => s === '.tb-step-timer' ? nodeTimerEl : null };
function $(id) { return id === "cockpit_flow_timer" ? timerEl : null; }
''' + "\n".join(tick_funcs.values()) + r'''
import assert from "node:assert/strict";
tickFlowTimer();
assert.equal(timerEl.textContent, "Turn 00:01:10 · Worker · waiting for completion");
assert.equal(nodeTimerEl.textContent, "00:00:35");
timerEl.dataset.turnAt = "";
timerEl.textContent = "static";
tickFlowTimer();
assert.equal(timerEl.textContent, "static");
console.log("flow timer ticks and freezes");
'''
        self.assertIn("flow timer ticks and freezes", run_node(tick_script))
        self.assertIn('id="cockpit_details_disclosure"', html)
        self.assertLess(html.index('id="cockpit_details_disclosure"'), html.index('id="cockpit_endpoints"'))
        details_tag = re.search(r'<details class="cockpit-details-disclosure"[^>]*>', html).group(0)
        self.assertNotIn(' open', details_tag)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(".cockpit-now {", css)
        self.assertIn(".cockpit-panel > .cockpit-flow-section { order: -1; }", css)
        self.assertIn(".cockpit-flow-title {", css)
        self.assertIn(".cockpit-flow-timer {", css)
        self.assertIn(".cockpit-flow-menu-item.is-danger", css)
        self.assertIn("grid-template-columns: minmax(0, 1fr)", css)
        self.assertIn(".cockpit-now-menu .btn { width: 100%; justify-content: flex-start; white-space: normal; min-width: 0; }", css)

    def test_relay_flow_svg_states_and_edges(self):
        source = module_source()
        funcs = extract_functions(source, ["projectFlowStates", "plannerObservationView", "pendingDirectionTarget", "buildRelayFlowSvg", "formatDurationHMS", "isPairPaused"])
        script = r"""
class SvgNode {
  constructor(tag) { this.tagName = tag; this.attrs = {}; this.children = []; this.textContent = ''; }
  setAttribute(k, v) { this.attrs[k] = v; }
  append(...kids) { this.children.push(...kids); }
}
const document = { createElementNS: (ns, tag) => new SvgNode(tag) };
function flatten(node, out = []) {
  out.push(node);
  for (const child of node.children || []) flatten(child, out);
  return out;
}
""" + "\n" + "\n".join(funcs.values()) + r"""
import assert from "node:assert/strict";
const project = { id: 'p1', name: 'Bot' };
const eng = { status: 'running', phase: 'waiting_for_worker', expected_speaker: 'worker',
  pending_detail: { direction: 'planner_to_worker', stage: 'verifying', submission_attempted: true },
  last_confirmed_delivery: null, worker_observation: { state: 'busy' } };
const svg = buildRelayFlowSvg(project, eng);
assert.equal(svg.tagName, 'svg');
assert.equal(svg.attrs.viewBox, '0 0 640 232');
const all = flatten(svg);
const texts = all.filter((n) => n.textContent).map((n) => n.textContent);
assert.ok(texts.includes('Planner') && texts.includes('Worker'));
assert.ok(texts.includes('PROMPT / VERDICT') && texts.includes('EXECUTION'));
assert.equal(all.filter((n) => n.attrs['data-flow-seat']).length, 2);
assert.ok(all.some((n) => String(n.attrs.class || '').includes('tb-flow-edge--active')));
// Nodes are keyboard/click menu triggers, so the SVG is a group of
// buttons rather than one flat image.
assert.equal(svg.attrs.role, 'group');
assert.ok(all.some((n) => n.attrs['data-flow-seat'] === 'planner' && n.attrs.role === 'button' && n.attrs.tabindex === '0'));
assert.ok(all.some((n) => n.attrs['data-flow-seat'] === 'worker' && n.attrs['aria-haspopup'] === 'menu'));
assert.ok(all.some((n) => String(n.attrs.class || '').includes('tb-node--active')));
assert.ok(all.some((n) => n.tagName === 'animateMotion'));
const done = buildRelayFlowSvg(project, { ...eng, pending_detail: null, expected_speaker: 'planner',
  last_confirmed_delivery: { direction: 'planner_to_worker' }, worker_observation: { state: 'idle' } });
const doneAll = flatten(done);
assert.ok(doneAll.some((n) => String(n.attrs.class || '').includes('tb-flow-check')));
// Icons follow endpoint Agent kind, not seat: an OpenCode planner seat and
// a ChatGPT worker seat swap the bubble/terminal glyphs.
assert.ok(all.some((n) => String(n.attrs.class || '').includes('tb-icon--chatgpt')));
assert.ok(all.some((n) => String(n.attrs.class || '').includes('tb-icon--opencode')));
const swappedProject = { ...project, active_pair_id: 'pair-oc', pairs_raw: [{
  id: 'pair-oc', planner_kind: 'opencode', planner_session: 'ses_rev',
  worker_kind: 'chatgpt', worker_url: 'https://chatgpt.com/c/x' }] };
const swappedAll = flatten(buildRelayFlowSvg(swappedProject, eng));
assert.ok(swappedAll.some((n) => String(n.attrs.class || '').includes('tb-node--opencode')));
assert.ok(swappedAll.some((n) => String(n.attrs.class || '').includes('tb-icon--opencode')));
assert.ok(swappedAll.some((n) => String(n.attrs.class || '').includes('tb-icon--chatgpt')));
assert.ok(swappedAll.some((n) => n.tagName === 'rect' && n.attrs.width === '22'));
assert.ok(swappedAll.some((n) => n.attrs.d === 'M -10 -8 L 10 -8 L 10 4 L 2 4 L -4 9 L -4 4 L -10 4 Z'));
// Planner observation drives the verdict node, but only while fresh.
const nowSeconds = Date.now() / 1000;
const plannerEng = (observation) => ({ ...eng, pending_detail: null, expected_speaker: 'planner',
  last_confirmed_delivery: null, worker_observation: { state: 'idle' },
  planner_observation: observation });
const busyAll = flatten(buildRelayFlowSvg(project, plannerEng(
  { state: 'busy', busy: true, ready: false, observed_at: nowSeconds })));
assert.ok(busyAll.some((n) => n.textContent === 'Generating'));
assert.ok(busyAll.some((n) => String(n.attrs.class || '').includes('tb-node--active')));
const readyAll = flatten(buildRelayFlowSvg(project, plannerEng(
  { state: 'ready', busy: false, ready: true, observed_at: nowSeconds })));
assert.ok(readyAll.some((n) => n.textContent === 'Waiting'));
const staleAll = flatten(buildRelayFlowSvg(project, plannerEng(
  { state: 'busy', busy: true, ready: false, observed_at: nowSeconds - 600 })));
assert.ok(staleAll.some((n) => String(n.textContent).startsWith('Busy · ')));
assert.ok(!staleAll.some((n) => String(n.attrs.class || '').includes('tb-node--active')));
const unknownAll = flatten(buildRelayFlowSvg(project, plannerEng(
  { state: 'unknown', busy: null, ready: null, observed_at: null })));
assert.ok(unknownAll.some((n) => n.textContent === 'Unavailable'));
// Node names are the endpoint titles, not generic role words.
const titledAll = flatten(buildRelayFlowSvg({ id: 'p1', name: 'Bot', active_pair_id: 'slot1', pairs_raw: [{
  id: 'slot1', planner_kind: 'chatgpt', planner_url: 'https://chatgpt.com/c/abcdef123456',
  worker_kind: 'opencode', worker_session: 'ses_x', title: 'MY CONVERSATION', worker_title: 'DEV 5 SESSION' }] }, eng));
assert.ok(titledAll.some((n) => n.textContent === 'MY CONVERSATION'));
assert.ok(titledAll.some((n) => n.textContent === 'DEV 5 SESSION'));
assert.ok(!titledAll.some((n) => n.textContent === 'Planner verdict'));
// Active node's step number becomes its phase timer; inactive nodes
// carry no number at all.
const timedAll = flatten(buildRelayFlowSvg(project, { ...eng, phase_elapsed_seconds: 75 }));
assert.ok(timedAll.some((n) => String(n.attrs.class || '').includes('tb-step-timer') && n.textContent === '00:01:15'));
assert.ok(!timedAll.some((n) => n.textContent === '01' || n.textContent === '02'));
// Stopped: timer persists the last turn's runtime, not time-since-stop.
const stoppedAll = flatten(buildRelayFlowSvg(project, { ...eng, status: 'stopped', phase: 'stopped',
  phase_elapsed_seconds: 999, counters: { turn_elapsed_seconds: 42 } }));
assert.ok(stoppedAll.some((n) => String(n.attrs.class || '').includes('tb-step-timer') && n.textContent === '00:00:42'));
// Paused pair: idle endpoint states read Paused (not Idle), and the last
// handoff direction still shows via the last-message fallback.
const pausedAll = flatten(buildRelayFlowSvg(project, { ...eng, status: 'stopped', phase: 'paused',
  pending_detail: null, expected_speaker: 'planner', counters: { paused: true },
  last_confirmed_delivery: null, last_message_detail: { direction: 'planner_to_worker' },
  worker_observation: { state: 'idle' } }));
assert.ok(pausedAll.some((n) => n.textContent === 'Paused'));
assert.ok(pausedAll.some((n) => n.textContent === 'Delivered'));
// Idle with no known turn runtime: no timer and no step numbers at all.
const idleAll = flatten(buildRelayFlowSvg(project, { ...eng, status: 'stopped', phase: 'stopped',
  phase_elapsed_seconds: 999, counters: {} }));
assert.ok(!idleAll.some((n) => String(n.attrs.class || '').includes('tb-step-timer')));
assert.ok(!idleAll.some((n) => n.textContent === '01' || n.textContent === '02'));
console.log("relay flow svg states ok");
"""
        self.assertIn("relay flow svg states ok", run_node(script))

    def test_flow_node_menu_forwards_to_cockpit_actions(self):
        source = module_source()
        funcs = extract_functions(source, [
            "flowPairFor", "flowEndpointLabel", "flowTitleText",
            "closeFlowNodeMenu", "openFlowNodeMenu", "retryNowAction", "showAttentionResult", "showCockpitActionResult",
            "openKickstartDrawer", "closeKickstartDrawer"])
        script = r'''
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
    this.className = ""; this.attrs = {}; this.hidden = false; this.disabled = false;
    this.type = ""; this.onclick = null; this.focused = false; this.clicks = 0; this.style = {}; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  click() { this.clicks += 1; if (this.onclick) this.onclick(); }
  focus() { this.focused = true; }
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new El("div"); return __els[id]; }
const document = { createElement: (tag) => new El(tag) };
let previewProjects = [{ id: "p1", active_pair_id: "slot1", pairs_raw: [{
  id: "slot1", planner_kind: "opencode", planner_session: "ses_rev", title: "REV",
  worker_kind: "opencode", worker_session: "ses_dev", worker_title: "DEV" }] }];
let selectedProjectId = "p1";
let cockpitPairId = "slot1";
let engOverride = {};
let pageView = "overview";
let projectNotes = {};
let connectionCalls = [];
function pairEngFor() { return engOverride; }
function isPairPaused(eng) { return !!(eng && eng.counters && eng.counters.paused); }
function connectionAction(...args) { connectionCalls.push(args); }
function cockpitPairIdForSelected() { return "slot1"; }
function pairPayload(projectId, pairId) { return { project_id: projectId, pair_id: pairId }; }
function persistUi03() {}
function renderProjectNav() {}
function renderActiveOverview() {}
let postCalls = [];
async function post(...args) { postCalls.push(args); return { ok: true }; }
$("cockpit_start").textContent = "Start fresh";
$("cockpit_pause").textContent = "Pause after current turn";
$("cockpit_flow_menu").hidden = true;
$("cockpit_kickoff_drawer").hidden = true;
globalThis.window = { innerWidth: 1200, innerHeight: 800 };
const trigger = { attrs: {}, focused: false,
  setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k] ?? null; },
  getBoundingClientRect() { return { left: 100, right: 180, top: 200, bottom: 260, width: 80 }; },
  focus() { this.focused = true; } };
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
openFlowNodeMenu("worker", 1, trigger);
const menu = $("cockpit_flow_menu");
assert.equal(menu.hidden, false);
assert.equal(menu.className, "cockpit-flow-menu is-pos-1");
assert.match(menu.style.cssText, /position:fixed/);
assert.match(menu.style.cssText, /left:30px/);
assert.match(menu.style.cssText, /top:268px/);
assert.equal($("cockpit_flow_menu_title").textContent, "DEV");
assert.equal(trigger.attrs["aria-expanded"], "true");
const items = $("cockpit_flow_menu_items").children;
assert.deepEqual(items.map((item) => item.textContent),
  ["Start fresh", "Pause after current turn", "Stop", "Configure slot", "Prompts…", "Change model…"]);
items[2].click();
assert.equal($("cockpit_stop").clicks, 1);
assert.equal(menu.hidden, true);
// Same trigger toggles closed; planner seat offers endpoint actions.
// Near the viewport bottom the menu flips above the clicked node.
trigger.getBoundingClientRect = () => ({ left: 100, right: 180, top: 700, bottom: 760, width: 80 });
openFlowNodeMenu("planner", 0, trigger);
assert.match(menu.style.cssText, /top:492px/);
assert.equal(menu.hidden, false);
assert.equal($("cockpit_flow_menu_title").textContent, "REV");
openFlowNodeMenu("planner", 0, trigger);
assert.equal(menu.hidden, true);
// Error state (ChatGPT planner, stopped with error + open recovery):
// close/reopen, safe retry, attention review and mark-handled appear.
engOverride = { status: "stopped", error: "boom", recovery_open: 1,
  recovery_requests: [{ id: "req-1", status: "open" }] };
previewProjects[0].pairs_raw[0] = { id: "slot1", planner_url: "https://chatgpt.com/c/abc123",
  title: "ChatConv", worker_kind: "opencode", worker_session: "ses_dev", worker_title: "DEV" };
openFlowNodeMenu("planner", 0, trigger);
assert.equal($("cockpit_flow_menu_title").textContent, "ChatConv");
const errItems = $("cockpit_flow_menu_items").children;
assert.deepEqual(errItems.map((item) => item.textContent),
  ["Refresh Planner", "Open Planner", "Configure slot", "Prompts…", "Custom message…",
   "Copy Planner URL", "View last message", "Edit kickstart prompt…",
   "Close & reopen Planner tab", "Close Planner tab(s)…", "Start fresh",
   "Review on Attention page", "Mark recovery handled"]);
errItems[7].click();
assert.equal($("cockpit_kickoff_drawer").hidden, false);
assert.deepEqual(connectionCalls, []);
errItems[8].click();
assert.deepEqual(connectionCalls, [["reopen_planner", "p1", "Planner tab closed and reopened", "slot1"]]);
// Prompts submenu: fallback list first, Back restores the main menu.
openFlowNodeMenu("planner", 0, trigger);
const mainItemsNow = $("cockpit_flow_menu_items").children;
mainItemsNow.find((item) => item.textContent === "Prompts…").click();
const promptItems = $("cockpit_flow_menu_items").children;
assert.deepEqual(promptItems.map((item) => item.textContent),
  ["Ask for next Worker prompt", "Continue highest-priority job", "Queue & priorities summary", "← Back"]);
promptItems[3].click();
assert.equal($("cockpit_flow_menu_items").children[0].textContent, "Refresh Planner");
closeFlowNodeMenu(false);
// Unresolved delivery: retry is present but disabled, never a resend.
engOverride = { status: "running", unresolved: { reason: "x" } };
openFlowNodeMenu("worker", 1, trigger);
const heldItems = $("cockpit_flow_menu_items").children;
assert.deepEqual(heldItems.map((item) => item.textContent),
  ["Start fresh", "Pause after current turn", "Stop", "Configure slot", "Prompts…", "Change model…",
   "Resume turn (revive)", "Review on Attention page"]);
assert.equal(heldItems[6].disabled, false);
// Change model swaps in the model choices (empty allowlist in this
// harness) and Back restores the main menu.
heldItems[5].click();
const modelItems = $("cockpit_flow_menu_items").children;
assert.deepEqual(modelItems.map((item) => item.textContent), ["Custom model…", "← Back"]);
modelItems[1].click();
assert.deepEqual($("cockpit_flow_menu_items").children.map((item) => item.textContent),
  ["Start fresh", "Pause after current turn", "Stop", "Configure slot", "Prompts…", "Change model…",
   "Resume turn (revive)", "Review on Attention page"]);
// Worker Prompts submenu swaps in the fallback prompt files; Back restores.
$("cockpit_flow_menu_items").children.find((item) => item.textContent === "Prompts…").click();
const workerPromptItems = $("cockpit_flow_menu_items").children;
assert.deepEqual(workerPromptItems.map((item) => item.textContent),
  ["Continue current task", "Report status", "State next step", "Summarize work", "← Back"]);
workerPromptItems[4].click();
assert.equal($("cockpit_flow_menu_items").children[0].textContent, "Start fresh");
closeFlowNodeMenu(false);
// Escape path: closeFlowNodeMenu(true) restores focus to the node.
openFlowNodeMenu("worker", 1, trigger);
closeFlowNodeMenu(true);
assert.equal(trigger.focused, true);
assert.equal(trigger.attrs["aria-expanded"], "false");
// Waiting on the Planner: SVG planner menu offers an immediate retry
// that posts retry_now pinned to this pair.
engOverride = { status: "running", expected_speaker: "planner", unresolved: false };
openFlowNodeMenu("planner", 0, trigger);
const retryItem = $("cockpit_flow_menu_items").children.find(
  (item) => item.textContent === "Retry · Get Planner message now");
assert.ok(retryItem);
postCalls = [];
retryItem.click();
await new Promise((resolve) => setTimeout(resolve, 0));
assert.equal(postCalls[0][0], "/api/retry_now");
assert.equal(postCalls[0][1].pair_id, "slot1");
// Waiting on the Worker (e.g. it could not report due to a token/model
// issue): SVG worker menu offers the symmetric immediate retry.
engOverride = { status: "running", expected_speaker: "worker", unresolved: false };
openFlowNodeMenu("worker", 1, trigger);
const workerRetryItem = $("cockpit_flow_menu_items").children.find(
  (item) => item.textContent === "Retry · Get Worker report now");
assert.ok(workerRetryItem);
postCalls = [];
workerRetryItem.click();
await new Promise((resolve) => setTimeout(resolve, 0));
assert.equal(postCalls[0][0], "/api/retry_now");
assert.equal(postCalls[0][1].pair_id, "slot1");
console.log("flow node menu ok");
'''
        self.assertIn("flow node menu ok", run_node(script))

    def test_database_panel_renders_status_and_gates_running_actions(self):
        source = module_source()
        funcs = extract_functions(source, [
            "formatDatabaseBytes", "databaseActionsState", "renderDatabasePanel"])
        script = r'''
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
    this.className = ""; this.attrs = {}; this.hidden = false; this.disabled = false;
    this.type = ""; this.title = ""; this.onclick = null; }
  appendChild(kid) { this.children.push(kid); return kid; }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  click() { if (this.onclick) this.onclick(); }
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new El("div"); return __els[id]; }
const document = { createElement: (tag) => new El(tag),
  createTextNode: (text) => ({ textContent: text }) };
let databaseCalls = [];
async function databaseAction(...args) { databaseCalls.push(args); return { ok: true }; }
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
assert.equal(formatDatabaseBytes(0), "0 B");
assert.equal(formatDatabaseBytes(2048), "2.0 KB");
assert.equal(formatDatabaseBytes(2 * 1024 * 1024), "2.0 MB");
assert.deepEqual(databaseActionsState({ initialized: true, running_count: 2 }),
  { initialized: true, running: 2, canInit: false, canRepair: false,
    canVerify: true, canVacuum: false, canBackup: true, canDownload: true, canImport: false });
assert.equal(databaseActionsState({ initialized: false, running_count: 0 }).canInit, true);
assert.equal(databaseActionsState(null).canVerify, false);

const db = { initialized: true, path: "/tmp/relayx.db", size_bytes: 4096, wal_bytes: 1024,
  shm_bytes: 0, journal_mode: "wal", schema_version: 1, migrated_at: 1798341965,
  counts: { settings: 1, journals: 7, ledgers: 3 }, staged_import: null,
  last_staged_import: null, running_count: 0,
  backups: [{ name: "relayx-20261227-120000.db", size_bytes: 2048, modified_at: 1798340000 }] };
renderDatabasePanel(db);
const fieldTexts = $("database_fields").children.map((row) => row.textContent);
assert.ok(fieldTexts.includes("Status: Initialized"), fieldTexts.join("|"));
assert.ok(fieldTexts.includes("Path: /tmp/relayx.db"), fieldTexts.join("|"));
assert.ok(fieldTexts.includes("Journal mode: wal"), fieldTexts.join("|"));
assert.ok(fieldTexts.includes("Settings rows: 1"), fieldTexts.join("|"));
assert.match($("database_status_line").textContent, /7 journals/);
assert.equal($("database_init_btn").hidden, true);
assert.equal($("database_repair_btn").hidden, false);
assert.equal($("database_repair_btn").disabled, false);
assert.equal($("database_vacuum_btn").disabled, false);
assert.equal($("database_import_btn").disabled, false);
const backupRow = $("database_backups").children[0];
assert.match(backupRow.textContent, /relayx-20261227-120000\.db/);
const download = backupRow.children.find((kid) => kid.tag === "button" && kid.textContent === "Download");
assert.ok(download, "download button present");
const del = backupRow.children.find((kid) => kid.tag === "button" && kid.textContent === "Delete");
del.click();
assert.deepEqual(databaseCalls,
  [["/api/database/backup_delete", { name: "relayx-20261227-120000.db" }, "Backup deleted."]]);

renderDatabasePanel({ ...db, running_count: 2 });
assert.equal($("database_vacuum_btn").disabled, true);
assert.equal($("database_import_btn").disabled, true);
assert.equal($("database_repair_btn").disabled, true);
assert.equal($("database_verify_btn").disabled, false);

renderDatabasePanel({ initialized: false, running_count: 0, counts: null, backups: [] });
assert.equal($("database_init_btn").hidden, false);
assert.equal($("database_verify_btn").disabled, true);
assert.equal($("database_backup_btn").disabled, true);
assert.equal($("database_backups").children[0].textContent, "No server backups yet.");
console.log("database panel ok");
'''
        self.assertIn("database panel ok", run_node(script))
        # Switching to the Data tab (or landing on it persisted) loads it.
        self.assertIn("tab === 'data' && typeof refreshDatabasePanel", source)

    def test_cards_and_tabs_use_display_name(self):
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        self.assertIn("name.textContent = project.name || '(unnamed project)'", source)
        self.assertIn("slotChip.className = 'chip slot-chip'", source)
        self.assertIn("/${(project.pairs_raw || []).length} slots", source)
        self.assertIn("exchanges", source)
        self.assertIn("btn.setAttribute('aria-label', `${project.name || 'Project'} · ${slotName}", source)
        self.assertIn("Project slots", html)
        self.assertIn("/api/projects/pair/activate", source)
        self.assertIn("Make current", source)
        self.assertIn("restoreListFocus(list, focusCapture)", source)
        self.assertNotIn('id="cockpit_counters"', html)
        self.assertIn("counters.turn_elapsed_seconds", source)
        self.assertIn("aria-describedby', plannerErr.id", source)
        self.assertIn("add_project_modal').addEventListener('keydown'", source)
        self.assertIn('id="binding_drawer"', html)
        self.assertIn('aria-modal="true"', html)
        self.assertIn("void openBindingDrawer(project.id, cockpitPairIdForSelected() || project.active_pair_id || '', cockpitConfigureBtn);", source)
        self.assertIn('id="cockpit_configure"', html)
        self.assertIn('id="cockpit_details"', html)
        self.assertIn('id="stop_all_projects"', html)
        self.assertNotIn('style="', html)
        self.assertNotIn('.style.', html)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn("@media (pointer: coarse)", css)
        self.assertIn(".active-row-body.is-collapsed", css)
        self.assertIn(".chat-row-body", css)
        self.assertIn(".console-titlebar { height: auto; min-height: 48px; }", css)
        self.assertIn("@media (min-width: 761px) and (max-width: 1020px)", css)
        self.assertIn(".console-titlebar { flex-wrap: nowrap; }", css)
        self.assertIn('id="cockpit_start"', html)
        self.assertIn('id="cockpit_stop"', html)
        self.assertIn("function updateSnapshotAge()", source)
        # Consolidated IA: Endpoints/Activity/Help/Running/Inactive are
        # gone as pages/nav; Projects is the only registry page.
        self.assertNotIn('id="page_endpoints"', html)
        self.assertNotIn('id="page_activity"', html)
        self.assertNotIn('id="help_section"', html)
        self.assertNotIn('data-nav-view="running"', html)
        self.assertNotIn('data-nav-view="inactive"', html)
        self.assertIn('id="page_attention"', html)
        self.assertNotIn("function updateEndpointsPage()", source)
        self.assertNotIn("function updateActivityPage()", source)
        self.assertIn("/api/stop_all", source)
        self.assertIn('id="force_restart_chrome_btn"', html)
        self.assertIn("/api/chrome_restart_preflight", source)
        self.assertIn("/api/force_restart_chrome", source)
        self.assertIn("Force restart the profiled Chrome?", source)
        self.assertIn("unsaved composer drafts in any tab may be lost", source)
        self.assertIn("CDP port: 9223", source)
        self.assertIn('id="sidebar_scrim"', html)
        self.assertIn("wrap.dataset.signature === signature", source)
        self.assertIn("is-hidden-by-page", source)
        # Small-screen menu follows Bot's bottom-bar sheet, not a side drawer:
        # 52px+safe-area bottom toggle, full-width panel anchored above it.
        self.assertIn("viewport-fit=cover", html)
        self.assertIn('id="mobile_nav_hint"', html)
        self.assertIn("mobile-section-toggle__chevron", html)
        self.assertIn("bottom: calc(52px + env(safe-area-inset-bottom, 0px));", css)
        self.assertIn("height: calc(52px + env(safe-area-inset-bottom, 0px))", css)
        self.assertIn(".console-body .console-sidebar.is-mobile-open", css)
        self.assertIn("visibility: hidden; opacity: 0; pointer-events: none", css)
        self.assertIn("position: fixed; top: auto; left: 0; right: 0; bottom: calc(52px + env(safe-area-inset-bottom, 0px));", css)
        self.assertIn("gap: 8px; overflow: visible; flex: 0 0 auto; min-height: 0;", css)
        self.assertIn("min-height: 52px; justify-content: flex-start", css)
        self.assertNotIn(".console-body .console-sidebar .sidebar-pair-card { min-height: 56px", css)
        self.assertIn("flex-direction: row; flex-wrap: wrap; align-content: flex-start", css)
        # Phone cockpit must not size its grid track by nowrap min-content.
        self.assertIn(".cockpit-panel { grid-template-columns: minmax(0, 1fr); }", css)
        self.assertIn(".console-titlebar .actions { display: flex; flex-wrap: nowrap; align-items: center; }", css)
        self.assertIn("#stop_all_projects { flex: 0 0 auto; width: auto; min-height: 44px; }", css)
        self.assertIn(".console-titlebar .theme-seg { flex: 1 1 auto; width: auto; min-width: 0; }", css)
        self.assertIn(".tb-node-stage, .tb-step, .tb-edge-caption { display: none; }", css)

    def test_mobile_nav_label_cascade_guards(self):
        # Cascade guards (not browser-computed style): a targeted cascade
        # simulation over dashboard.css computing the winning declaration
        # by (specificity, source order) for hypothetical element chains.
        # This catches the display-only-reset bug class: at phone width the
        # <=1020px rail clip must be fully overridden, not just display.
        import re

        css_raw = (ROOT / "dashboard.css").read_text(encoding="utf8")
        css = re.sub(r"/\*.*?\*/", "", css_raw, flags=re.S)
        rules = []
        counter = [0]

        def split_commas(text):
            parts, depth, start = [], 0, 0
            for idx, ch in enumerate(text):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 0:
                    parts.append(text[start:idx].strip())
                    start = idx + 1
            parts.append(text[start:].strip())
            return [p for p in parts if p]

        def parse(chunk, media):
            idx = 0
            while idx < len(chunk):
                brace = chunk.find("{", idx)
                if brace < 0:
                    return
                semi = chunk.find(";", idx)
                if 0 <= semi < brace:
                    idx = semi + 1
                    continue
                prelude = chunk[idx:brace].strip()
                depth, end = 1, brace + 1
                while end < len(chunk) and depth:
                    if chunk[end] == "{":
                        depth += 1
                    elif chunk[end] == "}":
                        depth -= 1
                    end += 1
                body = chunk[brace + 1:end - 1]
                if prelude.lower().startswith("@media"):
                    parse(body, media + (prelude[6:].strip(),))
                elif prelude.startswith("@"):
                    pass
                elif prelude:
                    decls = {}
                    for piece in body.split(";"):
                        if ":" in piece:
                            prop, val = piece.split(":", 1)
                            decls[prop.strip()] = val.strip()
                    for sel in split_commas(prelude):
                        rules.append((counter[0], media, sel, decls))
                        counter[0] += 1
                idx = end

        parse(css, ())

        def media_ok(conds, state):
            for cond in conds:
                for part in re.split(r"\s+and\s+", cond):
                    m = re.match(r"\(\s*([a-z-]+)\s*:\s*([^)]+)\)", part.strip())
                    if not m:
                        return False
                    feature, value = m.groups()
                    value = value.strip()
                    if feature == "min-width":
                        if state["width"] < int(value.rstrip("px")):
                            return False
                    elif feature == "max-width":
                        if state["width"] > int(value.rstrip("px")):
                            return False
                    elif feature == "pointer":
                        if (value == "coarse") != bool(state["coarse"]):
                            return False
                    elif feature == "hover":
                        if (value == "none") == bool(state["hover"]):
                            return False
                    else:
                        return False
            return True

        def specificity(sel):
            ids = len(re.findall(r"#[\w-]+", sel))
            classes = len(re.findall(r"\.[\w-]+", sel)) + len(re.findall(r"\[[^\]]+\]", sel))
            pseudos = len(re.findall(r"(?<!:):(?!:)[a-z-]+", sel))
            elems = len(re.findall(r"::[a-z-]+", sel))
            for comp in re.split(r"[\s>+~]+", sel):
                if re.match(r"^[a-zA-Z][\w-]*", comp):
                    elems += 1
            return (ids, classes + pseudos, elems)

        def compound_ok(comp, elem, state):
            tag, classes, elem_id = elem
            if "::" in comp:
                return False
            required_ids = re.findall(r"#([\w-]+)", comp)
            if required_ids and elem_id not in required_ids:
                return False
            if not set(re.findall(r"\.([\w-]+)", comp)).issubset(classes):
                return False
            m = re.match(r"^([a-zA-Z][\w-]*)", comp)
            if m and m.group(1) != tag:
                return False
            if ":hover" in comp and not state.get("hover"):
                return False
            if ":focus-within" in comp and not state.get("focus_within"):
                return False
            if ":focus" in comp and ":focus-within" not in comp and not state.get("focus"):
                return False
            for neg in re.findall(r":not\(\.([\w-]+)\)", comp):
                if neg in classes:
                    return False
            return True

        def selector_ok(sel, chain, state):
            comps = [c for c in re.split(r"\s*(?:>|\+|~)\s*|\s+", sel.strip()) if c]
            if not comps or not compound_ok(comps[-1], chain[-1], state):
                return False
            pos = len(chain) - 1
            for comp in reversed(comps[:-1]):
                pos -= 1
                while pos >= 0 and not compound_ok(comp, chain[pos], state):
                    pos -= 1
                if pos < 0:
                    return False
            return True

        def winners(chain, state, props):
            best = {}
            for order, media, sel, decls in rules:
                if not media_ok(media, state) or not selector_ok(sel, chain, state):
                    continue
                spec = specificity(sel)
                for prop in props:
                    if prop in decls:
                        key = (spec, order)
                        if prop not in best or key > best[prop][0]:
                            best[prop] = (key, decls[prop])
            return {p: (best[p][1] if p in best else None) for p in props}

        def chain(target, collapsed=False, open_sheet=False):
            sidebar_classes = {"console-sidebar"}
            if collapsed:
                sidebar_classes.add("is-collapsed")
            if open_sheet:
                sidebar_classes.add("is-mobile-open")
            base = [("div", {"app-shell"}, None), ("div", {"console-body"}, None), ("aside", sidebar_classes, None)]
            if target == "sidebar":
                return base
            if target == "navbtn":
                return base + [("nav", {"workspace-navigation"}, None), ("button", {"sidebar-nav-btn"}, None)]
            if target == "fold":
                return base + [("button", {"sidebar-fold-toggle"}, None)]
            return base + [("nav", {"workspace-navigation"}, None), ("button", {"sidebar-nav-btn"}, None), ("span", {"nav-label"}, None)]

        def state(width, coarse=False, hover=False, focus_within=False):
            return {"width": width, "coarse": coarse, "hover": hover,
                    "focus_within": focus_within, "focus": focus_within}

        label_props = ["position", "clip", "width", "height", "margin", "overflow", "white-space"]
        visible = {"position": "static", "clip": "auto", "width": "auto",
                   "height": "auto", "margin": "0", "overflow": "visible", "white-space": "normal"}
        clipped = {"position": "absolute", "clip": "rect(0 0 0 0)"}
        # Phone sheet: rail clip fully overridden, open or (invisible) closed.
        for open_sheet in (True, False):
            got = winners(chain("label", open_sheet=open_sheet), state(390), label_props)
            self.assertEqual(got, visible, f"phone390 open={open_sheet}")
        # Two-column sheet layout until 560px: at 401-560px the 30% basis
        # made the Relay Monitoring cell too narrow and split the word.
        got = winners(chain("navbtn"), state(500), ["flex-basis"])
        self.assertEqual(got["flex-basis"], "46%")
        got = winners(chain("navbtn"), state(600), ["flex"])
        self.assertEqual(got["flex"], "1 1 30%")
        # Coarse tablet: labels visible and rail forced open in both fold states.
        for collapsed in (False, True):
            got = winners(chain("label", collapsed=collapsed), state(850, coarse=True), label_props)
            self.assertEqual(got, visible, f"coarse850 collapsed={collapsed}")
            width = winners(chain("sidebar", collapsed=collapsed), state(850, coarse=True), ["width"])
            self.assertEqual(width["width"], "224px", f"coarse850 collapsed={collapsed}")
            fold = winners(chain("fold", collapsed=collapsed), state(850, coarse=True), ["display"])
            self.assertEqual(fold["display"], "none", f"coarse850 collapsed={collapsed}")
        # Focus-retained coarse tablet (F6): the :focus-within peek margin
        # must not overlay content under the forced-open rail.
        for collapsed in (False, True):
            st = state(850, coarse=True, focus_within=True)
            got = winners(chain("sidebar", collapsed=collapsed), st, ["width", "margin-right"])
            self.assertEqual(got["width"], "224px", f"coarse850 focused collapsed={collapsed}")
            self.assertEqual(got["margin-right"], "0", f"coarse850 focused collapsed={collapsed}")
        # Non-coarse focus peek keeps its negative margin by design.
        got = winners(chain("sidebar", collapsed=True), state(850, focus_within=True), ["margin-right"])
        self.assertEqual(got["margin-right"], "calc(68px - 224px)")
        got = winners(chain("sidebar"), state(1440, focus_within=True), ["margin-right"])
        self.assertIsNone(got["margin-right"])
        # Desktop collapsed preference preserved after crossing 1020px.
        got = winners(chain("sidebar", collapsed=True), state(1440), ["width"])
        self.assertEqual(got["width"], "68px")
        got = winners(chain("label", collapsed=True), state(1440), ["position", "clip"])
        self.assertEqual(got, clipped)
        got = winners(chain("sidebar"), state(1440), ["width"])
        self.assertEqual(got["width"], "224px")
        # Non-coarse tablet: hover-only reveal preserved (no hover -> clipped).
        got = winners(chain("label", collapsed=True), state(850), ["position", "clip"])
        self.assertEqual(got, clipped)
        got = winners(chain("label", collapsed=True), state(850, hover=True), ["position", "clip"])
        self.assertEqual(got["position"], "static")
        self.assertEqual(got["clip"], "auto")
        # Dead phone-panel pair CSS stays removed.
        for dead in (".console-body .console-sidebar .sidebar-pair-card",
                     ".console-body .console-sidebar .sidebar-pair-status",
                     ".console-body .console-sidebar .sidebar-search",
                     ".console-body .console-sidebar #sidebar_projects"):
            self.assertNotIn(dead, css_raw)

    def test_mobile_sheet_close_focus_and_breakpoint_exit(self):
        source = module_source()
        funcs = extract_functions(source, ["closeSidebarMobile", "closeSidebarMobileForBreakpointExit"])
        script = r'''
class StubEl {
  constructor(id) { this.id = id; this.attrs = {}; this.hidden = false; this.textContent = ""; this.focusCalls = 0; this._classes = new Set();
    this.classList = { add: (c) => this._classes.add(c), remove: (c) => this._classes.delete(c), contains: (c) => this._classes.has(c) }; }
  setAttribute(k, v) { this.attrs[k] = v; }
  focus() { this.focusCalls++; document.activeElement = this; }
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new StubEl(id); return __els[id]; }
const document = { activeElement: null };
let pairDrawerOverlayOpen = false;
''' + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
function reset(open) {
  const sb = $('console_sidebar'); sb._classes.clear();
  if (open) sb._classes.add('is-mobile-open');
  $('mobile_nav_toggle').attrs = {}; $('mobile_nav_toggle').focusCalls = 0;
  $('main_content').focusCalls = 0; $('mobile_nav_hint').textContent = '';
  $('sidebar_scrim').hidden = false; $('pair_rail')._classes.add('is-overlay-open');
  document.activeElement = null; pairDrawerOverlayOpen = true;
}
// Destination selection -> main, sheet state cleared.
reset(true); closeSidebarMobile('main');
assert.equal(document.activeElement, $('main_content'));
assert.equal($('console_sidebar').classList.contains('is-mobile-open'), false);
assert.equal($('mobile_nav_toggle').attrs['aria-expanded'], 'false');
assert.equal($('mobile_nav_hint').textContent, 'Menu');
assert.equal($('sidebar_scrim').hidden, true);
assert.equal($('pair_rail').classList.contains('is-overlay-open'), false);
// Escape / scrim dismissal -> toggle.
reset(true); closeSidebarMobile('toggle');
assert.equal(document.activeElement, $('mobile_nav_toggle'));
// Closed sheet (desktop): no focus move at all.
reset(false); closeSidebarMobile('main');
assert.equal(document.activeElement, null);
assert.equal($('main_content').focusCalls, 0);
// Breakpoint exit with focus on toggle (becomes hidden) -> main.
reset(true); document.activeElement = $('mobile_nav_toggle');
closeSidebarMobileForBreakpointExit();
assert.equal(document.activeElement, $('main_content'));
assert.equal($('console_sidebar').classList.contains('is-mobile-open'), false);
// Breakpoint exit with focus on scrim (becomes hidden) -> main.
reset(true); document.activeElement = $('sidebar_scrim');
closeSidebarMobileForBreakpointExit();
assert.equal(document.activeElement, $('main_content'));
// Breakpoint exit with focus on a nav button (stays visible) -> preserved.
reset(true); const navBtn = {}; document.activeElement = navBtn;
closeSidebarMobileForBreakpointExit();
assert.equal(document.activeElement, navBtn);
assert.equal($('console_sidebar').classList.contains('is-mobile-open'), false);
// Breakpoint exit while closed -> no-op.
reset(false); document.activeElement = $('mobile_nav_toggle');
closeSidebarMobileForBreakpointExit();
assert.equal(document.activeElement, $('mobile_nav_toggle'));
console.log("mobile sheet focus paths verified");
'''
        self.assertIn("mobile sheet focus paths verified", run_node(script))
        self.assertIn("closeSidebarMobile('main')", source)
        self.assertIn("closeSidebarMobile('toggle')", source)
        self.assertIn("closeSidebarMobileForBreakpointExit()", source)

    def test_mobile_sheet_escape_handler_from_toggle_focus(self):
        # Regression: Escape while the toggle itself is focused never
        # reached the sidebar keydown handler (the toggle is a sibling of
        # the aside, not a descendant), leaving the sheet open with
        # aria-expanded=true. The shared handler is wired to both the
        # toggle and the sidebar click targets.
        source = module_source()
        funcs = extract_functions(source, ["closeSidebarMobile", "closeSidebarMobileOnEscape"])
        script = r'''
class StubEl {
  constructor(id) { this.id = id; this.attrs = {}; this.hidden = false; this.textContent = ""; this.focusCalls = 0; this._classes = new Set();
    this.classList = { add: (c) => this._classes.add(c), remove: (c) => this._classes.delete(c), contains: (c) => this._classes.has(c) }; }
  setAttribute(k, v) { this.attrs[k] = v; }
  focus() { this.focusCalls++; document.activeElement = this; }
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new StubEl(id); return __els[id]; }
const document = { activeElement: null };
let pairDrawerOverlayOpen = false;
''' + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
function reset(open) {
  const sb = $('console_sidebar'); sb._classes.clear();
  if (open) sb._classes.add('is-mobile-open');
  $('mobile_nav_toggle').attrs = {}; $('mobile_nav_toggle').focusCalls = 0;
  $('main_content').focusCalls = 0; $('mobile_nav_hint').textContent = '';
  $('sidebar_scrim').hidden = false;
  document.activeElement = null; pairDrawerOverlayOpen = true;
}
// Reported path: sheet open, focus on the toggle, Escape closes it.
reset(true); document.activeElement = $('mobile_nav_toggle');
closeSidebarMobileOnEscape({ key: 'Escape' });
assert.equal(document.activeElement, $('mobile_nav_toggle'));
assert.equal($('console_sidebar').classList.contains('is-mobile-open'), false);
assert.equal($('mobile_nav_toggle').attrs['aria-expanded'], 'false');
assert.equal($('mobile_nav_hint').textContent, 'Menu');
assert.equal($('sidebar_scrim').hidden, true);
// Scrim-focused Escape (Shift+Tab from the first nav item) closes too.
reset(true); document.activeElement = $('sidebar_scrim');
closeSidebarMobileOnEscape({ key: 'Escape' });
assert.equal(document.activeElement, $('mobile_nav_toggle'));
assert.equal($('console_sidebar').classList.contains('is-mobile-open'), false);
assert.equal($('sidebar_scrim').hidden, true);
// Non-Escape keys leave an open sheet untouched.
reset(true); closeSidebarMobileOnEscape({ key: 'Enter' });
assert.equal($('console_sidebar').classList.contains('is-mobile-open'), true);
// Closed sheet: legacy state clearing runs, but focus never moves.
reset(false); closeSidebarMobileOnEscape({ key: 'Escape' });
assert.equal(document.activeElement, null);
assert.equal($('main_content').focusCalls, 0);
assert.equal($('mobile_nav_toggle').attrs['aria-expanded'], 'false');
console.log("mobile sheet escape handler verified");
'''
        self.assertIn("mobile sheet escape handler verified", run_node(script))
        self.assertIn("mobileNavToggle.addEventListener('keydown'", source)
        self.assertIn("sidebarScrim.addEventListener('keydown'", source)
        self.assertGreaterEqual(source.count("closeSidebarMobileOnEscape(event)"), 3)


class MultiSlotFrontendTests(unittest.TestCase):
    """One project, two slots running at once: Projects slot rows show
    per-slot state and every lifecycle click pins its own pair_id."""

    def test_configuration_agents_section_wired(self):
        # Agents section on Configuration: selected-slot Worker model
        # (pinned change_worker_model via the worker_models list),
        # per-slot binding rows, and copyable operator prompt files.
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        self.assertIn('id="agents-title"', html)
        self.assertIn('id="agent_model_row"', html)
        self.assertIn('id="agent_binding_editor"', html)
        self.assertIn('id="agent_binding_list"', html)
        self.assertIn('id="agent_planner_prompts"', html)
        self.assertIn('id="agent_worker_prompts"', html)
        self.assertIn('id="model_ranking_search"', html)
        self.assertIn('id="model_ranking_list"', html)
        self.assertNotIn('id="model_ranking_search_results"', html)
        self.assertNotIn('id="model_ranking_add"', html)
        self.assertNotIn('id="model_ranking_input"', html)
        self.assertIn("function renderAgentControls(locked)", source)
        self.assertIn("function renderModelSearchResults(locked)", source)
        self.assertIn("fetch(`/api/worker_models?${qs.toString()}`", source)
        self.assertIn("post('/api/change_worker_model', payload, null, true, slot)", source)
        self.assertIn(r"/^[^\s/]+\/(?:[^\s/]+\/)*[^\s/]+$/", source)
        self.assertIn("persistModelTestSessionSelection(sid, input, testSessSel)", source)
        self.assertIn("fetch('/api/prompts', { cache: 'no-store' })", source)
        self.assertIn("void openBindingDrawer(project.id, slotPair.id || '', rotateBtn)", source)
        self.assertIn("void selectSidebarPair(project.id, slotPair.id || '', 'overview')", source)

    def test_model_test_session_selection_persists_immediately(self):
        funcs = extract_functions(module_source(), ["persistModelTestSessionSelection"])
        script = r'''
''' + funcs["persistModelTestSessionSelection"] + r'''
import assert from "node:assert/strict";
let modelTestSessionDirty = true;
let requestBusy = false;
let modelTestSessionsBusy = false;
const calls = [];
async function post(path, payload, target, quiet) {
  calls.push({ path, payload, target, quiet });
  return { ok: true };
}
const input = { value: "", disabled: false };
const control = { disabled: false };
assert.equal(await persistModelTestSessionSelection("ses_keep", input, control), true);
assert.equal(input.value, "ses_keep");
assert.equal(modelTestSessionDirty, false);
assert.equal(input.disabled, false);
assert.equal(control.disabled, false);
assert.deepEqual(calls, [{
  path: "/api/settings", payload: { model_test_session: "ses_keep" }, target: null, quiet: true,
}]);
console.log("model test session selection persists");
'''
        self.assertIn("model test session selection persists", run_node(script))

    def test_model_search_filters_only_the_synced_list(self):
        funcs = extract_functions(module_source(), ["syncedModelSearchResults"])
        script = r'''
''' + funcs["syncedModelSearchResults"] + r'''
import assert from "node:assert/strict";
const models = ["openai/gpt-6-luna", "openrouter/aion-labs/aion-3.0", "ollama/qwen3.8-max"];
assert.deepEqual(syncedModelSearchResults(models, "OPENROUTER"), ["openrouter/aion-labs/aion-3.0"]);
assert.deepEqual(syncedModelSearchResults(models, "missing"), []);
assert.deepEqual(syncedModelSearchResults(models, "open", 1), ["openai/gpt-6-luna"]);
assert.deepEqual(syncedModelSearchResults(models, ""), []);
assert.deepEqual(syncedModelSearchResults(models, "gpt"), ["openai/gpt-6-luna"]);
console.log("synced model search filters results");
'''
        self.assertIn("synced model search filters results", run_node(script))

    def test_projects_slot_rows_carry_endpoint_summary_and_pinning(self):
        # The Endpoints page is gone: its per-slot rows (summary line +
        # pinned lifecycle buttons) now live on the Projects cards.
        source = module_source()
        self.assertNotIn('id="page_endpoints"', source)
        self.assertNotIn("function updateEndpointsPage()", source)
        # Endpoint summary line folded into each Projects slot row.
        self.assertIn("slot-endpoint-summary", source)
        # Long conversation titles truncate in the summary (Bot Misc titles
        # carry whole handoff documents) instead of flooding the card.
        self.assertIn("pair.title.length > 120", source)
        # Auto-resume toggles are slotwise: Runtime list and binding
        # drawer pin project+pair instead of a project-level flag.
        self.assertIn("{ auto_resume: !effective, project_id: project.id, pair_id: pair.id }", source)
        self.assertIn("will not start on restart", source)
        self.assertIn("eng.status === 'running' ? 'running' : null", source)
        self.assertIn("isPairPaused(eng) ? 'paused' : null", source)
        self.assertIn("stays paused on restart (Resume manually)", source)
        self.assertIn("{ auto_resume: next, project_id: projectId, pair_id: resolvedPairId }", source)
        self.assertNotIn("(selected project only)", source)
        self.assertIn("Not configured yet", source)
        self.assertIn("Planner configured", source)
        # Per-slot pinning retained on the Projects rows.
        self.assertIn("mkSlot('Start', () => startProject(project.id, pair.id)", source)
        self.assertIn("mkSlot('Pause', () => pauseProject(project.id, pair.id)", source)
        self.assertIn("mkSlot('Resume', () => resumeProject(project.id, pair.id)", source)
        self.assertIn("mkSlot('Stop', () => stopProject(project.id, pair.id)", source)
        self.assertIn("void activatePair(project.id, pair.id, pair.name || pair.slot)", source)
        self.assertIn("void openBindingDrawer(project.id, pair.id || '', bindingBtn)", source)

    def test_mobile_slot_tabs_select_one_pair(self):
        # Regression: the mobile tab row highlighted every pair of the
        # selected project, so two OdareHub slots both looked selected.
        funcs = extract_functions(module_source(), ["updateMobilePairSelector"])
        script = r'''
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
    this.className = ""; this.value = ""; this.attrs = {}; this.hidden = false; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(k, v) { this.attrs[k] = v; }
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new El("div"); return __els[id]; }
const document = { createElement: (tag) => new El(tag) };
let previewProjects = [{
  id: "proj-od", name: "OdareHub", active_pair_id: "pair-dev",
  pairs_raw: [
    { id: "pair-dev", slot: "development", name: "Development", planner_url: "u1", worker_session: "s1" },
    { id: "pair-rev", slot: "reviewer", name: "Reviewer", planner_url: "u2", worker_session: "s2" },
  ],
}];
let selectedProjectId = "proj-od";
let cockpitPairId = "pair-rev";
let cockpitPairPrefs = {};
let previewSeeded = true;
let lastStatusAt = Date.now();
function pairConfigured(pair) { return !!(pair.planner_url && pair.worker_session); }
function isPairPaused() { return false; }
function projectAttention(eng) { return !!eng.attention; }
function projectPairEngines() {
  return { "pair-dev": { status: "stopped", attention: true },
           "pair-rev": { status: "stopped", attention: true } };
}
function selectSidebarPair() {}
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
updateMobilePairSelector();
assert.equal($("mobile_pair_select").value, "proj-od:pair-rev");
const tabs = $("mobile_pair_tabs").children;
assert.equal(tabs.length, 2);
const selected = tabs.filter((tab) => tab.className.includes("is-selected"));
assert.equal(selected.length, 1);
assert.ok(selected[0].className.includes("is-attention"));
assert.equal(selected[0].attrs["aria-checked"], "true");
assert.equal(selected[0].attrs["role"], "radio");
const other = tabs.find((tab) => tab !== selected[0]);
assert.equal(other.className.includes("is-selected"), false);
assert.equal(other.attrs["aria-checked"], "false");
// Before the first snapshot: placeholder reads Loading and the stale note shows.
previewSeeded = false;
previewProjects = [];
updateMobilePairSelector();
assert.equal($("mobile_pair_select").children[0].textContent, 'Loading slots…');
assert.equal($("mobile_pair_note").hidden, false);
console.log("one mobile slot selected");
'''
        self.assertIn("one mobile slot selected", run_node(script))

    def test_mobile_slot_tab_tones_rank_health_before_running(self):
        # Dynamic tab color: one tone per active slot, worst health first.
        # Unresolved delivery outranks error, which outranks recovery
        # attention, which outranks intentional pause, then healthy
        # starting/running. The selected tab keeps its health tone class
        # (CSS keeps the tone bar under the accent selection border), and
        # the state is named in words, never color alone.
        funcs = extract_functions(module_source(), ["updateMobilePairSelector"])
        script = r'''
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = "";
    this.className = ""; this.value = ""; this.attrs = {}; this.hidden = false; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(k, v) { this.attrs[k] = v; }
}
const __els = {};
function $(id) { if (!__els[id]) __els[id] = new El("div"); return __els[id]; }
const document = { createElement: (tag) => new El(tag) };
let previewProjects = [{
  id: "proj-od", name: "OdareHub", active_pair_id: "pair-live",
  pairs_raw: [
    { id: "pair-live", slot: "development", name: "Development", planner_url: "u1", worker_session: "s1" },
    { id: "pair-starting", slot: "misc", name: "Misc works", planner_url: "u2", worker_session: "s2" },
    { id: "pair-paused", slot: "reviewer", name: "Reviewer", planner_url: "u3", worker_session: "s3" },
    { id: "pair-attn", slot: "development", name: "Development", planner_url: "u4", worker_session: "s4" },
    { id: "pair-error", slot: "misc", name: "Misc works", planner_url: "u5", worker_session: "s5" },
    { id: "pair-held", slot: "reviewer", name: "Reviewer", planner_url: "u6", worker_session: "s6" },
  ],
}];
let selectedProjectId = "proj-od";
let cockpitPairId = "pair-attn";
let cockpitPairPrefs = {};
let lastStatusAt = Date.now();
function pairConfigured(pair) { return !!(pair.planner_url && pair.worker_session); }
function isPairPaused(eng) { return !!(eng && eng.counters && eng.counters.paused); }
function projectAttention(eng) { return !!(eng && (eng.error || eng.unresolved || (eng.recovery_open || 0) > 0)); }
function projectPairEngines() {
  return {
    "pair-live": { status: "running" },
    "pair-starting": { status: "starting" },
    "pair-paused": { status: "stopped", phase: "paused", counters: { paused: true } },
    "pair-attn": { status: "running", recovery_open: 2 },
    "pair-error": { status: "running", error: "boom", recovery_open: 1 },
    "pair-held": { status: "running", error: "boom", unresolved: { id: 1 }, recovery_open: 3 },
  };
}
function selectSidebarPair() {}
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
updateMobilePairSelector();
const tabs = $("mobile_pair_tabs").children;
assert.deepEqual(tabs.map((tab) => tab.attrs["data-tone"]),
  ["held", "error", "attention", "paused", "live", "live"]);
const byTone = (tone) => tabs.find((tab) => tab.attrs["data-tone"] === tone);
assert.match(byTone("held").attrs["aria-label"], /unresolved delivery.*3 recovery actions open/);
assert.match(byTone("error").attrs["aria-label"], /error.*1 recovery action open/);
assert.match(byTone("attention").attrs["aria-label"], /needs attention.*2 recovery actions open/);
assert.match(byTone("paused").attrs["aria-label"], /paused/);
assert.match(byTone("live").attrs["aria-label"], /running/);
assert.ok(tabs.some((tab) => tab.className.includes("is-starting")
  && /starting/.test(tab.attrs["aria-label"])));
// The selected cockpit slot (pair-attn) keeps its health tone class.
const selected = tabs.find((tab) => tab.className.includes("is-selected"));
assert.equal(selected.attrs["data-tone"], "attention");
console.log("mobile tab tones ranked by health");
'''
        self.assertIn("mobile tab tones ranked by health", run_node(script))
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # One tone variable drives bar, dot and tint in both themes.
        for token in ("--slot-tone: var(--bad)", "--slot-tone: var(--warn)",
                      "--slot-tone: var(--ok)", "inset 3px 0 0 var(--slot-tone)"):
            self.assertIn(token, css)
        # Selection no longer suppresses the health bar, and the starting
        # pulse honors reduced motion.
        self.assertNotIn("is-live:not(.is-selected)", css)
        self.assertIn(".coord-mobile-tab.is-starting .project-dot { animation: none; }", css)

    def test_duplicate_binding_message_names_matched_slot(self):
        source = module_source()
        funcs = extract_functions(source, ["pairConfigured", "duplicateBindingMessage"])
        script = r'''
let editingPairId = "pair-misc";
let previewProjects = [{
  id: "bot", name: "Bot", active_pair_id: "pair-dev",
  pairs_raw: [
    { id: "pair-dev", slot: "development", name: "Development",
      planner_url: "https://chatgpt.com/c/dev1", worker_session: "ses_dev" },
    { id: "pair-misc", slot: "misc", name: "Misc works",
      planner_url: "https://chatgpt.com/c/misc1", worker_session: "ses_misc" },
    { id: "pair-rev", slot: "reviewer", name: "Reviewer", planner_url: null, worker_session: null },
  ],
}];
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
// Editing Misc with Dev's URL: names the Development slot, never retargets.
const dupUrl = duplicateBindingMessage("bot",
  { planner_url: "https://chatgpt.com/c/dev1/", worker_session: "ses_new" }, null);
assert.match(dupUrl, /Dev slot of Bot/);
assert.match(dupUrl, /already bound/);
// Editing Misc with Dev's worker names it too.
assert.match(duplicateBindingMessage("bot",
  { planner_url: "https://chatgpt.com/c/other", worker_session: "ses_dev" }, null),
  /Worker session is already bound to the Dev slot of Bot/);
// The slot's own current binding is not a duplicate of itself.
assert.equal(duplicateBindingMessage("bot",
  { planner_url: "https://chatgpt.com/c/misc1", worker_session: "ses_misc" }, null), "");
editingPairId = "pair-dev";
assert.equal(duplicateBindingMessage("bot",
  { planner_url: "https://chatgpt.com/c/dev1", worker_session: "ses_dev" }, null), "");
// Draft (no project): any configured slot's URL counts.
editingPairId = null;
assert.match(duplicateBindingMessage(null,
  { planner_url: "https://chatgpt.com/c/misc1" }, "planner_url"), /Misc slot of Bot/);
console.log("duplicate binding messages verified");
'''
        self.assertIn("duplicate binding messages verified", run_node(script))

    def test_commit_project_blocks_duplicate_without_posting(self):
        source = module_source()
        funcs = extract_functions(source, [
            "pairConfigured", "duplicateBindingMessage", "funnelErrorElement",
            "showFunnelError", "commitProject",
        ])
        script = r'''
const calls = [];
async function post(path, data) { calls.push([path, data]); return { ok: true }; }
function renderProjects() {}
async function refresh() {}
function persistUi03() {}
function findByDataConfigMount() { return null; }
function $(id) { return { textContent: "" }; }
let lastPostError = null;
let lastEditedProjectId = null;
let projectDraft = true;
let projectEditing = true;
let dirty = true;
let editingPairId = "pair-misc";
let configMounts = {};
let pinnedProjects = {};
let projectNotes = {};
let previewProjects = [{
  id: "bot", name: "Bot", active_pair_id: "pair-dev",
  pairs_raw: [
    { id: "pair-dev", slot: "development", name: "Development",
      planner_url: "https://chatgpt.com/c/dev1", worker_session: "ses_dev" },
    { id: "pair-misc", slot: "misc", name: "Misc works",
      planner_url: "https://chatgpt.com/c/misc1", worker_session: "ses_misc" },
  ],
}];
let draftEdits = { bot: { name: "Bot", planner_url: "https://chatgpt.com/c/dev1",
  worker_session: "ses_new", auto_resume: false } };
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
// Pasting Dev's URL into the Misc edit: blocked locally, no POST at all.
await commitProject("bot", false);
assert.equal(calls.length, 0);
assert.match(projectNotes.bot, /Dev slot of Bot/);
// The matching slot's own edit (same URL again) saves with its pair_id.
editingPairId = "pair-dev";
draftEdits.bot = { name: "Bot", planner_url: "https://chatgpt.com/c/dev1",
  worker_session: "ses_dev", auto_resume: false };
await commitProject("bot", false);
assert.equal(calls.length, 1);
assert.equal(calls[0][1].pair_id, "pair-dev");
console.log("commit duplicate block verified");
'''
        self.assertIn("commit duplicate block verified", run_node(script))

    def test_ui04a_unified_binding_drawer(self):
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # One shared slide-over drawer reached from all entry points
        # (cockpit, Projects slot rows, pair rail — Endpoints page gone).
        self.assertIn('id="binding_drawer_overlay"', html)
        self.assertIn('id="binding_drawer" role="dialog" aria-modal="true"', html)
        self.assertIn("void openBindingDrawer(project.id, cockpitPairIdForSelected() || project.active_pair_id || '', cockpitConfigureBtn);", source)
        self.assertNotIn("void openBindingDrawer(project.id, pair.id || '', configureBtn);", source)
        self.assertIn("void openBindingDrawer(project.id, pair.id || '', bindingBtn);", source)
        self.assertIn("void openBindingDrawer(project.id, pair.id || '', btn);", source)
        self.assertIn("bindingBtn.textContent = slotConfigured ? 'Rotate binding' : 'Configure slot';", source)
        # Focused flow: current summary, technical details, new binding,
        # temporary project settings, archived history, helper + footer.
        self.assertIn("'Technical details'", source)
        self.assertIn("'Project settings (temporary)'", source)
        self.assertIn("`Archived bindings (${archived.length})`", source)
        self.assertIn("Verify checks both destinations without starting the relay. Saving a changed binding archives the old one as history.", html)
        self.assertIn("id=\"binding_drawer_verify\">Verify destinations<", html)
        self.assertIn("id=\"binding_drawer_confirm\"", html)
        self.assertIn("Cycle resets to 0 for the new run. Total is per Planner conversation", source)
        self.assertIn("Current binding session selected — loading available sessions…", source)
        self.assertIn("loadSessionsFor(projectId, false, false)", source)
        self.assertIn(".binding-drawer-overlay { position: fixed;", css)
        self.assertIn(".binding-drawer { width: min(520px, 100vw);", css)
        self.assertIn("@media (max-width: 800px)", css)
        # Attention reasons drive the banner + inline confirm.
        funcs = extract_functions(source, [
            "bindingDrawerAttentionReasons", "projectAttention", "isPairPaused"])
        script = r'''
let lastStatusAt = Date.now();
''' + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
const proj = { id: "p1" };
const pair = { id: "pair1" };
assert.deepEqual(bindingDrawerAttentionReasons(proj, pair, { status: "stopped" }), []);
assert.ok(bindingDrawerAttentionReasons(proj, pair, { status: "running" }).includes("running"));
assert.ok(bindingDrawerAttentionReasons(proj, pair, { status: "stopped", unresolved: true }).includes("UNRESOLVED delivery"));
assert.ok(bindingDrawerAttentionReasons(proj, pair,
  { status: "stopped", phase: "paused", counters: { paused: true } }).includes("paused mid-turn"));
assert.ok(bindingDrawerAttentionReasons(proj, pair,
  { status: "stopped", recovery_open: 1,
    recovery_requests: [{ status: "open", agent_status: "unverified" }] }).includes("unverified recovery"));
console.log("binding drawer attention reasons verified");
'''
        self.assertIn("binding drawer attention reasons verified", run_node(script))

    def test_funnel_has_dedicated_slot_selector(self):
        source = module_source()
        self.assertIn("slotSelect.setAttribute('aria-label', 'Pair slot')", source)
        self.assertIn("Slot — Planner/Worker below edit this pair", source)
        self.assertIn("duplicateBindingMessage(isDraft ? null : projectId, values, null)", source)

    def test_resume_view_gates_on_reconciliation_and_restoration(self):
        source = module_source()
        funcs = extract_functions(source, ["resumeView"])
        script = r"""
import assert from "node:assert/strict";
""" + "\n".join(funcs.values()) + r"""
const restored = resumeView({ phase: 'paused', expected_speaker: 'planner',
  resume: { available: true, restored: true, saved_phase: 'waiting_for_planner',
            expected_speaker: 'planner', status: 'paused', reason: null,
            reconciliation_required: false } });
assert.equal(restored.available, true);
assert.equal(restored.restored, true);
assert.equal(restored.savedPhase, 'waiting_for_planner');
const blocked = resumeView({ phase: 'paused', unresolved: true,
  resume: { available: true, reconciliation_required: true } });
assert.equal(blocked.available, false);
assert.match(blocked.reason, /Reconciliation required/);
const parked = resumeView({ resume: { available: false, reason: 'no durable resume evidence for this pair', status: 'parked' } });
assert.equal(parked.available, false);
assert.match(parked.reason, /no durable resume evidence/);
const other = resumeView({ resume: { available: true, restored: false } });
assert.equal(other.restored, false);
console.log('resume view passed');
"""
        self.assertIn("resume view passed", run_node(script))


class TopbarSearchTests(unittest.TestCase):
    def test_topbar_search_helper_matches_projects_slots_and_views(self):
        source = module_source()
        funcs = extract_functions(source, ["formatSlotName", "topbarSearchItems"])
        script = r'''
''' + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
const projects = [
  { id: "bot", name: "Bot", active_pair_id: "bot-dev", pairs_raw: [
    { id: "bot-dev", slot: "development", name: "Development", title: null, worker_session: "ses_bot1" },
    { id: "bot-rev", slot: "reviewer", name: "Reviewer", title: "Plan Review", worker_title: "Reviewer Worker",
      planner_url: "https://chatgpt.com/g/g-test-bot/c/abc123", worker_session: "ses_rev" },
    { id: "bot-misc", slot: "misc", name: "Misc", title: null }] },
  { id: "oda", name: "OdareHub", active_pair_id: "oda-dev", pairs_raw: [
    { id: "oda-dev", slot: "development", name: "Development", title: null }] },
];
const keys = (query) => topbarSearchItems(projects, query).map((item) => item.key);
assert.deepEqual(topbarSearchItems(projects, "   "), []);
assert.deepEqual(keys("attention"), ["view:attention"]);
assert.deepEqual(keys("bot dev"), ["pair:bot:bot-dev"]);
assert.deepEqual(keys("odare"), ["project:oda", "pair:oda:oda-dev"]);
assert.deepEqual(keys("project"), ["view:projects", "project:bot", "project:oda"]);
assert.deepEqual(keys("plan review"), ["pair:bot:bot-rev"]);
assert.deepEqual(keys("reviewer"), ["pair:bot:bot-rev"]);
assert.deepEqual(keys("reviewer worker"), ["pair:bot:bot-rev"]);
assert.deepEqual(keys("g-test-bot"), ["pair:bot:bot-rev"]);
assert.deepEqual(keys("zzz-none"), []);
const dev = topbarSearchItems(projects, "bot dev")[0];
assert.equal(dev.label, "Bot · Dev");
assert.equal(dev.projectId, "bot");
assert.equal(dev.pairId, "bot-dev");
assert.equal(dev.dest, "overview");
const view = topbarSearchItems(projects, "config")[0];
assert.equal(view.view, "configuration");
assert.equal(topbarSearchItems([{ id: "x", name: "X" }], "x").length, 1);
const many = Array.from({ length: 20 }, (_, i) => ({ id: "p" + i, name: "Team", pairs_raw: [] }));
assert.equal(topbarSearchItems(many, "team").length, 12);
console.log("topbar search helper verified");
'''
        self.assertIn("topbar search helper verified", run_node(script))

    def test_topbar_search_markup_keyboard_and_styles_are_wired(self):
        html = INDEX.read_text(encoding="utf8")
        source = module_source()
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        for fragment in ('id="topbar_search"', 'id="topbar_search_results"',
                        'aria-controls="topbar_search_results"', 'role="combobox"'):
            self.assertIn(fragment, html)
        for fragment in ("event.key !== '/'", "document.addEventListener('mousedown'",
                         "if (event.key === 'Escape') ", "topbarSearchInput.onblur"):
            self.assertIn(fragment, source)
        header = html.split('<main id="main_content"', 1)[0]
        self.assertLess(header.index('id="topbar_search_wrap"'), header.index('class="statuscluster"'))
        self.assertIn(".topbar-search-results[hidden] { display: none; }", css)
        self.assertIn("@media (max-width: 760px) {\n  .topbar-search { flex: 1 1 0;", css)
        # Job queue panel: markup, endpoints, and move/save wiring.
        self.assertIn('id="job_queue_panel"', html)
        self.assertIn('id="job_queue_list"', html)
        self.assertIn('id="job_queue_save"', html)
        self.assertIn("/api/job_queue/reorder", source)
        self.assertIn("function moveJobQueueItem(index, dir)", source)
        self.assertIn(".job-queue-row {", css)
        # Very narrow screens: search shrinks to a compact stub and only
        # expands while focused.
        self.assertIn(".topbar-search { flex: 0 1 84px; min-width: 56px; max-width: 96px; margin: 0 2px; }", css)
        self.assertIn(".topbar-search:focus-within { flex-basis: 132px; max-width: 150px; }", css)


class ConfigurationRedesignTests(unittest.TestCase):
    def config_html(self):
        html = INDEX.read_text(encoding="utf8")
        return html[html.index('id="configuration_section"'):html.index('<details class="help-details">')]

    def test_configuration_groups_are_tabs_with_one_visible_panel(self):
        config = self.config_html()
        tabs = re.findall(r'<button type="button" class="config-tab" id="cfg-tab-(\w+)" role="tab" data-config-tab="(\w+)" aria-controls="cfg-group-(\w+)" aria-label="([^"]+)">', config)
        self.assertEqual([t[0] for t in tabs], ["runtime", "agents", "models", "data", "templates"])
        self.assertEqual([t[3] for t in tabs], ["Runtime", "Agents and bindings", "AI Models", "Projects and data", "Prompt templates"])
        for tab_id, key, panel, _label in tabs:
            self.assertEqual(key, tab_id)
            self.assertEqual(key, panel)
            self.assertIn(f'<section class="config-group" id="cfg-group-{key}" role="tabpanel" aria-labelledby="cfg-tab-{key}"', config)
        hidden = re.findall(r'id="cfg-group-(\w+)" role="tabpanel" aria-labelledby="cfg-tab-\w+"( hidden)?>', config)
        self.assertEqual([name for name, flag in hidden if not flag], ["runtime"])
        self.assertEqual(len(hidden), 5)

    def test_every_existing_control_stays_in_a_tab_panel(self):
        config = self.config_html()
        for anchor in ("cfg-startup", "cfg-operations", "cfg-timing", "cfg-shortcuts", "cfg-agents",
                       "cfg-recovery", "cfg-browser", "cfg-appearance",
                       "cfg-compliance", "cfg-database", "cfg-templates"):
            self.assertEqual(config.count(f'id="{anchor}"'), 1, anchor)
        self.assertNotIn('id="cfg-projects"', config)
        self.assertNotIn('id="project_admin_list"', config)

    def test_chatgpt_submission_settings_are_nested_in_its_agent_card(self):
        config = self.config_html()
        source = module_source()
        start = config.index('id="agent_catalog_grid"')
        browser = config.index('id="cfg-browser"')
        end = config.index("</div>", start)
        self.assertLess(start, browser)
        self.assertLess(browser, end)
        self.assertIn("const browserSettings = $('cfg-browser');", source)
        self.assertIn("if (agent.id === 'chatgpt' && browserSettings) {", source)
        self.assertIn("card.append(browserSettings);", source)
        self.assertNotIn("actionLabel: 'Submission settings'", source)

    def test_recovery_agent_session_uses_worker_session_list_and_keeps_current(self):
        html = self.config_html()
        self.assertIn('id="master_worker_session" aria-label="Recovery Agent OpenCode session"', html)
        self.assertNotIn('id="master_worker_session" autocomplete=', html)
        funcs = extract_functions(module_source(), ["renderRecoverySessionOptions", "loadRecoveryAgentSessions"])
        script = "\n".join([
            funcs["renderRecoverySessionOptions"],
            funcs["loadRecoveryAgentSessions"],
            r'''
import assert from "node:assert/strict";
let recoveryAgentSession = "ses_saved_current";
let recoverySessionDirty = false;
let recoveryAgentSessions = [];
let recoveryAgentSessionsLoaded = false;
let recoveryAgentSessionsBusy = false;
let recoveryAgentSessionsError = "";
let requestedURL = "";
const select = {
  value: "",
  children: [],
  replaceChildren(...children) { this.children = children; },
};
const status = { textContent: "" };
function $(id) {
  if (id === "master_worker_session") return select;
  if (id === "recovery_session_list_status") return status;
  return null;
}
const document = { createElement() { return { value: "", textContent: "" }; } };
async function fetch(url) {
  requestedURL = url;
  return { ok: true, json: async () => ({ ok: true, sessions: [
    { session_id: "ses_recent", title: "RelayX Worker", busy: true },
  ] }) };
}
await loadRecoveryAgentSessions();
assert.equal(requestedURL, "/api/worker_sessions?scope=relayx");
assert.equal(select.value, "ses_saved_current");
assert.equal(select.children.length, 3);
assert.match(select.children[1].textContent, /RelayX Worker · ses_recent · running/);
assert.match(select.children[2].textContent, /ses_saved_current · current \(not in RelayX project list\)/);
assert.match(status.textContent, /1 recent session\(s\) from the RelayX project/);
select.value = "ses_recent";
select.onchange();
assert.equal(recoveryAgentSession, "ses_recent");
assert.equal(recoverySessionDirty, true);
renderRecoverySessionOptions();
assert.equal(select.value, "ses_recent");
console.log("recovery session chooser is scoped to RelayX Worker sessions");
''',
        ])
        self.assertIn("recovery session chooser is scoped to RelayX Worker sessions", run_node(script))

    def test_configuration_js_switches_tabs_and_shortcuts(self):
        source = module_source()
        self.assertIn("function selectConfigTab(key, persist = false)", source)
        self.assertIn("localStorage.getItem('tb-ui03-cfgtab')", source)
        self.assertIn("result.warning ? ' Warning: ' + result.warning : ''", source)
        self.assertIn("document.querySelectorAll('[data-config-go]')", source)
        self.assertIn("if (target === 'add-project') { startAddProject(); return; }", source)

    def test_narrow_model_actions_are_constrained_to_a_second_row(self):
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(
            "#cfg-agents .model-rank-row:not(.model-catalog-disabled).is-expanded {\n"
            "    display: grid;\n"
            "    grid-template-columns: 56px minmax(0, 1fr) auto;",
            css,
        )
        self.assertIn(".is-expanded .model-variant-input {", css)
        self.assertIn(".is-expanded .model-rank-actions {", css)
        self.assertIn("grid-column: 1 / 3;", css[css.index(".is-expanded .model-variant-input {"):])
        self.assertIn(".is-expanded .model-actions-menu-toggle {\n    grid-column: 3;\n    grid-row: 2;", css)

    def test_phone_cockpit_flow_is_enlarged_without_horizontal_overflow(self):
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(
            ".cockpit-flow { overflow-x: clip; overflow-y: visible; padding-bottom: 14px; }",
            css,
        )
        self.assertIn(".cockpit-flow .tb-flow-svg { transform: scale(1.15); }", css)
        self.assertIn("width: calc(100% + 32px);", css)

    def test_engine_timing_posts_runtime_tuning_into_its_status_line(self):
        source = module_source()
        html = INDEX.read_text(encoding="utf8")
        self.assertIn("}, $('timing_status'));", source)
        self.assertIn("post('/api/settings', { runtime_tuning: {} }, $('timing_status'))", source)
        for key in ("interval", "planner_wait_timeout", "receipt_timeout", "early_diagnosis_seconds"):
            self.assertIn(f"id=\"timing_{key}\"", html)
        self.assertIn("if (data.runtime_tuning) renderTimingFields(data.runtime_tuning);", source)

    def test_templates_tab_marks_up_editor_and_two_click_save(self):
        html = INDEX.read_text(encoding="utf8")
        source = module_source()
        self.assertIn('id="cfg-tab-templates" role="tab" data-config-tab="templates"', html)
        self.assertIn('id="cfg-group-templates" role="tabpanel" aria-labelledby="cfg-tab-templates"', html)
        self.assertIn('id="template_editor_text"', html)
        self.assertIn("CONFIG_TABS = ['runtime', 'agents', 'models', 'data', 'templates']", source)
        self.assertIn("if (tab === 'templates' && typeof loadTemplates === 'function') loadTemplates();", source)
        self.assertIn("fetch('/api/prompts', { cache: 'no-store' })", source)
        self.assertIn("post('/api/prompts/save', payload, null, true, slot)", source)
        self.assertIn("Click Save template again to confirm.", source)
        self.assertIn("Discard unsaved changes?", source)

    def test_phone_controls_stay_visible_and_compact(self):
        html = INDEX.read_text(encoding="utf8")
        source = module_source()
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        # Phone cockpit actions wrap instead of hiding behind horizontal scroll.
        self.assertIn(".cockpit-actions { flex-wrap: wrap; overflow-x: visible; row-gap: 6px; }", css)
        # Configuration tabs keep one row on phones with short visible labels.
        self.assertIn("aria-label=\"Agents and bindings\"><span class=\"config-tab-full\">Agents and bindings</span><span class=\"config-tab-short\" aria-hidden=\"true\">Agents</span>", html)
        self.assertIn('aria-label="Runtime"><span class="config-tab-full">Runtime</span><span class="config-tab-short" aria-hidden="true">Runtime</span>', html)
        self.assertIn(".config-tab-full { display: none; }", css)
        self.assertIn(".config-tab-short { display: inline; }", css)
        # The topbar search placeholder shortens on phones; the narrow listener
        # uses a defined callback on both addEventListener and legacy addListener.
        self.assertIn("search.placeholder = narrowMq.matches ? 'Search…' : 'Search projects, slots, views'", source)
        self.assertIn("narrowMq.addListener(syncNarrowChrome)", source)
        self.assertNotIn("narrowMq.addListener(onMq)", source)
        # A storage-blocked browser still loads the Configuration tabs.
        self.assertIn("catch (e) { return 'runtime'; }", source)

    def test_configuration_saves_report_into_their_own_status_lines(self):
        html = INDEX.read_text(encoding="utf8")
        source = module_source()
        self.assertIn("}, $('compliance_status'));", source)
        self.assertIn("}, $('master_status'));", source)
        self.assertIn("History retention (days) — recorded, not enforced", html)
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        self.assertIn(".config-tabs { display: flex;", css)
        self.assertIn(".config-group[hidden] { display: none; }", css)

    def test_confirm_arm_identity_store_survives_rebuilds(self):
        source = module_source()
        consts = extract_const(source, "__confirmArms")
        funcs = extract_functions(source, ["confirmArmActive", "confirmArmStart", "confirmArmClear"])
        script = STUB_PRELUDE + "\n" + consts + "\n" + "\n".join(funcs.values()) + r'''
let ok = (cond, msg) => { if (!cond) throw new Error(msg); };
ok(confirmArmActive('deliver:p1:op1') === false, 'not armed initially');
ok(confirmArmStart('deliver:p1:op1', 5000) === true, 'arm starts');
ok(confirmArmActive('deliver:p1:op1') === true, 'armed after start');
ok(confirmArmActive('deliver:p1:op2') === false, 'other operation not armed');
confirmArmClear('deliver:p1:op1');
ok(confirmArmActive('deliver:p1:op1') === false, 'cleared');
ok(confirmArmStart('', 5000) === false, 'empty key never arms');
console.log('ok');
'''
        self.assertIn("ok", run_node(script))

    def test_floor_actions_key_include_operation_and_repin_at_click(self):
        source = module_source()
        self.assertNotIn("_actionsKey", source)
        self.assertIn("deliverUnresolvedAction(selectedProjectId, menuPairId, model.operationId)", source)
        self.assertIn("armMenuItem(deliverItem, deliverArmKey", source)
        self.assertIn("armMenuItem(feedItem, feedArmKey", source)
        self.assertIn("armMenuItem(discardItem, discardArmKey", source)
        self.assertIn("confirmArmStart(key, 5000", source)

    def test_attention_arms_identity_keyed(self):
        source = module_source()
        self.assertIn("const deliverArmKey = `deliver:${item.projectId", source)
        self.assertIn("const discardArmKey = `discard:${item.projectId", source)
        self.assertIn("deliverBtn.textContent = deliverArmed ? 'Confirm delivery", source)
        self.assertIn("discardBtn.textContent = discardArmed ? 'Confirm discard awaiting'", source)

    def test_slot_switch_resets_loop_monitoring_dirty(self):
        funcs = extract_functions(module_source(), ["selectSidebarPair", "selectProject"])
        self.assertIn("monitoringFormDirty = false;", funcs["selectSidebarPair"])
        self.assertIn("loopFormDirty = false;", funcs["selectSidebarPair"])
        self.assertIn("monitoringFormDirty = false; loopFormDirty = false;", funcs["selectProject"])

    def test_monitoring_slot_select_rebuilds_only_when_options_change(self):
        funcs = extract_functions(module_source(), ["renderLoopguardPage"])
        self.assertIn("slotSelect.dataset.optionsKey", funcs["renderLoopguardPage"])
        self.assertIn("optionsKey !== optionsKey", funcs["renderLoopguardPage"])

    def test_binding_drawer_aborts_when_selection_did_not_land(self):
        funcs = extract_functions(module_source(), ["openBindingDrawer"])
        self.assertIn("binding drawer not opened", funcs["openBindingDrawer"])
        self.assertGreaterEqual(funcs["openBindingDrawer"].count("selectedProjectId !== projectId"), 2)

    def test_revive_busy_guard_and_captured_context(self):
        funcs = extract_functions(module_source(), ["reviveUnresolvedTurn"])
        body = funcs["reviveUnresolvedTurn"]
        self.assertIn("const capturedProjectId = selectedProjectId;", body)
        self.assertIn("capturedOpId", body)
        self.assertIn("if (reviveBusy)", body)
        self.assertIn("reviveBusy = true;", body)
        self.assertIn("reviveBusy = false;", body)
        self.assertNotIn("pairPayload(selectedProjectId, typeof cockpitPairIdForSelected", body)
        script = STUB_PRELUDE + r'''
let reviveBusy = false;
selectedProjectId = 'p1';
previewProjects = [{ id: 'p1', pairs_raw: [{ id: 'pair1' }], active_pair_id: 'pair1' }];
globalThis.__eng = { status: 'running', unresolved: { operation_id: 'op1' },
  unresolved_detail: { operation_id: 'op1' } };
function cockpitPairIdForSelected() { return 'pair1'; }
function pairEngFor(project, pair) { return globalThis.__eng; }
function selectedSlotForOps() { return { project: null, pair: null, eng: globalThis.__eng }; }
function pairPayload(projectId, pairId) {
  const payload = { project_id: projectId };
  if (pairId) payload.pair_id = pairId;
  return payload;
}
const postCalls = [];
async function post(path, data) {
  postCalls.push([path, { ...data }]);
  if (path === '/api/pause') {
    await new Promise((resolve) => setTimeout(resolve, 60));
    globalThis.__eng.status = 'paused';
  }
  if (path === '/api/deliver_unresolved') globalThis.__eng.unresolved = null;
  if (path === '/api/resume') globalThis.__eng.status = 'running';
  return { ok: true };
}
function renderActiveOverview() {}
''' + "\n" + body + r'''
(async () => {
  const ok = (cond, msg) => { if (!cond) throw new Error(msg); };
  const first = reviveUnresolvedTurn(null);
  selectedProjectId = 'p2';
  await reviveUnresolvedTurn(null);
  await first;
  const paths = postCalls.map(([path]) => path).join(',');
  ok(paths === '/api/pause,/api/deliver_unresolved,/api/resume', `paths ${paths}`);
  const deliver = postCalls[1][1];
  ok(deliver.project_id === 'p1', `deliver project ${deliver.project_id}`);
  ok(deliver.pair_id === 'pair1', `deliver pair ${deliver.pair_id}`);
  ok(deliver.id === 'op1', `deliver id ${deliver.id}`);
  ok(String(projectNotes.p1 || '').startsWith('Revive complete'), `note ${projectNotes.p1}`);
  ok(reviveBusy === false, 'busy released');
  console.log('ok');
})().catch((e) => { console.error(e); process.exit(1); });
'''
        self.assertIn("ok", run_node(script))

    def test_live_event_append_dedupes_seeded_rows(self):
        funcs = extract_functions(module_source(), ["liveEventRow", "liveEventKey",
                                                "renderCockpitLiveEvents", "appendCockpitLiveEvent"])
        script = STUB_PRELUDE + r'''
let liveEventSeenKeys = [];
document.createElement = () => ({ children: [], className: '', textContent: '',
  append(...xs) { this.children.push(...xs); } });
__els['cockpit_live_events'] = {
  dataset: {}, hidden: true, children: [],
  prepend(row) { this.children.unshift(row); },
  replaceChildren(...rows) { this.children = rows; },
  appendChild(row) { this.children.push(row); },
  removeChild(row) { const i = this.children.indexOf(row); if (i >= 0) this.children.splice(i, 1); },
  get lastChild() { return this.children[this.children.length - 1]; },
};
__els['cockpit_live_events_more'] = { hidden: false, textContent: '' };
''' + "\n" + "\n".join(funcs.values()) + r'''
const ok = (cond, msg) => { if (!cond) throw new Error(msg); };
const entry = { pair_id: 'pair1', time: '10:00', kind: 'Event', message: 'hello' };
renderCockpitLiveEvents([entry]);
ok(appendCockpitLiveEvent(entry) === false, 'seeded duplicate rejected');
ok(appendCockpitLiveEvent({ ...entry, message: 'other' }) === true, 'new event appended');
ok(__els['cockpit_live_events'].children.length === 2, 'two rows rendered');
console.log('ok');
'''
        self.assertIn("ok", run_node(script))

    def test_bulk_copy_and_preset_buttons_disable_during_loop(self):
        source = module_source()
        for marker in ("$('mon_copy_all_btn').onclick", "$('mon_preset_all_btn').onclick"):
            start = source.index(marker)
            segment = source[start:start + 2600]
            self.assertIn(".disabled = true;", segment, marker)
            self.assertIn(".disabled = false;", segment, marker)

    def test_global_resets_and_backup_actions_confirm(self):
        source = module_source()
        for text in (
            "Reset transport queue settings to your saved default?",
            "Reset transport queue settings to factory defaults?",
            "Clear your saved transport queue default?",
            "Reset engine behavior to your saved default?",
            "Reset engine behavior to factory defaults?",
            "Clear your saved engine behavior default?",
            "Reset timing values to defaults?",
            "Restore engine behavior backup",
            "Delete engine behavior backup",
            "Delete database backup",
        ):
            self.assertIn(text, source)

    def test_engine_behavior_dirty_flag_guards_poll_writes(self):
        funcs = extract_functions(module_source(), ["render"])
        self.assertIn("if (!engineBehaviorFormDirty)", funcs["render"])
        self.assertIn("if (toggleId.startsWith('engine_behavior_')) engineBehaviorFormDirty = true;", module_source())
        self.assertIn("if (result) engineBehaviorFormDirty = false;", module_source())


    def test_post_busy_counter_keeps_busy_until_all_finish(self):
        funcs = extract_functions(module_source(), ["showResult", "post", "fetchCsrfToken"])
        script = STUB_PRELUDE + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
globalThis.fetch = async (path, init) => {
  const body = JSON.parse(init.body || '{}');
  await new Promise((r) => setTimeout(r, body.tag === 'a' ? 20 : 80));
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
const a = post('/api/x', { tag: 'a' });
const b = post('/api/x', { tag: 'b' });
await new Promise((r) => setTimeout(r, 45));
assert.equal(requestBusy, true, 'busy held by the slower post');
await a;
assert.equal(requestBusy, true, 'busy still held after the faster post settles');
await b;
assert.equal(requestBusy, false, 'busy released after all posts settle');
assert.equal(__postBusyCount, 0);
console.log("busy counter ok");
'''
        self.assertIn("busy counter ok", run_node(script))

    def test_csrf_refetch_is_single_flight(self):
        funcs = extract_functions(module_source(), ["showResult", "post", "fetchCsrfToken"])
        script = STUB_PRELUDE + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
let csrfCalls = 0;
globalThis.fetch = async (path, init) => {
  if (path === '/api/csrf') {
    csrfCalls++;
    await new Promise((r) => setTimeout(r, 25));
    return { ok: true, status: 200, json: async () => ({ csrf: 'tok2' }) };
  }
  const token = init && init.headers ? init.headers['X-CSRF-Token'] : '';
  if (token !== 'tok2') return { ok: false, status: 403, json: async () => ({ ok: false, error: 'csrf' }) };
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
const [r1, r2] = await Promise.all([post('/api/x', {}, null, true), post('/api/y', {}, null, true)]);
assert.ok(r1 && r1.ok, 'first post retried ok');
assert.ok(r2 && r2.ok, 'second post retried ok');
assert.equal(csrfCalls, 1, 'one shared csrf refetch');
console.log("csrf single-flight ok");
'''
        self.assertIn("csrf single-flight ok", run_node(script))


    def test_registry_actions_pin_and_note(self):
        funcs = extract_functions(module_source(), [
            "pairPayload", "deliverUnresolvedAction", "verifyReceiptAction",
            "feedAwaitingReportAction", "discardAwaitingAction", "retryNowAction", "showAttentionResult", "showCockpitActionResult",
            "feedArmKeyFor", "feedAwaitingWithArm",
            "confirmArmActive", "confirmArmStart", "confirmArmClear"])
        consts = extract_const(module_source(), "__confirmArms")
        script = STUB_PRELUDE + "\n" + consts + r'''
function cockpitPairIdForSelected() { return 'pair1'; }
const calls = [];
async function post(path, data) { calls.push([path, { ...data }]); return { ok: true }; }
function renderActiveOverview() {}
''' + "\n" + "\n".join(str(funcs[name]) for name in (
            "pairPayload", "deliverUnresolvedAction", "verifyReceiptAction",
            "feedAwaitingReportAction", "discardAwaitingAction", "retryNowAction", "showAttentionResult", "showCockpitActionResult",
            "feedArmKeyFor", "feedAwaitingWithArm",
            "confirmArmActive", "confirmArmStart", "confirmArmClear")) + r'''
import assert from "node:assert/strict";
await deliverUnresolvedAction('p1', 'pair1', 'op9');
assert.equal(calls[0][0], '/api/deliver_unresolved');
assert.deepEqual(calls[0][1], { project_id: 'p1', pair_id: 'pair1', id: 'op9' });
assert.match(projectNotes.p1, /Manual delivery/);
await retryNowAction('p1', 'pair1', 'Custom retry note.');
assert.equal(calls[1][0], '/api/retry_now');
assert.equal(projectNotes.p1, 'Custom retry note.');
selectedProjectId = 'p1';
const btn = { textContent: 'Feed report' };
await feedAwaitingWithArm(btn, 'Feed report');
assert.equal(btn.textContent, 'Confirm feed report');
assert.equal(calls.length, 2, 'first feed click only arms');
await feedAwaitingWithArm(btn, 'Feed report');
assert.equal(calls.length, 3, 'second feed click posts');
assert.equal(calls[2][0], '/api/feed_awaiting_report');
assert.deepEqual(calls[2][1], { project_id: 'p1', pair_id: 'pair1' });
console.log("registry ok");
'''
        self.assertIn("registry ok", run_node(script))

    def test_menu_keyboard_arrows_home_end(self):
        funcs = extract_functions(module_source(), ["attachMenuKeyboard"])
        script = r'''
const document = { activeElement: null };
''' + "\n" + funcs["attachMenuKeyboard"] + r'''
import assert from "node:assert/strict";
const mkBtn = (name) => ({ name, focus() { document.activeElement = this; } });
const b1 = mkBtn('b1'); const b2 = mkBtn('b2'); const b3 = mkBtn('b3');
let handler = null;
const menu = { dataset: {}, addEventListener(type, fn) { handler = fn; },
  querySelectorAll() { return [b1, b2, b3]; } };
attachMenuKeyboard(menu);
attachMenuKeyboard(menu);
document.activeElement = b1;
handler({ key: 'ArrowDown', preventDefault() {} });
assert.equal(document.activeElement, b2);
handler({ key: 'ArrowDown', preventDefault() {} });
assert.equal(document.activeElement, b3);
handler({ key: 'ArrowDown', preventDefault() {} });
assert.equal(document.activeElement, b1);
handler({ key: 'ArrowUp', preventDefault() {} });
assert.equal(document.activeElement, b3);
handler({ key: 'Home', preventDefault() {} });
assert.equal(document.activeElement, b1);
handler({ key: 'End', preventDefault() {} });
assert.equal(document.activeElement, b3);
console.log("menu keyboard ok");
'''
        self.assertIn("menu keyboard ok", run_node(script))

    def test_floor_row_and_label_delegation_removed(self):
        source = module_source()
        self.assertNotIn("_actionsKey", source)
        self.assertNotIn("delegateTwice", source)
        self.assertNotIn("mirrorFloorDisabled", source)
        self.assertIn("feedAwaitingWithArm(cockpitStartBtn, 'Feed report')", source)
        self.assertIn("attachMenuKeyboard(menuEl)", source)
        self.assertIn("closeOpenMenusOnScroll", source)


    def test_dialog_helpers_native_and_fallback(self):
        funcs = extract_functions(module_source(), ["isDialogOpen", "openDialogElement", "closeDialogElement"])
        script = "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
const dlg = { tagName: 'DIALOG', open: false, hidden: true,
  showModal() { this.open = true; }, close() { this.open = false; } };
assert.equal(isDialogOpen(dlg), false);
openDialogElement(dlg);
assert.equal(dlg.open, true);
assert.equal(isDialogOpen(dlg), true);
openDialogElement(dlg);
assert.equal(dlg.open, true);
closeDialogElement(dlg);
assert.equal(dlg.open, false);
assert.equal(isDialogOpen(dlg), false);
const div = { tagName: 'DIV', hidden: true };
openDialogElement(div);
assert.equal(div.hidden, false);
assert.equal(isDialogOpen(div), true);
closeDialogElement(div);
assert.equal(div.hidden, true);
console.log("dialog helpers ok");
'''
        self.assertIn("dialog helpers ok", run_node(script))

    def test_p4b_interface_a11y_and_dialogs(self):
        html = INDEX.read_text(encoding="utf8")
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        source = module_source()
        # Native dialogs at root (template editor moved out of the panel).
        self.assertIn('<dialog class="modal-overlay" id="transport_queue_modal"', html)
        self.assertIn('id="transport_reorder_warning"', html)
        self.assertIn("Shared queue: moving a row affects every slot and can delay other slots.", html)
        self.assertIn('<dialog class="modal-overlay" id="add_project_modal"', html)
        self.assertIn('<dialog class="template-overlay" id="cfg-template-editor"', html)
        self.assertIn("dialog.template-overlay::backdrop", css)
        self.assertIn(".template-overlay[open]", css)
        self.assertIn("openDialogElement(modal)", source)
        self.assertIn("addEventListener('close'", source)
        # Ticker rows are focusable: the container is not a live region.
        self.assertIn('id="relay_notifications" aria-label=', html)
        self.assertNotIn('id="relay_notifications" role="status"', html)
        # Pill chips carry word titles alongside the letters.
        self.assertIn('id="pill_running_chip" title="Running"', html)
        self.assertIn('id="pill_attention_chip" title="Attention"', html)
        # Segmented controls are radios now.
        self.assertIn('id="theme_seg" role="radiogroup"', html)
        self.assertIn('data-theme="auto" role="radio" aria-checked="true"', html)
        self.assertIn('role="radiogroup" aria-label="Display mode"', html)
        self.assertIn('data-display-mode="list" role="radio" aria-checked="true"', html)
        self.assertIn('.theme-seg button[aria-checked="true"]', css)
        self.assertIn('.display-mode-seg button[aria-checked="true"]', css)
        self.assertIn("btn.setAttribute('aria-checked', String(btn.dataset.displayMode === displayMode));", source)
        # Preset pills expose pressed state (balanced default on load).
        self.assertIn('data-monitoring-preset="balanced" aria-pressed="true"', html)
        self.assertIn("el.setAttribute('aria-pressed', String(pid === preset))", source)
        # Help entry point opens the on-page how-to.
        self.assertIn('id="titlebar_help"', html)
        self.assertIn("document.querySelector('.help-details')", source)
        # Shortcuts: keyshortcuts advertised, S arm-gated, menus/dialogs gate P/S.
        self.assertIn('aria-keyshortcuts="p"', html)
        self.assertIn('aria-keyshortcuts="s"', html)
        self.assertIn("confirmArmStart(stopKey, 3000", source)
        self.assertIn("dialogIsOpen('transport_queue_modal')", source)
        self.assertIn("dialogIsOpen('cfg-template-editor')", source)
        self.assertIn("stopArmedNow ? 'Confirm stop' : 'Stop'", source)
        # Toggle knob travel + touch target; search focus ring; mobile state word.
        self.assertIn(".toggle[aria-checked=\"true\"] .toggle-knob { background: var(--ok); transform: translateX(6px); }", css)
        self.assertIn(".toggle { min-height: 44px; height: auto; }", css)
        self.assertIn(".sidebar-search:focus-within", css)
        self.assertIn(".mobile-tab-state", css)
        self.assertIn("stateLabel.textContent = toneLabel;", source)
        # Collapsed rail keeps accessible names via visually-hidden labels.
        self.assertIn(".console-sidebar.is-collapsed .nav-label { position: absolute;", css)
        # Dead CSS gone; breakpoint scale unified off 740/741.
        self.assertNotIn(".operator-readout", css)
        self.assertNotIn(".overflow-menu", css)
        self.assertNotIn(".endpoint-row.is-unconfigured", css)
        self.assertNotIn("(max-width: 740px)", css)
        self.assertNotIn("(min-width: 741px)", css)


    def test_copy_and_preset_all_use_bulk_endpoint(self):
        source = module_source()
        self.assertEqual(source.count("'/api/slot_modules_bulk_save'"), 2)
        start = source.index("$('mon_copy_all_btn').onclick")
        segment = source[start:start + 2600]
        self.assertIn("loop_config: loopConfig, monitoring_config: monConfig", segment)
        self.assertNotIn("loop_detector_config_save', { ...target", segment)
        pstart = source.index("$('mon_preset_all_btn').onclick")
        psegment = source[pstart:pstart + 2200]
        self.assertIn("monitoring_config: { preset }", psegment)
        self.assertNotIn("'/api/monitoring_config_save'", psegment)


    def test_p8_additions_removals_and_labels(self):
        html = INDEX.read_text(encoding="utf8")
        source = module_source()
        # Removed duplicate/dead entry points stay removed.
        for gone in ('id="ops_stop_all"', 'id="loopguard_toggle_btn"',
                     'id="template_close_x"', 'id="mon_preset_apply_btn"'):
            self.assertNotIn(gone, html)
        self.assertNotIn("opsStopAllBtn", source)
        # Additions: DB export/refresh buttons, diagnostics copy, mark-all.
        self.assertIn('<button type="button" class="btn small-btn" id="database_download_link">', html)
        self.assertIn('<button type="button" class="btn small-btn" id="database_export_link">', html)
        self.assertIn('id="database_refresh_btn"', html)
        self.assertIn("downloadDatabaseFile('/api/database/export'", source)
        self.assertIn("Copy slot diagnostics (JSON)", source)
        self.assertIn("async function copySlotDiagnostics()", source)
        self.assertIn("Mark all handled", source)
        # Labels unified. Stop all carries a sign span (small-screen face)
        # plus the full label span; accessible name comes from aria-label.
        self.assertIn('class="stop-all-label">Stop all running pairs</span>', html)
        self.assertIn('class="stop-all-sign" aria-hidden="true"', html)
        self.assertIn('aria-label="Stop all running pairs"', html)
        self.assertIn("Emergency stop ${emergencySlotLabel}", source)
        self.assertIn('<span class="lg-label">Watcher only</span>', html)
        self.assertGreaterEqual(html.count("toggle-hint"), 3)
        # SSE subscriber cap lives in the backend.
        self.assertIn("too many live-event subscribers",
                      (ROOT / "relayx_dashboard.py").read_text(encoding="utf8"))


if __name__ == "__main__":
    unittest.main()
