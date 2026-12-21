"""Unit tests for canonical permanent slots and user-added custom slots."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from terminalbot_dashboard import App, DEFAULTS, _fixed_pair_slots
from test_dashboard import FakeAdapters


class TestMultiSlot(unittest.TestCase):
    def _make_app(self, tmp: str):
        runtime = Path(tmp) / "runtime"
        dev_root = Path(tmp) / "dev"
        dev_root.mkdir(parents=True, exist_ok=True)
        adapters = FakeAdapters()
        app = App(runtime=runtime, adapters=adapters, dev_root=dev_root)
        project = {
            "id": "proj_test_00000000000001",
            "name": "OdareHub",
            "pairs": [
                {
                    "id": "p-dev",
                    "slot": "development",
                    "name": "Development",
                    "planner_url": DEFAULTS["planner_url"],
                    "worker_session": DEFAULTS["worker_session"],
                },
                {"id": "p-misc", "slot": "misc", "name": "Misc works"},
                {"id": "p-rev", "slot": "reviewer", "name": "Reviewer"},
            ],
            "active_pair_id": "p-dev",
        }
        app.projects = [project]
        app.selected_project_id = "proj_test_00000000000001"
        app._write_projects(
            app.projects,
            app.selected_project_id,
            app.master_worker_session,
            app.model_allowlist,
            app.history_retention_days,
        )
        return app, runtime, dev_root, adapters

    def test_add_slot_preserves_canonical_and_persists_without_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, runtime, dev_root, adapters = self._make_app(tmp)
            result = app.add_slot("proj_test_00000000000001", "QA Checks")
            self.assertTrue(result["ok"])
            self.assertEqual(result["pair"]["slot"], "qa-checks")
            self.assertEqual(result["pair"]["name"], "QA Checks")

            slots = result["project"]["pairs"]
            self.assertEqual(
                [s["slot"] for s in slots],
                ["development", "misc", "reviewer", "qa-checks"],
            )

            # _fixed_pair_slots round-trip preserves canonical + custom slot
            normalized, extras = _fixed_pair_slots(slots)
            self.assertEqual(extras, [])
            self.assertEqual(
                [s["slot"] for s in normalized],
                ["development", "misc", "reviewer", "qa-checks"],
            )
            self.assertEqual(normalized[3]["name"], "QA Checks")

            # Reloading App preserves the custom slot and does not rewrite settings.json
            settings_path = runtime / "settings.json"
            before_bytes = settings_path.read_text()
            before_mtime = settings_path.stat().st_mtime_ns
            reloaded = App(runtime=runtime, adapters=adapters, dev_root=dev_root)
            reloaded_proj = next(p for p in reloaded.projects if p["id"] == "proj_test_00000000000001")
            self.assertEqual(
                [s["slot"] for s in reloaded_proj["pairs"]],
                ["development", "misc", "reviewer", "qa-checks"],
            )
            self.assertEqual(settings_path.read_text(), before_bytes)
            self.assertEqual(settings_path.stat().st_mtime_ns, before_mtime)

            saved = json.loads(before_bytes)
            self.assertEqual(len(saved["projects"][0]["pairs"]), 4)

    def test_add_slot_rejects_invalid_and_duplicate_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _runtime, _dev_root, _adapters = self._make_app(tmp)

            for bad in ("", "   ", "!!!", "---", "x" * 33):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        app.add_slot("proj_test_00000000000001", bad)

            for alias in ("Dev", "development", "Misc", "Misc works", "Rev", "Reviewer"):
                with self.subTest(alias=alias):
                    with self.assertRaises(ValueError):
                        app.add_slot("proj_test_00000000000001", alias)

            app.add_slot("proj_test_00000000000001", "Release Ops")
            for dup in ("Release Ops", "release ops", "release-ops"):
                with self.subTest(dup=dup):
                    with self.assertRaises(ValueError):
                        app.add_slot("proj_test_00000000000001", dup)
    def test_background_submission_applies_to_every_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _runtime, _dev_root, adapters = self._make_app(tmp)
            project = app.projects[0]
            misc = next(q for q in project["pairs"] if q["slot"] == "misc")
            misc["planner_url"] = "https://chatgpt.com/c/misc-main"
            misc["worker_session"] = "ses_misc"
            app.save({"background_submission": True})
            self.assertTrue(adapters.background_submit)
            summaries = app.status()["pair_engines"]
            self.assertEqual(len(summaries), 2)
            self.assertEqual({row["submission_mode"] for row in summaries.values()}, {"background"})
            app.save({"background_submission": False})
            self.assertEqual({row["submission_mode"] for row in app.status()["pair_engines"].values()},
                             {"foreground"})

    def test_pair_engine_status_exposes_planner_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _runtime, _dev_root, _adapters = self._make_app(tmp)
            engine = app._engine_for_pair("proj_test_00000000000001", pair_id="p-dev")
            engine.state.update({"planner_backoff": True, "planner_backoff_seconds": 120.0,
                                 "planner_backoff_evidence": "confirmed-429",
                                 "planner_backoff_attempt": 2,
                                 "planner_wait_deadline": time.time() + 100})
            summary = app.status()["pair_engines"]["p-dev"]
            self.assertEqual(summary["planner_cooldown"]["reason"], "confirmed-429")
            self.assertEqual(summary["planner_cooldown"]["attempt"], 2)
            self.assertGreater(summary["planner_cooldown"]["remaining_seconds"], 90)

    def test_start_skips_planner_tab_cleanup_when_conversation_is_shared(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _runtime, _dev_root, adapters = self._make_app(tmp)
            project = app.projects[0]
            misc_pair = next(q for q in project["pairs"] if q["slot"] == "misc")
            # Shared conversation: normally blocked at save, but archived or
            # manual states can still expose it. Cleanup must not close it.
            misc_pair["planner_url"] = DEFAULTS["planner_url"]
            misc_pair["worker_session"] = "ses_shared_misc"
            try:
                self.assertTrue(app._planner_shared_with_other_pair(project["id"], "p-dev"))
                app.mutate("start", {"project_id": project["id"], "pair_id": "p-dev"})
                self.assertEqual([call for call in adapters.planner_tab_calls
                                  if call[0] == "reset"], [])
                self.assertEqual([call[0] for call in adapters.planner_tab_calls], ["state"])
            finally:
                for engine in list(app.engines.values()):
                    try:
                        engine.stop()
                    except Exception:
                        pass


if __name__ == "__main__":
    unittest.main()
