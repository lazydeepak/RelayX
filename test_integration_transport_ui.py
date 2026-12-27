"""TB-MP-INTEGRATION-01: backend/frontend contract over real HTTP.

Producer (App.status /api/status) and consumer (shipped dashboard domain scripts
helpers) are verified together: the actual HTTP transport snapshot is fed
to the extracted JavaScript render helpers under node. Isolated temp
runtimes with fake adapters only — no live providers, no browser, no
network beyond loopback test server. Every started engine is stopped in
a finally block.
"""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

from relayx_dashboard import App, make_server
from relayx_runner import RelayRunner, _binding_id
from test_dashboard import FakeAdapters
from test_frontend_concurrency import extract_const, extract_functions, run_node

ROOT = Path(__file__).resolve().parent


def wait_for(predicate, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class IntegrationHttpTransportTests(unittest.TestCase):
    PROJECT_DIRS = ("EngineA", "EngineB")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()
        self.devroot = os.path.join(self.tmp.name, "dev")
        for name in self.PROJECT_DIRS:
            os.makedirs(os.path.join(self.devroot, name))

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, adapters=None):
        return App(self.tmp.name, adapters=adapters or self.adapters,
                   dev_root=self.devroot)

    def two_project_app(self, adapters=None):
        app = self.app(adapters)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        return app, selected, other

    def serve(self, app):
        server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, f"http://127.0.0.1:{server.server_port}"

    def get_status(self, base):
        return json.loads(urlopen(base + "/api/status", timeout=30).read())

    def stop_all(self, app):
        for pid in list(app.engines):
            try:
                app.mutate("stop", {"project_id": pid})
            except Exception:
                pass

    def test_http_status_transport_contract_with_queue(self):
        app, selected, other = self.two_project_app()
        pair_sel = next(p for p in app.projects if p["id"] == selected)["pairs"][0]
        pair_other = next(p for p in app.projects if p["id"] == other)["pairs"][0]
        server, thread, base = self.serve(app)
        waiter_thread = None
        try:
            record = app.adapters.acquire_transport({
                "project_id": selected, "planner_url": pair_sel["planner_url"],
                "worker_session": pair_sel["worker_session"],
                "binding_id": _binding_id(pair_sel["planner_url"], pair_sel["worker_session"]),
                "generation": app._engine_for(selected)._master_epoch,
                "operation": "submit", "operation_id": "op-http-1",
                "coalesce_key": "op-http-1"})
            self.assertIsInstance(record, dict)
            granted = {}

            def waiter():
                granted["record"] = app.adapters.acquire_transport({
                    "project_id": other, "planner_url": pair_other["planner_url"],
                    "worker_session": pair_other["worker_session"],
                    "binding_id": _binding_id(pair_other["planner_url"], pair_other["worker_session"]),
                    "generation": 0, "operation": "refresh",
                    "operation_id": None, "coalesce_key": None})
                if isinstance(granted.get("record"), dict):
                    app.adapters.release_transport()

            waiter_thread = threading.Thread(target=waiter)
            waiter_thread.start()
            self.assertTrue(wait_for(
                lambda: len(self.get_status(base)["transport"]["pending"]) == 1, 20))
            state = self.get_status(base)
            transport = state["transport"]
            self.assertTrue(transport["available"])
            self.assertIsInstance(transport["snapshot_seq"], int)
            self.assertEqual(len(transport["boot_id"]), 32)
            owner = transport["owner"]
            self.assertEqual(owner["project_id"], selected)
            self.assertEqual(owner["attempt_id"], record["attempt_id"])
            self.assertEqual(owner["request_id"], record["request_id"])
            self.assertEqual(owner["operation"], "submit")
            self.assertEqual(owner["stage"], "executing")
            self.assertEqual(
                owner["binding_id"],
                _binding_id(pair_sel["planner_url"], pair_sel["worker_session"]))
            pending = transport["pending"][0]
            self.assertEqual(pending["position"], 1)
            self.assertEqual(pending["project_id"], other)
            self.assertIsNone(pending["attempt_id"])
            self.assertTrue(pending["request_id"])
            self.assertNotIn("stage", pending)
            self.assertNotIn("deadline_at", pending)
            # Engine summaries carry generation/binding/counters for correlation.
            for pid in (selected, other):
                summary = state["engines"][pid]
                self.assertIsInstance(summary["generation"], int)
                self.assertEqual(len(summary["binding_id"]), 64)
                self.assertIn("counters", summary)
                self.assertIn("recovery_requests", summary)
        finally:
            try:
                app.adapters.release_transport()
            except Exception:
                pass
            if waiter_thread is not None:
                waiter_thread.join(timeout=30)
            server.shutdown(); thread.join(); server.server_close()
            self.stop_all(app)

    def test_project_activity_endpoint_bounded_and_attributed(self):
        app, selected, _other = self.two_project_app()
        server, thread, base = self.serve(app)
        try:
            from urllib.parse import quote
            url = base + "/api/projects/" + quote(selected, safe="") + "/activity?limit=5"
            body = json.loads(urlopen(url, timeout=30).read())
        finally:
            server.shutdown(); thread.join(); server.server_close()
            self.stop_all(app)
        self.assertTrue(body["ok"])
        self.assertEqual(body["project_id"], selected)
        self.assertIsInstance(body["activity"], list)
        self.assertLessEqual(len(body["activity"]), 5)

    def test_http_snapshot_sequence_advances_with_stable_boot(self):
        app, _selected, _other = self.two_project_app()
        server, thread, base = self.serve(app)
        try:
            first = self.get_status(base)["transport"]
            second = self.get_status(base)["transport"]
            self.assertEqual(first["boot_id"], second["boot_id"])
            self.assertGreater(second["snapshot_seq"], first["snapshot_seq"])
            self.assertGreaterEqual(second["snapshot_at"], first["snapshot_at"])
        finally:
            server.shutdown(); thread.join(); server.server_close()
            self.stop_all(app)

    def test_http_unavailable_transport_is_explicit(self):
        class NoTransport(FakeAdapters):
            transport_status = None

        app, _selected, _other = self.two_project_app(NoTransport())
        server, thread, base = self.serve(app)
        try:
            transport = self.get_status(base)["transport"]
        finally:
            server.shutdown(); thread.join(); server.server_close()
            self.stop_all(app)
        self.assertFalse(transport["available"])
        self.assertIsNone(transport["owner"])
        self.assertEqual(transport["pending"], [])
        self.assertEqual(len(transport["boot_id"]), 32)
        self.assertTrue(transport["error"])

    def test_expired_deadline_terminating_over_http(self):
        app, selected, _other = self.two_project_app()
        pair = next(p for p in app.projects if p["id"] == selected)["pairs"][0]
        server, thread, base = self.serve(app)
        granted = threading.Event()

        def holder():
            app.adapters.acquire_transport({
                "project_id": selected, "planner_url": pair["planner_url"],
                "worker_session": pair["worker_session"],
                "binding_id": _binding_id(pair["planner_url"], pair["worker_session"]),
                "generation": 0, "operation": "submit",
                "operation_id": "op-deadline", "coalesce_key": "op-deadline"},
                hold_timeout=0.2)
            granted.set()
            time.sleep(0.6)
            app.adapters.release_transport()

        holder_thread = threading.Thread(target=holder)
        try:
            holder_thread.start()
            self.assertTrue(granted.wait(timeout=30))

            def terminating():
                owner = self.get_status(base)["transport"]["owner"]
                return bool(owner) and owner.get("stage") == "terminating"

            self.assertTrue(wait_for(terminating, 20))
            # Ownership retained past the deadline until actual release.
            owner = self.get_status(base)["transport"]["owner"]
            self.assertIsNotNone(owner)
            self.assertEqual(owner["project_id"], selected)
        finally:
            holder_thread.join(timeout=30)
            self.assertFalse(holder_thread.is_alive())
            server.shutdown(); thread.join(); server.server_close()
            self.stop_all(app)
        self.assertIsNone(app.adapters.transport_status()["owner"])
        self.assertEqual(app.adapters.transport_status()["last_outcome"]["outcome"], "timeout")

    def test_http_lifecycle_isolation(self):
        app, selected, other = self.two_project_app()
        server, thread, base = self.serve(app)

        def api(path, payload):
            from urllib.request import Request
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            request = Request(base + path, data=json.dumps(payload).encode(),
                                method="POST", headers={
                                    "Content-Type": "application/json",
                                    "Origin": base, "X-CSRF-Token": csrf})
            try:
                return json.loads(urlopen(request, timeout=60).read()), 200
            except Exception as exc:  # noqa: BLE001 - error body is the assertion
                body = exc.read().decode() if hasattr(exc, "read") else "{}"
                return json.loads(body or "{}"), getattr(exc, "code", 0)

        try:
            posted, code = api("/api/start", {"project_id": selected})
            self.assertTrue(posted.get("ok"), posted)
            posted, code = api("/api/start", {"project_id": other})
            self.assertTrue(posted.get("ok"), posted)
            state = self.get_status(base)
            self.assertEqual(state["engines"][selected]["status"], "running")
            self.assertEqual(state["engines"][other]["status"], "running")
            # Pause one: the other keeps running.
            posted, code = api("/api/pause", {"project_id": selected})
            self.assertTrue(posted.get("ok"), posted)
            self.assertTrue(wait_for(
                lambda: not app._engine_for(selected).running
                and app._engine_for(selected).state.get("phase") == "paused", 30))
            self.assertTrue(app._engine_for(other).running)
            # Resume it, then stop it: the other is unaffected throughout.
            posted, code = api("/api/resume", {"project_id": selected})
            self.assertTrue(posted.get("ok"), posted)
            self.assertTrue(wait_for(lambda: app._engine_for(selected).running, 30))
            posted, code = api("/api/stop", {"project_id": selected})
            self.assertTrue(posted.get("ok"), posted)
            self.assertFalse(app._engine_for(selected).running)
            self.assertTrue(app._engine_for(other).running)
        finally:
            self.stop_all(app)
            server.shutdown(); thread.join(); server.server_close()


class ProducerConsumerBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.devroot = os.path.join(self.tmp.name, "dev")
        for name in ("EngineA", "EngineB"):
            os.makedirs(os.path.join(self.devroot, name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_actual_http_snapshot_renders_with_shipped_helpers(self):
        adapters = FakeAdapters()
        app = App(self.tmp.name, adapters=adapters, dev_root=self.devroot)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        pair_sel = next(p for p in app.projects if p["id"] == selected)["pairs"][0]
        pair_other = next(p for p in app.projects if p["id"] == other)["pairs"][0]
        server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        waiter_thread = None
        try:
            record = adapters.acquire_transport({
                "project_id": selected, "planner_url": pair_sel["planner_url"],
                "worker_session": pair_sel["worker_session"],
                "binding_id": _binding_id(pair_sel["planner_url"], pair_sel["worker_session"]),
                "generation": app._engine_for(selected)._master_epoch, "operation": "submit",
                "operation_id": "op-bridge-1", "coalesce_key": "op-bridge-1"})
            self.assertIsInstance(record, dict)

            def waiter():
                granted = adapters.acquire_transport({
                    "project_id": other, "planner_url": pair_other["planner_url"],
                    "worker_session": pair_other["worker_session"],
                    "binding_id": _binding_id(pair_other["planner_url"], pair_other["worker_session"]),
                    "generation": 1, "operation": "refresh",
                    "operation_id": None, "coalesce_key": None})
                if isinstance(granted, dict):
                    adapters.release_transport()

            waiter_thread = threading.Thread(target=waiter)
            waiter_thread.start()
            self.assertTrue(wait_for(
                lambda: len(json.loads(
                    urlopen(base + "/api/status", timeout=30).read())["transport"]["pending"]) == 1, 20))
            payload = json.loads(urlopen(base + "/api/status", timeout=30).read())
        finally:
            try:
                adapters.release_transport()
            except Exception:
                pass
            if waiter_thread is not None:
                waiter_thread.join(timeout=30)
            server.shutdown(); thread.join(); server.server_close()
            for engine in list(app.engines.values()):
                try:
                    if engine.running:
                        engine.stop()
                except Exception:
                    pass
        payload_path = Path(self.tmp.name) / "http_status.json"
        payload_path.write_text(json.dumps({
            "transport": payload["transport"],
            "projects": [{"id": p["id"], "name": p["name"]} for p in payload["projects"]],
            "engines": payload["engines"],
        }), encoding="utf8")
        source = "\n".join((ROOT / name).read_text(encoding="utf8") for name in (
            "dashboard-state.js", "dashboard-nav.js", "dashboard-transport.js",
            "dashboard-config.js", "dashboard-cockpit.js", "dashboard-app.js"))
        funcs = extract_functions(source, ["transportLabel", "transportQueueRows"])
        consts = "\n".join([
            extract_const(source, "TRANSPORT_OP_LABELS"),
            extract_const(source, "TRANSPORT_STAGE_LABELS"),
            extract_const(source, "TRANSPORT_OUTCOME_LABELS"),
        ])
        script = consts + "\n" + "\n".join(funcs.values()) + r'''
import assert from "node:assert/strict";
import fs from "node:fs";
const payload = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const byId = Object.fromEntries(payload.projects.map((p) => [p.id, p]));
const rows = transportQueueRows(payload.transport, byId);
assert.ok(rows.owner, "expected an owner from the real HTTP snapshot");
assert.equal(rows.owner.name, byId[rows.owner.project_id].name);
assert.equal(rows.owner.operationLabel, "Submit");
assert.equal(rows.pending.length, 1);
assert.equal(rows.pending[0].position, 1);
assert.equal(rows.pending[0].name, byId[rows.pending[0].project_id].name);
assert.ok(rows.pending[0].waitSeconds >= 0);
// Engine correlation fields agree with the producer snapshot.
const ownerEngine = payload.engines[rows.owner.project_id];
assert.equal(ownerEngine.binding_id, payload.transport.owner.binding_id);
assert.equal(ownerEngine.generation, payload.transport.owner.generation);
console.log("producer/consumer bridge verified");
'''
        self.assertIn("producer/consumer bridge verified", run_node(script.replace(
            "process.argv[2]", repr(str(payload_path)))))


class MasterIndependenceTests(unittest.TestCase):
    def test_master_delegation_proceeds_while_browser_transport_held(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        adapters = FakeAdapters()
        engine = RelayRunner(tmp.name, "https://chatgpt.com/c/proj-a", "ses_m",
                             adapters, interval=0.01, watermark=False,
                             master_worker_session="ses_master_x",
                             master_runner=lambda *a, **k: SimpleNamespace(
                                 returncode=0,
                                 stdout=json.dumps({
                                     "type": "text", "sessionID": "ses_master_x",
                                     "part": {"type": "text", "text": "RESULT: RESOLVED"}}),
                                 stderr=""))
        held = threading.Event()
        release = threading.Event()

        def holder():
            adapters.acquire_transport({"planner_url": "u-hold", "operation": "open"})
            held.set()
            release.wait(timeout=30)
            adapters.release_transport()

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(held.wait(timeout=30))
            done = threading.Event()
            outcome = {}

            def delegate():
                outcome["result"] = engine._delegate_to_master(
                    "browser held elsewhere", source="concurrent")
                done.set()

            worker = threading.Thread(target=delegate)
            worker.start()
            self.assertTrue(done.wait(timeout=30))
            worker.join(timeout=10)
            self.assertIsNotNone(outcome.get("result"))
        finally:
            release.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
