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

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from relayx_dashboard import App
from relayx_runner import LiveAdapters, PlannerSubmissionError, RelayRunner, _binding_id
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
            queued = adapters.transport_status()["pending"]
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
        self.assertEqual(adapters.transport_status()["pending"], [])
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
            self.assertEqual(len(adapters.transport_status()["pending"]), 1)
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
        self.assertTrue(status["available"])
        self.assertIsInstance(status["snapshot_seq"], int)
        self.assertIsInstance(status["snapshot_at"], float)
        self.assertEqual(len(status["boot_id"]), 32)
        self.assertIsNone(status["owner"])
        self.assertEqual(status["pending"], [])
        self.assertIsNone(status["last_outcome"])
        self.assertIsNone(status["error"])
        # Sequence advances monotonically per snapshot.
        again = adapters.transport_status()
        self.assertGreater(again["snapshot_seq"], status["snapshot_seq"])
        self.assertEqual(again["boot_id"], status["boot_id"])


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

        def gated_submit(self, url, text, background=None, method=None):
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
            self.assertEqual(adapters.transport_status()["pending"][0]["planner_url"],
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

        def flaky_submit(self, url, text, background=None, method=None):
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

        def timeout_submit(self, url, text, background=None, method=None):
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


class TransportContractTests(unittest.TestCase):
    """TB-MP-TRANSPORT-01B: rev-t2b snapshot shape, identity, deadlines."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def adapters(self):
        return LiveAdapters(self.tmp.name, runner=lambda *a, **k: None)

    def test_owner_and_pending_carry_t2b_identity(self):
        adapters = self.adapters()
        owner_identity = {
            "project_id": "proj-a", "planner_url": "https://chatgpt.com/c/aaa111",
            "worker_session": "ses_aaa111", "generation": 4,
            "operation": "submit", "operation_id": "op-p2w-1",
            "coalesce_key": "op-p2w-1",
        }
        pending_identity = {
            "project_id": "proj-b", "planner_url": "https://chatgpt.com/c/bbb222",
            "worker_session": "ses_bbb222", "generation": 2,
            "operation": "submit", "operation_id": "op-p2w-2",
            "coalesce_key": "op-p2w-2",
        }
        record = adapters.acquire_transport(owner_identity)
        self.assertIsInstance(record, dict)
        self.assertTrue(record["attempt_id"])
        self.assertTrue(record["request_id"])
        entered = threading.Event()
        outcome = {}

        def waiter():
            entered.set()
            record = adapters.acquire_transport(pending_identity)
            outcome["record"] = record
            if isinstance(record, dict):
                adapters.release_transport()

        thread = threading.Thread(target=waiter)
        try:
            thread.start()
            self.assertTrue(entered.wait(timeout=30))
            self.assertTrue(wait_for(
                lambda: len(adapters.transport_status()["pending"]) == 1, 15))
            snap = adapters.transport_status()
            owner = snap["owner"]
            self.assertEqual(owner["project_id"], "proj-a")
            self.assertEqual(owner["binding_id"],
                             _binding_id("https://chatgpt.com/c/aaa111", "ses_aaa111"))
            self.assertEqual(owner["generation"], 4)
            self.assertEqual(owner["operation_id"], "op-p2w-1")
            self.assertEqual(owner["attempt_id"], record["attempt_id"])
            self.assertEqual(owner["request_id"], record["request_id"])
            self.assertEqual(owner["stage"], "executing")
            self.assertGreater(owner["deadline_at"], owner["started_at"])
            self.assertLessEqual(owner["enqueued_at"], owner["started_at"])
            pending = snap["pending"][0]
            self.assertEqual(pending["position"], 1)
            self.assertEqual(pending["project_id"], "proj-b")
            self.assertIsNone(pending["attempt_id"])  # minted only on acquisition
            self.assertTrue(pending["request_id"])
            self.assertNotIn("stage", pending)
            self.assertNotIn("deadline_at", pending)
            self.assertGreater(pending["wait_deadline_at"], pending["enqueued_at"])
            self.assertGreaterEqual(pending["wait_seconds"], 0)
        finally:
            adapters.release_transport()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())

    def test_duplicate_live_submission_is_coalesced(self):
        adapters = self.adapters()
        identity = {
            "project_id": "proj-a", "planner_url": "https://chatgpt.com/c/aaa111",
            "worker_session": "ses_aaa111", "generation": 4,
            "operation": "submit", "operation_id": "op-p2w-1",
            "coalesce_key": "op-p2w-1",
        }
        self.assertIsInstance(adapters.acquire_transport(identity), dict)
        try:
            outcome = {}

            def duplicate():
                outcome["record"] = adapters.acquire_transport(dict(identity))

            thread = threading.Thread(target=duplicate)
            thread.start()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertIs(outcome.get("record"), False)
            self.assertEqual(adapters.transport_status()["pending"], [])
        finally:
            adapters.release_transport()

    def test_expired_deadline_marks_terminating_but_retains_owner(self):
        adapters = self.adapters()
        granted = threading.Event()
        outcome = {}

        def holder():
            outcome["record"] = adapters.acquire_transport(
                {"planner_url": "u-deadline", "operation": "submit"}, hold_timeout=0.2)
            granted.set()
            time.sleep(0.6)  # past the deadline while still operating
            adapters.release_transport()

        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(granted.wait(timeout=30))
        self.assertTrue(wait_for(
            lambda: (adapters.transport_status()["owner"] or {}).get("stage") == "terminating", 15))
        snap = adapters.transport_status()
        self.assertIsNotNone(snap["owner"])  # retained until actual release
        self.assertEqual(snap["owner"]["stage"], "terminating")
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        after = adapters.transport_status()
        self.assertIsNone(after["owner"])
        self.assertEqual(after["last_outcome"]["outcome"], "timeout")
        self.assertEqual(after["last_outcome"]["attempt_id"],
                         outcome["record"]["attempt_id"])

    def test_wait_deadline_tightens_behind_short_owner(self):
        adapters = self.adapters()
        record = adapters.acquire_transport(
            {"project_id": "proj-a", "operation": "submit"}, hold_timeout=30.0)
        self.assertIsInstance(record, dict)
        entered = threading.Event()
        outcome = {}

        def waiter():
            entered.set()
            got = adapters.acquire_transport(
                {"project_id": "proj-b", "operation": "title",
                 "operation_id": "op-title-1", "coalesce_key": "op-title-1"},
                hold_timeout=60.0)
            outcome["record"] = got
            if isinstance(got, dict):
                adapters.release_transport()

        thread = threading.Thread(target=waiter, daemon=True)
        try:
            thread.start()
            self.assertTrue(entered.wait(timeout=30))
            self.assertTrue(wait_for(
                lambda: len(adapters.transport_status()["pending"]) == 1, 15))
            pending = adapters.transport_status()["pending"][0]
            budget = pending["wait_deadline_at"] - pending["enqueued_at"]
            # Dynamic bound: owner remaining (~30s) + grace (60s) + own hold
            # (60s) ≈ 150s — tighter than the legacy max(300, 2*60)=300s,
            # and never below the 120s floor.
            self.assertGreaterEqual(budget, 120.0)
            self.assertLess(budget, 200.0)
        finally:
            adapters.release_transport()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())

    def test_per_project_waiter_cap_rejects_excess(self):
        adapters = self.adapters()
        holder = adapters.acquire_transport(
            {"project_id": "proj-holder", "operation": "submit"})
        self.assertIsInstance(holder, dict)
        threads = []
        outcomes = {}

        def make_waiter(index):
            def waiter():
                got = adapters.acquire_transport(
                    {"project_id": "proj-flood", "operation": "readiness",
                     "operation_id": f"op-flood-{index}",
                     "coalesce_key": f"op-flood-{index}"})
                outcomes[index] = got
                if isinstance(got, dict):
                    adapters.release_transport()
            return waiter

        try:
            for index in range(6):
                thread = threading.Thread(target=make_waiter(index), daemon=True)
                thread.start()
                threads.append(thread)
            self.assertTrue(wait_for(
                lambda: len(adapters.transport_status()["pending"]) == 6, 15))
            # Seventh waiter for the same project is rejected immediately
            # (from its own thread — the holder thread would be reentrant)
            # instead of parking behind the cap.
            rejected_outcome = {}

            def excess():
                rejected_outcome["record"] = adapters.acquire_transport(
                    {"project_id": "proj-flood", "operation": "readiness",
                     "operation_id": "op-flood-extra", "coalesce_key": "op-flood-extra"})

            excess_thread = threading.Thread(target=excess, daemon=True)
            excess_thread.start()
            excess_thread.join(timeout=10)
            self.assertFalse(excess_thread.is_alive())
            self.assertIs(rejected_outcome.get("record"), False)
            self.assertEqual(
                adapters.transport_status()["metrics"]["fairness_rejected"], 1)
            # A different project is unaffected by the cap.
            other = {}

            def other_waiter():
                got = adapters.acquire_transport(
                    {"project_id": "proj-other", "operation": "readiness",
                     "operation_id": "op-other-1", "coalesce_key": "op-other-1"})
                other["record"] = got
                if isinstance(got, dict):
                    adapters.release_transport()

            other_thread = threading.Thread(target=other_waiter, daemon=True)
            other_thread.start()
            threads.append(other_thread)
            self.assertTrue(wait_for(
                lambda: len(adapters.transport_status()["pending"]) == 7, 15))
        finally:
            adapters.release_transport()
            for thread in threads:
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())

    def test_outcome_recording_uses_attempt_identity(self):
        adapters = self.adapters()
        record = adapters.acquire_transport(
            {"project_id": "proj-a", "planner_url": "https://chatgpt.com/c/aaa111",
             "worker_session": "ses_aaa111", "generation": 4,
             "operation": "submit", "operation_id": "op-p2w-9"})
        self.assertTrue(adapters.note_transport_stage("verifying"))
        self.assertEqual(adapters.transport_status()["owner"]["stage"], "verifying")
        self.assertTrue(adapters.note_transport_outcome(
            "confirmed", "receipt_verified", record))
        adapters.release_transport()
        outcome = adapters.transport_status()["last_outcome"]
        self.assertEqual(outcome["outcome"], "confirmed")
        self.assertEqual(outcome["project_id"], "proj-a")
        self.assertEqual(outcome["attempt_id"], record["attempt_id"])
        self.assertEqual(outcome["generation"], 4)


class DashboardTransportContractTests(unittest.TestCase):
    """TB-MP-TRANSPORT-01B: App.status transport + engine binding surface."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.devroot = os.path.join(self.tmp.name, "dev")
        for name in ("EngineA", "EngineB"):
            os.makedirs(os.path.join(self.devroot, name))

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, adapters=None):
        return App(self.tmp.name, adapters=adapters or FakeAdapters(),
                   dev_root=self.devroot)

    def two_project_app(self, adapters=None):
        app = self.app(adapters)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        return app, selected, other

    def test_status_exposes_transport_and_engine_identity(self):
        app, selected, other = self.two_project_app()
        state = app.status()
        transport = state["transport"]
        self.assertTrue(transport["available"])
        self.assertEqual(len(transport["boot_id"]), 32)
        self.assertIsInstance(transport["snapshot_seq"], int)
        self.assertIsInstance(transport["snapshot_at"], float)
        self.assertIsNone(transport["owner"])
        self.assertEqual(transport["pending"], [])
        for pid in (selected, other):
            summary = state["engines"][pid]
            pair = next(p for p in app.projects if p["id"] == pid)["pairs"][0]
            self.assertIsInstance(summary["generation"], int)
            self.assertEqual(summary["planner_url"], pair["planner_url"])
            self.assertEqual(summary["worker_session"], pair["worker_session"])
            expected = hashlib.sha256(
                (pair["planner_url"] + "\0" + pair["worker_session"]).encode()).hexdigest()
            self.assertEqual(summary["binding_id"], expected)
            # UI-02A detail fields (additive; pending direction preserved).
            self.assertIn("worker_observation", summary)
            self.assertIn(summary["worker_observation"]["state"],
                          {"busy", "idle", "unknown"})
            self.assertIn("pending_detail", summary)
            self.assertEqual(summary["pending_detail"] is None,
                             summary["pending"] is None)
            self.assertIn("expected_speaker", summary)
            self.assertIn("last_planner_id", summary)
            self.assertIn("last_worker_id", summary)
            self.assertIn("last_confirmed_delivery", summary)
            self.assertIsInstance(summary["extraction"], str)
            self.assertIsInstance(summary["delivery"], str)
        # An owned transport attributes to the exact project in status.
        pair = next(p for p in app.projects if p["id"] == selected)["pairs"][0]
        record = app.adapters.acquire_transport({
            "project_id": selected, "planner_url": pair["planner_url"],
            "worker_session": pair["worker_session"],
            "binding_id": _binding_id(pair["planner_url"], pair["worker_session"]),
            "generation": app._engine_for(selected)._master_epoch,
            "operation": "submit", "operation_id": "op-contract-1",
            "coalesce_key": "op-contract-1"})
        self.assertIsInstance(record, dict)
        try:
            owner = app.status()["transport"]["owner"]
            self.assertEqual(owner["project_id"], selected)
            self.assertEqual(owner["attempt_id"], record["attempt_id"])
        finally:
            app.adapters.release_transport()

    def test_unavailable_transport_is_explicit_never_idle(self):
        class NoTransport(FakeAdapters):
            transport_status = None

        app, selected, _other = self.two_project_app(NoTransport())
        first = app.status()["transport"]
        self.assertFalse(first["available"])
        self.assertIsNone(first["owner"])
        self.assertEqual(first["pending"], [])
        self.assertEqual(len(first["boot_id"]), 32)
        self.assertTrue(first["error"])
        second = app.status()["transport"]
        self.assertGreater(second["snapshot_seq"], first["snapshot_seq"])

    def test_worker_observation_uses_ten_second_cache_window(self):
        calls = []

        class CachingFake(FakeAdapters):
            def worker_state(self, session, cache_seconds=0):
                calls.append(cache_seconds)
                return super().worker_state(session)

        app, _selected, _other = self.two_project_app(CachingFake())
        calls.clear()
        app.status()
        self.assertTrue(calls)
        self.assertTrue(all(value == 10.0 for value in calls), calls)

    def test_status_prefetches_worker_observations_for_all_pairs(self):
        sessions = []

        class RecordingFake(FakeAdapters):
            def worker_state(self, session, cache_seconds=0):
                sessions.append(session)
                return super().worker_state(session)

        app, selected, other = self.two_project_app(RecordingFake())
        sessions.clear()
        state = app.status()
        expected = set()
        for project in app.projects:
            for pair in project.get("pairs") or []:
                if pair.get("worker_session"):
                    expected.add(pair["worker_session"])
        self.assertTrue(expected)
        self.assertTrue(expected.issubset(set(sessions)), sessions)
        for pid in (selected, other):
            self.assertIn("worker_observation", state["engines"][pid])

    def test_checked_in_fixture_corpus_matches_agreed_hash_and_shape(self):
        path = Path(__file__).resolve().parent / "transport_fixtures_rev_t2b.json"
        raw = path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "ea2d655cee8052f69369d5ef6a76e710b4425e1a75d5ca0dc60eee7706d98989")
        doc = json.loads(raw)
        self.assertEqual(len(doc["fixtures"]), 20)
        transports = []
        for fixture in doc["fixtures"]:
            if "status" in fixture:
                transports.append(fixture["status"]["transport"])
            else:
                transports.append(fixture["accepted"]["transport"])
                transports.append(fixture["late_rejected"]["transport"])
        for transport in transports:
            for key in ("available", "snapshot_seq", "snapshot_at", "boot_id",
                        "owner", "pending", "last_outcome", "error"):
                self.assertIn(key, transport)
            self.assertEqual([p["position"] for p in transport["pending"]],
                             list(range(1, len(transport["pending"]) + 1)))
            for entry in transport["pending"]:
                self.assertIsNone(entry["attempt_id"])
                self.assertNotIn("stage", entry)
                self.assertNotIn("deadline_at", entry)
