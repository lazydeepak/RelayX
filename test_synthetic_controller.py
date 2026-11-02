import json, subprocess, tempfile, threading, unittest
from unittest.mock import patch
from pathlib import Path

from dashboard import App


class SyntheticControllerHarnessTests(unittest.TestCase):
    """Exercise the real pinned CLI with inert adapters, never live providers."""

    def test_real_packaged_controller_start_stop_lock_and_no_orphans(self):
        entered = threading.Event()
        release = threading.Event()

        def runner(command, **kwargs):
            if "--mode" in command and "start" in command:
                entered.set()
                release.wait(20)
            return subprocess.run(command, **kwargs)

        with tempfile.TemporaryDirectory() as runtime, tempfile.TemporaryDirectory() as project:
            with patch("dashboard.install_controller_dependencies"):
                app = App(runtime, runner=runner)
            app.settings = {"planner_url": "https://example.test/c/synthetic-conversation", "worker_session": "ses_synthetic"}
            app.last_verification = {
                "settings": dict(app.settings),
                "result": {"planner": {"conversation_id": "synthetic-conversation"},
                           "worker": {"location": project, "project_id": "synthetic-project"}},
            }
            self.assertEqual(app.status()["status"], "stopped")
            app._prepare_binding()

            result = []
            thread = threading.Thread(target=lambda: result.append(app.mutate("start")))
            thread.start()
            self.assertTrue(entered.wait(5))
            with self.assertRaises(RuntimeError):
                app.mutate("start")
            release.set()
            thread.join(30)
            self.assertFalse(thread.is_alive())
            self.assertEqual(app.status()["status"], "stopped")
            self.assertFalse((Path(runtime) / "state/controller-owner.json").exists())

            stopped = app.mutate("stop")
            self.assertTrue(stopped["ok"])
            self.assertEqual(app.status()["status"], "stopped")


if __name__ == "__main__":
    unittest.main()
