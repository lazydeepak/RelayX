"""Isolated host-shutdown regression tests (temporary runtimes, fake adapters)."""
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from relayx_dashboard import App
from relayx_store import RelayxStore
from test_dashboard import FakeAdapters

PLANNER = "https://chatgpt.com/c/signal-test"
WORKER = "ses_signal"


class HostShutdownTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.runtime = self.tmp / "runtime"
        self.dev = self.tmp / "dev"
        self.dev.mkdir()
        (self.dev / "EngineA").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def app(self):
        return App(self.runtime, adapters=FakeAdapters(), dev_root=self.dev)

    def journal_path(self):
        identity = hashlib.sha256(f"{PLANNER}\0{WORKER}".encode()).hexdigest()
        return self.runtime / f"pair-{identity}.json"

    def journal(self):
        identity = hashlib.sha256(f"{PLANNER}\0{WORKER}".encode()).hexdigest()
        data = RelayxStore(self.runtime).read_journal(identity)
        if data is None:
            raise AssertionError(f"journal missing from store for identity {identity}")
        return data

    def started_app(self):
        app = self.app()
        created = app.save_project({"name": "EngineA", "planner_url": PLANNER,
                                    "worker_session": WORKER})["project"]
        app.mutate("start", {"project_id": created["id"]})
        return app, created["id"]

    def test_shutdown_is_idempotent_and_preserves_running_intent(self):
        app, project_id = self.started_app()
        try:
            self.assertTrue(app.relay.running)
            first = app.shutdown()
            second = app.shutdown()
            self.assertTrue(first["ok"])
            self.assertTrue(second.get("already"))
            self.assertEqual(self.journal()["operator_intent"]["value"], "running")
            self.assertFalse(app.relay.running)
        finally:
            app.shutdown()

    def test_shutdown_preserves_paused_and_stopped_intent(self):
        for intent in ("paused", "stopped"):
            with self.subTest(intent=intent):
                if self.runtime.exists():
                    import shutil
                    shutil.rmtree(self.runtime)
                app, _ = self.started_app()
                try:
                    app.relay._record_operator_intent(intent)
                    app.shutdown()
                    self.assertEqual(self.journal()["operator_intent"]["value"], intent)
                finally:
                    app.shutdown()

    def test_shutdown_preserves_uncertain_delivery_evidence(self):
        app, _ = self.started_app()
        try:
            # Stop first so the loop is quiesced and cannot race the
            # evidence operation into the journal fence; shutdown must
            # then preserve both the stopped intent and the evidence.
            app.relay.stop()
            self.assertFalse(app.relay.running)
            operation = app.relay._new_operation("worker_to_planner", "worker-1", "report")
            operation["submission_attempted"] = True
            # Seed the fence directly: the stopped loop may already have
            # fenced its own interrupted operation, so _begin_operation's
            # another-uncertain guard would (correctly) refuse this one.
            journal = app.relay._read_pair_journal()
            journal["uncertain"] = app.relay._journal_operation(operation)
            app.relay._write_pair_journal(journal)
            app.shutdown()
            journal = self.journal()
            self.assertEqual(journal["operator_intent"]["value"], "stopped")
            self.assertEqual(journal["uncertain"]["operation_id"], operation["operation_id"])
        finally:
            app.shutdown()

    def test_shutdown_blocks_new_start_and_resume(self):
        app, project_id = self.started_app()
        try:
            app.shutdown()
            with self.assertRaisesRegex(ValueError, "Host shutdown in progress"):
                app.mutate("start", {"project_id": project_id})
            self.assertEqual(app.relay.resume().get("status"), "shutting_down")
        finally:
            app.shutdown()

    def test_operator_stop_still_persists_stopped_intent(self):
        app, project_id = self.started_app()
        try:
            app.mutate("stop", {"project_id": project_id})
            self.assertEqual(self.journal()["operator_intent"]["value"], "stopped")
        finally:
            app.shutdown()

    def test_shutdown_during_planner_generation_preserves_evidence(self):
        app = self.app()
        app.adapters.planner = {"id": "planner-stream", "text": "partial",
                                "role": "assistant", "completed": False}
        created = app.save_project({"name": "EngineA", "planner_url": PLANNER,
                                    "worker_session": WORKER})["project"]
        app.mutate("start", {"project_id": created["id"]})
        try:
            app.shutdown()
            journal = self.journal()
            self.assertEqual(journal["operator_intent"]["value"], "running")
            self.assertIsNotNone(journal.get("engine_resume"))
        finally:
            app.shutdown()

    def test_shutdown_during_worker_execution_preserves_evidence(self):
        app = self.app()
        app.adapters.worker_busy = True
        created = app.save_project({"name": "EngineA", "planner_url": PLANNER,
                                    "worker_session": WORKER})["project"]
        app.mutate("start", {"project_id": created["id"]})
        try:
            app.shutdown()
            self.assertEqual(self.journal()["operator_intent"]["value"], "running")
        finally:
            app.shutdown()

    def test_sigint_and_sigterm_shutdown_preserve_intent_and_ownership(self):
        child_code = (
            "import sys\n"
            "from relayx_dashboard import App, install_shutdown_handlers\n"
            "from test_dashboard import FakeAdapters\n"
            "runtime, dev = sys.argv[1], sys.argv[2]\n"
            "app = App(runtime, adapters=FakeAdapters(), dev_root=dev)\n"
            "project = app.save_project({'name': 'EngineA', 'planner_url': %r, "
            "'worker_session': %r})['project']\n"
            "app.mutate('start', {'project_id': project['id']})\n"
            "class Server:\n"
            "    def shutdown(self): pass\n"
            "stop_event = install_shutdown_handlers(app, Server())\n"
            "print('READY', flush=True)\n"
            "stop_event.wait(30)\n"
            "print('DONE', flush=True)\n" % (PLANNER, WORKER))
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum):
                runtime = self.tmp / f"runtime-{signum}"
                child = subprocess.Popen([sys.executable, "-c", child_code, str(runtime), str(self.dev)],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         text=True, cwd=str(Path(__file__).resolve().parent))
                try:
                    self.assertEqual(child.stdout.readline().strip(), "READY")
                    child.send_signal(signum)
                    stdout, stderr = child.communicate(timeout=30)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.communicate()
                self.assertEqual(child.returncode, 0, stderr or stdout)
                identity = hashlib.sha256(f"{PLANNER}\0{WORKER}".encode()).hexdigest()
                journal = RelayxStore(runtime).read_journal(identity)
                self.assertEqual(journal["operator_intent"]["value"], "running")
                # The next host acquires ownership and retains continuity
                # evidence (it may correctly stay parked on an unresolved
                # boundary instead of auto-starting).
                next_host = App(runtime, adapters=FakeAdapters(), dev_root=self.dev)
                try:
                    next_host._host_begin_admission("test")
                    next_host._host_end_admission("test")
                    self.assertTrue(next_host.relay.running
                                    or next_host.relay._restored_resume is not None
                                    or next_host.relay._restored_pending is not None)
                finally:
                    next_host.shutdown()

    def test_shutdown_timeout_retains_ownership_until_adapter_terminates(self):
        app = self.app()
        block = threading.Event()
        entered = threading.Event()
        original = app.adapters.planner_latest

        def slow(url):
            # Block only the relay loop, never Start admission on the main thread.
            if threading.current_thread() is not threading.main_thread():
                entered.set()
                block.wait(10)
            return original(url)

        app.adapters.planner_latest = slow
        created = app.save_project({"name": "EngineA", "planner_url": PLANNER,
                                    "worker_session": WORKER})["project"]
        app.mutate("start", {"project_id": created["id"]})
        self.assertTrue(entered.wait(5), "the adapter call must be in flight")
        result = app.shutdown(wait_timeout=0.1)
        self.assertFalse(result["ok"])
        self.assertIsNotNone(app._host_lock_fd, "runtime ownership retained")
        other = os.open(app._host_lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(other)
        block.set()
        self.assertTrue(app.relay.await_shutdown(10)["ok"])
        app._host_release_if_idle()
        self.assertIsNone(app._host_lock_fd)

    def test_all_engines_signalled_before_waiting(self):
        app = self.app()
        block = threading.Event()
        original = app.adapters.planner_latest

        def slow(url):
            if "stall" in url:
                block.wait(10)
            return original(url)

        app.adapters.planner_latest = slow
        created = app.save_project({"name": "EngineA", "planner_url": "https://chatgpt.com/c/stall",
                                    "worker_session": "ses_stall"})["project"]
        app.mutate("start", {"project_id": created["id"]})
        app.save_project({"id": created["id"], "slot": "misc",
                          "pair_id": created["pairs"][1]["id"], "name": "EngineA",
                          "planner_url": "https://chatgpt.com/c/fast",
                          "worker_session": "ses_fast"})
        engines = list(app.engines.values())
        self.assertGreaterEqual(len(engines), 2)
        outcome = []
        caller = threading.Thread(target=lambda: outcome.append(app.shutdown(wait_timeout=5)))
        caller.start()
        try:
            deadline = time.time() + 2
            while time.time() < deadline and not all(e._shutting_down for e in engines):
                time.sleep(0.01)
            self.assertTrue(all(e._shutting_down for e in engines),
                            "every engine is signalled before waiting")
            self.assertFalse(outcome, "shutdown waits for the stalled engine")
        finally:
            block.set()
            caller.join(10)
        self.assertTrue(outcome and outcome[0]["ok"])

    def test_repeated_shutdown_requests_and_evidence_preserved(self):
        app, _ = self.started_app()
        operation = app.relay._new_operation("worker_to_planner", "worker-1", "report")
        operation["submission_attempted"] = True
        app.relay._begin_operation(operation)
        results = []
        threads = [threading.Thread(target=lambda: results.append(app.shutdown(wait_timeout=5)))
                   for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertTrue(all(row["ok"] for row in results), results)
        journal = self.journal()
        self.assertEqual(journal["operator_intent"]["value"], "running")
        self.assertEqual(journal["uncertain"]["operation_id"], operation["operation_id"])


if __name__ == "__main__":
    unittest.main()
