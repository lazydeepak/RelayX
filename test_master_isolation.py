"""MP-02D verification: Master Worker response isolation.

Two RelayRunner instances share one master session (the multi-project
hazard) while keeping separate bindings, journals, and locks — all on an
isolated temp runtime with fake transports. No live providers, no browser,
no network. Every started loop is stopped in a finally block.

Covered: serialized delegation (no subprocess interleaving), per-issue and
per-project attribution, duplicate-transcript rejection, stale-context
rejection (owner Stop, binding rotation, new run, dismissed request),
timeout cleanup without poisoning, unchanged single-issue behavior, and
continued normal automation alongside an in-flight delegation.
"""

import json
import threading
import time
import tempfile
import unittest
from types import SimpleNamespace

from terminalbot_runner import (
    RelayRunner,
    _master_session_state,
    _master_session_states,
    _master_transcript_text,
)
from test_dashboard import FakeAdapters


def master_reply(*texts, session="ses_master_shared"):
    lines = [json.dumps({"type": "text", "sessionID": session,
                         "part": {"type": "text", "text": text}}) for text in texts]
    return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")


def open_requests(engine):
    return [r for r in engine.recovery_requests
            if isinstance(r, dict) and r.get("status") == "open"]


def find_request(engine, issue_id):
    for request in engine.recovery_requests:
        if isinstance(request, dict) and request.get("id") == issue_id:
            return request
    return None


class MasterIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        _master_session_states.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, planner, worker, master="ses_master_shared", **kwargs):
        kwargs.setdefault("master_runner", lambda *a, **k: master_reply("RESULT: RESOLVED"))
        session = kwargs.pop("master_worker_session", master)
        return RelayRunner(self.tmp.name, planner, worker, FakeAdapters(),
                           master_worker_session=session, **kwargs)

    def test_concurrent_delegations_do_not_interleave(self):
        calls = []
        lock = threading.Lock()

        def fake_master(cmd, **kwargs):
            # Distinct single-text transcript per invocation: serialized
            # delegation means each response is attributable, and replay
            # detection stays quiet. Single text matters: the parser joins
            # multi-part answers without a separator, so the RESULT line
            # must already be line-delimited inside one text part.
            with lock:
                calls.append(("enter", time.monotonic()))
                n = sum(1 for kind, _ in calls if kind == "enter")
            time.sleep(0.2)
            with lock:
                calls.append(("exit", time.monotonic()))
            return master_reply(f"Concurrent probe {n}.\nRESULT: RESOLVED")

        first = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                            master_runner=fake_master)
        second = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                             master_runner=fake_master)
        results = {}

        def run(name, engine, issue):
            results[name] = engine._delegate_to_master(issue, source="concurrent")

        first_thread = threading.Thread(target=run, args=("first", first, "issue-a"))
        second_thread = threading.Thread(target=run, args=("second", second, "issue-b"))
        try:
            first_thread.start()
            # Let the first delegation enter the shared subprocess before the
            # second arrives, so they genuinely contend for the session lock.
            time.sleep(0.05)
            second_thread.start()
            first_thread.join(timeout=60)
            second_thread.join(timeout=60)
            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
        finally:
            for thread in (first_thread, second_thread):
                if thread.is_alive():
                    thread.join(timeout=5)
        enters = sorted(t for k, t in calls if k == "enter")
        exits = sorted(t for k, t in calls if k == "exit")
        self.assertEqual(len(enters), 2)
        self.assertEqual(len(exits), 2)
        # Serialized: the second invocation starts only after the first ends.
        self.assertGreaterEqual(enters[1], exits[0])
        # Each engine consumed exactly its own decision.
        closed_first = [r for r in first.recovery_requests if r.get("status") == "closed"]
        closed_second = [r for r in second.recovery_requests if r.get("status") == "closed"]
        self.assertEqual(len(closed_first), 1)
        self.assertEqual(closed_first[0]["decision"], "RESOLVED")
        self.assertEqual(len(closed_second), 1)
        self.assertEqual(closed_second[0]["decision"], "RESOLVED")

    def test_cross_project_response_not_consumed(self):
        transcript = master_reply("RESULT: RESOLVED")
        first = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                            master_runner=lambda *a, **k: transcript)
        self.assertIsNotNone(first._delegate_to_master("issue-a", source="concurrent"))
        request_a = find_request(first, first.recovery_requests[-1]["id"])
        self.assertEqual(request_a["status"], "closed")
        self.assertEqual(request_a["decision"], "RESOLVED")
        second = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                             master_runner=lambda *a, **k: transcript)
        self.assertIsNone(second._delegate_to_master("issue-b", source="concurrent"))
        open_second = open_requests(second)
        self.assertEqual(len(open_second), 1)
        self.assertIsNone(open_second[0].get("decision"))
        self.assertEqual(open_second[0].get("agent_status"), "unverified")
        self.assertIn("Duplicate", open_second[0].get("note") or "")

    def test_duplicate_transcript_within_one_engine_rejected(self):
        transcript = master_reply("outer\nRESULT: RESOLVED\ntrailer")
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: transcript)
        self.assertIsNotNone(engine._delegate_to_master("issue one", source="concurrent"))
        # A second, distinct issue whose transcript is byte-identical to the
        # already-consumed one must not be treated as a fresh decision.
        result = engine._delegate_to_master("issue two", source="concurrent")
        self.assertIsNone(result)
        resolved = [r for r in engine.recovery_requests if r.get("decision") == "RESOLVED"]
        self.assertEqual(len(resolved), 1)

    def test_stale_after_owner_stop_blocks_arm(self):
        gate = threading.Event()
        entered = threading.Event()

        def fake_master(cmd, **kwargs):
            entered.set()
            self.assertTrue(gate.wait(timeout=30))
            return master_reply("RESULT: STOP_AUTOMATION")

        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=fake_master)
        outcome = {}

        def run():
            outcome["result"] = engine._delegate_to_master("stall issue", source="worker-stall")

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            engine.manual_stop_requested = True
            engine.stop_event.set()
            gate.set()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        finally:
            gate.set()
            thread.join(timeout=10)
        self.assertIsNone(outcome.get("result"))
        self.assertFalse(engine.master_stop_authorized)
        stale_open = [r for r in engine.recovery_requests if r.get("status") == "open"]
        self.assertTrue(stale_open)
        self.assertIn("Execution context changed", stale_open[0].get("note") or "")

    def test_stale_after_binding_change_blocks_arm(self):
        gate = threading.Event()
        entered = threading.Event()

        def blocking_master(cmd, **kwargs):
            entered.set()
            self.assertTrue(gate.wait(timeout=30))
            return master_reply("RESULT: STOP_AUTOMATION")

        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=blocking_master)
        outcome = {}

        def run():
            outcome["out"] = engine._delegate_to_master("rotate issue", source="issue-escalation")

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            engine.planner_url = "https://chatgpt.com/c/pair-a-rotated"
            engine.worker_session = "ses_worker_a_rotated"
            gate.set()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        finally:
            gate.set()
            thread.join(timeout=10)
        self.assertIsNone(outcome.get("out"))
        self.assertFalse(engine.master_stop_authorized)

    def test_stale_after_new_run_blocks_arm(self):
        gate = threading.Event()
        entered = threading.Event()

        def blocking_master(cmd, **kwargs):
            entered.set()
            self.assertTrue(gate.wait(timeout=30))
            return master_reply("RESULT: RESOLVED")

        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=blocking_master)
        outcome = {}

        def run():
            outcome["out"] = engine._delegate_to_master("run race", source="concurrent")

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            # Simulate a new relay run starting mid-delegation.
            engine.state["run_started_at"] = time.time()
            engine.running = True
            gate.set()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        finally:
            gate.set()
            thread.join(timeout=10)
        self.assertIsNone(outcome.get("out"))
        stale_open = [r for r in engine.recovery_requests if r.get("status") == "open"]
        self.assertTrue(stale_open)
        self.assertIn("Execution context changed", stale_open[0].get("note") or "")

    def test_dismissed_request_stays_closed(self):
        gate = threading.Event()
        entered = threading.Event()
        calls = {"n": 0}

        def blocking_master(cmd, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                entered.set()
                self.assertTrue(gate.wait(timeout=30))
            return master_reply("RESULT: RESOLVED")

        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=blocking_master)
        results = {}
        thread = threading.Thread(target=lambda: results.setdefault(
            "out", engine._delegate_to_master("dismiss race", source="concurrent")))
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            request = next(r for r in engine.recovery_requests if r.get("status") == "open")
            engine.dismiss_recovery(request["id"], note="operator handled first")
            gate.set()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        finally:
            gate.set()
            thread.join(timeout=10)
        self.assertIsNone(results.get("out"))
        final = find_request(engine, request["id"])
        self.assertEqual(final["status"], "closed")
        self.assertEqual(final["decision"], "OPERATOR_HANDLED")
        self.assertFalse(engine.master_stop_authorized)

    def test_timeout_cleanup_allows_later_delegation(self):
        calls = []

        def flaky_master(cmd, **kwargs):
            calls.append(time.time())
            if len(calls) == 1:
                raise TimeoutError("synthetic master timeout")
            return master_reply("RESULT: RESOLVED")

        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=flaky_master)
        first = engine._delegate_to_master("first attempt", source="concurrent")
        self.assertIsInstance(first, TimeoutError)
        open_first = open_requests(engine)
        self.assertEqual(len(open_first), 1)
        self.assertEqual(open_first[0]["agent_status"], "failed")
        second = engine._delegate_to_master("second attempt", source="concurrent")
        self.assertIsNotNone(second)
        closed = [r for r in engine.recovery_requests if r.get("status") == "closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["decision"], "RESOLVED")

    def test_protocol_unchanged_no_token_required(self):
        text = "All steady.\nRESULT: RESOLVED"
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: master_reply(text))
        self.assertNotIn("TOKEN", text.upper())
        self.assertNotIn("CORRELATION", text.upper())
        result = engine._delegate_to_master("plain issue", source="concurrent")
        self.assertIsNotNone(result)
        closed = [r for r in engine.recovery_requests if r.get("status") == "closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["decision"], "RESOLVED")

    def test_shared_session_state_is_per_session(self):
        first_transcript = master_reply("RESULT: RESOLVED", session="ses_master_one")
        second_transcript = master_reply("RESULT: RESOLVED", session="ses_master_two")
        first = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                            master_worker_session="ses_master_one",
                            master_runner=lambda *a, **k: first_transcript)
        second = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                             master_worker_session="ses_master_two",
                             # Same bytes, different session: must apply, not dedup.
                             master_runner=lambda *a, **k: second_transcript)
        self.assertIsNotNone(first._delegate_to_master("issue one", source="concurrent"))
        self.assertIsNotNone(second._delegate_to_master("issue two", source="concurrent"))
        closed_first = [r for r in first.recovery_requests if r.get("status") == "closed"]
        closed_second = [r for r in second.recovery_requests if r.get("status") == "closed"]
        self.assertEqual(len(closed_first), 1)
        self.assertEqual(len(closed_second), 1)

    def test_transcript_identity_rules(self):
        def text(payload):
            return _master_transcript_text(SimpleNamespace(stdout=payload, returncode=0))

        # Whole-transcript identity: identical transcripts match, while any
        # difference — even outside the decision line — makes them distinct.
        self.assertEqual(text("RESULT: RESOLVED"), text("RESULT: RESOLVED"))
        self.assertNotEqual(text("RESULT: RESOLVED"),
                            text("Analysis.\nRESULT: RESOLVED"))
        self.assertNotEqual(text("RESULT: RESOLVED"), text("RESULT: UNRESOLVED"))
        # Non-text / missing payloads degrade to empty, never crash the gate.
        self.assertEqual(text(None), "")
        self.assertEqual(text(""), "")
        self.assertEqual(_master_transcript_text(SimpleNamespace(stdout=12345, returncode=0)), "")

    def test_live_loop_unaffected_by_parallel_delegation(self):
        first = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a")
        second = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                             master_runner=lambda *a, **k: master_reply("RESULT: RESOLVED"))
        thread = None
        try:
            first.start(kickoff=False, heal=False)
            deadline = time.time() + 30
            while not first.running and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(first.running)
            done = {}
            thread = threading.Thread(target=lambda: done.setdefault(
                "out", second._delegate_to_master("parallel issue", source="concurrent")))
            thread.start()
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
            self.assertIsNotNone(done.get("out"))
            self.assertTrue(first.running)
            closed = [r for r in second.recovery_requests if r.get("status") == "closed"]
            self.assertEqual(len(closed), 1)
            self.assertFalse(first.recovery_requests)
        finally:
            try:
                first.stop()
            except Exception:
                pass
            if thread is not None:
                thread.join(timeout=30)
