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
import threading
import time
import tempfile
import unittest

from terminalbot_dashboard import App, PairValidationError
from test_dashboard import FakeAdapters
from terminalbot_runner import _planner_cycle_key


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
        self.assertIs(app.engines[selected], first[0])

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
        self.assertEqual(first._lock_path, pathlib.Path(app.runtime) / f"automation-{selected}.lock")
        self.assertEqual(second._lock_path, pathlib.Path(app.runtime) / f"automation-{other}.lock")
        self.assertEqual(app._host_lock_path(), pathlib.Path(app.runtime) / "automation.lock")

    # -- host ownership ----------------------------------------------------

    def test_legacy_global_lock_excludes_competing_admission(self):
        app = self.app()
        holder = os.open(str(app._host_lock_path()), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaises(ValueError):
                app.mutate("start")
            self.assertIsNone(app._host_lock_fd)
            self.assertEqual(app._host_admissions, 0)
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
            app.mutate("start")
        engine = app.engines[app.selected_project_id]
        self.assertIsNone(engine._lock_fd)
        self.assertIsNone(app._host_lock_fd)
        self.assertEqual(app._host_admissions, 0)
        self.assertFalse(engine.running)

    # -- concurrent projects ------------------------------------------------

    def test_independent_project_locks_beneath_shared_host(self):
        app, selected, other = self.two_project_app()
        first = app._engine_for(selected)
        second = app._engine_for(other)
        try:
            app.mutate("start")
            self.assertTrue(first.running)
            self.assertIsNotNone(app._host_lock_fd)
            second.start(kickoff=True, heal=True)
            try:
                self.assertTrue(second.running)
            finally:
                second.stop()
        finally:
            try:
                app.mutate("stop")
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
                app.mutate("start")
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
            self.assertTrue(app.engines[app.selected_project_id].running)
        finally:
            try:
                app.mutate("stop")
            except Exception:
                pass

    # -- admission integrity --------------------------------------------------

    def test_stale_engine_cannot_target_replaced_binding(self):
        app, selected, _ = self.two_project_app()
        before = app._engine_for(selected)
        app.save_project({"id": selected, "name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/rotated",
                          "worker_session": "ses_rotated"})
        after = app.engines[selected]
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
        second.join(timeout=60)
        self.assertFalse(second.is_alive())
        self.assertEqual(outcomes.get("second"), "ok")
        app.adapters.gate.set()
        first.join(timeout=60)
        self.assertFalse(first.is_alive())
        self.assertEqual(outcomes.get("first"), "duplicate")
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
            app.mutate("start")
            self.assertTrue(app.engines[app.selected_project_id].running)
        finally:
            try:
                app.mutate("stop")
            except Exception:
                pass
        archived = sorted(p.name for p in (app.runtime / "evidence-archive").iterdir())
        self.assertTrue(any("unresolved_state" in name for name in archived), archived)
        self.assertTrue(any("dispatched_hashes" in name for name in archived), archived)
        self.assertFalse((app.runtime / "unresolved_state.json").exists())
