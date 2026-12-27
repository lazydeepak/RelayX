"""MP-02E verification: parallel-project integrated regression.

Complements the 240-test baseline with deterministic end-to-end coverage
across two independent projects. All runtimes are isolated temp dirs, all
transports are fake adapters; no live providers, no browser, no network.
Every started engine/loop is stopped in a finally block.

Covered:
- Concurrent simulated Planner -> Worker -> Planner exchanges with
  content, destination, receipt, counter, journal, ledger and
  duplicate-prevention evidence; blocked-project non-interference.
- Lifecycle/ownership: simultaneous distinct starts, timed-out Stop with
  eventual ownership release, restart preservation of owner Pause/Stop
  with auto-resume disabled, independent pause/resume.
- Master attribution: actual Pause -> Resume invalidation of an
  in-flight delegation, exactly-once arming under concurrent apply.
- Dashboard attribution: concurrent per-project errors, busy-project
  re-entry guard with other-project availability, theme hooks (structural
  only — visual rendering needs a browser and is NOT TESTED here).
- Shared diagnostic log collision (MP-02B-DIAG-01): per-session evidence
  in concurrent worker-delivery failures.
"""

import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

from relayx_dashboard import App
from relayx_runner import LiveAdapters, RelayRunner, _master_session_states
from test_dashboard import FakeAdapters


def wait_for(predicate, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def master_reply(*texts, session="ses_master_shared"):
    lines = [json.dumps({"type": "text", "sessionID": session,
                         "part": {"type": "text", "text": text}}) for text in texts]
    return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")


class ConcurrentExchangesTests(unittest.TestCase):
    """MP-02E.1: two projects complete simulated exchanges independently."""

    def setUp(self):
        _master_session_states.clear()
        self.tmp_a = tempfile.TemporaryDirectory()
        self.tmp_b = tempfile.TemporaryDirectory()
        self.adapters_a = FakeAdapters()
        self.adapters_b = FakeAdapters()
        self.adapters_a.auto_ack = False
        self.adapters_b.auto_ack = False

    def tearDown(self):
        self.tmp_a.cleanup()
        self.tmp_b.cleanup()

    def engine(self, tmp, url, session, adapters):
        return RelayRunner(tmp.name, url, session, adapters,
                           interval=0.01, watermark=False)

    def test_two_projects_complete_exchanges_independently(self):
        engine_a = self.engine(self.tmp_a, "https://chatgpt.com/c/proj-a",
                               "ses_proj_a", self.adapters_a)
        engine_b = self.engine(self.tmp_b, "https://chatgpt.com/c/proj-b",
                               "ses_proj_b", self.adapters_b)
        try:
            engine_a.start()
            engine_b.start()
            self.assertTrue(wait_for(lambda: engine_a.running and engine_b.running, 15))
            # Wave 1: fresh Planner turns arrive on both projects.
            self.adapters_a.planner = {"id": "planner-A1", "text": "Build feature A",
                                      "role": "assistant", "completed": True}
            self.adapters_b.planner = {"id": "planner-B1", "text": "Build feature B",
                                      "role": "assistant", "completed": True}
            self.assertTrue(wait_for(
                lambda: len(self.adapters_a.sent_worker) >= 1
                and len(self.adapters_b.sent_worker) >= 1, 15))
            # Content + destination identity per project.
            self.assertEqual(self.adapters_a.sent_worker[0], ("ses_proj_a", "Build feature A"))
            self.assertEqual(self.adapters_b.sent_worker[0], ("ses_proj_b", "Build feature B"))
            # Full round trip: Worker report forwarded to each Planner.
            self.assertTrue(wait_for(
                lambda: len(self.adapters_a.sent_planner) >= 1
                and len(self.adapters_b.sent_planner) >= 1, 15))
            self.assertEqual(self.adapters_a.sent_planner[0][1], "reply:Build feature A")
            self.assertEqual(self.adapters_b.sent_planner[0][1], "reply:Build feature B")
            self.assertTrue(wait_for(
                lambda: engine_a.state.get("cycle_count", 0) >= 1
                and engine_b.state.get("cycle_count", 0) >= 1, 15))
            # Journals: dispatched payload hashes recorded per pair binding.
            journal_a = engine_a._read_pair_journal()
            self.assertTrue(journal_a.get("dispatched_raw_hashes"))
            self.assertEqual(journal_a.get("planner_url"), "https://chatgpt.com/c/proj-a")
            # Ledgers: in-memory totals advance; the per-URL cumulative file
            # materializes at restore (the seed already counted the
            # journaled completion, so the increment is a counted no-op).
            self.assertGreaterEqual(engine_a.status()["counters"]["total_cycle_count"], 1)
            self.assertGreaterEqual(engine_b.status()["counters"]["total_cycle_count"], 1)
            journal_b = engine_b._read_pair_journal()
            self.assertTrue(journal_b.get("dispatched_raw_hashes"))
            # Durability: a reconstructed runner restores the file + total
            # from journal history.
            rebuilt = self.engine(self.tmp_a, "https://chatgpt.com/c/proj-a",
                                  "ses_proj_a", self.adapters_a)
            self.assertTrue(rebuilt._ledger_exists(), "per-URL cycle ledger was not restored")
            ledger_a = rebuilt._read_cycle_ledger()
            self.assertGreaterEqual(ledger_a.get("total_cycle_count", 0), 1)
            self.assertGreaterEqual(rebuilt.status()["counters"]["total_cycle_count"], 1)
            # Duplicate prevention: re-presenting the consumed turn dispatches nothing.
            sent_before = (len(self.adapters_a.sent_worker), len(self.adapters_b.sent_worker))
            time.sleep(0.5)
            self.assertEqual((len(self.adapters_a.sent_worker), len(self.adapters_b.sent_worker)),
                             sent_before)
            # Wave 2: new turns on both projects dispatch again.
            self.adapters_a.planner = {"id": "planner-A2", "text": "Follow-up A",
                                      "role": "assistant", "completed": True}
            self.adapters_b.planner = {"id": "planner-B2", "text": "Follow-up B",
                                      "role": "assistant", "completed": True}
            self.assertTrue(wait_for(
                lambda: len(self.adapters_a.sent_worker) >= 2
                and len(self.adapters_b.sent_worker) >= 2, 15))
            self.assertEqual(self.adapters_a.sent_worker[1], ("ses_proj_a", "Follow-up A"))
            self.assertEqual(self.adapters_b.sent_worker[1], ("ses_proj_b", "Follow-up B"))
        finally:
            for engine in (engine_a, engine_b):
                try:
                    engine.stop()
                except Exception:
                    pass

    def test_blocked_project_does_not_interrupt_healthy(self):
        self.adapters_a.worker_busy = True
        engine_a = self.engine(self.tmp_a, "https://chatgpt.com/c/proj-a",
                               "ses_proj_a", self.adapters_a)
        engine_b = self.engine(self.tmp_b, "https://chatgpt.com/c/proj-b",
                               "ses_proj_b", self.adapters_b)
        try:
            engine_a.start()
            engine_b.start()
            self.assertTrue(wait_for(lambda: engine_a.running and engine_b.running, 15))
            self.adapters_a.planner = {"id": "planner-A1", "text": "Blocked job",
                                      "role": "assistant", "completed": True}
            self.adapters_b.planner = {"id": "planner-B1", "text": "Healthy job",
                                      "role": "assistant", "completed": True}
            # Healthy project completes a full cycle while the other waits.
            self.assertTrue(wait_for(lambda: engine_b.state.get("cycle_count", 0) >= 1, 15))
            self.assertEqual(engine_a.state.get("cycle_count", 0), 0)
            self.assertTrue(engine_a.running)
            self.assertEqual(self.adapters_b.sent_worker[0], ("ses_proj_b", "Healthy job"))
            # Unblocking lets the waiting project proceed on its own binding.
            self.adapters_a.worker_busy = False
            self.adapters_a.worker = {"id": "worker-fresh", "text": "ready",
                                     "role": "assistant", "completed": True}
            self.assertTrue(wait_for(
                lambda: len(self.adapters_a.sent_worker) >= 1, 15))
            self.assertEqual(self.adapters_a.sent_worker[0], ("ses_proj_a", "Blocked job"))
        finally:
            for engine in (engine_a, engine_b):
                try:
                    engine.stop()
                except Exception:
                    pass


class LifecycleOwnershipTests(unittest.TestCase):
    """MP-02E.2: lifecycle and runtime ownership across projects."""

    PROJECT_DIRS = ("EngineA", "EngineB")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()
        self.devroot = os.path.join(self.tmp.name, "dev")
        for name in self.PROJECT_DIRS:
            os.makedirs(os.path.join(self.devroot, name))

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, **kwargs):
        kwargs.setdefault("adapters", self.adapters)
        kwargs.setdefault("dev_root", self.devroot)
        return App(self.tmp.name, **kwargs)

    def two_project_app(self):
        app = self.app()
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        return app, selected, other

    def wait_until(self, predicate, timeout=30, message="condition not met"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.assertTrue(predicate(), message)

    def stop_all(self, app):
        for engine in list(app.engines.values()):
            try:
                if engine.running:
                    engine.stop()
            except Exception:
                pass

    def test_simultaneous_distinct_starts(self):
        app, selected, other = self.two_project_app()
        try:
            outcomes = {}
            barrier = threading.Barrier(2)

            def start(pid):
                try:
                    barrier.wait(timeout=30)
                    outcomes[pid] = app.mutate("start", {"project_id": pid})
                except Exception as exc:  # noqa: BLE001 - recorded for assertion
                    outcomes[pid] = exc

            threads = [threading.Thread(target=start, args=(pid,))
                       for pid in (selected, other)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
                self.assertFalse(thread.is_alive())
            for pid in (selected, other):
                self.assertTrue(isinstance(outcomes[pid], dict) and outcomes[pid].get("ok"),
                                outcomes[pid])
            self.assertTrue(app._engine_for(selected).running)
            self.assertTrue(app._engine_for(other).running)
            self.assertIsNot(app._engine_for(selected), app._engine_for(other))
            self.assertEqual(app._engine_for(selected).planner_url,
                             next(p for p in app.projects if p["id"] == selected)["pairs"][0]["planner_url"])
        finally:
            self.stop_all(app)

    def test_timed_out_stop_then_ownership_release(self):
        app, selected, other = self.two_project_app()
        try:
            self.assertTrue(app.mutate("start", {"project_id": selected})["ok"])
            self.assertTrue(app.mutate("start", {"project_id": other})["ok"])
            engine_a = app._engine_for(selected)
            # A zero-timeout Stop observes the live loop without killing it.
            first = engine_a.stop(timeout=0)
            self.assertEqual(first.get("status"), "stopping")
            self.assertTrue(app._engine_for(other).running)
            # The full Stop then ends the loop; the other project is untouched
            # and the process lock is retained while it runs.
            self.assertTrue(app.mutate("stop", {"project_id": selected})["ok"])
            self.assertFalse(engine_a.running)
            self.assertTrue(app._engine_for(other).running)
            self.assertIsNotNone(app._host_lock_fd)
            self.assertTrue(app.mutate("stop", {"project_id": other})["ok"])
            self.assertIsNone(app._host_lock_fd)
        finally:
            self.stop_all(app)

    def test_restart_preserves_owner_pause_stop_and_disabled_auto_resume(self):
        app, selected, other = self.two_project_app()
        try:
            for pid in (selected, other):
                app.select_project(pid)
                pair = next(p for p in app.projects if p["id"] == pid)["pairs"][0]
                app.save_project({"id": pid,
                                  "name": next(p for p in app.projects if p["id"] == pid)["name"],
                                  "planner_url": pair["planner_url"],
                                  "worker_session": pair["worker_session"],
                                  "auto_resume": True})
            self.assertTrue(app.mutate("start", {"project_id": selected})["ok"])
            self.assertTrue(app.mutate("start", {"project_id": other})["ok"])
            self.assertTrue(app.mutate("pause", {"project_id": selected})["ok"])
            self.wait_until(lambda: not app._engine_for(selected).running
                            and app._engine_for(selected).state.get("phase") == "paused",
                            message="pause did not settle")
            self.assertTrue(app.mutate("stop", {"project_id": other})["ok"])
            saved = json.loads((Path(self.tmp.name) / "settings.json").read_text(encoding="utf8"))
            flags = {p["id"]: p.get("auto_resume") for p in saved["projects"]}
            self.assertFalse(flags[selected])
            self.assertFalse(flags[other])
            journals = {}
            for engine in app.engines.values():
                journals[engine.project_id] = engine._read_pair_journal().get("operator_intent", {}).get("value")
            self.assertEqual(journals[selected], "paused")
            self.assertEqual(journals[other], "stopped")
        finally:
            self.stop_all(app)
        # Simulated restart: fresh App over the same runtime.
        restarted = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            state = restarted.status()
            running = [pid for pid, eng in state["engines"].items()
                       if eng.get("status") == "running"]
            self.assertEqual(running, [])
            saved = json.loads((Path(self.tmp.name) / "settings.json").read_text(encoding="utf8"))
            flags = {p["id"]: p.get("auto_resume") for p in saved["projects"]}
            self.assertFalse(any(flags.values()))
        finally:
            self.stop_all(restarted)

    def test_independent_pause_and_resume(self):
        app, selected, other = self.two_project_app()
        try:
            self.assertTrue(app.mutate("start", {"project_id": selected})["ok"])
            self.assertTrue(app.mutate("start", {"project_id": other})["ok"])
            self.assertTrue(app.mutate("pause", {"project_id": selected})["ok"])
            self.wait_until(lambda: not app._engine_for(selected).running
                            and app._engine_for(selected).state.get("phase") == "paused",
                            message="pause did not settle")
            self.assertTrue(app._engine_for(other).running)
            resumed = app.mutate("resume", {"project_id": selected})
            self.assertTrue(resumed.get("ok"), resumed)
            self.wait_until(lambda: app._engine_for(selected).running, message="resume did not start")
            self.assertTrue(app._engine_for(other).running)
        finally:
            self.stop_all(app)


class MasterAttributionIntegrationTests(unittest.TestCase):
    """MP-02E.3: outstanding provider-response attribution verification."""

    def setUp(self):
        _master_session_states.clear()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def wait_until(self, predicate, timeout=30, message="condition not met"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.assertTrue(predicate(), message)

    def test_actual_pause_resume_invalidates_inflight_delegation(self):
        gate = threading.Event()
        entered = threading.Event()

        def blocking_master(cmd, **kwargs):
            entered.set()
            self.assertTrue(gate.wait(timeout=30))
            return master_reply("Analysis.\nRESULT: RESOLVED")

        engine = RelayRunner(self.tmp.name, "https://chatgpt.com/c/pair-a", "ses_worker_a",
                             FakeAdapters(), interval=0.01,
                             master_worker_session="ses_master_shared",
                             master_runner=blocking_master)
        outcome = {}
        try:
            engine.start()
            self.assertTrue(wait_for(lambda: engine.running, 15))
            epoch_at_start = engine._master_epoch
            thread = threading.Thread(target=lambda: outcome.setdefault(
                "out", engine._delegate_to_master("inflight issue", source="concurrent")))
            thread.start()
            self.assertTrue(entered.wait(timeout=30))
            # A real Pause -> Resume cycle around the in-flight delegation.
            self.assertEqual(engine.graceful_pause().get("status"), "pausing")
            self.wait_until(lambda: not engine.running
                            and engine.state.get("phase") == "paused",
                            message="loop did not pause")
            self.assertGreater(engine._master_epoch, epoch_at_start)
            resumed = engine.resume()
            self.assertTrue(resumed.get("ok"), resumed)
            self.wait_until(lambda: engine.running, message="resume did not restart the loop")
            gate.set()
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
            self.assertIsNone(outcome.get("out"))
            pending = [r for r in engine.recovery_requests if r.get("status") == "open"]
            self.assertTrue(pending)
            self.assertIn("Execution context changed", pending[0].get("note") or "")
            self.assertFalse(engine.master_stop_authorized)
        finally:
            gate.set()
            try:
                engine.stop()
            except Exception:
                pass
            thread.join(timeout=10) if "thread" in locals() else None

    def test_concurrent_duplicate_apply_arms_stop_exactly_once(self):
        engine = RelayRunner(self.tmp.name, "https://chatgpt.com/c/pair-a", "ses_worker_a",
                             FakeAdapters(), interval=0.01,
                             master_worker_session="ses_master_shared")
        with engine.lock:
            request = engine._record_recovery_request("race issue", source="concurrent")
            request_id = request["id"]
            attempt_id = uuid.uuid4().hex
            engine._master_active_attempts[request_id] = attempt_id
            frozen = {"planner_url": engine.planner_url,
                      "worker_session": engine.worker_session,
                      "epoch": engine._master_epoch,
                      "run_started_at": engine.state.get("run_started_at"),
                      "running": False,
                      "manual_stop_requested": False,
                      "pause_requested": False}
            engine._master_attempt_frozen[attempt_id] = frozen
        result = master_reply("RESULT: STOP_AUTOMATION")
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []

        def apply():
            try:
                barrier.wait(timeout=30)
                outcomes.append(engine._apply_master_attempt(
                    attempt_id, request_id, frozen, result, None,
                    "STOP_AUTOMATION", None, True))
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors.append(exc)

        threads = [threading.Thread(target=apply) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        # Exactly one application wins; the other is a rejected reconsumption.
        self.assertEqual(sum(1 for o in outcomes if o is result), 1)
        self.assertEqual(sum(1 for o in outcomes if o is None), 1)
        self.assertTrue(engine.master_stop_authorized)
        final = next(r for r in engine.recovery_requests if r.get("id") == request_id)
        self.assertEqual(final["status"], "closed")
        self.assertEqual(final["decision"], "STOP_AUTOMATION")
        self.assertEqual(engine._master_completed_attempts.count(attempt_id), 1)


class DashboardAttributionTests(unittest.TestCase):
    """MP-02E.5: per-project error/busy attribution and structural UI checks."""

    PROJECT_DIRS = ("EngineA", "EngineB")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()
        self.devroot = os.path.join(self.tmp.name, "dev")
        for name in self.PROJECT_DIRS:
            os.makedirs(os.path.join(self.devroot, name))

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, **kwargs):
        kwargs.setdefault("adapters", self.adapters)
        kwargs.setdefault("dev_root", self.devroot)
        return App(self.tmp.name, **kwargs)

    def two_project_app(self):
        app = self.app()
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        return app, selected, other

    def test_concurrent_errors_attribute_per_project(self):
        app, selected, other = self.two_project_app()
        errors = {}

        def fail(pid):
            try:
                app.mutate("unsupported-action", {"project_id": pid})
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors[pid] = str(exc)

        threads = [threading.Thread(target=fail, args=(pid,)) for pid in (selected, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        self.assertIn("Unsupported operation", errors[selected])
        self.assertIn("Unsupported operation", errors[other])
        state = app.status()
        self.assertIn("Unsupported operation", state["engines"][selected].get("error") or "")
        self.assertIn("Unsupported operation", state["engines"][other].get("error") or "")

    def test_repeated_click_rejected_while_other_project_proceeds(self):
        app, selected, other = self.two_project_app()
        try:
            # Simulate an in-flight dashboard operation on one project.
            with app.lock:
                app._busy_projects.add(selected)
            with self.assertRaisesRegex(ValueError, "already in progress"):
                app.mutate("start", {"project_id": selected})
            # The other project's controls remain available.
            self.assertTrue(app.mutate("stop", {"project_id": other})["ok"])
            state = app.status()
            self.assertIn("already in progress",
                          state["engines"][selected].get("error") or "")
            self.assertFalse(state["engines"][other].get("error"))
        finally:
            with app.lock:
                app._busy_projects.discard(selected)
            for engine in list(app.engines.values()):
                try:
                    if engine.running:
                        engine.stop()
                except Exception:
                    pass

    def test_theme_hooks_present_for_both_themes(self):
        root = Path(__file__).resolve().parent
        html = (root / "index.html").read_text(encoding="utf8")
        css = (root / "dashboard.css").read_text(encoding="utf8")
        for mode in ('data-theme="auto"', 'data-theme="light"', 'data-theme="dark"'):
            self.assertIn(mode, html)
        self.assertIn("tb-theme", html)
        self.assertIn('color-scheme', css)
        self.assertIn('[data-theme="light"]', css)
        # Visual rendering itself needs a real browser and is NOT TESTED here.

    def test_start_selected_retired_from_workspaces(self):
        root = Path(__file__).resolve().parent
        html = (root / "index.html").read_text(encoding="utf8")
        source = "\n".join((root / name).read_text(encoding="utf8") for name in (
            "dashboard-state.js", "dashboard-nav.js", "dashboard-transport.js",
            "dashboard-config.js", "dashboard-cockpit.js", "dashboard-app.js"))
        # Batch-start selection was an old-list artifact: retired by owner
        # direction. Per-card Start (startOneProject) is the only start path.
        self.assertNotIn("start_selected", source)
        self.assertNotIn("mapLimit", source)
        self.assertNotIn("project-check-box", source)
        self.assertIn("function startOneProject", source)
        self.assertIn('id="active_overview_list"', html)


class SharedDiagnosticLogTests(unittest.TestCase):
    """MP-02E.6 / MP-02B-DIAG-01: shared debug log under concurrent failure."""

    def setUp(self):
        self.target = Path(tempfile.gettempdir()) / "relayx-opencode-debug.log"
        if self.target.exists():
            self.target.unlink()

    def tearDown(self):
        try:
            if self.target.exists():
                self.target.unlink()
        except OSError:
            pass

    def test_concurrent_worker_failures_carry_own_session_evidence(self):
        import subprocess

        def failing_runner(session):
            def run(cmd, **kwargs):
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="out-" + session,
                    stderr="boom-detail-" + session)
            return run

        errors = {}

        def deliver(session):
            try:
                LiveAdapters(tempfile.gettempdir(),
                             runner=failing_runner(session),
                             worker_delivery="cli").deliver_worker(session, "probe")
                errors[session] = "unexpected-ok"
            except RuntimeError as exc:
                errors[session] = str(exc)

        sessions = ("ses_diag_a", "ses_diag_b")
        threads = [threading.Thread(target=deliver, args=(session,)) for session in sessions]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
        for session in sessions:
            self.assertIn("Session: " + session, errors[session])
            self.assertIn("boom-detail-" + session, errors[session])
        # The shared file self-identifies whichever incident wrote it last.
        self.assertTrue(self.target.exists())
        content = self.target.read_text(encoding="utf8")
        self.assertIn("session=ses_diag_", content)
        self.assertIn("STDERR", content)
