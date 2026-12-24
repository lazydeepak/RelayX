"""Durable-resume regression preparation (isolated temp runtimes, fake adapters).

The ``expectedFailure`` tests document CURRENT restart-continuity defects.
They must start passing once the approved ``engine_resume`` design is
implemented; the other tests pin safeguards that must not regress.
"""
import tempfile
import threading
import time
import unittest
from unittest import mock

from relayx_runner import PARKED_ORDERING_REASON, RESUME_SCHEMA, RelayRunner, _resume_binding
from test_dashboard import FakeAdapters


class ResumeContinuityReproductionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, adapters, planner_url="https://chatgpt.com/c/planner", session="ses_one", **kwargs):
        return RelayRunner(self.tmp.name, planner_url, session,
                           adapters, interval=.01, watermark=False, **kwargs)

    def wait_for(self, predicate, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(.01)
        return False

    def test_unconsumed_planner_prompt_is_not_baselined_by_auto_resume(self):
        # No durable evidence: the engine must park, never silently consume
        # the pending instruction by baselining it.
        adapters = FakeAdapters()
        adapters.planner = {"id": "pending-planner", "text": "do the next job",
                            "role": "assistant", "completed": True,
                            "writing_blocks": ["do the next job"]}
        runner = self.make(adapters)
        runner.start(kickoff=False, restore=True)
        try:
            self.assertTrue(self.wait_for(lambda: runner.resume_unavailable_reason is not None))
            self.assertNotEqual(runner.state.get("last_planner_id"), "pending-planner")
            self.assertEqual(adapters.sent_worker, [])
        finally:
            runner.stop()

    def test_record_boundary_processes_unconsumed_prompt_exactly_once(self):
        adapters = FakeAdapters()
        adapters.planner = {
            "id": "pending-planner", "text": "do the next job", "role": "assistant",
            "completed": True, "writing_blocks": ["do the next job"],
            "all_turns": [{"id": "older-planner", "text": "old"},
                          {"id": "pending-planner", "text": "do the next job"}]}
        first = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        first.state.update({"last_planner_id": "older-planner", "expected_speaker": "planner",
                            "phase": "waiting_for_planner"})
        first._record_operator_intent("running")
        restarted = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        restarted.start(kickoff=False, restore=True)
        try:
            self.assertTrue(self.wait_for(lambda: adapters.sent_worker != []))
            self.assertEqual(len(adapters.sent_worker), 1)
            self.assertFalse(restarted._boundary_guard)
        finally:
            restarted.stop()

    def test_paused_turn_survives_restart_and_can_resume(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first.state.update({"phase": "paused", "paused_at": time.time(),
                            "expected_speaker": "planner", "last_planner_id": "p1",
                            "turn_started_at": time.time() - 10})
        first._record_operator_intent("paused")
        second = self.make(adapters)
        self.assertEqual(second.state.get("phase"), "paused")
        result = second.resume()
        try:
            self.assertTrue(result["ok"], result)
            self.assertEqual(second.state.get("last_planner_id"), "p1")
            self.assertTrue(second._boundary_guard,
                            "manual Resume keeps the transcript-ordering safeguard")
        finally:
            second.stop()

    def test_uncertain_delivery_survives_restart_without_resubmission(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        operation = first._new_operation("worker_to_planner", "worker-1", "report")
        operation["submission_attempted"] = True
        first._begin_operation(operation)
        second = self.make(adapters)
        self.assertIsNone(second._restored_pending)
        self.assertFalse(second.restore_pending_run())
        self.assertEqual(
            (second._read_pair_journal().get("uncertain") or {}).get("operation_id"),
            operation["operation_id"])

    def test_binding_change_invalidates_journal_continuity(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        journal = runner._read_pair_journal()
        journal["planner_url"] = "https://chatgpt.com/c/other"
        runner._write_pair_journal(journal)
        with self.assertRaisesRegex(RuntimeError, "binding mismatch"):
            runner._read_pair_journal()

    # -- Slice 1: schema and journal persistence --------------------------

    def test_resume_record_round_trip(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        runner._begin_operation(operation)
        stored = runner._read_pair_journal()["engine_resume"]
        for field in ("schema", "binding", "intent", "resumable_phase", "expected_speaker",
                      "last_planner_id", "last_worker_id", "last_confirmed", "pending_ref",
                      "awaiting_worker_ref", "uncertain_ref", "cycle", "generation", "recorded_at"):
            self.assertIn(field, stored)
        self.assertEqual(stored["schema"], RESUME_SCHEMA)
        self.assertEqual(stored["uncertain_ref"]["operation_id"], operation["operation_id"])
        self.assertEqual(stored["pending_ref"]["operation_id"], operation["operation_id"])
        self.assertEqual(stored["binding"]["pair_id"], "pair-1")
        self.assertEqual(stored["binding"]["project_id"], "proj-1")
        restarted = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        self.assertIsNone(restarted.resume_unavailable_reason)
        self.assertEqual(restarted._restored_resume["binding"], stored["binding"])

    def test_resume_binding_rejects_rotation(self):
        base = _resume_binding("https://chatgpt.com/c/abc", "ses_1", "pair-1", "proj-1")
        rotated = [
            _resume_binding("https://chatgpt.com/c/abc", "ses_2", "pair-1", "proj-1"),
            _resume_binding("https://chatgpt.com/c/abc", "ses_1", "pair-2", "proj-1"),
            _resume_binding("https://chatgpt.com/c/abc", "ses_1", "pair-1", "proj-2"),
            _resume_binding("https://chatgpt.com/c/other", "ses_1", "pair-1", "proj-1"),
        ]
        for record in rotated:
            self.assertNotEqual(base["fingerprint"], record["fingerprint"])

    def test_resume_binding_canonical_planner_url_equivalence(self):
        long_url = ("https://chatgpt.com/g/g-p-0123456789abcdef-project/c/"
                    "6b27b110-4eec-83ec-9863-d943f3891217")
        short_url = "https://chatgpt.com/c/6b27b110-4eec-83ec-9863-d943f3891217"
        self.assertEqual(_resume_binding(long_url, "ses_1", "pair-1", "proj-1")["fingerprint"],
                         _resume_binding(short_url, "ses_1", "pair-1", "proj-1")["fingerprint"])

    def test_resume_record_validation_rejects_wrong_binding(self):
        runner = self.make(FakeAdapters(), pair_id="pair-1", project_id="proj-1")
        wrong = {"schema": RESUME_SCHEMA,
                 "binding": _resume_binding(runner.planner_url, "ses_other", "pair-1", "proj-1")}
        self.assertIn("binding mismatch", runner._resume_record_rejection(wrong))
        good = {"schema": RESUME_SCHEMA,
                "binding": _resume_binding(runner.planner_url, runner.worker_session,
                                           "pair-1", "proj-1")}
        self.assertIsNone(runner._resume_record_rejection(good))

    def test_missing_resume_record_is_compatible(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        journal = runner._read_pair_journal()
        journal.pop("engine_resume", None)
        runner._write_pair_journal(journal)
        restarted = self.make(adapters)
        self.assertIsNone(restarted._restored_resume)
        self.assertIsNone(restarted.resume_unavailable_reason)

    def test_parked_ordering_recheck_resolves_once_transcript_is_authoritative(self):
        # A restore can park while the Planner is mid-reply; once it finishes,
        # the rendered transcript orders both identities and the park must be
        # re-evaluated instead of blocking forever.
        adapters = FakeAdapters()
        adapters.planner = {"id": "pending-planner", "text": "do the next job",
                            "role": "assistant", "completed": True,
                            "writing_blocks": ["do the next job"],
                            "all_turns": [{"id": "older-planner", "text": "old"},
                                          {"id": "pending-planner", "text": "do the next job"}]}
        runner = self.make(adapters)
        runner.state.update({"last_planner_id": "older-planner", "expected_speaker": "planner",
                             "phase": "waiting_for_planner"})
        runner.resume_unavailable_reason = PARKED_ORDERING_REASON
        runner._boundary_guard = True
        runner._planner_turn()
        self.assertIsNone(runner.resume_unavailable_reason)
        self.assertEqual([text for _session, text in adapters.sent_worker], ["do the next job"])

    def test_parked_ordering_recheck_stays_parked_when_still_unknown(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "pending-planner", "text": "reply",
                            "role": "assistant", "completed": True,
                            "writing_blocks": [],
                            "all_turns": [{"id": "pending-planner", "text": "reply"}]}
        runner = self.make(adapters)
        runner.state.update({"last_planner_id": "missing-boundary",
                             "expected_speaker": "planner",
                             "phase": "waiting_for_planner"})
        runner.resume_unavailable_reason = PARKED_ORDERING_REASON
        runner._boundary_guard = True
        runner._planner_turn()
        self.assertEqual(runner.resume_unavailable_reason, PARKED_ORDERING_REASON)
        self.assertEqual(adapters.sent_worker, [])
        self.assertGreater(runner.state.get("parked_ordering_next_check") or 0, time.time())

    def test_malformed_resume_record_is_parked_with_reason(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        journal = runner._read_pair_journal()
        journal["engine_resume"] = {"schema": 999, "binding": {}}
        runner._write_pair_journal(journal)
        restarted = self.make(adapters)
        self.assertIsNone(restarted._restored_resume)
        self.assertIn("schema", restarted.resume_unavailable_reason)
        journal = runner._read_pair_journal()
        journal["engine_resume"] = "garbage"
        runner._write_pair_journal(journal)
        restarted = self.make(adapters)
        self.assertIsNone(restarted._restored_resume)
        self.assertIn("malformed", restarted.resume_unavailable_reason)
        del journal["engine_resume"]

    def test_attempt_write_preserves_existing_journal_evidence(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        journal = runner._read_pair_journal()
        journal.update({
            "last_confirmed": {"operation": {"operation_id": "op-old",
                                             "direction": "worker_to_planner"},
                               "confirmed_at": 1.0},
            "confirmed_deliveries": [{"operation": {"operation_id": "op-old"}}],
            "awaiting_worker": {"source_id": "planner-msg",
                                "worker_response_baseline_id": "w-base"},
            "dispatched_raw_hashes": ["abc"],
        })
        runner._write_pair_journal(journal)
        operation = runner._new_operation("worker_to_planner", "worker-2", "next report")
        runner._begin_operation(operation)
        after = runner._read_pair_journal()
        self.assertEqual(after["last_confirmed"], journal["last_confirmed"])
        self.assertEqual(after["confirmed_deliveries"], journal["confirmed_deliveries"])
        self.assertEqual(after["awaiting_worker"], journal["awaiting_worker"])
        self.assertEqual(after["dispatched_raw_hashes"], ["abc"])
        self.assertEqual(after["engine_resume"]["awaiting_worker_ref"]["source_id"], "planner-msg")
        self.assertEqual(after["engine_resume"]["last_confirmed"]["operation_id"], "op-old")

    # -- Slice 2: atomic confirmation and watermark persistence ----------

    def pending_operation(self, runner, direction, source, **fields):
        operation = runner._new_operation(direction, source, "payload-" + source)
        operation.update(fields)
        runner._begin_operation(operation)
        return operation

    def receipt(self, identity="destination-1"):
        return {"confirmed": True, "destination_message_id": identity}

    def test_confirmation_persists_watermarks_for_both_directions(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        planner_op = self.pending_operation(runner, "planner_to_worker", "planner-msg",
                                            worker_response_baseline_id="w-base")
        runner.confirm_delivery(planner_op, self.receipt("worker-dest"))
        self.assertEqual(runner.state["last_planner_id"], "planner-msg")
        self.assertEqual(runner.state["expected_speaker"], "worker")
        journal = runner._read_pair_journal()
        record = journal["engine_resume"]
        self.assertEqual(record["last_planner_id"], "planner-msg")
        self.assertEqual(record["expected_speaker"], "worker")
        self.assertEqual(record["last_confirmed"]["operation_id"], planner_op["operation_id"])
        self.assertIsNone(record["uncertain_ref"])
        self.assertIn(planner_op["payload_sha256"], journal["dispatched_raw_hashes"])
        worker_op = self.pending_operation(runner, "worker_to_planner", "worker-msg")
        runner.confirm_delivery(worker_op, self.receipt("planner-dest"))
        self.assertEqual(runner.state["last_worker_id"], "worker-msg")
        self.assertEqual(runner.state["cycle_count"], 1)
        self.assertEqual(runner.state["turn_count"], 2)
        self.assertEqual(runner._read_pair_journal()["engine_resume"]["cycle"]["cycle_count"], 1)

    def test_kickoff_confirmation_only_advances_planner_watermark_when_bound(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        unbound = self.pending_operation(runner, "terminalbot_to_planner", "recovery-1",
                                         bind_source_to_planner_watermark=False)
        runner.confirm_delivery(unbound, self.receipt())
        self.assertIsNone(runner.state["last_planner_id"])
        bound = self.pending_operation(runner, "terminalbot_to_planner", "recovery-2",
                                       bind_source_to_planner_watermark=True)
        runner.confirm_delivery(bound, self.receipt())
        self.assertEqual(runner.state["last_planner_id"], "recovery-2")

    def test_duplicate_confirmation_is_idempotent(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = self.pending_operation(runner, "worker_to_planner", "worker-msg")
        runner.confirm_delivery(operation, self.receipt())
        counters = (runner.state["turn_count"], runner.state["cycle_count"])
        confirmed = len(runner._read_pair_journal()["confirmed_deliveries"])
        runner.confirm_delivery(operation, self.receipt())
        self.assertEqual((runner.state["turn_count"], runner.state["cycle_count"]), counters)
        self.assertEqual(len(runner._read_pair_journal()["confirmed_deliveries"]), confirmed)

    def test_journal_write_failure_preserves_previous_state(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = self.pending_operation(runner, "worker_to_planner", "worker-1")
        before = dict(runner.state)
        with mock.patch.object(runner, "_write_pair_journal", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                runner.confirm_delivery(operation, self.receipt())
        for field in ("last_worker_id", "turn_count", "cycle_count",
                      "expected_speaker", "phase", "pending"):
            self.assertEqual(runner.state.get(field), before.get(field), field)
        journal = runner._read_pair_journal()
        self.assertEqual((journal.get("uncertain") or {}).get("operation_id"),
                         operation["operation_id"])

    def test_restart_after_replacement_recovers_committed_watermarks(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        operation = self.pending_operation(runner, "worker_to_planner", "worker-msg")
        with mock.patch.object(runner, "_apply_confirmed_state",
                               side_effect=RuntimeError("crash after durable write")):
            with self.assertRaises(RuntimeError):
                runner.confirm_delivery(operation, self.receipt())
        self.assertNotEqual(runner.state.get("last_worker_id"), "worker-msg")
        journal = runner._read_pair_journal()
        self.assertEqual(journal["engine_resume"]["last_worker_id"], "worker-msg")
        self.assertEqual(journal["last_confirmed"]["operation"]["operation_id"],
                         operation["operation_id"])
        restarted = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        self.assertEqual((restarted._restored_resume or {}).get("last_worker_id"), "worker-msg")

    def test_delayed_receipt_confirms_once(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 2
        runner = self.make(adapters, receipt_timeout=2, receipt_poll_interval=.01)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_planner(operation)
        self.assertEqual(runner.state["last_confirmed_operation_id"], operation["operation_id"])
        self.assertEqual(len(adapters.sent_planner), 1)

    # -- Slice 3: operator intent and lifecycle persistence --------------

    def test_pause_persists_resumable_phase_and_intent(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        runner.start(kickoff=False, restore=True)
        try:
            self.assertTrue(self.wait_for(lambda: runner.running))
            self.assertEqual(runner.graceful_pause()["ok"], True)
            self.assertTrue(self.wait_for(lambda: not runner.running, timeout=5))
        finally:
            if runner.running:
                runner.stop()
        journal = runner._read_pair_journal()
        self.assertEqual(journal["operator_intent"]["value"], "paused")
        record = journal["engine_resume"]
        self.assertEqual(record["intent"], "paused")
        self.assertIsNotNone(record["resumable_phase"])
        self.assertIsNotNone(record["paused_at"])
        self.assertEqual(journal.get("uncertain"), None)

    def test_pause_during_planner_generation_persists_phase(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-stream", "text": "partial", "role": "assistant",
                            "completed": False}
        runner = self.make(adapters)
        runner._planner_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_planner_completion")
        runner.running = True
        runner.graceful_pause()
        runner.stop_event.set()
        runner._persist_resume()
        record = runner._read_pair_journal()["engine_resume"]
        self.assertEqual(record["resumable_phase"], "waiting_for_planner_completion")
        self.assertEqual(record["intent"], "paused")

    def test_stop_persists_intent_and_preserves_evidence(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["submission_attempted"] = True
        runner._begin_operation(operation)
        runner._record_operator_intent("stopped")
        journal = runner._read_pair_journal()
        self.assertEqual(journal["operator_intent"]["value"], "stopped")
        self.assertEqual(journal["uncertain"]["operation_id"], operation["operation_id"])
        self.assertEqual(journal["engine_resume"]["uncertain_ref"]["operation_id"],
                         operation["operation_id"])
        self.assertEqual(journal["engine_resume"]["intent"], "stopped")

    def test_failed_start_admission_preserves_resume_evidence(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner._persist_resume()
        before = runner._read_pair_journal()["engine_resume"]
        def broken_verify(url, session):
            raise RuntimeError("provider unavailable")
        adapters.verify = broken_verify
        with self.assertRaises(RuntimeError):
            runner.start(kickoff=True)
        after = runner._read_pair_journal()["engine_resume"]
        self.assertEqual(after["recorded_at"], before["recorded_at"])

    def test_resume_keeps_saved_counters_and_sends_no_kickoff(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.state.update({"phase": "paused", "paused_at": time.time(),
                             "cycle_count": 4, "turn_count": 5,
                             "expected_speaker": "planner",
                             "last_planner_id": "planner-saved",
                             "resumable_phase": "waiting_for_planner"})
        result = runner.resume()
        self.assertTrue(result["ok"], result)
        try:
            self.assertEqual(runner.state["cycle_count"], 4)
            self.assertEqual(runner.state["turn_count"], 5)
            self.assertIsNone(runner.state.get("resumable_phase"))
            self.assertEqual(adapters.sent_planner, [], "Resume must not kick off")
        finally:
            runner.stop()

    def test_concurrent_confirmation_and_operator_intent_preserve_both(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = self.pending_operation(runner, "worker_to_planner", "worker-msg")
        barrier = threading.Barrier(2)
        def confirm():
            barrier.wait()
            runner.confirm_delivery(operation, self.receipt())
        def intent():
            barrier.wait()
            for value in ("paused", "stopped"):
                runner._record_operator_intent(value)
        threads = [threading.Thread(target=confirm), threading.Thread(target=intent)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(10)
        journal = runner._read_pair_journal()
        self.assertEqual(journal["operator_intent"]["value"], "stopped")
        self.assertEqual(journal["last_confirmed"]["operation"]["operation_id"],
                         operation["operation_id"])
        self.assertEqual(journal["engine_resume"]["last_worker_id"], "worker-msg")

    def test_polling_tick_does_not_write_journal(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.state["last_planner_id"] = adapters.planner["id"]
        writes = []
        original = runner._write_pair_journal
        runner._write_pair_journal = lambda data: (writes.append(1), original(data))[1]
        runner._planner_turn()
        self.assertEqual(writes, [], "a polling tick must not write the journal")

    def test_independent_lifecycle_persistence_across_pairs(self):
        adapters = FakeAdapters()
        first = self.make(adapters, planner_url="https://chatgpt.com/c/one", session="ses_one",
                          pair_id="pair-1", project_id="proj-1")
        second = self.make(adapters, planner_url="https://chatgpt.com/c/two", session="ses_two",
                           pair_id="pair-2", project_id="proj-1")
        first._record_operator_intent("paused")
        second._record_operator_intent("stopped")
        self.assertEqual(first._read_pair_journal()["operator_intent"]["value"], "paused")
        self.assertEqual(second._read_pair_journal()["operator_intent"]["value"], "stopped")
        self.assertNotEqual(first._read_pair_journal()["engine_resume"]["binding"]["fingerprint"],
                            second._read_pair_journal()["engine_resume"]["binding"]["fingerprint"])

    def test_stop_intent_remains_stopped_after_restart(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first._record_operator_intent("stopped")
        second = self.make(adapters)
        self.assertEqual((second._restored_resume or {}).get("intent"), "stopped")
        self.assertEqual(second.state.get("phase"), "stopped")

    def test_planner_generating_during_restart_is_consumed_once(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-stream", "text": "partial", "role": "assistant",
                            "completed": False,
                            "all_turns": [{"id": "older", "text": "old"},
                                          {"id": "planner-stream", "text": "partial"}]}
        first = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        first.state.update({"last_planner_id": "older", "expected_speaker": "planner",
                            "phase": "waiting_for_planner"})
        first._record_operator_intent("running")
        restarted = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        restarted.start(kickoff=False, restore=True)
        try:
            self.assertTrue(self.wait_for(
                lambda: restarted.state.get("phase") == "waiting_for_planner_completion"))
            adapters.planner = {"id": "planner-stream", "text": "complete answer",
                                "role": "assistant", "completed": True,
                                "writing_blocks": ["next worker job"],
                                "all_turns": [{"id": "older", "text": "old"},
                                              {"id": "planner-stream", "text": "complete answer"}]}
            self.assertTrue(self.wait_for(lambda: adapters.sent_worker != []))
            self.assertEqual(len(adapters.sent_worker), 1)
        finally:
            restarted.stop()

    def test_worker_busy_during_restart_adopts_turn_without_redispatch(self):
        adapters = FakeAdapters()
        adapters.worker_busy = True
        first = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        first.state.update({"last_planner_id": "p1", "last_worker_id": "w1",
                            "expected_speaker": "worker", "phase": "waiting_for_worker"})
        first._record_operator_intent("running")
        restarted = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        restarted.start(kickoff=False, restore=True)
        try:
            self.assertTrue(self.wait_for(
                lambda: restarted.state.get("expected_speaker") == "worker"))
            self.assertEqual(adapters.sent_worker, [], "executing turn is adopted, not redispatched")
        finally:
            restarted.stop()

    def test_older_transcript_message_is_not_consumed(self):
        adapters = FakeAdapters()
        adapters.planner = {
            "id": "older-message", "text": "stale job", "role": "assistant",
            "completed": True, "writing_blocks": ["stale job"],
            "all_turns": [{"id": "older-message", "text": "stale job"},
                          {"id": "newer-boundary", "text": "already consumed"}]}
        first = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        first.state.update({"last_planner_id": "newer-boundary", "expected_speaker": "planner",
                            "phase": "waiting_for_planner"})
        first._record_operator_intent("running")
        restarted = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        restarted.start(kickoff=False, restore=True)
        try:
            time.sleep(0.2)
            self.assertEqual(adapters.sent_worker, [], "older message must not be consumed")
            self.assertEqual(restarted.state.get("last_planner_id"), "newer-boundary")
        finally:
            restarted.stop()

    def test_ambiguous_transcript_parks_without_dispatch(self):
        adapters = FakeAdapters()
        adapters.planner = {
            "id": "candidate", "text": "job", "role": "assistant", "completed": True,
            "writing_blocks": ["job"],
            "all_turns": [{"id": "candidate", "text": "job"}]}
        first = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        first.state.update({"last_planner_id": "not-in-transcript",
                            "expected_speaker": "planner", "phase": "waiting_for_planner"})
        first._record_operator_intent("running")
        restarted = self.make(adapters, pair_id="pair-1", project_id="proj-1")
        restarted.start(kickoff=False, restore=True)
        try:
            self.assertTrue(self.wait_for(lambda: restarted.resume_unavailable_reason is not None))
            self.assertEqual(adapters.sent_worker, [])
        finally:
            restarted.stop()

    # -- Slice 5: legacy upgrade and counters ----------------------------

    def legacy_journal(self, runner, **fields):
        journal = runner._read_pair_journal()
        journal.update(fields)
        journal.pop("engine_resume", None)
        runner._write_pair_journal(journal)

    def test_legacy_clean_running_slot_continues_from_confirmed_evidence(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-new", "text": "next job", "role": "assistant",
                            "completed": True, "writing_blocks": ["next job"],
                            "all_turns": [{"id": "planner-old", "text": "old job"},
                                          {"id": "planner-new", "text": "next job"}]}
        first = self.make(adapters)
        self.legacy_journal(first, last_confirmed={
            "operation": {"operation_id": "op-old", "direction": "planner_to_worker",
                          "source_id": "planner-old"}, "confirmed_at": 1.0})
        restarted = self.make(adapters)
        restarted.start(restore=True)
        try:
            self.assertTrue(self.wait_for(lambda: adapters.sent_worker != []))
        finally:
            restarted.stop()

    def test_legacy_paused_slot_without_record_is_not_resumed(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first._record_operator_intent("paused")
        journal = first._read_pair_journal()
        journal.pop("engine_resume", None)
        first._write_pair_journal(journal)
        restarted = self.make(adapters)
        self.assertIsNone(restarted._restored_resume)
        self.assertEqual(restarted.resume().get("status"), "not_paused")

    def test_legacy_stopped_slot_stays_stopped(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first._record_operator_intent("stopped")
        journal = first._read_pair_journal()
        journal.pop("engine_resume", None)
        first._write_pair_journal(journal)
        restarted = self.make(adapters)
        self.assertEqual(restarted.state.get("phase"), "stopped")

    def test_legacy_awaiting_worker_slot_adopts_worker(self):
        adapters = FakeAdapters()
        adapters.worker_busy = True
        first = self.make(adapters)
        self.legacy_journal(first, awaiting_worker={
            "source_id": "planner-msg", "worker_response_baseline_id": "w-base"})
        restarted = self.make(adapters)
        restarted.start(restore=True)
        try:
            self.assertTrue(self.wait_for(
                lambda: restarted.state.get("expected_speaker") == "worker"))
            self.assertEqual(adapters.sent_worker, [])
        finally:
            restarted.stop()

    def test_legacy_attempted_delivery_requires_reconciliation(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        operation = first._new_operation("worker_to_planner", "worker-1", "report")
        operation["submission_attempted"] = True
        first._begin_operation(operation)
        journal = first._read_pair_journal()
        journal.pop("engine_resume", None)
        first._write_pair_journal(journal)
        restarted = self.make(adapters)
        restarted.start(restore=True)
        try:
            self.assertTrue(self.wait_for(
                lambda: restarted.resume_unavailable_reason is not None))
            self.assertIn("unconfirmed", restarted.resume_unavailable_reason)
        finally:
            restarted.stop()

    def test_legacy_missing_baseline_parks(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start(restore=True)
        try:
            self.assertTrue(self.wait_for(lambda: runner.resume_unavailable_reason is not None))
        finally:
            runner.stop()

    def test_cycle_ledger_recovers_interrupted_increment_once(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        journal = first._read_pair_journal()
        journal["confirmed_deliveries"] = [
            {"operation": {"operation_id": "op-1", "direction": "planner_to_worker"}},
            {"operation": {"operation_id": "op-2", "direction": "worker_to_planner"}},
        ]
        first._write_pair_journal(journal)
        self.assertEqual(first._restore_total_cycle_count(), 1)
        second = self.make(adapters)
        self.assertEqual(second._restore_total_cycle_count(), 1)

    def test_malformed_resume_does_not_block_other_pairs(self):
        adapters = FakeAdapters()
        broken = self.make(adapters, planner_url="https://chatgpt.com/c/broken", session="ses_broken")
        journal = broken._read_pair_journal()
        journal["engine_resume"] = {"schema": "garbage"}
        broken._write_pair_journal(journal)
        self.assertIn("schema", self.make(adapters, planner_url="https://chatgpt.com/c/broken", session="ses_broken").resume_unavailable_reason)
        self.assertIsNone(self.make(adapters, planner_url="https://chatgpt.com/c/healthy", session="ses_healthy").resume_unavailable_reason)

    def test_repeated_parking_does_not_duplicate_recovery_request(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner._park_resume("no durable resume evidence for this pair")
        runner._park_resume("no durable resume evidence for this pair")
        requests = [r for r in runner._read_pair_journal().get("recovery_requests") or []
                    if r.get("source") == "resume-unavailable"]
        self.assertEqual(len(requests), 1)

    def test_awaiting_planner_response_survives_restart_and_clears_on_new_message(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = self.pending_operation(runner, "terminalbot_to_planner", "kickoff-1",
                                           bind_source_to_planner_watermark=True)
        runner.confirm_delivery(operation, self.receipt())
        self.assertTrue(runner.state.get("awaiting_planner_response"))
        runner._persist_resume()
        restarted = self.make(adapters)
        self.assertTrue((restarted._restored_resume or {}).get("awaiting_planner_response"))
        restarted.state["last_planner_id"] = "older"
        adapters.planner = {"id": "newer", "text": "reply", "role": "assistant",
                            "completed": True, "writing_blocks": [],
                            "all_turns": [{"id": "older", "text": "old"},
                                          {"id": "newer", "text": "reply"}]}
        restarted._planner_turn()
        self.assertFalse(restarted.state.get("awaiting_planner_response"),
                         "a completed response clears the outstanding expectation")


if __name__ == "__main__":
    unittest.main()
