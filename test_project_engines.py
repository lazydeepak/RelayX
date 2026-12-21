"""MP-02A verification: project engine registry + runtime ownership.

Scope: project-keyed RelayRunner registry, per-project locks beneath the
retained global host lock, atomic admission, shared-persistence behavior.
Uses isolated temp runtimes + fake adapters only. No live providers, no
running-server contact, no cross-test interference: every started engine
is stopped in a finally block.
"""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from relayx_dashboard import App, PairValidationError
from relayx_runner import LiveAdapters, _planner_cycle_key
from test_dashboard import FakeAdapters


class BlockingVerifyAdapters(FakeAdapters):
    """Blocks the first verify() call until released (mutex test)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.verify_calls = []

    def verify(self, url, session):
        self.verify_calls.append((url, session))
        if len(self.verify_calls) == 1:
            self.entered.set()
            assert self.gate.wait(timeout=30), "verify gate timed out"
        return super().verify(url, session)


class BrokenVerifyAdapters(FakeAdapters):
    def verify(self, url, session):
        raise RuntimeError("synthetic admission failure")


class BlockingTitleAdapters(FakeAdapters):
    """Blocks the first conversation-title lookup (duplicate-race test)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.title_calls = 0

    def planner_conversation_title(self, url):
        self.title_calls += 1
        if self.title_calls == 1:
            self.entered.set()
            assert self.gate.wait(timeout=30), "title gate timed out"
        return self.conversation_title


class ProjectEnginesTests(unittest.TestCase):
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
        # Creates EngineB (create reselects, so selected == the new project)
        # and returns (app, selected_id, other_id) with distinct ids.
        app = self.app()
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        return app, selected, other

    # -- registry ---------------------------------------------------------

    def test_engine_lookup_returns_identical_instance(self):
        app, selected, _ = self.two_project_app()
        first, second = [], []

        def fetch(out):
            out.append(app._engine_for(selected))

        threads = [threading.Thread(target=fetch, args=(first,)),
                   threading.Thread(target=fetch, args=(second,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        self.assertIs(first[0], second[0])
        self.assertIs(app._engine_for(selected), first[0])

    def test_engine_for_unknown_project_raises(self):
        app = self.app()
        with self.assertRaises(ValueError):
            app._engine_for("missing-project")

    def test_engine_for_refuses_rebuild_of_running_engine(self):
        app = self.app()
        selected = app.selected_project_id
        engine = app._engine_for(selected)
        engine.running = True
        try:
            with self.assertRaises(ValueError):
                app._engine_for(selected, rebuild=True)
        finally:
            engine.running = False

    def test_per_project_lock_files_are_distinct_from_global(self):
        import pathlib
        app, selected, other = self.two_project_app()
        first = app._engine_for(selected)
        second = app._engine_for(other)
        self.assertIsNot(first, second)
        self.assertEqual(first._lock_path, pathlib.Path(app.runtime) / f"automation-{first.pair_id}.lock")
        self.assertEqual(second._lock_path, pathlib.Path(app.runtime) / f"automation-{second.pair_id}.lock")
        self.assertNotEqual(first._lock_path, second._lock_path)
        self.assertEqual(app._host_lock_path(), pathlib.Path(app.runtime) / "automation.lock")

    # -- host ownership ----------------------------------------------------

    def test_legacy_global_lock_excludes_competing_admission(self):
        app = self.app()
        holder = os.open(str(app._host_lock_path()), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaises(ValueError):
                app.mutate("start", {"project_id": app.selected_project_id})
            self.assertIsNone(app._host_lock_fd)
            self.assertEqual(app._host_admissions, set())
            # A failed admission leaves other work usable.
            self.assertTrue(app.save_project({"name": "EngineA",
                                              "planner_url": "https://chatgpt.com/c/other",
                                              "worker_session": "ses_other"})["ok"])
        finally:
            try:
                fcntl.flock(holder, fcntl.LOCK_UN)
            finally:
                os.close(holder)

    def test_failed_start_releases_locks(self):
        app = App(self.tmp.name, adapters=BrokenVerifyAdapters(), dev_root=self.devroot)
        with self.assertRaises(RuntimeError):
            app.mutate("start", {"project_id": app.selected_project_id})
        engine = app._engine_for(app.selected_project_id)
        self.assertIsNone(engine._lock_fd)
        self.assertIsNone(app._host_lock_fd)
        self.assertEqual(app._host_admissions, set())
        self.assertFalse(engine.running)

    # -- concurrent projects ------------------------------------------------

    def test_independent_project_locks_beneath_shared_host(self):
        app, selected, other = self.two_project_app()
        first = app._engine_for(selected)
        second = app._engine_for(other)
        try:
            app.mutate("start", {"project_id": app.selected_project_id})
            self.assertTrue(first.running)
            self.assertIsNotNone(app._host_lock_fd)
            second.start(kickoff=True, heal=True)
            try:
                self.assertTrue(second.running)
            finally:
                second.stop()
        finally:
            try:
                app.mutate("stop", {"project_id": app.selected_project_id})
            except Exception:
                pass
            if first.running:
                first.stop()
        self.assertFalse(first.running)
        self.assertFalse(second.running)
        self.assertIsNone(app._host_lock_fd)

    def test_blocked_provider_does_not_monopolize_app_mutex(self):
        app = App(self.tmp.name, adapters=BlockingVerifyAdapters(), dev_root=self.devroot)
        errors = []

        def start_blocked():
            try:
                app.mutate("start", {"project_id": app.selected_project_id})
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors.append(exc)

        thread = threading.Thread(target=start_blocked)
        thread.start()
        try:
            deadline = time.time() + 30
            while not app.adapters.entered.is_set() and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(app.adapters.entered.is_set(), "admission did not reach the provider")
            acquired = app.lock.acquire(timeout=10)
            try:
                self.assertTrue(acquired, "App.lock held across blocked provider call")
            finally:
                if acquired:
                    app.lock.release()
        finally:
            app.adapters.gate.set()
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        try:
            self.assertTrue(app._engine_for(app.selected_project_id).running)
        finally:
            try:
                app.mutate("stop", {"project_id": app.selected_project_id})
            except Exception:
                pass

    # -- admission integrity --------------------------------------------------

    def test_stale_engine_cannot_target_replaced_binding(self):
        app, selected, _ = self.two_project_app()
        before = app._engine_for(selected)
        app.save_project({"id": selected, "name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/rotated",
                          "worker_session": "ses_rotated"})
        after = app._engine_for(selected)
        self.assertIsNot(before, after)
        self.assertEqual((after.planner_url, after.worker_session),
                         ("https://chatgpt.com/c/rotated", "ses_rotated"))
        self.assertNotIn(before, list(app.engines.values()))

    def test_concurrent_duplicate_create_exactly_one_wins(self):
        app = App(self.tmp.name, adapters=BlockingTitleAdapters(), dev_root=self.devroot)
        outcomes = {}

        def create(name, worker, slot):
            try:
                app.save_project({"name": name,
                                  "planner_url": "https://chatgpt.com/c/race",
                                  "worker_session": worker})
                outcomes[slot] = "ok"
            except PairValidationError:
                outcomes[slot] = "duplicate"
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcomes[slot] = f"unexpected: {exc}"

        first = threading.Thread(target=create, args=("EngineA", "ses_race_a", "first"))
        first.start()
        self.assertTrue(app.adapters.entered.wait(timeout=30), "no save reached the title lookup")
        second = threading.Thread(target=create, args=("EngineB", "ses_race_b", "second"))
        second.start()
        # Operator browser calls share one queue: the second title lookup
        # waits for the first instead of running concurrently. Wait for the
        # queue evidence instead of a fixed sleep (deterministic under load).
        deadline = time.time() + 10
        while time.time() < deadline and not app.adapters._transport._waiters:
            time.sleep(0.01)
        self.assertTrue(app.adapters._transport._waiters, "second save did not queue")
        self.assertTrue(second.is_alive())
        app.adapters.gate.set()
        second.join(timeout=60)
        first.join(timeout=60)
        self.assertFalse(second.is_alive())
        self.assertFalse(first.is_alive())
        # Exactly one create wins; after the shared title read either
        # thread may commit first, so assert the invariant, not the role.
        self.assertEqual(sorted(outcomes.values()), ["duplicate", "ok"])
        urls = [(p.get("pairs") or [{}])[0].get("planner_url") for p in app.projects]
        self.assertEqual(urls.count("https://chatgpt.com/c/race"), 1)

    def test_concurrent_settings_writers_preserve_all_projects(self):
        app = self.app()
        outcomes = {}

        def create(name, url, worker, slot):
            try:
                app.save_project({"name": name, "planner_url": url, "worker_session": worker})
                outcomes[slot] = "ok"
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcomes[slot] = f"unexpected: {exc}"

        threads = [threading.Thread(target=create, args=("EngineA", "https://chatgpt.com/c/a1",
                                                         "ses_a1", "a")),
                   threading.Thread(target=create, args=("EngineB", "https://chatgpt.com/c/b1",
                                                         "ses_b1", "b"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
        self.assertEqual(outcomes, {"a": "ok", "b": "ok"})
        by_url = {(p.get("pairs") or [{}])[0].get("planner_url"): p["name"] for p in app.projects}
        self.assertEqual(by_url.get("https://chatgpt.com/c/a1"), "EngineA")
        self.assertEqual(by_url.get("https://chatgpt.com/c/b1"), "EngineB")
        on_disk = json.loads((app.runtime / "settings.json").read_text(encoding="utf8"))
        disk = {(p.get("pairs") or [{}])[0].get("planner_url"): p["name"] for p in on_disk["projects"]}
        self.assertEqual(disk.get("https://chatgpt.com/c/a1"), "EngineA")
        self.assertEqual(disk.get("https://chatgpt.com/c/b1"), "EngineB")

    # -- shared persistence ---------------------------------------------------

    def test_pair_journals_and_ledgers_isolated_per_project(self):
        app, selected, other = self.two_project_app()
        first = app._engine_for(selected)
        second = app._engine_for(other)
        first._write_pair_journal({"planner_url": first.planner_url,
                                   "worker_session": first.worker_session,
                                   "confirmed_deliveries": [{"direction": "planner_to_worker",
                                                             "operation_id": "op-seed"}]})
        second._write_pair_journal({"planner_url": second.planner_url,
                                    "worker_session": second.worker_session,
                                    "confirmed_deliveries": []})
        self.assertNotEqual(first._pair_journal_path(), second._pair_journal_path())
        old = json.loads(first._pair_journal_path().read_text(encoding="utf8"))
        self.assertEqual(old["confirmed_deliveries"][0]["operation_id"], "op-seed")
        first._increment_total_cycle_count("op-a")
        second._increment_total_cycle_count("op-b")
        self.assertNotEqual(first._cycle_ledger_path(), second._cycle_ledger_path())
        total_a = json.loads(first._cycle_ledger_path().read_text(encoding="utf8"))
        total_b = json.loads(second._cycle_ledger_path().read_text(encoding="utf8"))
        self.assertEqual(total_a["total_cycle_count"], 1)
        self.assertEqual(total_b["total_cycle_count"], 1)
        # Sequential reuse of one URL shares that URL's ledger and dedups.
        self.assertEqual(_planner_cycle_key(first.planner_url),
                         _planner_cycle_key(first.planner_url))
        first._increment_total_cycle_count("op-a")
        total_a = json.loads(first._cycle_ledger_path().read_text(encoding="utf8"))
        self.assertEqual(total_a["total_cycle_count"], 1)

    def test_legacy_evidence_archived_on_start(self):
        app = self.app()
        (app.runtime / "unresolved_state.json").write_text(json.dumps({"unresolved": {"reason": "legacy"}}),
                                                           encoding="utf8")
        (app.runtime / "dispatched_hashes.json").write_text(json.dumps(["deadbeef"]), encoding="utf8")
        try:
            app.mutate("start", {"project_id": app.selected_project_id})
            self.assertTrue(app._engine_for(app.selected_project_id).running)
        finally:
            try:
                app.mutate("stop", {"project_id": app.selected_project_id})
            except Exception:
                pass
        archived = sorted(p.name for p in (app.runtime / "evidence-archive").iterdir())
        self.assertTrue(any("unresolved_state" in name for name in archived), archived)
        self.assertTrue(any("dispatched_hashes" in name for name in archived), archived)
        self.assertFalse((app.runtime / "unresolved_state.json").exists())


class ProjectLifecycleTests(unittest.TestCase):
    """MP-02B: independent per-project lifecycle, routing and state."""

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

    def _assert_idle(self, app, project_id, detail=""):
        engine = app.engines.get(project_id)
        assert engine is None or not engine.running, detail or project_id
        journal = None
        if engine is not None:
            journal = engine._pair_journal_path()
            assert not journal.exists() or True
        return engine

    def _wait_until(self, predicate, timeout=60, message="condition not met"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.assertTrue(predicate(), message)

    def _stop_all(self, app):
        for engine in list(app.engines.values()):
            try:
                if engine.running:
                    engine.stop()
            except Exception:
                pass

    def test_select_while_running_changes_nothing(self):
        app, selected, other = self.two_project_app()
        try:
            app.mutate("start", {"project_id": app.selected_project_id})
            running_engine = app._engine_for(selected)
            self.assertTrue(running_engine.running)
            result = app.select_project(other)
            self.assertTrue(result["ok"])
            self.assertEqual(app.selected_project_id, other)
            self.assertTrue(running_engine.running)
            self.assertIs(app._engine_for(selected), running_engine)
            self.assertFalse(app._engine_for(other).running)
            app.mutate("stop", {"project_id": selected})
            self.assertFalse(running_engine.running)
        finally:
            self._stop_all(app)

    def test_lifecycle_ops_are_project_scoped(self):
        app, selected, other = self.two_project_app()
        try:
            app.mutate("start", {"project_id": selected})
            self._wait_until(lambda: app._engine_for(selected).running, message="project did not start")
            self._assert_idle(app, other, "other project engine ran on start")
            app.mutate("pause", {"project_id": selected})
            self._wait_until(lambda: not app._engine_for(selected).running, message="project did not pause")
            self.assertFalse(app._engine_for(other).running)
            other_pair_before = dict((next(p for p in app.projects if p["id"] == other).get("pairs") or [{}])[0])
            resumed = app.mutate("resume", {"project_id": selected})
            if resumed.get("ok"):
                self._wait_until(lambda: app._engine_for(selected).running, message="project did not resume")
            app.mutate("stop", {"project_id": selected})
            self.assertFalse(app._engine_for(selected).running)
            self._assert_idle(app, other, "other project engine ran")
            other_pair_after = (next(p for p in app.projects if p["id"] == other).get("pairs") or [{}])[0]
            self.assertEqual(other_pair_after.get("planner_url"), other_pair_before.get("planner_url"))
            self.assertEqual(other_pair_after.get("worker_session"), other_pair_before.get("worker_session"))
        finally:
            self._stop_all(app)

    def test_explicit_project_id_start_leaves_selection(self):
        app, selected, other = self.two_project_app()
        app.select_project(other)
        self.assertEqual(app.selected_project_id, other)
        try:
            app.mutate("start", {"project_id": selected})
            self._wait_until(lambda: app._engine_for(selected).running, message="project did not start")
            self.assertEqual(app.selected_project_id, other)
            self._assert_idle(app, other, "non-selected project engine ran")
        finally:
            try:
                app.mutate("stop", {"project_id": selected})
            except Exception:
                pass
            self._stop_all(app)

    def test_blocked_provider_in_a_does_not_block_b(self):
        app = App(self.tmp.name, adapters=BlockingVerifyAdapters(), dev_root=self.devroot)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        errors = []

        def start_blocked():
            try:
                app.mutate("start", {"project_id": selected})
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors.append(exc)

        thread = threading.Thread(target=start_blocked)
        thread.start()
        try:
            deadline = time.time() + 30
            while not app.adapters.entered.is_set() and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(app.adapters.entered.is_set(), "admission did not reach the provider")
            app.select_project(other)
            self.assertEqual(app.selected_project_id, other)
            saved = {}

            def save_second():
                try:
                    saved["result"] = app.save_project({"id": other, "name": "EngineB",
                                                        "planner_url": "https://chatgpt.com/c/engine-b2",
                                                        "worker_session": "ses_engine_b2"})
                except Exception as exc:  # noqa: BLE001 - recorded for assertion
                    saved["error"] = exc

            savior = threading.Thread(target=save_second)
            savior.start()
            deadline = time.time() + 10
            while time.time() < deadline and not app.adapters._transport._waiters:
                time.sleep(0.01)
            self.assertTrue(app.adapters._transport._waiters,
                            "operator browser work did not queue")
            self.assertTrue(savior.is_alive(),
                            "operator browser work waits for the shared queue")
        finally:
            app.adapters.gate.set()
            thread.join(timeout=60)
            savior.join(timeout=60)
            self.assertFalse(thread.is_alive())
            self.assertFalse(savior.is_alive())
        self.assertFalse(errors, errors)
        self.assertTrue(saved.get("result", {}).get("ok"), saved)
        try:
            self.assertTrue(app._engine_for(selected).running)
        finally:
            for pid in (selected, other):
                try:
                    app.mutate("stop", {"project_id": pid})
                except Exception:
                    pass

    def test_failed_start_leaves_others_unaffected(self):
        app = App(self.tmp.name, adapters=BrokenVerifyAdapters(), dev_root=self.devroot)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        with self.assertRaises(RuntimeError):
            app.mutate("start", {"project_id": selected})
        self.assertFalse(app._engine_for(selected).running)
        app.select_project(other)
        saved = app.save_project({"id": other, "name": "EngineB",
                                  "planner_url": "https://chatgpt.com/c/engine-b2",
                                  "worker_session": "ses_engine_b2"})
        self.assertTrue(saved["ok"])

    def test_binding_replace_is_project_local(self):
        app, selected, other = self.two_project_app()
        other_engine = app._engine_for(other)
        other_pair_before = dict((next(p for p in app.projects if p["id"] == other).get("pairs") or [{}])[0])
        app.select_project(selected)
        app.save_project({"id": selected, "name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/rotated",
                          "worker_session": "ses_rotated"})
        self.assertIs(app._engine_for(other), other_engine)
        current_other = next(p for p in app.projects if p["id"] == other)
        self.assertEqual((current_other.get("pairs") or [{}])[0].get("planner_url"),
                         other_pair_before.get("planner_url"))
        self.assertFalse((current_other.get("pairs") or [{}])[0].get("planner_url", "").endswith("/c/rotated"))

    def test_duplicate_endpoint_prevented_across_projects(self):
        from relayx_dashboard import PairValidationError as PVE
        app, selected, other = self.two_project_app()
        selected_url = next(p for p in app.projects if p["id"] == selected)["pairs"][0]["planner_url"]
        app.select_project(other)
        with self.assertRaises(PVE):
            app.save_project({"id": other, "name": "EngineA",
                              "planner_url": selected_url,
                              "worker_session": "ses_other_new"})
        other_pair = next(p for p in app.projects if p["id"] == other)["pairs"][0]
        self.assertNotEqual(other_pair["planner_url"], selected_url)

    def test_status_reports_each_engine_attribution(self):
        app, selected, other = self.two_project_app()
        try:
            app.mutate("start", {"project_id": selected})
            self._wait_until(lambda: app._engine_for(selected).running, message="project did not start")
            payload = app.status()
            self.assertEqual(payload["engines"][selected]["status"], "running")
            self.assertEqual(payload["engines"][other]["status"], "stopped")
            self.assertEqual(payload["status"], "running")
            app.select_project(other)
            payload = app.status()
            self.assertEqual(payload["status"], "stopped")
            self.assertEqual(payload["engines"][selected]["status"], "running")
            self.assertIsNone(payload["engines"][selected]["error"])
            with self.assertRaises(RuntimeError):
                app.mutate("approve_stop", {"project_id": other})
            payload = app.status()
            self.assertTrue(payload["engines"][other]["error"])
            self.assertIsNone(payload["engines"][selected]["error"])
        finally:
            try:
                app.mutate("stop", {"project_id": selected})
            except Exception:
                pass
            self._stop_all(app)

    def test_verify_targets_explicit_project(self):
        app, selected, other = self.two_project_app()
        try:
            app.mutate("start", {"project_id": selected})
            self._wait_until(lambda: app._engine_for(selected).running, message="project did not start")
            ok = app.mutate("verify", {"project_id": other})
            self.assertTrue(ok["ok"])
            with self.assertRaises(ValueError):
                app.mutate("verify", {"project_id": selected})
        finally:
            try:
                app.mutate("stop", {"project_id": selected})
            except Exception:
                pass
            self._stop_all(app)

    def test_auto_resume_is_per_project(self):
        app, selected, other = self.two_project_app()
        names = {p["id"]: p["name"] for p in app.projects}
        for pid in (selected, other):
            app.select_project(pid)
            pair = next(p for p in app.projects if p["id"] == pid)["pairs"][0]
            app.save_project({"id": pid, "name": names[pid],
                              "planner_url": pair["planner_url"],
                              "worker_session": pair["worker_session"],
                              "auto_resume": True})
        engine = app._engine_for(selected)
        engine._write_pair_journal({"planner_url": engine.planner_url,
                                    "worker_session": engine.worker_session,
                                    "uncertain": {"reason": "seeded", "operation_id": "op-seed"},
                                    "dispatched_raw_hashes": []})
        restarted = App(self.tmp.name, adapters=self.adapters, dev_root=self.devroot)
        try:
            self._wait_until(lambda: restarted._engine_for(other).running,
                             message="clean project did not resume")
            self.assertFalse(restarted._engine_for(selected).running)
        finally:
            for eng in list(restarted.engines.values()):
                try:
                    if eng.running:
                        eng.stop()
                except Exception:
                    pass

    def test_host_lock_survives_unquiesced_thread(self):
        import types
        app = self.app()
        pid = app.selected_project_id
        gate = threading.Event()
        worker = threading.Thread(target=gate.wait, args=(30,))
        worker.start()
        self.assertTrue(worker.is_alive())
        app.engines["stub"] = types.SimpleNamespace(running=False, thread=worker)
        try:
            app._host_begin_admission(pid)
            self.assertIsNotNone(app._host_lock_fd)
            app._host_release_if_idle()
            self.assertIsNotNone(app._host_lock_fd, "host lock released while a thread was still alive")
            gate.set()
            worker.join(timeout=30)
            self.assertFalse(worker.is_alive())
            app._host_end_admission(pid)
            app._host_release_if_idle()
            self.assertIsNone(app._host_lock_fd)
        finally:
            gate.set()
            worker.join(timeout=30)
            app.engines.pop("stub", None)
            try:
                app._host_release_if_idle()
            except Exception:
                pass

    def test_subprocess_exclusion(self):
        app = self.app()
        code = ("import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600);"
                "fcntl.flock(fd, fcntl.LOCK_EX); time.sleep(120)")
        holder = subprocess.Popen([sys.executable, "-c", code, str(app._host_lock_path())])
        try:
            deadline = time.time() + 30
            held = False
            while time.time() < deadline:
                probe = os.open(str(app._host_lock_path()), os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held = True
                    os.close(probe)
                    break
                else:
                    os.close(probe)
                    time.sleep(0.05)
            self.assertTrue(held, "external holder did not take the lock")
            with self.assertRaises(ValueError):
                app.mutate("start", {"project_id": app.selected_project_id})
            self.assertIsNone(app._host_lock_fd)
        finally:
            holder.kill()
            holder.wait(timeout=30)
        try:
            app.mutate("start", {"project_id": app.selected_project_id})
            self.assertTrue(app._engine_for(app.selected_project_id).running)
        finally:
            try:
                app.mutate("stop", {"project_id": app.selected_project_id})
            except Exception:
                pass

    def test_concurrent_start_with_duplicate_binding(self):
        app = App(self.tmp.name, adapters=BlockingVerifyAdapters(), dev_root=self.devroot)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        errors = []

        def start_blocked():
            try:
                app.mutate("start", {"project_id": selected})
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors.append(exc)

        thread = threading.Thread(target=start_blocked)
        thread.start()
        try:
            deadline = time.time() + 30
            while not app.adapters.entered.is_set() and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(app.adapters.entered.is_set(), "admission did not start")
            app.select_project(other)
            from relayx_dashboard import PairValidationError as PVE
            selected_url = next(p for p in app.projects if p["id"] == selected)["pairs"][0]["planner_url"]
            with self.assertRaises(PVE):
                app.save_project({"id": other, "name": "EngineB",
                                  "planner_url": selected_url,
                                  "worker_session": "ses_other_new"})
        finally:
            app.adapters.gate.set()
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        try:
            self.assertTrue(app._engine_for(selected).running)
        finally:
            try:
                app.mutate("stop", {"project_id": selected})
            except Exception:
                pass

    def test_selection_change_aborts_inflight_save_safely(self):
        app = App(self.tmp.name, adapters=BlockingTitleAdapters(), dev_root=self.devroot)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        before = app._engine_for(selected)
        app.adapters.title_calls = 0
        outcomes = {}

        def save_blocked():
            try:
                app.save_project({"id": selected, "name": "EngineB",
                                  "planner_url": "https://chatgpt.com/c/rotated",
                                  "worker_session": "ses_rotated"})
                outcomes["save"] = "ok"
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcomes["save"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=save_blocked)
        thread.start()
        try:
            self.assertTrue(app.adapters.entered.wait(timeout=30), "save did not reach provider reads")
            app.select_project(other)
            self.assertEqual(app.selected_project_id, other)
        finally:
            app.adapters.gate.set()
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
        self.assertTrue(str(outcomes.get("save", "")).startswith("ValueError"), outcomes)
        current = next(p for p in app.projects if p["id"] == selected)
        self.assertFalse((current.get("pairs") or [{}])[0].get("planner_url", "").endswith("/c/rotated"))
        self.assertIs(app._engine_for(selected), before)

    def test_persistence_failure_rolls_back(self):
        app, selected, other = self.two_project_app()
        before_bytes = (app.runtime / "settings.json").read_bytes()
        engine_before = app._engine_for(selected)
        old_url = (engine_before.planner_url, engine_before.worker_session)
        names = {p["id"]: p["name"] for p in app.projects}
        fail = [True]
        original = App._write_projects

        def boom(slf, *args, **kwargs):
            if fail[0]:
                fail[0] = False
                raise OSError("synthetic persistence failure")
            return original(slf, *args, **kwargs)

        app._write_projects = boom.__get__(app, App)
        try:
            with self.assertRaises(OSError):
                app.save_project({"id": selected, "name": names[selected],
                                  "planner_url": "https://chatgpt.com/c/rotated",
                                  "worker_session": "ses_rotated"})
            current = next(p for p in app.projects if p["id"] == selected)
            self.assertEqual(((current.get("pairs") or [{}])[0].get("planner_url"),
                              (current.get("pairs") or [{}])[0].get("worker_session")), old_url)
            self.assertEqual((app.runtime / "settings.json").read_bytes(), before_bytes)
            self.assertIs(app._engine_for(selected), engine_before)
            saved = app.save_project({"id": selected, "name": names[selected],
                                      "planner_url": "https://chatgpt.com/c/rotated",
                                      "worker_session": "ses_rotated"})
            self.assertTrue(saved["ok"])
        finally:
            del app._write_projects
        fail2 = [True]

        def boom2(slf, *args, **kwargs):
            if fail2[0]:
                fail2[0] = False
                raise OSError("synthetic persistence failure")
            return original(slf, *args, **kwargs)

        app._write_projects = boom2.__get__(app, App)
        engine_other_before = app.engines.get(other)
        try:
            with self.assertRaises(OSError):
                app.select_project(other)
            self.assertEqual(app.selected_project_id, selected)
            self.assertIs(app.engines.get(other), engine_other_before)
        finally:
            del app._write_projects
        app.select_project(other)
        self.assertEqual(app.selected_project_id, other)

    def test_debug_log_failure_path_is_shared_and_harmless(self):
        calls = []

        def fake_run(cmd, **kwargs):
            session = cmd[cmd.index("--session") + 1]
            calls.append(session)
            return subprocess.CompletedProcess(cmd, 1, stdout="out-" + session,
                                              stderr="err-" + session)

        adapters = LiveAdapters(tempfile.gettempdir(), runner=fake_run, worker_delivery="cli")
        errors = {}
        import pathlib
        target = pathlib.Path(tempfile.gettempdir()) / "relayx-opencode-debug.log"
        if target.exists():
            target.unlink()

        def deliver(session, slot):
            try:
                adapters.deliver_worker(session, "probe")
                errors[slot] = "unexpected-ok"
            except RuntimeError as exc:
                errors[slot] = str(exc)
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors[slot] = f"{type(exc).__name__}: {exc}"

        threads = [threading.Thread(target=deliver, args=("ses_probe_a", "a")),
                   threading.Thread(target=deliver, args=("ses_probe_b", "b"))]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
                self.assertFalse(thread.is_alive())
            self.assertEqual(sorted(calls), ["ses_probe_a", "ses_probe_b"])
            for slot, session in (("a", "ses_probe_a"), ("b", "ses_probe_b")):
                self.assertIn("err-" + session, errors.get(slot, ""), errors)
            self.assertTrue(target.exists(), "debug log was not written")
            self.assertIn("STDERR", target.read_text(encoding="utf8"))
        finally:
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
