"""MP-02D verification (corrected): Master Worker response attribution by
invocation identity.

Two RelayRunner instances share one master session (the multi-project
hazard) while keeping separate bindings, journals, and locks — all on an
isolated temp runtime with fake transports. No live providers, no browser,
no network. Every started loop is stopped in a finally block.

Attribution mechanism under test: ownership is established by invocation
identity, never by response content.

- One delegation runs at a time per master session (per-session
  serialization lock); the value a delegation attributes is always the
  return value of its own synchronous subprocess call.
- Each delegation mints a fresh attempt id. Re-presenting an already
  applied attempt is rejected; a newer attempt for the same request
  supersedes the earlier one. Independent invocations always mint fresh
  ids, so byte-identical text from two verified invocations is accepted
  as two independent decisions.
- A pre-invocation gate skips launching when the attempt is already
  invalid (owner Stop/Pause, dismissal, rebinding, new execution
  generation, supersession). Verification and every state mutation then
  happen atomically inside a single engine-lock hold.
- Only fixed-size identity evidence is retained (attempt ids, capped);
  no response content is stored for attribution.
"""

import itertools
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
)
from test_dashboard import FakeAdapters


_mid_seq = itertools.count(1)


def master_reply(*texts, session="ses_master_shared", msg_ids=None):
    """Fake Master stream mirroring the real interface: every part carries
    provider-issued ``id``/``messageID`` (SDK TextPart shape). Fresh calls
    mint fresh ids; pass explicit ``msg_ids`` to replay a response."""
    lines = []
    for index, text in enumerate(texts):
        mid = (msg_ids[index] if msg_ids and index < len(msg_ids)
               else "msg-%06d" % next(_mid_seq))
        lines.append(json.dumps({"type": "text", "sessionID": session,
                                 "part": {"id": "prt-" + mid, "messageID": mid,
                                          "type": "text", "text": text}}))
    return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")


def legacy_reply(*texts, session="ses_master_shared"):
    """Pre-identity stream shape: no part ids. Attribution falls back to
    attempt identity only."""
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

    # --- Serialization: one invocation at a time per shared session --------

    def test_concurrent_delegations_do_not_interleave(self):
        calls = []
        lock = threading.Lock()

        def fake_master(cmd, **kwargs):
            with lock:
                calls.append(("enter", time.monotonic()))
            time.sleep(0.2)
            with lock:
                calls.append(("exit", time.monotonic()))
            return master_reply("Concurrent probe.\nRESULT: RESOLVED")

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
        # Each engine applied exactly its own invocation's decision.
        for eng in (first, second):
            closed = [r for r in eng.recovery_requests if r.get("status") == "closed"]
            self.assertEqual(len(closed), 1)
            self.assertEqual(closed[0]["decision"], "RESOLVED")

    # --- Invocation identity, not content comparison ------------------------

    def test_identical_text_from_independent_invocations_is_accepted(self):
        # The same text from two independent invocations carries fresh
        # provider message ids each time: two independent decisions.
        def fresh_reply():
            return master_reply("All steady.\nRESULT: RESOLVED")

        first = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                            master_runner=lambda *a, **k: fresh_reply())
        self.assertIsNotNone(first._delegate_to_master("issue-a", source="concurrent"))
        second = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                             master_runner=lambda *a, **k: fresh_reply())
        self.assertIsNotNone(second._delegate_to_master("issue-b", source="concurrent"))
        for eng in (first, second):
            closed = [r for r in eng.recovery_requests if r.get("status") == "closed"]
            self.assertEqual(len(closed), 1)
            self.assertEqual(closed[0]["decision"], "RESOLVED")
        # Same engine, two distinct issues, identical text, fresh ids each
        # time: also accepted.
        engine = self.engine("https://chatgpt.com/c/pair-c", "ses_worker_c",
                             master_runner=lambda *a, **k: fresh_reply())
        self.assertIsNotNone(engine._delegate_to_master("issue one", source="concurrent"))
        self.assertIsNotNone(engine._delegate_to_master("issue two", source="concurrent"))
        resolved = [r for r in engine.recovery_requests if r.get("decision") == "RESOLVED"]
        self.assertEqual(len(resolved), 2)

    def test_replayed_provider_ids_under_fresh_attempt_are_rejected(self):
        # A byte-identical replay of an already-applied stream carries
        # already-applied provider message ids: rejected even though the
        # presenting attempt is fresh. This distinguishes stale provider
        # output from a retired attempt (different rejection, same None).
        transcript = master_reply("All steady.\nRESULT: RESOLVED")
        first = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                            master_runner=lambda *a, **k: transcript)
        self.assertIsNotNone(first._delegate_to_master("issue-a", source="concurrent"))
        second = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                             master_runner=lambda *a, **k: transcript)
        self.assertIsNone(second._delegate_to_master("issue-b", source="concurrent"))
        open_second = open_requests(second)
        self.assertEqual(len(open_second), 1)
        self.assertIsNone(open_second[0].get("decision"))
        self.assertEqual(open_second[0].get("agent_status"), "unverified")
        self.assertIn("already-applied", open_second[0].get("note") or "")
        # A replayed STOP arms nothing.
        stop_transcript = master_reply("RESULT: STOP_AUTOMATION")
        stopper = self.engine("https://chatgpt.com/c/pair-c", "ses_worker_c",
                              master_runner=lambda *a, **k: stop_transcript)
        self.assertIsNotNone(stopper._delegate_to_master("halt", source="concurrent"))
        self.assertTrue(stopper.master_stop_authorized)
        replay = self.engine("https://chatgpt.com/c/pair-d", "ses_worker_d",
                             master_runner=lambda *a, **k: stop_transcript)
        self.assertIsNone(replay._delegate_to_master("halt again", source="concurrent"))
        self.assertFalse(replay.master_stop_authorized)

    def test_id_less_stream_falls_back_to_attempt_identity(self):
        # Streams without provider ids (older shapes) attribute by attempt
        # only: identical bytes from independent invocations are accepted.
        transcript = legacy_reply("All steady.\nRESULT: RESOLVED")
        first = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                            master_runner=lambda *a, **k: transcript)
        self.assertIsNotNone(first._delegate_to_master("issue-a", source="concurrent"))
        second = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                             master_runner=lambda *a, **k: transcript)
        self.assertIsNotNone(second._delegate_to_master("issue-b", source="concurrent"))

    def test_applied_provider_ids_are_bounded(self):
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a")
        applied = _master_session_state("ses_master_shared")["applied_ids"]
        with engine.lock:
            engine._record_master_message_ids_locked(
                ["msg-%06d" % n for n in range(300)], applied)
        self.assertLessEqual(len(applied), 256)
        # Newest evidence is retained.
        self.assertIn("msg-%06d" % 299, applied)
        self.assertNotIn("msg-%06d" % 0, applied)

    def test_reconsumption_of_the_same_attempt_is_rejected(self):
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: master_reply("RESULT: RESOLVED"))
        result = engine._delegate_to_master("single issue", source="concurrent")
        self.assertIsNotNone(result)
        request_id = engine.recovery_requests[-1]["id"]
        attempt_id = engine._master_completed_attempts[-1]
        # Re-presenting the same attempt (same response identity) can never
        # authorize anything again: silent None, no state touched.
        before = [dict(r) for r in engine.recovery_requests]
        again = engine._apply_master_attempt(
            attempt_id, request_id,
            {"planner_url": engine.planner_url, "worker_session": engine.worker_session,
             "epoch": engine._master_epoch, "run_started_at": engine.state.get("run_started_at"),
             "running": False, "manual_stop_requested": False, "pause_requested": False},
            result, None, "RESOLVED", None, True)
        self.assertIsNone(again)
        self.assertEqual([dict(r) for r in engine.recovery_requests], before)
        self.assertFalse(engine.master_stop_authorized)

    def test_superseded_attempt_cannot_apply(self):
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: master_reply("RESULT: RESOLVED"))
        result = engine._delegate_to_master("lone issue", source="concurrent")
        self.assertIsNotNone(result)
        request_id = engine.recovery_requests[-1]["id"]
        # Simulate a newer attempt for the same request superseding an
        # in-flight older one: forge the active slot forward, then present
        # the older attempt.
        old_attempt = "attempt-old-forged"
        with engine.lock:
            engine._master_active_attempts[request_id] = "attempt-new-forged"
        outcome = engine._apply_master_attempt(
            old_attempt, request_id,
            {"planner_url": engine.planner_url, "worker_session": engine.worker_session,
             "epoch": engine._master_epoch, "run_started_at": engine.state.get("run_started_at"),
             "running": False, "manual_stop_requested": False, "pause_requested": False},
            result, None, "RESOLVED", None, True)
        self.assertIsNone(outcome)
        final = find_request(engine, request_id)
        self.assertEqual(final["status"], "closed")  # original application stands
        self.assertEqual(final["decision"], "RESOLVED")

    # --- Stale output can never authorize -----------------------------------

    def test_subsumed_transcript_with_two_decisions_is_unverified(self):
        # An old response embedded in a modified transcript (two decision
        # lines) is ambiguous: the single-decision grammar rejects it, so it
        # authorizes nothing.
        transcript = master_reply("Earlier turn.\nRESULT: RESOLVED\n",
                                  "Later turn.\nRESULT: RESOLVED")
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: transcript)
        result = engine._delegate_to_master("subsumed issue", source="concurrent")
        self.assertIsNotNone(result)  # contract: unparseable returns the result
        self.assertIsNone(engine._master_decision(result))
        pending = open_requests(engine)
        self.assertEqual(len(pending), 1)
        self.assertIsNone(pending[0].get("decision"))
        self.assertFalse(engine.master_stop_authorized)

    def test_conflicting_results_remain_unverified(self):
        transcript = master_reply("RESULT: RESOLVED\nRESULT: STOP_AUTOMATION")
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: transcript)
        result = engine._delegate_to_master("conflicted issue", source="concurrent")
        self.assertIsNotNone(result)
        self.assertIsNone(engine._master_decision(result))
        pending = open_requests(engine)
        self.assertEqual(len(pending), 1)
        self.assertIsNone(pending[0].get("decision"))
        self.assertFalse(engine.master_stop_authorized)

    def test_wrong_session_response_is_unverified(self):
        transcript = master_reply("RESULT: RESOLVED", session="ses_master_other")
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: transcript)
        result = engine._delegate_to_master("foreign issue", source="concurrent")
        self.assertIsNotNone(result)
        self.assertIsNone(engine._master_decision(result))
        self.assertEqual(len(open_requests(engine)), 1)
        self.assertFalse(engine.master_stop_authorized)

    def test_late_output_after_timeout_is_not_attributed(self):
        calls = []

        def flaky_master(cmd, **kwargs):
            calls.append(time.time())
            if len(calls) == 1:
                raise TimeoutError("synthetic master timeout")
            return master_reply("Second invocation.\nRESULT: RESOLVED")

        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=flaky_master)
        first = engine._delegate_to_master("first attempt", source="concurrent")
        self.assertIsInstance(first, TimeoutError)
        first_request_id = engine.recovery_requests[-1]["id"]
        first_attempt = engine._master_completed_attempts[-1]
        second = engine._delegate_to_master("second attempt", source="concurrent")
        self.assertIsNotNone(second)
        # Each invocation attributed only to its own request.
        first_req = find_request(engine, first_request_id)
        self.assertEqual(first_req["status"], "open")
        self.assertEqual(first_req["agent_status"], "failed")
        closed = [r for r in engine.recovery_requests if r.get("status") == "closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["decision"], "RESOLVED")
        # A late-arriving result for the timed-out attempt is rejected: the
        # attempt is already retired and can never authorize anything.
        late = master_reply("First invocation, late.\nRESULT: RESOLVED")
        outcome = engine._apply_master_attempt(
            first_attempt, first_request_id,
            {"planner_url": engine.planner_url, "worker_session": engine.worker_session,
             "epoch": engine._master_epoch, "run_started_at": engine.state.get("run_started_at"),
             "running": False, "manual_stop_requested": False, "pause_requested": False},
            late, None, "RESOLVED", None, True)
        self.assertIsNone(outcome)
        self.assertEqual(find_request(engine, first_request_id)["status"], "open")
        self.assertFalse(engine.master_stop_authorized)

    # --- Execution-context safeguards ---------------------------------------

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

    def test_pause_then_resume_does_not_resurrect_obsolete_delegation(self):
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
            # Pause and Resume each advance the execution generation, so the
            # in-flight attempt frozen at the old generation is stale — and
            # the Resume cannot make it current again.
            epoch_before = engine._master_epoch
            engine._master_epoch += 1  # Pause transition.
            engine._master_epoch += 1  # Resume transition.
            self.assertGreater(engine._master_epoch, epoch_before)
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

    def test_generation_advances_on_lifecycle_transitions(self):
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a")
        idle_epoch = engine._master_epoch
        engine.start(kickoff=False, heal=False)
        try:
            self.assertGreater(engine._master_epoch, idle_epoch)
            after_start = engine._master_epoch
            engine.graceful_pause()
            self.assertGreater(engine._master_epoch, after_start)
            after_pause = engine._master_epoch
            engine.stop()
            self.assertGreater(engine._master_epoch, after_pause)
        finally:
            try:
                engine.stop()
            except Exception:
                pass
        # Idle rebinding and emergency stop also advance the generation.
        swap_epoch = engine._master_epoch
        engine.swap_connection("https://chatgpt.com/c/pair-b", "ses_worker_b")
        self.assertGreater(engine._master_epoch, swap_epoch)
        emergency_epoch = engine._master_epoch
        engine.emergency_stop()
        self.assertGreater(engine._master_epoch, emergency_epoch)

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

    def test_queued_delegation_invalidated_by_owner_action_does_not_launch(self):
        invocations = []
        release = threading.Event()
        entered = threading.Event()

        def slow_master(cmd, **kwargs):
            invocations.append(cmd)
            entered.set()
            self.assertTrue(release.wait(timeout=30))
            return master_reply("RESULT: RESOLVED")

        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=slow_master)
        # Occupy the shared session lock so the delegation below queues.
        coordination = _master_session_state("ses_master_shared")
        first_done = {}

        def occupy():
            with coordination["lock"]:
                entered.set()
                self.assertTrue(release.wait(timeout=30))

        occupier = threading.Thread(target=occupy)
        occupier.start()
        self.assertTrue(entered.wait(timeout=30))
        entered.clear()
        outcome = {}
        queued = threading.Thread(target=lambda: outcome.setdefault(
            "out", engine._delegate_to_master("queued issue", source="concurrent")))
        try:
            queued.start()
            time.sleep(0.2)  # let the delegation block on the session lock
            # Owner stops the pair while the delegation is queued.
            engine.manual_stop_requested = True
            engine.stop_event.set()
            release.set()
            occupier.join(timeout=30)
            queued.join(timeout=30)
            self.assertFalse(occupier.is_alive())
            self.assertFalse(queued.is_alive())
        finally:
            release.set()
            occupier.join(timeout=10)
            queued.join(timeout=10)
        self.assertIsNone(outcome.get("out"))
        # The Master invocation was never launched.
        self.assertEqual(invocations, [])
        self.assertFalse(engine.master_stop_authorized)
        pending = open_requests(engine)
        self.assertEqual(len(pending), 1)
        self.assertIn("Execution context changed", pending[0].get("note") or "")

    # --- Cross-project non-interference -------------------------------------

    def test_unrelated_project_operational_throughout_delegation(self):
        gate = threading.Event()
        entered = threading.Event()

        def slow_master(cmd, **kwargs):
            entered.set()
            self.assertTrue(gate.wait(timeout=30))
            return master_reply("Slow analysis.\nRESULT: RESOLVED")

        slow_engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                                  master_runner=slow_master)
        # A different master session: per-session serialization must not
        # queue unrelated projects behind the slow delegation.
        live_engine = self.engine("https://chatgpt.com/c/pair-b", "ses_worker_b",
                                  master="ses_master_live",
                                  master_runner=lambda *a, **k: master_reply(
                                      "RESULT: RESOLVED", session="ses_master_live"))
        outcome = {}
        thread = threading.Thread(target=lambda: outcome.setdefault(
            "out", slow_engine._delegate_to_master("slow issue", source="concurrent")))
        try:
            live_engine.start(kickoff=False, heal=False)
            deadline = time.time() + 30
            while not live_engine.running and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(live_engine.running)
            thread.start()
            self.assertTrue(entered.wait(timeout=30))
            # The unrelated project completes its own delegation and keeps
            # running while the slow one is still in flight.
            other = live_engine._delegate_to_master("other issue", source="concurrent")
            self.assertIsNotNone(other)
            self.assertTrue(live_engine.running)
            self.assertFalse(live_engine.recovery_requests[0].get("decision") is None)
            gate.set()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
            self.assertTrue(live_engine.running)
        finally:
            gate.set()
            thread.join(timeout=10)
            try:
                live_engine.stop()
            except Exception:
                pass
        self.assertIsNotNone(outcome.get("out"))
        slow_closed = [r for r in slow_engine.recovery_requests if r.get("status") == "closed"]
        self.assertEqual(len(slow_closed), 1)
        self.assertEqual(slow_closed[0]["decision"], "RESOLVED")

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

    # --- Compatibility and bounded evidence ---------------------------------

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
                             master_runner=lambda *a, **k: second_transcript)
        self.assertIsNotNone(first._delegate_to_master("issue one", source="concurrent"))
        self.assertIsNotNone(second._delegate_to_master("issue two", source="concurrent"))
        closed_first = [r for r in first.recovery_requests if r.get("status") == "closed"]
        closed_second = [r for r in second.recovery_requests if r.get("status") == "closed"]
        self.assertEqual(len(closed_first), 1)
        self.assertEqual(len(closed_second), 1)

    def test_identity_evidence_is_bounded_and_content_free(self):
        engine = self.engine("https://chatgpt.com/c/pair-a", "ses_worker_a",
                             master_runner=lambda *a, **k: master_reply("RESULT: RESOLVED"))
        for index in range(70):
            self.assertIsNotNone(
                engine._delegate_to_master(f"bounded issue {index}", source="concurrent"))
        # Completed attempt ids are capped; in-flight maps drain.
        self.assertLessEqual(len(engine._master_completed_attempts), 64)
        self.assertEqual(engine._master_active_attempts, {})
        self.assertEqual(engine._master_attempt_frozen, {})
        # Provider message ids are retained bounded in the shared
        # per-session coordination entry; no response content of any kind
        # is stored anywhere for attribution.
        applied = _master_session_state("ses_master_shared")["applied_ids"]
        self.assertLessEqual(len(applied), 256)
        self.assertGreater(len(applied), 0)
        self.assertEqual(set(_master_session_state("ses_master_shared").keys()),
                         {"lock", "applied_ids"})
