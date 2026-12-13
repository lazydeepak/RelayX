"""Concern 1 verification: shared Planner browser transport ownership.

Isolated temp runtimes with fake adapters only — no live providers, no
browser, no network. Every started loop is stopped in a finally block.

Covered: mutual exclusion and FIFO ordering across threads, validity
aborts (stale binding/stop), release on every exit path (including
failure), reentrant nested acquisition (receipt refresh inside an owned
span cannot deadlock), engine-level serialization of two projects behind
one shared transport, and no automatic duplicate after an ambiguous
submission (single submit attempt, uncertain — never blindly resent).
"""

import threading
import time
import tempfile
import unittest

from terminalbot_runner import LiveAdapters, RelayRunner, PlannerSubmissionError
from test_dashboard import FakeAdapters


def wait_for(predicate, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class TransportOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def adapters(self):
        return LiveAdapters(self.tmp.name, runner=lambda *a, **k: None)

    def test_concurrent_acquisitions_serialize_fifo(self):
        adapters = self.adapters()
        order = []
        release_first = threading.Event()
        entered_second = threading.Event()

        def hold_first():
            self.assertTrue(adapters.acquire_transport({"planner_url": "u-a", "operation": "submit"}))
            try:
                order.append("first-held")
                self.assertTrue(release_first.wait(timeout=30))
                order.append("first-releasing")
            finally:
                adapters.release_transport()

        def queued_second():
            entered_second.set()
            self.assertTrue(adapters.acquire_transport({"planner_url": "u-b", "operation": "submit"}))
            try:
                order.append("second-held")
            finally:
                adapters.release_transport()

        first = threading.Thread(target=hold_first)
        second = threading.Thread(target=queued_second)
        try:
            first.start()
            self.assertTrue(wait_for(lambda: adapters.transport_status()["owner"] is not None, 10))
            second.start()
            self.assertTrue(entered_second.wait(timeout=30))
            deadline = time.time() + 5
            while time.time() < deadline and len(order) < 1:
                time.sleep(0.05)
            # Second waiter queues instead of proceeding while owned.
            queued = adapters.transport_status()["queued"]
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["planner_url"], "u-b")
            self.assertNotIn("second-held", order)
            release_first.set()
            second.join(timeout=30)
            first.join(timeout=30)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
        finally:
            release_first.set()
            first.join(timeout=10)
            second.join(timeout=10)
        self.assertEqual(order, ["first-held", "first-releasing", "second-held"])
        self.assertIsNone(adapters.transport_status()["owner"])

    def test_invalid_attempt_never_acquires(self):
        adapters = self.adapters()
        self.assertFalse(adapters.acquire_transport(
            {"planner_url": "u-x", "operation": "submit"}, valid=lambda: False))
        self.assertIsNone(adapters.transport_status()["owner"])
        self.assertEqual(adapters.transport_status()["queued"], [])
        # The lock stays usable afterwards.
        self.assertTrue(adapters.acquire_transport({"planner_url": "u-x", "operation": "submit"}))
        adapters.release_transport()

    def test_stop_during_queue_aborts_launch(self):
        adapters = self.adapters()
        entered = threading.Event()
        release = threading.Event()
        valid = {"ok": True}
        outcome = {}

        def holder():
            self.assertTrue(adapters.acquire_transport({"planner_url": "u-h", "operation": "submit"}))
            try:
                entered.set()
                self.assertTrue(release.wait(timeout=30))
            finally:
                adapters.release_transport()

        def waiter():
            outcome["granted"] = adapters.acquire_transport(
                {"planner_url": "u-w", "operation": "submit"}, lambda: valid["ok"])

        owner = threading.Thread(target=holder)
        queued = threading.Thread(target=waiter)
        try:
            owner.start()
            self.assertTrue(entered.wait(timeout=30))
            queued.start()
            time.sleep(0.5)  # let the waiter queue behind the owner
            self.assertEqual(len(adapters.transport_status()["queued"]), 1)
            # Owner stops the project while the waiter is queued.
            valid["ok"] = False
            release.set()
            owner.join(timeout=30)
            queued.join(timeout=30)
            self.assertFalse(owner.is_alive())
            self.assertFalse(queued.is_alive())
        finally:
            valid["ok"] = True
            release.set()
            owner.join(timeout=10)
            queued.join(timeout=10)
        self.assertIs(outcome.get("granted"), False)
        self.assertIsNone(adapters.transport_status()["owner"])

    def test_failure_releases_ownership(self):
        adapters = self.adapters()
        self.assertTrue(adapters.acquire_transport({"planner_url": "u-f", "operation": "submit"}))
        try:
            raise RuntimeError("synthetic transport failure")
        except RuntimeError:
            pass
        finally:
            adapters.release_transport()
        # A later delegation can acquire immediately: no wedge.
        self.assertTrue(adapters.acquire_transport({"planner_url": "u-g", "operation": "submit"}))
        adapters.release_transport()
        self.assertIsNone(adapters.transport_status()["owner"])

    def test_nested_acquire_does_not_deadlock(self):
        # Receipt refresh runs inside an owned submit span (reentrant).
        adapters = self.adapters()
        self.assertTrue(adapters.acquire_transport({"planner_url": "u-n", "operation": "submit"}))
        try:
            self.assertTrue(adapters.acquire_transport({"planner_url": "u-n", "operation": "refresh"}))
            adapters.release_transport()
        finally:
            adapters.release_transport()
        self.assertIsNone(adapters.transport_status()["owner"])
        with self.assertRaises(RuntimeError):
            adapters.release_transport()  # non-owner release is a bug signal

    def test_owned_refresh_call_does_not_deadlock(self):
        # The exact receipt-wait pattern: a refresh issued from the owning
        # thread inside an owned span must re-enter, not deadlock.
        adapters = FakeAdapters()
        self.assertTrue(adapters.acquire_transport({"planner_url": "u-r", "operation": "submit"}))
        try:
            result = adapters.refresh_planner("https://chatgpt.com/c/proj-r")
            self.assertTrue(result.get("ok"))
            opened = adapters.open_planner("https://chatgpt.com/c/proj-r")
            self.assertTrue(opened.get("opened"))
        finally:
            adapters.release_transport()
        self.assertIsNone(adapters.transport_status()["owner"])

    def test_status_shape(self):
        adapters = self.adapters()
        status = adapters.transport_status()
        self.assertIsNone(status["owner"])
        self.assertEqual(status["queued"], [])


class EngineTransportIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp_a = tempfile.TemporaryDirectory()
        self.tmp_b = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp_a.cleanup()
        self.tmp_b.cleanup()

    def make_engine(self, tmp, url, session, adapters):
        return RelayRunner(tmp.name, url, session, adapters,
                           interval=0.01, watermark=False)

    def test_competing_projects_serialize_submits(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        engine_a = self.make_engine(self.tmp_a, "https://chatgpt.com/c/proj-a",
                                   "ses_proj_a", adapters)
        engine_b = self.make_engine(self.tmp_b, "https://chatgpt.com/c/proj-b",
                                   "ses_proj_b", adapters)
        calls = []
        entered = threading.Event()
        release = threading.Event()
        started_b = []
        finished_a = []
        original = FakeAdapters.submit_message

        def gated_submit(self, url, text):
            calls.append((url, text, time.monotonic()))
            if len(calls) == 1:
                entered.set()
                assert release.wait(timeout=30), "test gate timed out"
                finished_a.append(time.monotonic())
            else:
                started_b.append(time.monotonic())
            return original(self, url, text)

        adapters.submit_message = gated_submit.__get__(adapters, FakeAdapters)
        results = {}

        def run(name, engine, issue):
            operation = engine._new_operation("worker_to_planner", "worker-" + name, issue)
            engine.state["pending"] = operation
            results[name] = engine._submit_and_confirm_planner(operation)

        first = threading.Thread(target=run, args=("a", engine_a, "Report A ready"))
        second = threading.Thread(target=run, args=("b", engine_b, "Report B ready"))
        try:
            first.start()
            self.assertTrue(entered.wait(timeout=30))
            second.start()
            time.sleep(0.5)
            # B is queued behind A's owned transaction: no second submit yet.
            self.assertEqual(len(calls), 1)
            self.assertEqual(adapters.transport_status()["queued"][0]["planner_url"],
                             "https://chatgpt.com/c/proj-b")
            release.set()
            first.join(timeout=60)
            second.join(timeout=60)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
        finally:
            release.set()
            first.join(timeout=10)
            second.join(timeout=10)
        self.assertEqual(len(calls), 2)
        # Serialized: B's submit started only after A's submit finished.
        self.assertGreaterEqual(started_b[0], finished_a[0])
        # Both deliveries confirmed on their own bindings.
        for engine in (engine_a, engine_b):
            self.assertIsNotNone(engine.state.get("last_confirmed_delivery"))
        self.assertIsNone(adapters.transport_status()["owner"])

    def test_ambiguous_submit_is_not_retried_automatically(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        attempts = []

        def flaky_submit(self, url, text):
            attempts.append((url, text))
            raise PlannerSubmissionError("synthetic ambiguous submit", True)

        adapters.submit_message = flaky_submit.__get__(adapters, FakeAdapters)
        engine = self.make_engine(self.tmp_a, "https://chatgpt.com/c/proj-a",
                                 "ses_proj_a", adapters)
        try:
            engine.start()
            self.assertTrue(wait_for(lambda: engine.running, 15))
            # A fresh Planner turn arrives after Start so it is not
            # baselined away as historical.
            adapters.planner = {"id": "planner-loop-1", "text": "Run the nightly job",
                                "role": "assistant", "completed": True}
            # The loop runs one planner turn, dispatches to the worker, gets
            # the report, then hits the ambiguous submit.
            self.assertTrue(wait_for(
                lambda: engine.state.get("unresolved") is not None, 30))
            unresolved = engine.state.get("unresolved")
            self.assertTrue(unresolved.get("submission_attempted"))
            count_at_fence = len(attempts)
            self.assertEqual(count_at_fence, 1)
            # The fenced operation is never blindly resent.
            time.sleep(2.0)
            self.assertEqual(len(attempts), count_at_fence)
            self.assertIsNotNone(engine.state.get("unresolved"))
        finally:
            try:
                engine.stop()
            except Exception:
                pass

    def test_submit_timeout_releases_ownership_and_preserves_evidence(self):
        import subprocess
        adapters = FakeAdapters()
        adapters.auto_ack = False
        attempts = []

        def timeout_submit(self, url, text):
            attempts.append((url, text))
            raise subprocess.TimeoutExpired(["node", "send_chatgpt.js"], 600)

        adapters.submit_message = timeout_submit.__get__(adapters, FakeAdapters)
        engine = self.make_engine(self.tmp_a, "https://chatgpt.com/c/proj-a",
                                 "ses_proj_a", adapters)
        try:
            engine.start()
            self.assertTrue(wait_for(lambda: engine.running, 15))
            adapters.planner = {"id": "planner-loop-2", "text": "Run the nightly job",
                                "role": "assistant", "completed": True}
            self.assertTrue(wait_for(
                lambda: engine.state.get("unresolved") is not None, 30))
            unresolved = engine.state.get("unresolved")
            # Uncertain outcome: attempted, never confirmed, never resent.
            self.assertTrue(unresolved.get("submission_attempted"))
            self.assertEqual(len(attempts), 1)
            # The shared transport is released for other projects.
            self.assertIsNone(adapters.transport_status()["owner"])
            time.sleep(2.0)
            self.assertEqual(len(attempts), 1)
        finally:
            try:
                engine.stop()
            except Exception:
                pass
