"""Multi-slot verification: several fixed slots of ONE project run at once.

Each configured pair (Development / Misc works / Reviewer) owns its own
engine, lock file, admission, busy/error attribution, and lifecycle.
Starting, pausing, stopping, editing, live-swapping, or activating one
slot must never stop or rebuild another slot of the same project.
Uses isolated temp runtimes + fake adapters only.
"""

import json
import os
import tempfile
import time
import unittest

from terminalbot_dashboard import App, PairValidationError
from test_dashboard import FakeAdapters


class MultiSlotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()
        self.devroot = os.path.join(self.tmp.name, "dev")
        os.makedirs(os.path.join(self.devroot, "EngineA"))

    def tearDown(self):
        self.tmp.cleanup()

    def app(self):
        return App(self.tmp.name, adapters=self.adapters, dev_root=self.devroot)

    def wait_until(self, predicate, message="condition not met", timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(message)

    def two_slot_app(self):
        """App with one project: Development configured + Misc configured.

        Returns (app, project_id, dev_pair_id, misc_pair_id). The new
        project is selected and Development is its active pair.
        """
        app = self.app()
        created = app.save_project({
            "name": "EngineA",
            "planner_url": "https://chatgpt.com/c/dev-main",
            "worker_session": "ses_dev",
        })["project"]
        pid = created["id"]
        misc = created["pairs"][1]
        result = app.save_project({
            "id": pid, "slot": "misc", "pair_id": misc["id"],
            "name": "EngineA",
            "planner_url": "https://chatgpt.com/c/misc-main",
            "worker_session": "ses_misc",
        })
        project = result["project"]
        dev_id = project["pairs"][0]["id"]
        misc_id = project["pairs"][1]["id"]
        self.assertEqual(project["active_pair_id"], dev_id)
        return app, pid, dev_id, misc_id

    def stop_all_engines(self, app):
        for engine in list(app.engines.values()):
            try:
                engine.stop()
            except Exception:
                pass

    # -- simultaneous running ---------------------------------------------

    def test_two_slots_of_one_project_run_simultaneously(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        try:
            dev = app._engine_for_pair(pid, pair_id=dev_id)
            misc = app._engine_for_pair(pid, pair_id=misc_id)
            self.assertIsNot(dev, misc)
            self.assertEqual(dev.pair_id, dev_id)
            self.assertEqual(misc.pair_id, misc_id)
            self.assertEqual(dev.slot, "development")
            self.assertEqual(misc.slot, "misc")
            self.assertIn("This slot is Development", dev._startup_kickoff_text())
            self.assertIn("This slot is Misc works", misc._startup_kickoff_text())
            self.assertNotEqual(dev._lock_path, misc._lock_path)

            self.assertTrue(app.mutate("start", {"project_id": pid, "pair_id": dev_id})["ok"])
            self.assertTrue(app.mutate("start", {"project_id": pid, "pair_id": misc_id})["ok"])
            self.wait_until(lambda: dev.running and misc.running,
                            message="both slots should be running")

            status = app.status()
            pair_engines = status["pair_engines"]
            self.assertEqual(pair_engines[dev_id]["status"], "running")
            self.assertEqual(pair_engines[misc_id]["status"], "running")
            # Legacy per-project summary stays the ACTIVE pair's summary.
            self.assertEqual(status["engines"][pid]["pair_id"], dev_id)
            self.assertEqual(status["engines"][pid]["status"], "running")

            # A duplicate Start is an idempotent no-op: rejected, but the
            # benign note is never persisted as a pair/project error.
            with self.assertRaises(Exception):
                app.mutate("start", {"project_id": pid, "pair_id": dev_id})
            self.assertIsNone(app.status()["pair_engines"][dev_id]["error"])
            self.assertIsNone(app.status()["engines"][pid]["error"])

            # Stopping one slot leaves the other running.
            stopped = app.mutate("stop", {"project_id": pid, "pair_id": misc_id})
            self.assertTrue(stopped["ok"])
            self.assertEqual(stopped["pair_id"], misc_id)
            self.wait_until(lambda: not misc.running, message="misc did not stop")
            self.assertTrue(dev.running)
            status = app.status()
            self.assertEqual(status["pair_engines"][dev_id]["status"], "running")
            self.assertEqual(status["pair_engines"][misc_id]["status"], "stopped")
        finally:
            self.stop_all_engines(app)

    def test_pause_and_resume_are_slot_scoped(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        try:
            dev = app._engine_for_pair(pid, pair_id=dev_id)
            misc = app._engine_for_pair(pid, pair_id=misc_id)
            app.mutate("start", {"project_id": pid, "pair_id": dev_id})
            app.mutate("start", {"project_id": pid, "pair_id": misc_id})
            self.wait_until(lambda: dev.running and misc.running)

            self.assertTrue(app.mutate("pause", {"project_id": pid, "pair_id": misc_id})["ok"])
            self.wait_until(lambda: not misc.running
                            and misc.state.get("phase") == "paused",
                            message="misc pause did not settle")
            self.assertTrue(dev.running)
            pair_engines = app.status()["pair_engines"]
            # Runner contract: a paused engine reports status=stopped,
            # phase=paused, counters.paused=True.
            self.assertEqual(pair_engines[misc_id]["phase"], "paused")
            self.assertTrue(pair_engines[misc_id]["counters"]["paused"])
            self.assertEqual(pair_engines[dev_id]["status"], "running")

            self.assertTrue(app.mutate("resume", {"project_id": pid, "pair_id": misc_id})["ok"])
            self.wait_until(lambda: misc.running, message="misc did not resume")
            self.assertTrue(dev.running)
        finally:
            self.stop_all_engines(app)

    def test_activate_standby_while_both_run_stops_neither(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        try:
            dev = app._engine_for_pair(pid, pair_id=dev_id)
            misc = app._engine_for_pair(pid, pair_id=misc_id)
            app.mutate("start", {"project_id": pid, "pair_id": dev_id})
            app.mutate("start", {"project_id": pid, "pair_id": misc_id})
            self.wait_until(lambda: dev.running and misc.running)

            activated = app.activate_pair(pid, misc_id)
            self.assertEqual(activated["project"]["active_pair_id"], misc_id)
            # Neither engine was stopped or rebuilt.
            self.assertTrue(dev.running)
            self.assertTrue(misc.running)
            self.assertIs(app._engine_for_pair(pid, pair_id=dev_id), dev)
            self.assertIs(app._engine_for_pair(pid, pair_id=misc_id), misc)
            # Mirror + settings follow the newly active pair.
            self.assertIs(app.relay, misc)
            self.assertEqual(app.settings["worker_session"], "ses_misc")
            # Legacy summary now describes Misc; pair map still has both.
            status = app.status()
            self.assertEqual(status["engines"][pid]["pair_id"], misc_id)
            self.assertEqual(status["pair_engines"][dev_id]["status"], "running")
            self.assertEqual(status["pair_engines"][misc_id]["status"], "running")
        finally:
            self.stop_all_engines(app)

    # -- binding edits ------------------------------------------------------

    def test_edit_stopped_standby_while_active_runs(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        try:
            dev = app._engine_for_pair(pid, pair_id=dev_id)
            misc_before = app._engine_for_pair(pid, pair_id=misc_id)
            app.mutate("start", {"project_id": pid, "pair_id": dev_id})
            self.wait_until(lambda: dev.running)

            result = app.save_project({
                "id": pid, "slot": "misc", "pair_id": misc_id, "name": "EngineA",
                "planner_url": "https://chatgpt.com/c/misc-rotated",
                "worker_session": "ses_misc2",
            })
            project = result["project"]
            misc_slot = project["pairs"][1]
            self.assertEqual(misc_slot["worker_session"], "ses_misc2")
            self.assertTrue(misc_slot["planner_url"].endswith("/c/misc-rotated"))
            # Active slot untouched: same engine object, still running.
            self.assertTrue(dev.running)
            self.assertIs(app._engine_for_pair(pid, pair_id=dev_id), dev)
            self.assertIs(app.relay, dev)
            # Standby engine rebuilt idle on the new binding.
            misc_after = app._engine_for_pair(pid, pair_id=misc_id)
            self.assertIsNot(misc_after, misc_before)
            self.assertEqual(misc_after.worker_session, "ses_misc2")
            self.assertFalse(misc_after.running)
            pair_engines = app.status()["pair_engines"]
            self.assertEqual(pair_engines[dev_id]["status"], "running")
            self.assertEqual(pair_engines[misc_id]["status"], "stopped")
            self.assertEqual(pair_engines[misc_id]["worker_session"], "ses_misc2")
        finally:
            self.stop_all_engines(app)

    def test_live_swap_running_standby_swaps_only_that_engine(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        try:
            dev = app._engine_for_pair(pid, pair_id=dev_id)
            misc = app._engine_for_pair(pid, pair_id=misc_id)
            app.mutate("start", {"project_id": pid, "pair_id": dev_id})
            app.mutate("start", {"project_id": pid, "pair_id": misc_id})
            self.wait_until(lambda: dev.running and misc.running)
            dev_url = dev.planner_url

            result = app.save_project({
                "id": pid, "slot": "misc", "pair_id": misc_id, "name": "EngineA",
                "planner_url": "https://chatgpt.com/c/misc-live-rotated",
                "worker_session": "ses_misc_live",
            })
            self.assertTrue(result["ok"])
            self.assertIn("live", result.get("message", ""))
            self.wait_until(lambda: misc.planner_url.endswith("/c/misc-live-rotated"),
                            message="misc engine did not swap live")
            self.assertEqual(misc.worker_session, "ses_misc_live")
            self.assertTrue(misc.running)
            # Development untouched: same engine, same binding, still running.
            self.assertIs(app._engine_for_pair(pid, pair_id=dev_id), dev)
            self.assertEqual(dev.planner_url, dev_url)
            self.assertTrue(dev.running)
            self.assertIs(app.relay, dev)
            self.assertEqual(app.settings["worker_session"], "ses_dev")
        finally:
            self.stop_all_engines(app)

    # -- guards / stop-all ----------------------------------------------------

    def test_unknown_and_unconfigured_pair_mutations_rejected(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        try:
            with self.assertRaises(ValueError):
                app.mutate("start", {"project_id": pid, "pair_id": "no-such-pair"})
            reviewer_id = app.projects[0]["pairs"][2]["id"]
            with self.assertRaises(ValueError):
                app.mutate("start", {"project_id": pid, "pair_id": reviewer_id})
            # Legacy no-pair_id start still resolves the active pair.
            dev = app._engine_for_pair(pid, pair_id=dev_id)
            self.assertTrue(app.mutate("start", {"project_id": pid})["ok"])
            self.wait_until(lambda: dev.running)
            self.assertTrue(app.mutate("stop", {"project_id": pid})["ok"])
            self.wait_until(lambda: not dev.running)
        finally:
            self.stop_all_engines(app)

    def test_stop_all_stops_every_slot_of_the_project(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        try:
            dev = app._engine_for_pair(pid, pair_id=dev_id)
            misc = app._engine_for_pair(pid, pair_id=misc_id)
            app.mutate("start", {"project_id": pid, "pair_id": dev_id})
            app.mutate("start", {"project_id": pid, "pair_id": misc_id})
            self.wait_until(lambda: dev.running and misc.running)

            result = app.stop_all()
            self.assertTrue(result["ok"], result)
            self.assertEqual(sorted(result["stopped"]), sorted([dev_id, misc_id]))
            self.wait_until(lambda: not dev.running and not misc.running,
                            message="stop_all did not stop both slots")
        finally:
            self.stop_all_engines(app)

    def test_duplicate_binding_names_matched_slot_and_blocks_save(self):
        # Pasting one slot's Planner URL (or worker) into another slot's
        # edit must name the matched slot + project and block the save —
        # never silently retarget the edit onto the matched slot.
        app, pid, dev_id, misc_id = self.two_slot_app()
        with self.assertRaises(PairValidationError) as caught:
            app.save_project({
                "id": pid, "slot": "misc", "pair_id": misc_id, "name": "EngineA",
                "planner_url": "https://chatgpt.com/c/dev-main",
                "worker_session": "ses_brand_new_worker",
            })
        self.assertIn("Development slot of project EngineA",
                      caught.exception.errors["planner_url"])
        with self.assertRaises(PairValidationError) as caught_worker:
            app.save_project({
                "id": pid, "slot": "misc", "pair_id": misc_id, "name": "EngineA",
                "planner_url": "https://chatgpt.com/c/misc-other",
                "worker_session": "ses_dev",
            })
        self.assertIn("Development slot of project EngineA",
                      caught_worker.exception.errors["worker_session"])
        # Nothing was saved: Misc still holds its original binding.
        project = next(p for p in app.projects if p["id"] == pid)
        misc_slot = next(pair for pair in project["pairs"] if pair["id"] == misc_id)
        self.assertEqual(misc_slot["worker_session"], "ses_misc")
        self.assertTrue(misc_slot["planner_url"].endswith("/c/misc-main"))
        self.assertEqual(project["active_pair_id"], dev_id)

    def test_status_pair_engines_cover_all_configured_slots(self):
        app, pid, dev_id, misc_id = self.two_slot_app()
        status = app.status()
        # Every configured slot of every project appears (inc. the
        # default project created by App()).
        owner_by_pair = {pair["id"]: project["id"]
                         for project in app.projects
                         for pair in project.get("pairs") or []
                         if pair.get("planner_url") and pair.get("worker_session")}
        self.assertEqual(set(status["pair_engines"].keys()), set(owner_by_pair.keys()))
        self.assertIn(dev_id, status["pair_engines"])
        self.assertIn(misc_id, status["pair_engines"])
        for pair_id, summary in status["pair_engines"].items():
            self.assertEqual(summary["project_id"], owner_by_pair[pair_id])
            self.assertEqual(summary["pair_id"], pair_id)
            self.assertEqual(summary["status"], "stopped")
        saved = json.loads((app.runtime / "settings.json").read_text(encoding="utf8"))
        self.assertEqual(saved["schema"], 6)
        self.assertEqual(len(saved["projects"][0]["pairs"]), 3)


if __name__ == "__main__":
    unittest.main()
