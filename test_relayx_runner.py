import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from relayx_runner import (
    BROWSER_HOLD_TIMEOUTS,
    TRANSPORT_HOLD_TIMEOUT,
    BrowserOperationCancelled,
    BrowserTerminationUnverified,
    LiveAdapters,
    PlannerNotReady,
    PlannerSubmissionError,
    RelayRunner,
    WorkerBusyNoProgress,
    _bounded_subprocess_run,
    _BrowserTransport,
    _retry_after_seconds,
    _terminate_owned_process_group,
)
from test_dashboard import FakeAdapters


class _OverlapAdapters(FakeAdapters):
    """Records how many Planner browser calls run at the same time."""

    def __init__(self):
        super().__init__()
        self._active = 0
        self.max_active = 0
        self._submit_active = 0
        self.max_submit_active = 0
        self._guard = threading.Lock()

    def planner_latest(self, url):
        with self._guard:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            time.sleep(0.05)
            return super().planner_latest(url)
        finally:
            with self._guard:
                self._active -= 1

    def submit_message(self, url, text, owner=None, background=None, method=None):
        with self._guard:
            self._submit_active += 1
            self.max_submit_active = max(self.max_submit_active, self._submit_active)
        try:
            time.sleep(0.05)
            return super().submit_message(url, text, background=background, method=method)
        finally:
            with self._guard:
                self._submit_active -= 1


class RelayRunnerTests(unittest.TestCase):
    def setUp(self): self.tmp = tempfile.TemporaryDirectory()
    def tearDown(self): self.tmp.cleanup()

    def wait_for(self, predicate, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate(): return True
            time.sleep(.01)
        return False

    def make(self, adapters, session="ses_one", **kwargs):
        return RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", session, adapters,
                           interval=.01, watermark=False, **kwargs)

    def test_model_fallback_requires_successful_model_test_probe(self):
        adapters = FakeAdapters()
        probes = []
        runner = self.make(
            adapters, model_fallback_enabled=True,
            approved_worker_models=("openai/current", "openai/fallback"),
            model_test_callback=lambda model: probes.append(model) or {"ok": True, "detail": "OK"})
        runner.worker_model = "openai/current"
        self.assertEqual(runner.try_model_fallback(reason="provider_quota"), "openai/fallback")
        self.assertEqual(probes, ["openai/fallback"])
        self.assertEqual(adapters.session_model_calls, [("ses_one", "openai/fallback")])

    def test_model_fallback_does_not_switch_when_probe_fails_or_is_missing(self):
        for callback in (
                lambda _model: {"ok": False, "detail": "provider rejected model"},
                None):
            adapters = FakeAdapters()
            runner = self.make(
                adapters, model_fallback_enabled=True,
                approved_worker_models=("openai/current", "openai/fallback"),
                model_test_callback=callback)
            runner.worker_model = "openai/current"
            self.assertIsNone(runner.try_model_fallback(reason="provider_quota"))
            self.assertEqual(runner.worker_model, "openai/current")
            self.assertEqual(adapters.session_model_calls, [])

    def complete_cycle(self, runner, tag):
        prompt = runner._new_operation("planner_to_worker", f"planner-{tag}", f"prompt-{tag}")
        runner._begin_operation(prompt)
        runner.confirm_delivery(prompt, {"confirmed": True, "destination_message_id": f"worker-dest-{tag}"})
        report = runner._new_operation("worker_to_planner", f"worker-{tag}", f"reply-{tag}")
        runner._begin_operation(report)
        runner.confirm_delivery(report, {"confirmed": True, "destination_message_id": f"planner-dest-{tag}"})
        return prompt, report

    def test_complete_turn_fresh_baseline_and_ack_turn(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start()
        adapters.planner = {"id": "planner-1", "text": "hello", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: runner.state["last_confirmed_turn"] is not None
                                      and runner.state["expected_speaker"] == "planner"))
        self.assertEqual(adapters.sent_worker[0], ("ses_one", "hello"))
        self.assertEqual(adapters.sent_planner[0][1], "reply:hello")
        self.assertEqual(runner.state["expected_speaker"], "planner")
        self.assertEqual(runner.state["last_confirmed_turn"]["worker_id"], "worker-reply-1")
        # One full Planner → Worker → Planner round trip: two turns, one cycle.
        self.assertEqual(runner.state["turn_count"], 2)
        self.assertEqual(runner.state["cycle_count"], 1)
        self.assertEqual(runner.state["total_cycle_count"], 1)
        adapters.planner = {"id": "planner-ack", "text": "Acknowledged", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 2))
        self.assertEqual(adapters.sent_worker[1], ("ses_one", "Acknowledged"))
        # The send above lands before the receipt confirmation on the loop
        # thread; wait for the confirmation instead of racing it.
        self.assertTrue(self.wait_for(lambda: runner.state["turn_count"] == 3))
        self.assertEqual(runner.state["cycle_count"], 1)
        self.assertEqual(runner.state["total_cycle_count"], 1)
        runner.stop()

    def test_planner_submit_splits_receipt_and_submit_holds(self):
        adapters = FakeAdapters()
        acquires = []
        original_acquire = adapters.acquire_transport

        def acquire(owner, valid=None, hold_timeout=None):
            acquires.append((owner.get("operation"), hold_timeout))
            return original_acquire(owner, valid, hold_timeout)

        adapters.acquire_transport = acquire
        runner = self.make(adapters)
        runner.start()
        try:
            adapters.planner = {"id": "planner-1", "text": "hello", "role": "assistant", "completed": True}
            self.assertTrue(self.wait_for(lambda: runner.state["last_confirmed_turn"] is not None))
            self.assertEqual(adapters.sent_planner[0][1], "reply:hello")
        finally:
            runner.stop()
        receipt_phases = [i for i, (op, _t) in enumerate(acquires) if op == "receipt"]
        submit_phases = [i for i, (op, _t) in enumerate(acquires) if op == "submit"]
        self.assertTrue(receipt_phases, acquires)
        self.assertTrue(submit_phases, acquires)
        self.assertLess(receipt_phases[0], submit_phases[0])
        self.assertEqual(acquires[receipt_phases[0]][1], 120.0)
        self.assertEqual(acquires[submit_phases[0]][1], 240.0)

    def test_total_cycle_count_persists_per_planner_url_across_runners_and_workers(self):
        adapters = FakeAdapters()
        first = self.make(adapters, session="ses_one")
        self.complete_cycle(first, "one")
        self.assertEqual(first.state["cycle_count"], 1)
        self.assertEqual(first.state["total_cycle_count"], 1)
        self.assertEqual(first.status()["counters"]["total_cycle_count"], 1)

        # A reconstructed runner (dashboard restart / pair reselection) with
        # a different worker session still sees this URL's total, while its
        # this-run cycle count starts at zero.
        second = self.make(adapters, session="ses_two")
        self.assertEqual(second.state["cycle_count"], 0)
        self.assertEqual(second.state["total_cycle_count"], 1)
        self.assertEqual(second.status()["counters"]["total_cycle_count"], 1)
        self.complete_cycle(second, "two")
        self.assertEqual(second.state["cycle_count"], 1)
        self.assertEqual(second.state["total_cycle_count"], 2)

        # A different Planner URL has its own total...
        other = RelayRunner(self.tmp.name, "https://chatgpt.com/c/other-planner", "ses_one",
                            adapters, interval=.01, watermark=False)
        self.assertEqual(other.status()["counters"]["total_cycle_count"], 0)
        # ...while the same conversation reached via a gizmo-prefixed URL shares it.
        same_conversation = RelayRunner(
            self.tmp.name, "https://chatgpt.com/g/g-p-abc123-bot/c/planner", "ses_three",
            adapters, interval=.01, watermark=False)
        self.assertEqual(same_conversation.status()["counters"]["total_cycle_count"], 2)

    def test_total_cycle_count_seeds_from_existing_pair_journal_history(self):
        adapters = FakeAdapters()
        probe = self.make(adapters, session="ses_one")
        probe._cycle_ledger_path().unlink(missing_ok=True)
        if getattr(probe, "_store", None) is not None:
            probe._store.delete_ledger(probe._ledger_identity())
        journal = probe._read_pair_journal()
        def confirmed(operation_id, direction):
            return {"operation": {"operation_id": operation_id, "direction": direction}, "receipt": {}, "confirmed_at": 1}
        journal["confirmed_deliveries"] = [
            confirmed("op-unpaired-0", "worker_to_planner"),
            confirmed("op-prompt-1", "planner_to_worker"),
            confirmed("op-prompt-1b", "planner_to_worker"),
            confirmed("op-report-1", "worker_to_planner"),
            confirmed("op-kickoff", "terminalbot_to_planner"),
            confirmed("op-prompt-2", "planner_to_worker"),
            confirmed("op-report-2", "worker_to_planner"),
            confirmed("op-unpaired-1", "worker_to_planner"),
        ]
        probe._write_pair_journal(journal)

        seeded = self.make(adapters, session="ses_two")
        self.assertEqual(seeded.state["total_cycle_count"], 2)
        self.assertEqual(seeded.status()["counters"]["total_cycle_count"], 2)
        ledger = seeded._read_cycle_ledger()
        self.assertEqual(ledger["total_cycle_count"], 2)
        self.assertEqual(ledger["counted_operation_ids"], ["op-report-1", "op-report-2"])

    def test_total_cycle_count_does_not_double_count_same_operation(self):
        adapters = FakeAdapters()
        first = self.make(adapters, session="ses_one")
        prompt, report = self.complete_cycle(first, "one")
        self.assertEqual(first.state["total_cycle_count"], 1)

        second = self.make(adapters, session="ses_two")
        second._record_confirmed(
            second._new_operation("planner_to_worker", prompt["source_id"], prompt["original_text"]),
            {"confirmed": True, "destination_message_id": "worker-dest-one"})
        duplicate_report = second._new_operation(
            "worker_to_planner", report["source_id"], report["original_text"])
        self.assertEqual(duplicate_report["operation_id"], report["operation_id"])
        second._begin_operation(duplicate_report)
        second.confirm_delivery(duplicate_report, {"confirmed": True, "destination_message_id": "planner-dest-one"})
        self.assertEqual(second.state["total_cycle_count"], 1)
        ledger = second._read_cycle_ledger()
        self.assertEqual(ledger["total_cycle_count"], 1)

    def test_total_cycle_count_reconciles_with_journal_history_on_restore(self):
        adapters = FakeAdapters()
        first = self.make(adapters, session="ses_one")
        self.complete_cycle(first, "one")
        self.assertEqual(first.state["total_cycle_count"], 1)
        # Simulate a completion recorded in the pair journal while the
        # ledger was not updated (e.g. by an older build): restore adopts it.
        journal = first._read_pair_journal()
        journal["confirmed_deliveries"] += [
            {"operation": {"operation_id": "op-extra-prompt", "direction": "planner_to_worker"}, "receipt": {}, "confirmed_at": 2},
            {"operation": {"operation_id": "op-extra-report", "direction": "worker_to_planner"}, "receipt": {}, "confirmed_at": 3},
        ]
        first._write_pair_journal(journal)

        recovered = self.make(adapters, session="ses_two")
        self.assertEqual(recovered.state["total_cycle_count"], 2)
        ledger = recovered._read_cycle_ledger()
        self.assertEqual(ledger["total_cycle_count"], 2)
        self.assertIn("op-extra-report", ledger["counted_operation_ids"])

    def test_swap_connection_while_stopped_rebinds(self):
        runner = self.make(FakeAdapters())
        result = runner.swap_connection("https://chatgpt.com/c/fresh", "ses_fresh")
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "swapped-idle")
        self.assertEqual(runner.planner_url, "https://chatgpt.com/c/fresh")
        self.assertEqual(runner.worker_session, "ses_fresh")
        self.assertEqual(runner.state["cycle_count"], 0)
        self.assertEqual(runner.state["total_cycle_count"], 0)

    def test_swap_connection_same_destinations_is_noop(self):
        runner = self.make(FakeAdapters())
        result = runner.swap_connection("https://chatgpt.com/c/planner", "ses_one")
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "unchanged")

    def test_swap_connection_while_running_rebaselines_live(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start()
        try:
            # start() marks the relay running synchronously; no status
            # polling here (tight status polls during kickoff are flaky).
            self.assertEqual(runner.status()["status"], "running")
            result = runner.swap_connection("https://chatgpt.com/c/fresh", "ses_fresh")
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "running")
            self.assertEqual(runner.planner_url, "https://chatgpt.com/c/fresh")
            self.assertEqual(runner.status()["counters"]["total_cycle_count"], 0)
            self.assertTrue(runner.thread.is_alive())
            self.assertEqual(runner.status()["status"], "running")
        finally:
            runner.stop()

    def test_record_confirmed_trims_history_and_tracks_leg_incrementally(self):
        probe = self.make(FakeAdapters())
        journal = probe._read_pair_journal()
        journal["confirmed_deliveries"] = [
            {"operation": {"operation_id": f"op-old-{i}",
                           "direction": "planner_to_worker" if i % 2 == 0 else "worker_to_planner"},
             "receipt": {}, "confirmed_at": 1}
            for i in range(60)]
        probe._write_pair_journal(journal)
        # Construction seeds the ledger from the full pre-trim history.
        runner = self.make(FakeAdapters())
        self.assertEqual(runner.state["total_cycle_count"], 30)
        self.complete_cycle(runner, "new")
        journal = runner._read_pair_journal()
        self.assertEqual(len(journal["confirmed_deliveries"]), 50)
        self.assertEqual(journal["last_cycle_direction"], "worker_to_planner")
        self.assertEqual(runner.state["total_cycle_count"], 31)

    def test_kickoff_confirmation_does_not_disturb_cycle_leg(self):
        runner = self.make(FakeAdapters())
        prompt = runner._new_operation("planner_to_worker", "p-1", "prompt-1")
        runner._begin_operation(prompt)
        runner.confirm_delivery(prompt, {"confirmed": True, "destination_message_id": "dest-p1"})
        kickoff = runner._new_operation("terminalbot_to_planner", "kick-1", "kickoff?")
        runner._begin_operation(kickoff)
        runner.confirm_delivery(kickoff, {"confirmed": True, "destination_message_id": "dest-k1"})
        self.assertEqual(runner.state["total_cycle_count"], 0)
        report = runner._new_operation("worker_to_planner", "w-1", "reply-1")
        runner._begin_operation(report)
        runner.confirm_delivery(report, {"confirmed": True, "destination_message_id": "dest-w1"})
        self.assertEqual(runner.state["total_cycle_count"], 1)

    def test_missing_leg_marker_recovers_via_journal_reconciliation(self):
        first = self.make(FakeAdapters())
        journal = first._read_pair_journal()
        journal["confirmed_deliveries"] = [
            {"operation": {"operation_id": "op-legacy-prompt", "direction": "planner_to_worker"},
             "receipt": {}, "confirmed_at": 1}]
        first._write_pair_journal(journal)
        # A pre-upgrade journal has no leg marker, so this completion is
        # missed in memory...
        report = first._new_operation("worker_to_planner", "w-legacy", "reply")
        first._begin_operation(report)
        first.confirm_delivery(report, {"confirmed": True, "destination_message_id": "dest-w"})
        self.assertEqual(first.state["total_cycle_count"], 0)
        # ...but the next restore re-seeds from the full journal history.
        recovered = self.make(FakeAdapters())
        self.assertEqual(recovered.state["total_cycle_count"], 1)

    def test_unreadable_cycle_ledger_survives_and_is_preserved(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner._cycle_ledger_path().write_text("{not json", encoding="utf8")
        recovered = self.make(adapters, session="ses_two")
        self.assertEqual(recovered.state["total_cycle_count"], 0)
        self.assertEqual(recovered.status()["counters"]["total_cycle_count"], 0)
        self.assertEqual(recovered._cycle_ledger_path().read_text(encoding="utf8"), "{not json")

    def test_run_and_turn_elapsed_exclude_paused_time(self):
        runner = self.make(FakeAdapters())
        now = time.time()
        runner.state.update({"run_started_at": now - 100, "paused_seconds": 20.0,
                             "turn_started_at": now - 10})
        self.assertAlmostEqual(runner._run_elapsed_seconds(), 80, delta=2)
        self.assertAlmostEqual(runner._turn_elapsed_seconds(), 10, delta=2)
        # While paused the counters freeze at the pause timestamp.
        runner.state.update({"paused_at": now - 5})
        self.assertAlmostEqual(runner._run_elapsed_seconds(), 75, delta=2)
        self.assertAlmostEqual(runner._turn_elapsed_seconds(), 5, delta=2)
        # After stop they stay frozen at the end timestamp.
        runner.state.update({"paused_at": None, "run_ended_at": now - 2})
        self.assertAlmostEqual(runner._run_elapsed_seconds(), 78, delta=2)
        self.assertAlmostEqual(runner._turn_elapsed_seconds(), 8, delta=2)

    def test_status_reports_starting_while_start_holds_the_lock(self):
        class SlowAdapters(FakeAdapters):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()
            def verify(self, url, session):
                self.entered.set()
                self.release.wait(5)
                return super().verify(url, session)

        adapters = SlowAdapters()
        runner = self.make(adapters)
        starter = threading.Thread(target=runner.start, daemon=True)
        starter.start()
        try:
            self.assertTrue(adapters.entered.wait(5))
            began = time.time()
            value = runner.status()
            self.assertLess(time.time() - began, 2)
            self.assertEqual(value["status"], "starting")
            self.assertEqual(value["phase"], "starting")
        finally:
            adapters.release.set()
            starter.join(5)
        self.assertFalse(starter.is_alive())
        self.assertNotEqual(runner.status()["status"], "starting")
        runner.stop()

    def test_planner_timeout_parks_idle_instead_of_prompting(self):
        # Owner decision: a healthy idle conversation gets no recovery prompt;
        # genuine recovery remains for unhealthy tabs or outstanding work.
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.01, master_worker_session="ses_master")
        runner.state["last_planner_id"] = adapters.planner["id"]
        runner.state["phase"] = "planner_timeout"
        runner._trigger_planner_recovery()
        self.assertEqual(adapters.sent_planner, [])
        self.assertIsNone(runner.state["planner_wait_deadline"])

    def test_worker_busy_timeout_asks_master_to_inspect_without_discarding_work(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        master_calls = []

        def master_runner(*args, **kwargs):
            master_calls.append(args[0])
            return SimpleNamespace(returncode=0, stdout="INSPECTED", stderr="")

        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.01, master_worker_session="ses_master",
                             master_runner=master_runner, worker_wait_timeout=0)
        runner.state["expected_speaker"] = "worker"
        runner.worker_wait_started_at = time.time() - 1
        runner._worker_turn()
        self.assertEqual(len(master_calls), 1)
        self.assertIn("progress has been unverifiable", master_calls[0][-1])
        self.assertEqual(runner.state["phase"], "waiting_for_worker")
        self.assertIsNone(runner.state["unresolved"])

    def test_duplicate_planner_payload_is_suppressed_even_with_new_message_id(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters)
        runner.start()
        adapters.planner = {"id": "planner-1", "text": "same job", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        adapters.planner = {"id": "planner-2", "text": "same job", "role": "assistant", "completed": True}
        time.sleep(.1)
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertEqual(runner.state["phase"], "waiting_for_planner")
        runner.stop()

    def test_whole_reply_duplicate_is_suppressed(self):
        # Whole-reply provenance must not bypass the dispatched-payload hash:
        # the same full text under a new message id is still a replay.
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters)
        runner.start()
        text = "TASK: same whole job.\nREPORT: done."
        adapters.planner = {"id": "planner-whole-1", "text": text, "writing_blocks": [],
                            "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        adapters.planner = {"id": "planner-whole-2", "text": text, "writing_blocks": [],
                            "role": "assistant", "completed": True}
        time.sleep(.1)
        self.assertEqual(len(adapters.sent_worker), 1)
        runner.stop()

    def test_dispatched_hashes_persist_across_restart(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters)
        runner.start()
        adapters.planner = {"id": "planner-1", "text": "same job", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertTrue(self.wait_for(lambda: runner.state["last_confirmed_turn"] is not None))
        runner.stop()
        # Restart with fresh runner (simulating process restart)
        restarted = self.make(adapters)
        restarted.start()
        adapters.planner = {"id": "planner-2", "text": "same job", "role": "assistant", "completed": True}
        time.sleep(.1)
        # Should NOT be re-dispatched because hash persisted
        self.assertEqual(len(adapters.sent_worker), 1)
        restarted.stop()

    def test_goal_command_keeps_first_token_without_relay_watermark(self):
        # /goal is a real command trigger: the relay watermark must never
        # precede it on a Worker-bound delivery. Other directions and
        # ordinary prompts keep the watermark.
        adapters = FakeAdapters()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.01, watermark=True)
        goal = runner._new_operation("planner_to_worker", "planner-goal", "/goal Achieve the agreed objective.\n\nTASK:\nDo it.")
        self.assertTrue(goal["text"].startswith("/goal Achieve"))
        self.assertNotIn("[Relay", goal["text"])
        # Exact token boundary: /goals or a mid-text /goal is not the command.
        not_command = runner._new_operation("planner_to_worker", "planner-n", "/goals are nice")
        self.assertTrue(not_command["text"].startswith("[Relay"))
        mid_text = runner._new_operation("planner_to_worker", "planner-m", "Please run /goal later")
        self.assertTrue(mid_text["text"].startswith("[Relay"))
        # Planner-bound operations keep the first-line watermark.
        planner_bound = runner._new_operation("terminalbot_to_planner", "kick", "/goal planner side")
        self.assertTrue(planner_bound["text"].startswith("[Relay"))
        # Ordinary worker prompt keeps the watermark too.
        ordinary = runner._new_operation("planner_to_worker", "planner-o", "TASK: normal")
        self.assertTrue(ordinary["text"].startswith("[Relay"))

    def test_production_watermark_raw_digest_survives_restart_and_is_pair_scoped(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters, interval=.01)
        runner.start()
        adapters.planner = {"id": "first", "text": "same job", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertTrue(self.wait_for(lambda: runner.state["last_confirmed_turn"] is not None))
        runner.stop()
        raw = hashlib.sha256(b"same job").hexdigest()
        self.assertIn(raw, runner._read_pair_journal()["dispatched_raw_hashes"])
        restarted = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters, interval=.01)
        restarted.start()
        adapters.planner = {"id": "second", "text": "same job", "role": "assistant", "completed": True}
        time.sleep(.08)
        self.assertEqual(len(adapters.sent_worker), 1)
        restarted.stop()
        other = RelayRunner(self.tmp.name, "https://chatgpt.com/c/other", "ses_two", adapters)
        self.assertNotIn(raw, other.dispatched_planner_payloads)

    def test_unknown_worker_delivery_fenced_and_not_replayed_on_start(self):
        adapters = FakeAdapters(); adapters.ambiguous_worker = True
        runner = self.make(adapters); runner.start()
        adapters.planner = {"id": "uncertain", "text": "UI-32", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: runner.state["unresolved"] is not None))
        self.assertTrue(runner.running)
        self.assertFalse(runner.stop_event.is_set())
        runner.stop()
        recovered = self.make(adapters)
        recovered.start()  # Fresh start is never blocked; the prior attempt is archived and never re-sent.
        self.assertEqual(len(adapters.sent_worker), 1)
        journal = recovered._read_pair_journal()
        self.assertFalse(journal.get("uncertain"))
        archived = journal["superseded_uncertain"]
        self.assertEqual(len(archived), 1)
        self.assertTrue(archived[0]["reason"].startswith("operator start"))
        recovered.stop()

    def test_confirmed_worker_delivery_without_return_starts_fresh_after_restart(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        runner = self.make(adapters)
        runner.start()
        runner.stop()
        operation = runner._new_operation("planner_to_worker", "planner-ui32", "UI-32")
        operation["raw_payload_sha256"] = runner._payload_fingerprint("UI-32")[0]
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner.confirm_delivery(operation, {"confirmed": True, "destination_message_id": "worker-user-ui32"})
        recovered = self.make(adapters)
        recovered.start()  # Fresh start; the confirmed Worker delivery is archived, not awaited.
        self.assertEqual(adapters.sent_worker, [])
        recovered.stop()
        journal = recovered._read_pair_journal()
        self.assertIsNone(journal["awaiting_worker"])
        self.assertEqual([row["reason"].startswith("operator start") for row in journal["superseded_awaiting_worker"]], [True])

    def test_start_archives_awaiting_worker_recreated_by_a_successful_receipt_check(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        text = "prior worker payload"
        operation = {"operation_id": "op-prior", "direction": "planner_to_worker",
                     "source_id": "planner-msg-1", "payload_sha256": "x",
                     "payload_bytes": len(text), "text": text, "stage": "submitting",
                     "submission_attempted": True, "destination_baseline_ids": []}
        journal = runner._read_pair_journal()
        journal["uncertain"] = operation
        runner._write_pair_journal(journal)
        # The read-only receipt check during Start succeeds and records the
        # receipt; that write must not leave a fresh awaiting_worker fence.
        adapters.worker_messages = [{"id": "worker-user-9", "text": text, "role": "user"}]
        runner.start()
        journal = runner._read_pair_journal()
        self.assertIsNone(journal.get("awaiting_worker"))
        self.assertEqual(len(journal.get("superseded_awaiting_worker") or []), 1)
        self.assertIsNone(runner._unsafe_operation())
        self.assertNotEqual(runner.state.get("phase"), "unresolved")
        runner.stop()

    def test_master_response_must_identify_session_and_explicit_decision_and_is_not_retried(self):
        calls = []
        def master(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"type":"text", "sessionID":"ses_other",
                "part":{"type":"text", "text":"RESOLVED"}}), stderr="")
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", FakeAdapters(),
                             master_worker_session="ses_master", master_runner=master,
                             approved_worker_models=["provider/approved-model"])
        first = runner._delegate_to_master("uncertain delivery")
        self.assertIn("provider/approved-model", calls[0][-1])
        self.assertIn("No model change is permitted", calls[0][-1])
        self.assertIsNone(runner._master_decision(first))
        self.assertIsNone(runner._delegate_to_master("uncertain delivery"))
        self.assertEqual(len(calls), 1)
        valid = SimpleNamespace(returncode=0, stdout=json.dumps({"type":"text", "sessionID":"ses_master",
            "part":{"type":"text", "text":"RESOLVED"}}), stderr="")
        self.assertEqual(runner._master_decision(valid), "RESOLVED")
        with self.assertRaisesRegex(RuntimeError, "No verified Recovery Agent"):
            runner.approve_stop()
        stop_response = SimpleNamespace(returncode=0, stdout=json.dumps({"type":"text", "sessionID":"ses_master",
            "part":{"type":"text", "text":"STOP_AUTOMATION"}}), stderr="")
        runner.master_runner = lambda *a, **k: stop_response
        runner._delegate_to_master("new stop decision")  # Explicit, bound response.
        self.assertFalse(runner.stop_event.is_set())
        self.assertTrue(runner.approve_stop()["ok"])

    def test_recovery_call_is_visible_to_operator_when_no_recovery_agent_is_configured(self):
        runner = self.make(FakeAdapters())
        self.assertIsNone(runner._delegate_to_master("Worker session unavailable", source="worker-unavailable"))
        requests = runner.status()["recovery_requests"]
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request["status"], "open")
        self.assertEqual(request["assignee"], "operator")
        self.assertEqual(request["agent_status"], "not-configured")
        self.assertIn("Worker session unavailable", request["issue"])
        reloaded = self.make(FakeAdapters())
        self.assertEqual(len(reloaded.status()["recovery_requests"]), 1)
        reloaded.dismiss_recovery(request["id"])
        closed = reloaded.status()["recovery_requests"][0]
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["decision"], "OPERATOR_HANDLED")
        self.assertEqual(closed["actor"], "operator")
        with self.assertRaises(ValueError):
            reloaded.dismiss_recovery("missing-request")

    def test_unresolved_recovery_agent_decision_leaves_call_open_for_operator(self):
        def master(command, **kwargs):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"type": "text", "sessionID": "ses_master",
                "part": {"type": "text", "text": "UNRESOLVED"}}), stderr="")
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", FakeAdapters(),
                             master_worker_session="ses_master", master_runner=master)
        runner._delegate_to_master("Planner unavailable", source="planner-recovery")
        request = runner.status()["recovery_requests"][0]
        self.assertEqual(request["status"], "open")
        self.assertEqual(request["assignee"], "operator")
        self.assertEqual(request["decision"], "UNRESOLVED")
        runner.master_runner = lambda *a, **k: SimpleNamespace(
            returncode=0, stdout=json.dumps({"type": "text", "sessionID": "ses_master",
                                             "part": {"type": "text", "text": "RESOLVED"}}), stderr="")
        runner._delegate_to_master("Planner unavailable again", source="planner-recovery")
        closed = [r for r in runner.status()["recovery_requests"] if r["status"] == "closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["decision"], "RESOLVED")

    def test_master_delegation_teaches_promptless_planner_resolution_protocol(self):
        calls = []
        def master(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"type": "text", "sessionID": "ses_master",
                "part": {"type": "text", "text": "UNRESOLVED"}}), stderr="")
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", FakeAdapters(),
                             master_worker_session="ses_master", master_runner=master,
                             project_id="proj-pin")
        runner._delegate_to_master("Planner reply verbatim: NEXT: TASK: do the thing",
                                   source="planner-prompt", dedup_key="planner-prompt:test")
        self.assertEqual(len(calls), 1)
        payload = calls[0][-1]
        self.assertIn("Resolution protocol for a promptless Planner reply", payload)
        self.assertIn("one unambiguous full reply", payload)
        self.assertIn("Do not execute the reply yourself", payload)
        self.assertIn("operator must guide the Planner", payload)
        self.assertIn("writing block", payload)
        self.assertIn("temporary load-limit", payload)
        self.assertIn("do not repeatedly refresh or reopen", payload)
        self.assertIn("pin every dashboard API call", payload)
        self.assertIn('"project_id": "proj-pin"', payload)
        self.assertIn("never use stop_all for a single-pair incident", payload)

    def test_self_healed_worker_stall_closes_the_operator_call(self):
        runner = self.make(FakeAdapters())
        runner._record_recovery_request("Worker stall", source="worker-stall", dedup_key="worker-stall:ses_one")
        request_id = runner.status()["recovery_requests"][0]["id"]
        self.assertEqual(runner.status()["recovery_requests"][0]["status"], "open")
        self.assertEqual(runner._close_recovery_source("worker-stall"), [request_id])
        closed = runner.status()["recovery_requests"][0]
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["decision"], "SELF_HEALED")
        self.assertEqual(closed["actor"], "engine")

    def test_busy_planner_never_hits_readiness_timeout(self):
        """Busy (streaming) is not a failure; only a wedged page fences."""
        class BusyForeverThenReady(FakeAdapters):
            def __init__(self):
                super().__init__()
                self.checks = 0
            def planner_readiness(self, url, expected_text=None):
                self.checks += 1
                busy = self.checks <= 4
                return {"ready": not busy, "busy": busy, "streaming": busy,
                        "latest_message_is_assistant": not busy,
                        "reason": "Planner is generating" if busy else ""}
        adapters = BusyForeverThenReady()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             planner_ready_timeout=0.001, planner_ready_poll_interval=0.001,
                             receipt_timeout=0.1)
        operation = runner._new_operation("worker_to_planner", "worker-busy", "worker report")
        runner._begin_operation(operation)
        runner._submit_and_confirm_planner(operation)
        self.assertEqual(len(adapters.sent_planner), 1)

    def test_confirmed_planner_delivery_keeps_response_deadline(self):
        # Regression (live 2026-12-15): _submit_and_confirm_planner's outer
        # finally cleared planner_wait_deadline even after a confirmed
        # delivery set it, so a silent Planner parked the relay in
        # waiting_for_planner forever with the timeout recovery unreachable.
        adapters = FakeAdapters()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             planner_ready_poll_interval=0.001, receipt_timeout=0.1)
        operation = runner._new_operation("worker_to_planner", "worker-deadline", "worker report")
        runner._begin_operation(operation)
        runner._submit_and_confirm_planner(operation)
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(runner.planner_wait_timeout, 300.0)
        deadline = runner.state["planner_wait_deadline"]
        self.assertIsNotNone(deadline)
        self.assertGreater(deadline, time.time())

    def test_planner_timeout_event_fires_once_on_transition(self):
        runner = self.make(FakeAdapters())
        runner.state["phase"] = "waiting_for_planner"
        runner.state["planner_wait_deadline"] = time.time() - 1
        runner._wait_for_planner("waiting_for_planner")
        runner._wait_for_planner("waiting_for_planner")
        events = [a for a in runner.state["activity"] if a["kind"] == "timeout"]
        self.assertEqual(len(events), 1)
        self.assertEqual(runner.state["phase"], "planner_timeout")

    def test_prompt_scan_parks_in_waiting_not_timeout(self):
        adapters = FakeAdapters()
        # An explicit heading with an empty body yields no prompt, so the
        # bounded re-scan path still applies (whole-reply mode otherwise
        # dispatches any non-empty reply immediately).
        adapters.planner = {"id": "planner-scan-1", "text": "Next Worker prompt:\n",
                            "writing_blocks": [], "role": "assistant", "completed": True}
        runner = self.make(adapters)
        runner._planner_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_planner")
        self.assertIsNotNone(runner.state["planner_wait_deadline"])
        self.assertGreater(runner.state["planner_wait_deadline"], time.time())
        runner._planner_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_planner")

    def test_extract_classifies_temporary_chat_load_limit(self):
        url = "https://chatgpt.com/c/conv1"
        def fake_extract(payload):
            def fake_process(command, **kwargs):
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
            return LiveAdapters(self.tmp.name, runner=fake_process).planner_latest(url)
        limited = fake_extract({
            "conversation_url": url, "message_identifier": None, "extracted_text": "",
            "writing_blocks": [], "latest_message_is_assistant": False,
            "completion_status": "error", "conversation_id": "conv1",
            "diagnostics": {"tab_state": {"errorBanners": [
                "A temporary limit is preventing this chat from loading. Try again later."]}},
            "all_turns": []})
        self.assertTrue(limited["load_limited"])
        normal = fake_extract({
            "conversation_url": url, "message_identifier": "m1", "extracted_text": "hello",
            "writing_blocks": [], "latest_message_is_assistant": True,
            "completion_status": "completed", "conversation_id": "conv1",
            "diagnostics": {"tab_state": {"errorBanners": []}}, "all_turns": []})
        self.assertFalse(normal["load_limited"])

    def test_extract_classifies_out_of_usage_as_load_limit(self):
        # ChatGPT's account usage window renders as "You're out of usage until
        # HH:MM"; it is a load limit, not a missing Planner reply.
        url = "https://chatgpt.com/c/conv1"
        def fake_extract(payload):
            def fake_process(command, **kwargs):
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
            return LiveAdapters(self.tmp.name, runner=fake_process).planner_latest(url)
        limited = fake_extract({
            "conversation_url": url, "message_identifier": None, "extracted_text": "",
            "writing_blocks": [], "latest_message_is_assistant": False,
            "completion_status": "error", "conversation_id": "conv1",
            "diagnostics": {"tab_state": {"errorBanners": [
                "You're out of usage until 10:29 PM"]}},
            "all_turns": []})
        self.assertTrue(limited["load_limited"])

    def test_planner_max_length_raises_clear_error_instead_of_waiting(self):
        # ChatGPT's per-conversation maximum length: the conversation cannot
        # accept or produce messages. The engine must stop with an explicit
        # rotation error instead of waiting as if Planner were generating.
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-maxed", "text": "NEXT: ...", "writing_blocks": [],
                            "role": "assistant", "completed": True, "max_length": True}
        runner = self.make(adapters)
        with self.assertRaisesRegex(RuntimeError, "maximum length"):
            runner._planner_turn()
        with self.assertRaisesRegex(RuntimeError, "rotate the Planner binding"):
            runner._planner_readiness()
        self.assertEqual(adapters.sent_worker, [])
        self.assertEqual(adapters.sent_planner, [])

    def test_planner_load_limit_parks_with_backoff_without_dispatch(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-limited-1", "text": "", "writing_blocks": [],
                            "role": "other", "completed": False, "load_limited": True}
        runner = self.make(adapters)
        runner._planner_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_planner")
        deadline = runner.state["planner_wait_deadline"]
        self.assertIsNotNone(deadline)
        self.assertGreater(deadline, time.time())
        self.assertLessEqual(deadline, time.time() + 61)
        self.assertEqual(runner.state["planner_backoff_seconds"], 60.0)
        self.assertEqual(adapters.sent_planner, [])
        # A second tick inside the cooldown neither extends the deadline nor
        # re-emits the notice.
        runner._planner_turn()
        self.assertEqual(runner.state["planner_wait_deadline"], deadline)
        waits = [a for a in runner.state["activity"] if "cooling down" in a["message"]]
        self.assertEqual(len(waits), 1)
        # At expiry the single controlled probe still sees the limit, so the
        # next cooldown step applies instead of a refresh/reopen/retry.
        runner.state["planner_wait_deadline"] = time.time() - 1
        runner._planner_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_planner")
        self.assertEqual(runner.state["planner_backoff_seconds"], 120.0)

    def test_recovery_does_not_refresh_or_reopen_while_backed_off(self):
        # A conversation in 429/timeout cooldown gets no refresh, reopen, or
        # retry: recovery only re-parks and advances the cooldown at expiry.
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-limited-1", "text": "", "writing_blocks": [],
                            "role": "other", "completed": False, "load_limited": True}
        refresh_calls = []
        adapters.refresh_planner = lambda url: refresh_calls.append(url)
        runner = self.make(adapters)
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 300.0,
                             "planner_wait_deadline": time.time() - 1})
        runner._trigger_planner_recovery()
        self.assertEqual(refresh_calls, [])
        self.assertEqual(runner.state["phase"], "waiting_for_planner")
        self.assertEqual(runner.state["planner_backoff_seconds"], 600.0)
        self.assertGreaterEqual(runner.state["planner_wait_deadline"], time.time() + 590)
        # Inside the window nothing is doubled or refreshed either.
        deadline = runner.state["planner_wait_deadline"]
        runner._trigger_planner_recovery()
        self.assertEqual(refresh_calls, [])
        self.assertEqual(runner.state["planner_wait_deadline"], deadline)

    def test_adapter_reload_guard_and_submit_skip_after_fresh_refresh(self):
        calls = []
        def fake_process(command, **kwargs):
            calls.append(list(command))
            if "extract_chatgpt.js" in str(command[1]):
                payload = {"conversation_url": "https://chatgpt.com/c/conv1",
                           "message_identifier": None, "extracted_text": "",
                           "writing_blocks": [], "latest_message_is_assistant": False,
                           "completion_status": "error", "conversation_id": "conv1",
                           "diagnostics": {"tab_state": {"errorBanners": [
                               "A temporary limit is preventing this chat from loading. Try again later."]}},
                           "all_turns": []}
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
            if "verify-refresh" in command:
                return SimpleNamespace(returncode=0, stdout=json.dumps(
                    {"ok": True, "conversation_id": "conv1", "messages": [{"id": "u1", "text": "hi"}]}), stderr="")
            if "submit" in command:
                return SimpleNamespace(returncode=0, stdout=json.dumps(
                    {"ok": True, "submitted": True, "submission_attempted": True,
                     "filled_verified": True, "conversation_id": "conv1"}), stderr="")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        url = "https://chatgpt.com/c/conv1"
        adapter._last_reload_at["conv1"] = time.time()
        self.assertTrue(adapter.planner_latest(url)["load_limited"])
        self.assertNotIn("conv1", adapter._last_reload_at)
        first_until = adapter._load_limit_until["conv1"]
        self.assertTrue(adapter.planner_latest(url)["load_limited"])
        self.assertEqual(adapter._load_limit_until["conv1"], first_until)
        calls.clear()
        with self.assertRaises(RuntimeError):
            adapter.refresh_planner(url)
        with self.assertRaises(PlannerNotReady):
            adapter.submit_message(url, "hi")
        self.assertEqual(calls, [])
        adapter._load_limit_until["conv1"] = time.time() - 1
        adapter.refresh_planner(url)
        self.assertIn("conv1", adapter._last_reload_at)
        calls.clear()
        payload = adapter.submit_message(url, "hello")
        # Normal healthy submit performs no reload and never asks for one.
        self.assertNotIn("reload_skipped", payload)
        self.assertNotIn("--no-reload", calls[-1])
        self.assertIn("submit", calls[-1])
        latest = adapter.planner_latest(url)
        self.assertIn("extraction_seconds", latest)
        self.assertGreaterEqual(latest["extraction_seconds"], 0)
        self.assertTrue(latest["rate_limited"])

    def test_structured_prompt_acceptance_clears_journal_prompt_recovery(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner._record_prompt_recovery(True, True, "old-promptless-src")
        adapters.planner = {"id": "planner-structured", "text": "do it",
                            "writing_blocks": ["do it"], "role": "assistant", "completed": True}
        runner._planner_turn()
        journal = runner._read_pair_journal()
        self.assertFalse(journal["prompt_recovery"]["attempted"])
        self.assertFalse(journal["prompt_recovery"]["exhausted"])

    def test_recovery_does_not_reopen_after_refresh_when_conversation_rendered(self):
        adapters = FakeAdapters()
        refresh_calls, reopen_calls = [], []
        adapters.refresh_planner = lambda url: refresh_calls.append(url)
        adapters.reopen_planner = lambda url: reopen_calls.append(url)
        adapters.planner_readiness = lambda url, expected_text=None: {
            "ready": False, "busy": False, "streaming": False,
            "latest_message_is_assistant": True, "reason": "composer not visible"}
        runner = self.make(adapters)
        runner.state["last_planner_id"] = adapters.planner["id"]
        runner._trigger_planner_recovery()
        runner._trigger_planner_recovery()
        self.assertEqual(len(refresh_calls), 2)
        self.assertEqual(reopen_calls, [])
        self.assertEqual(runner.state["phase"], "planner_recovery_wait")

    def test_restart_restores_unsubmitted_queued_report_exactly_once(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        op = first._new_operation("worker_to_planner", "worker-report-1", "exact report text")
        first._begin_operation(op)
        op["stage"] = "waiting_for_planner_ready"
        first._set_operation(op, "waiting_for_planner_ready")
        second = self.make(adapters)
        self.assertIsNotNone(second._restored_pending)
        self.assertEqual(second._restored_pending["operation_id"], op["operation_id"])
        try:
            self.assertTrue(second.restore_pending_run())
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
            self.assertEqual(adapters.sent_planner[0][1], "exact report text")
            self.assertFalse(second.restore_pending_run())
        finally:
            second.stop()

    def test_restart_restore_never_overrides_pause_stop_or_emergency_intent(self):
        for label, mutate_journal in (
            ("paused", lambda j: j.update(operator_intent={"value": "paused"})),
            ("stopped", lambda j: j.update(operator_intent={"value": "stopped"})),
            ("emergency", lambda j: j.update(emergency_stopped=True)),
        ):
            with self.subTest(intent=label):
                adapters = FakeAdapters()
                first = self.make(adapters)
                op = first._new_operation("worker_to_planner", "worker-report-1", "exact report text")
                first._begin_operation(op)
                op["stage"] = "waiting_for_planner_ready"
                first._set_operation(op, "waiting_for_planner_ready")
                journal = first._read_pair_journal()
                mutate_journal(journal)
                first._write_pair_journal(journal)
                second = self.make(adapters)
                self.assertIsNotNone(second._restored_pending)
                self.assertFalse(second.restore_pending_run())
                self.assertFalse(second.running)
                self.assertEqual(adapters.sent_planner, [])
                second.stop()

    def test_wedged_planner_fences_instead_of_waiting_forever(self):
        class WedgedPage(FakeAdapters):
            def planner_readiness(self, url, expected_text=None):
                return {"ready": False, "busy": False, "streaming": False,
                        "latest_message_is_assistant": True,
                        "composer_count": 1, "composer_visible": False, "composer_editable": False,
                        "reason": "Planner composer is not visible and editable"}
        adapters = WedgedPage()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             planner_ready_poll_interval=0.001, planner_stall_timeout=0.05)
        operation = runner._new_operation("worker_to_planner", "worker-wedged", "worker report")
        runner._begin_operation(operation)
        with self.assertRaisesRegex(RuntimeError, "wedged|no DOM change|not generating"):
            runner._submit_and_confirm_planner(operation)
        self.assertEqual(adapters.sent_planner, [])

    def test_idle_interval_ramps_and_snaps_back(self):
        runner = self.make(FakeAdapters())
        runner._last_activity = time.time()
        self.assertEqual(runner._idle_interval(), runner.interval)
        runner._last_activity = time.time() - 200
        self.assertEqual(runner._idle_interval(), 30.0)
        runner._last_activity = time.time() - 400
        self.assertEqual(runner._idle_interval(), 60.0)
        runner._last_activity = time.time() - 700
        self.assertEqual(runner._idle_interval(), 120.0)
        # Anything live forces the fast cadence.
        runner.state["pending"] = {"operation_id": "x"}
        self.assertEqual(runner._idle_interval(), runner.interval)
        # A pending Planner response deadline is also an outstanding
        # expectation: stay fast instead of ramping to the idle heartbeat.
        runner.state["pending"] = None
        runner.state["expected_speaker"] = "planner"
        runner.state["planner_wait_deadline"] = time.time() + 60
        self.assertEqual(runner._idle_interval(), runner.interval)

    def test_graceful_pause_drains_worker_report_before_next_dispatch(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        runner = self.make(adapters)
        runner.start()
        self.assertEqual(runner.graceful_pause()["status"], "pausing")
        self.assertTrue(runner.running)
        adapters.worker = {"id":"worker-new", "text":"report", "role":"assistant", "completed":True}
        adapters.worker_busy = False
        self.assertTrue(self.wait_for(lambda: not runner.running))
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(runner.state["phase"], "paused")
        self.assertEqual(adapters.sent_worker, [])

    def test_stop_from_paused_clears_paused_position(self):
        # Regression: Stop on a paused (not-running) pair only recorded the
        # stopped intent, leaving phase/paused_at in place — the pair kept
        # reporting paused (and kept its dashboard tab) until restart.
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.state.update({"phase": "paused", "paused_at": time.time(),
                             "resumable_phase": "waiting_for_worker",
                             "expected_speaker": "worker"})
        runner.pause_requested = True
        result = runner.stop()
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(runner.state["phase"], "stopped")
        self.assertIsNone(runner.state["paused_at"])
        self.assertIsNone(runner.state["resumable_phase"])
        self.assertFalse(runner.pause_requested)
        snapshot = runner.status()
        self.assertFalse(snapshot["counters"]["paused"])
        self.assertFalse(snapshot["resume"]["available"])
        self.assertEqual(runner.resume()["status"], "not_paused")

    def test_restored_record_seeds_turn_identity_for_stopped_pair(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first.state.update({"cycle_count": 3, "turn_count": 7, "total_cycle_count": 5,
                            "resumable_phase": "waiting_for_worker"})
        first._record_operator_intent("stopped")
        second = self.make(adapters)
        self.assertEqual(second.state["cycle_count"], 3)
        self.assertEqual(second.state["turn_count"], 7)
        self.assertEqual(second.state["resumable_phase"], "waiting_for_worker")
        snapshot = second.status()
        self.assertEqual(snapshot["counters"]["cycle_count"], 3)
        self.assertEqual(snapshot["counters"]["turn_count"], 7)
        self.assertEqual(snapshot["resume"]["saved_phase"], "waiting_for_worker")

    def test_status_derives_saved_phase_from_expected_when_paused(self):
        runner = self.make(FakeAdapters())
        runner.state.update({"phase": "paused", "resumable_phase": None,
                             "expected_speaker": "worker"})
        self.assertEqual(runner.status()["resume"]["saved_phase"], "waiting_for_worker")
        runner.state["expected_speaker"] = "planner"
        self.assertEqual(runner.status()["resume"]["saved_phase"], "waiting_for_planner")

    def test_persist_resume_preserves_cycle_identity_when_state_zeroed(self):
        runner = self.make(FakeAdapters())
        journal = runner._read_pair_journal()
        journal["engine_resume"] = {
            "cycle": {"cycle_count": 3, "total_cycle_count": 5, "turn_count": 7,
                      "cycle_leg": "planner_to_worker"},
            "resumable_phase": "waiting_for_worker"}
        runner._write_pair_journal(journal)
        runner.state.update({"phase": "paused", "cycle_count": 0, "turn_count": 0,
                             "total_cycle_count": 0, "resumable_phase": None,
                             "cycle_leg": None})
        runner._persist_resume()
        record = runner._read_pair_journal().get("engine_resume") or {}
        self.assertEqual(record.get("resumable_phase"), "waiting_for_worker")
        self.assertEqual(record.get("cycle"), {"cycle_count": 3, "total_cycle_count": 5,
                                                "turn_count": 7,
                                                "cycle_leg": "planner_to_worker"})

    def test_stop_clear_paused_position_toggle_off_keeps_paused(self):
        runner = self.make(FakeAdapters(),
                           engine_behavior={"stop_clear_paused_position": False})
        runner.state.update({"phase": "paused", "paused_at": time.time()})
        result = runner.stop()
        self.assertTrue(result["ok"])
        self.assertEqual(runner.state["phase"], "paused")
        steps = {s["id"]: s["state"] for s in runner.status()["flow_steps"]}
        self.assertEqual(steps["clear_paused"], "skipped")
        self.assertEqual(runner.status()["flow_kind"], "stop")

    def test_resume_without_reverify_skips_verify_step(self):
        adapters = FakeAdapters()
        def forbidden_verify(*args, **kwargs):
            raise AssertionError("verify must be skipped")
        adapters.verify = forbidden_verify
        runner = self.make(adapters)
        runner.state["phase"] = "paused"
        runner.state["expected_speaker"] = "planner"
        runner.state["last_planner_id"] = adapters.planner["id"]
        runner.state["last_worker_id"] = adapters.worker["id"]
        result = runner.resume(reverify=False)
        self.assertTrue(result["ok"], result)
        steps = {s["id"]: s["state"] for s in runner.status()["flow_steps"]}
        self.assertEqual(steps["verify"], "skipped")
        self.assertEqual(steps["baseline"], "done")
        self.assertEqual(steps["launch"], "done")
        runner.stop()

    def test_worker_stall_delegate_toggle_off_records_without_master(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        master_calls = []
        def master_runner(*args, **kwargs):
            master_calls.append(args)
            return SimpleNamespace(returncode=0, stdout="RESOLVED", stderr="")
        runner = self.make(adapters, master_worker_session="ses_master",
                           master_runner=master_runner,
                           engine_behavior={"recovery_delegate_master": False})
        runner.worker_wait_timeout = 1
        runner._worker_turn()
        runner.worker_wait_started_at -= 2
        runner._worker_turn()
        self.assertEqual(master_calls, [])
        self.assertTrue(any(r.get("source") == "worker-stall"
                            for r in runner.recovery_requests))

    def test_feed_last_worker_report_for_stopped_pair_without_awaiting_fence(self):
        # Stopped while the Worker turn was in flight, with no awaiting
        # fence left: the finished report beyond the baseline still feeds
        # to the Planner through the resumed loop (Start fresh would
        # baseline-consume and lose it).
        adapters = FakeAdapters()
        adapters.worker = {"id": "worker-new", "text": "finished report",
                           "role": "assistant", "completed": True}
        runner = self.make(adapters)
        journal = runner._read_pair_journal()
        journal["last_confirmed"] = {"operation": {
            "direction": "planner_to_worker", "source_id": "planner-1"}}
        runner._write_pair_journal(journal)
        runner.state.update({"phase": "stopped", "last_worker_id": "worker-old",
                             "expected_speaker": "planner"})
        result = runner.feed_awaiting_worker_report()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["report_message_id"], "worker-new")
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) >= 1))
        self.assertEqual(adapters.sent_planner[0][1], "finished report")
        runner.stop()

    def test_feed_last_worker_report_refuses_while_worker_busy(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        adapters.worker = {"id": "worker-new", "text": "unfinished",
                           "role": "assistant", "completed": True}
        runner = self.make(adapters)
        journal = runner._read_pair_journal()
        journal["last_confirmed"] = {"operation": {
            "direction": "planner_to_worker", "source_id": "planner-1"}}
        runner._write_pair_journal(journal)
        runner.state.update({"phase": "stopped", "last_worker_id": "worker-old"})
        result = runner.feed_awaiting_worker_report()
        self.assertFalse(result["ok"])
        self.assertIn("still executing", result["error"])
        self.assertEqual(adapters.sent_planner, [])

    def test_feed_last_worker_report_requires_prior_handoff_baseline(self):
        adapters = FakeAdapters()
        adapters.worker = {"id": "worker-new", "text": "manual report",
                           "role": "assistant", "completed": True}
        runner = self.make(adapters)
        runner.state.update({"phase": "stopped", "last_worker_id": None})
        result = runner.feed_awaiting_worker_report()
        self.assertFalse(result["ok"])
        self.assertIn("no confirmed Planner-to-Worker handoff", result["error"])
        self.assertEqual(adapters.sent_planner, [])

    def test_worker_disconnection_waits_ten_minutes_before_master_escalation(self):
        adapters = FakeAdapters()
        calls = []
        adapters.worker_state = lambda session: (_ for _ in ()).throw(RuntimeError("offline"))
        def master(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=1, stdout="", stderr="offline")
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             master_worker_session="ses_master", master_runner=master)
        runner._worker_turn()
        self.assertEqual(runner.worker_connection_stage, 1)
        self.assertGreater(runner.worker_connection_retry_at - time.time(), 590)
        runner._worker_turn()
        self.assertEqual(calls, [])
        runner.worker_connection_retry_at = time.time() - 1
        runner._worker_turn()
        self.assertEqual(len(calls), 1)
        self.assertEqual(runner.state["phase"], "worker_unavailable")

    def test_verifiable_worker_progress_resets_one_hour_investigation_timer(self):
        adapters = FakeAdapters()
        markers = iter((1, 2, 2))
        adapters.worker_state = lambda session: {"busy": True, "latest": None,
                                                  "progress_marker": next(markers)}
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             worker_wait_timeout=3600)
        runner.state["expected_speaker"] = "worker"
        runner._worker_turn()
        runner.worker_wait_started_at -= 3601
        runner._worker_turn()
        self.assertGreater(runner.worker_wait_started_at, time.time() - 10)
        runner._worker_turn()
        self.assertFalse(runner.worker_recovery_attempted)

    def test_unverifiable_progress_without_master_notifies_operator_once(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        runner = self.make(adapters)
        runner.worker_wait_timeout = 1
        runner._worker_turn()
        runner.worker_wait_started_at -= 2
        runner._worker_turn()
        self.assertTrue(any("operator intervention required" in event["message"]
                            for event in runner.state["activity"]))
        count = len(runner.state["activity"])
        runner._worker_turn()
        self.assertEqual(len(runner.state["activity"]), count)

    def test_idle_worker_without_message_uses_bounded_stall_wait(self):
        # Regression (live OdareHub 2026-12-28): idle + no message used to
        # reset the stall timer on every poll, waiting forever silently.
        adapters = FakeAdapters()
        marker = {"value": 42}
        adapters.worker_state = lambda session, cache_seconds=0.0: {
            "busy": False, "latest": None, "latest_completed": None,
            "progress_marker": marker["value"]}
        runner = self.make(adapters)
        runner.worker_wait_timeout = 1
        runner._worker_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_worker")
        self.assertIsNotNone(runner.worker_wait_started_at)
        # Observed progress (marker change) resets the bounded wait.
        runner.worker_wait_started_at -= 10
        marker["value"] = 43
        runner._worker_turn()
        self.assertGreater(runner.worker_wait_started_at, time.time() - 10)
        self.assertFalse(runner.worker_recovery_attempted)
        # No progress for the timeout: escalate exactly once.
        runner.worker_wait_started_at -= 10
        runner._worker_turn()
        self.assertTrue(runner.worker_recovery_attempted)
        self.assertTrue(any("operator intervention required" in event["message"]
                            for event in runner.state["activity"]))
        count = len(runner.state["activity"])
        runner._worker_turn()
        self.assertEqual(len(runner.state["activity"]), count)

    def test_worker_turn_idle_baseline_report_uses_bounded_wait(self):
        adapters = FakeAdapters()  # idle, latest report is worker-old
        runner = self.make(adapters)
        runner.state["last_worker_id"] = "worker-old"
        runner.state["expected_speaker"] = "worker"
        runner._worker_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_worker")
        self.assertIsNotNone(runner.worker_wait_started_at)
        self.assertEqual(adapters.sent_planner, [])

    def test_worker_turn_reports_degraded_read_once(self):
        adapters = FakeAdapters()
        adapters.worker_state = lambda session, cache_seconds=0.0: {
            "busy": False, "latest": None, "latest_completed": None,
            "progress_marker": 7,
            "read_error": "paged Worker read failed (boom); full export fallback used"}
        runner = self.make(adapters)
        runner._worker_turn()
        runner._worker_turn()
        degraded = [event for event in runner.state["activity"]
                    if "read degraded" in event["message"]]
        self.assertEqual(len(degraded), 1)

    def test_default_unconfirmed_delivery_poll_interval_is_two_minutes(self):
        runner = self.make(FakeAdapters())
        self.assertEqual(runner.receipt_poll_interval, 120)

    def test_failed_planner_refresh_reopens_exact_bound_session_on_next_attempt(self):
        adapters = FakeAdapters()
        attempts = []
        adapters.refresh_planner = lambda url: (_ for _ in ()).throw(RuntimeError("refresh failed"))
        def reopen(url):
            attempts.append(url)
            return []
        adapters.reopen_planner = reopen
        runner = self.make(adapters)
        runner._trigger_planner_recovery()
        self.assertEqual(attempts, [])
        runner._trigger_planner_recovery()
        self.assertEqual(attempts, [runner.planner_url])

    def test_stop_is_not_a_persistent_start_lock(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start()
        runner.stop()
        self.assertTrue(self.wait_for(lambda: not runner.running))
        recovered = self.make(adapters)
        self.assertFalse(recovered.status()["emergency_stopped"])
        self.assertEqual(recovered.status()["operator_intent"], "stopped")
        recovered.start()
        recovered.stop()

    def test_resume_requires_paused_state_and_rechecks_exact_pair_identity(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.state["phase"] = "paused"
        runner.state["expected_speaker"] = "planner"
        runner.state["last_planner_id"] = adapters.planner["id"]
        runner.state["last_worker_id"] = adapters.worker["id"]
        result = runner.resume()
        self.assertTrue(result["ok"])
        self.assertEqual(adapters.verified[-1], (runner.planner_url, runner.worker_session))
        self.assertEqual(runner.status()["operator_intent"], "running")
        runner.stop()

    def test_resume_both_busy_keeps_pair_paused_without_guessing(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-live", "text": "", "role": "assistant",
                            "completed": False, "conversation_id": "planner"}
        adapters.worker_busy = True
        runner = self.make(adapters)
        runner.state["phase"] = "paused"
        result = runner.resume()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "awaiting_starting_side_selection")
        self.assertEqual(runner.state["phase"], "paused")
        self.assertFalse(runner.running)

    def test_resume_excludes_paused_time_from_the_turn_timer(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        now = time.time()
        runner.state.update({"phase": "paused", "expected_speaker": "planner",
                             "last_planner_id": adapters.planner["id"],
                             "last_worker_id": adapters.worker["id"],
                             "turn_started_at": now - 90, "paused_at": now - 30,
                             "paused_seconds": 0.0})
        result = runner.resume()
        self.assertTrue(result["ok"])
        # The 30s pause is excluded: the turn anchor moved forward by 30s.
        self.assertAlmostEqual(runner.state["turn_started_at"], now - 60, delta=2)
        self.assertAlmostEqual(runner.state["paused_seconds"], 30, delta=2)
        runner.stop()

    def test_failed_start_does_not_leave_status_stuck_on_starting(self):
        runner = self.make(FakeAdapters())
        runner._pair_journal_path().write_text(json.dumps(
            {"planner_url": "https://chatgpt.com/c/other", "worker_session": "ses_other"}))
        with self.assertRaises(RuntimeError):
            runner.start()
        self.assertNotEqual(runner.status()["status"], "starting")

    def test_scoped_planner_hold_prose_is_dispatched_whole(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, prompt_scan_window=0)
        runner.start()
        adapters.planner = {"id": "planner-hold", "text": "Planner decision: HOLD. No new Worker job authorized.",
                            "role": "assistant", "completed": True, "writing_blocks": []}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertIn("Planner decision: HOLD", adapters.sent_worker[0][1])
        self.assertEqual(adapters.sent_planner, [])
        runner.stop()

    def test_global_hold_prose_is_dispatched_whole(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, prompt_scan_window=0)
        runner.start()
        adapters.planner = {"id": "planner-global-hold", "text": "GLOBAL_HOLD: no work may proceed.",
                            "role": "assistant", "completed": True, "writing_blocks": []}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertIn("GLOBAL_HOLD", adapters.sent_worker[0][1])
        self.assertNotEqual(runner.state["phase"], "planner_hold")
        runner.stop()

    def test_missing_prompt_requests_one_generated_worker_prompt(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, prompt_scan_window=0)
        runner.start()
        adapters.planner = {"id": "planner-recommendation",
                            "text": "BOT-OBS-01E is selected as the next proposed job, but this review does not itself dispatch or authorize that job.",
                            "role": "assistant", "completed": True,
                            "writing_blocks": ["ambiguous prompt one", "ambiguous prompt two"]}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
        self.assertIn("Worker prompt not found", adapters.sent_planner[0][1])
        self.assertEqual(adapters.sent_worker, [])
        runner.stop()

    def test_prompt_is_dispatched_when_present_even_if_surrounding_text_withholds_authorization(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters)
        runner.start()
        adapters.planner = {"id": "planner-authorized-payload",
                            "text": "This review recommends the next job but does not itself authorize dispatch.",
                            "role": "assistant", "completed": True,
                            "writing_blocks": ["# PLANNER → WORKER\n\n**Task:** BOT-OBS-01E\n\nDo the bounded review."]}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertIn("BOT-OBS-01E", adapters.sent_worker[0][1])
        runner.stop()

    def test_streaming_user_historical_and_duplicate_planner_turns_not_forwarded(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        adapters.planner = {"id": "user-old", "text": "old user turn", "role": "user", "completed": True}
        runner = self.make(adapters); runner.start()
        adapters.planner = {"id": "streaming", "text": "partial", "role": "assistant", "completed": False}
        time.sleep(.08); self.assertEqual(adapters.sent_worker, [])
        adapters.planner = {"id": "user-turn", "text": "operator prompt", "role": "user", "completed": True}
        time.sleep(.08); self.assertEqual(adapters.sent_worker, [])
        adapters.planner = {"id": "planner-live", "text": "fresh", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: bool(adapters.sent_worker)))
        time.sleep(.08); self.assertEqual(len(adapters.sent_worker), 1)
        runner.stop()

    def test_planner_prompt_only_writing_block_is_forwarded_to_worker(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters)
        adapters.planner = {"id": "planner-prompt", "text": "analysis and commentary plus block",
                            "writing_blocks": ["exact Worker prompt only"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(adapters.sent_worker, [("ses_one", "exact Worker prompt only")])

    def test_whole_reply_is_forwarded_when_no_boundary_exists(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters)
        text = "TASK:\nDo the thing.\n\nREPORT:\nDone."
        adapters.planner = {"id": "planner-whole", "text": text, "writing_blocks": [],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(adapters.sent_worker, [("ses_one", text)])

    def test_explicit_next_worker_prompt_section_is_forwarded_without_dom_block(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters)
        adapters.planner = {
            "id": "planner-labelled-prompt",
            "text": (
                "The review is complete.\n\n"
                "### **Next Worker prompt**\n\n"
                "**Relay Beacon — Pair Start Preflight Regression Fix**\n\n"
                "Fix the owning-start admission regression and add tests.\n\n"
                "### **Updated queue**\n\nDo not advance beyond this assignment."
            ),
            "writing_blocks": [], "role": "assistant", "completed": True,
        }
        runner._planner_turn()
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertIn("Pair Start Preflight Regression Fix", adapters.sent_worker[0][1])
        self.assertIn("Fix the owning-start admission regression", adapters.sent_worker[0][1])
        self.assertNotIn("Updated queue", adapters.sent_worker[0][1])

    def test_prompt_detection_rechecks_same_completed_turn_for_delayed_widget(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        snapshots = [
            {"id": "planner-delayed-widget", "text": "Next Worker prompt:\n",
             "writing_blocks": [], "role": "assistant", "completed": True},
            {"id": "planner-delayed-widget", "text": "Next Worker prompt:\n",
             "writing_blocks": ["late rendered Worker prompt"],
             "role": "assistant", "completed": True},
        ]
        adapters.planner_latest = lambda _url: snapshots.pop(0)
        runner = self.make(adapters)
        runner._planner_turn()  # widget not rendered yet; scan window armed
        self.assertEqual(adapters.sent_worker, [])
        runner._planner_turn()  # re-scan of the same completed turn finds the block
        self.assertEqual(adapters.sent_worker, [("ses_one", "late rendered Worker prompt")])
        self.assertEqual(adapters.sent_planner, [])

    def test_missing_prompt_requests_once_then_forwards_only_recovered_prompt(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters, prompt_scan_window=0)
        adapters.planner = {"id": "planner-no-block", "text": "No structured prompt.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(adapters.sent_planner[0][1],
                         "Worker prompt not found. Please generate the next Worker prompt.")
        self.assertTrue(runner.state["prompt_recovery_attempted"])
        self.assertEqual(adapters.sent_worker, [])

        adapters.planner = {"id": "planner-with-block", "text": "Prompt plus commentary",
                            "writing_blocks": ["recovered Worker prompt"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(adapters.sent_worker, [("ses_one", "recovered Worker prompt")])
        self.assertFalse(runner.state["prompt_recovery_attempted"])

    def test_prompt_recovery_records_source_content_identity(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters, prompt_scan_window=0)
        adapters.planner = {"id": "planner-identity", "text": "No prompt.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        recovery = runner._read_pair_journal()["prompt_recovery"]
        digest, length = runner._planner_observation_identity("No prompt.")
        self.assertEqual(recovery["content_sha256"], digest)
        self.assertEqual(recovery["content_length"], length)

    def test_same_planner_source_with_changed_content_fails_closed(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters, prompt_scan_window=0)
        adapters.planner = {"id": "planner-mutated", "text": "No prompt.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        adapters.planner = {"id": "planner-mutated", "text": "Changed content.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(runner.state["phase"], "planner_identity_conflict")
        self.assertTrue(any("changed content" in row["message"] for row in runner.state["activity"]))

    def test_legacy_prompt_recovery_without_digest_remains_deduplicated(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters, prompt_scan_window=0)
        adapters.planner = {"id": "planner-legacy", "text": "No prompt.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        journal = runner._read_pair_journal()
        journal["prompt_recovery"].pop("content_sha256")
        journal["prompt_recovery"].pop("content_length")
        runner._write_pair_journal(journal)
        restarted = self.make(adapters, prompt_scan_window=0)
        restarted._planner_turn()
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(restarted.state["last_planner_id"], "planner-legacy")

    def test_runner_recreation_does_not_reprocess_same_missing_prompt_turn(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        master_calls = []

        def master_runner(*args, **kwargs):
            master_calls.append(args[0])
            return SimpleNamespace(returncode=0, stdout="WAIT", stderr="")

        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             interval=.01, master_worker_session="ses_master", master_runner=master_runner,
                             prompt_scan_window=0)
        adapters.planner = {"id": "planner-recovery-boundary", "text": "No prompt.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(len(adapters.sent_planner), 1)

        restarted = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                                interval=.01, master_worker_session="ses_master", master_runner=master_runner)
        restarted._planner_turn()
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(len(master_calls), 0)
        self.assertEqual(restarted.state["last_planner_id"], "planner-recovery-boundary")

    def test_prompt_recovery_journal_isolated_by_pair_identity(self):
        first = FakeAdapters(); first.auto_ack = False
        second = FakeAdapters(); second.auto_ack = False
        first.planner = {"id": "same-planner-id", "text": "No prompt one.",
                         "writing_blocks": ["ambiguous one", "ambiguous two"],
                         "role": "assistant", "completed": True}
        second.planner = {"id": "same-planner-id", "text": "No prompt two.",
                          "writing_blocks": ["ambiguous one", "ambiguous two"],
                          "role": "assistant", "completed": True}
        runner_one = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-one", "ses_one", first,
                                 prompt_scan_window=0)
        runner_two = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-two", "ses_two", second,
                                 prompt_scan_window=0)
        runner_one._planner_turn()
        runner_two._planner_turn()
        self.assertEqual(len(first.sent_planner), 1)
        self.assertEqual(len(second.sent_planner), 1)
        self.assertTrue(runner_one.state["prompt_recovery_attempted"])
        self.assertTrue(runner_two.state["prompt_recovery_attempted"])

    def test_second_missing_prompt_escalates_exact_reply_to_master(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        master_calls = []

        def master_runner(*args, **kwargs):
            master_calls.append(args[0])
            return SimpleNamespace(returncode=0, stdout="WAIT", stderr="")

        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             interval=.01, master_worker_session="ses_master", master_runner=master_runner,
                             prompt_scan_window=0)
        adapters.planner = {"id": "planner-no-block-1", "text": "No prompt one.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        adapters.planner = {"id": "planner-no-block-2", "text": "Still no prompt.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(runner.state["phase"], "waiting_for_planner")
        self.assertFalse(runner.stop_event.is_set())
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(adapters.sent_worker, [])
        self.assertEqual(len(master_calls), 1)
        self.assertIn("Still no prompt.", master_calls[0][-1])
        self.assertIn("Planner reply verbatim follows", master_calls[0][-1])
        self.assertTrue(any("escalating the exact reply" in row["message"]
                            for row in runner.state["activity"]))

    def test_prompt_recovery_exhaustion_survives_status_delivery_ack(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = self.make(adapters, prompt_scan_window=0)
        runner.state["prompt_recovery_attempted"] = True
        runner.state["prompt_recovery_exhausted"] = True
        runner.state["prompt_recovery_source_id"] = "planner-status"
        runner._record_prompt_recovery(True, True, "planner-status")

        operation = runner._new_operation(
            "planner_to_worker", "planner-status", "status/hold response"
        )
        runner._begin_operation(operation)
        runner.confirm_delivery(operation, {
            "confirmed": True,
            "destination_message_id": "worker-status-receipt",
        })

        self.assertTrue(runner.state["prompt_recovery_attempted"])
        self.assertTrue(runner.state["prompt_recovery_exhausted"])
        self.assertTrue(runner._read_pair_journal()["prompt_recovery"]["exhausted"])

    def test_exhausted_cycle_does_not_generate_duplicate_request_after_status(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        master_calls = []

        def master_runner(*args, **kwargs):
            master_calls.append(args[0])
            return SimpleNamespace(returncode=0, stdout="WAIT", stderr="")

        runner = self.make(
            adapters,
            prompt_scan_window=0,
            master_worker_session="ses_master",
            master_runner=master_runner,
        )
        adapters.planner = {
            "id": "planner-missing-1", "text": "No prompt.",
            "writing_blocks": ["ambiguous one", "ambiguous two"], "role": "assistant", "completed": True,
        }
        runner._planner_turn()
        adapters.planner = {
            "id": "planner-missing-2", "text": "Still no prompt.",
            "writing_blocks": ["ambiguous one", "ambiguous two"], "role": "assistant", "completed": True,
        }
        runner._planner_turn()
        self.assertEqual(len(master_calls), 1)
        self.assertTrue(runner.state["prompt_recovery_exhausted"])

        # An ambiguous status response is observed after escalation.
        adapters.planner = {
            "id": "planner-status-after-escalation",
            "text": "Assignment complete; remain stopped.",
            "writing_blocks": ["ambiguous one", "ambiguous two"], "role": "assistant", "completed": True,
        }
        runner._planner_turn()
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(len(master_calls), 1)
        self.assertTrue(runner.state["prompt_recovery_exhausted"])

        # A later genuinely structured prompt is still dispatched immediately.
        adapters.planner = {
            "id": "planner-new-assignment",
            "text": "New task.",
            "writing_blocks": ["Do the new bounded task."],
            "role": "assistant", "completed": True,
        }
        runner._planner_turn()
        self.assertEqual(adapters.sent_worker, [("ses_one", "Do the new bounded task.")])
        self.assertFalse(runner.state["prompt_recovery_exhausted"])

    def test_unresolved_escalation_waits_without_prompt_retry_and_accepts_new_block(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        master_calls = []

        def master_runner(*args, **kwargs):
            master_calls.append(args[0])
            output = "\n".join(json.dumps({
                "type": "text", "sessionID": "ses_master",
                "part": {"type": "text", "text": "UNRESOLVED"},
            }) for _ in range(1))
            return SimpleNamespace(returncode=0, stdout=output, stderr="")

        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             interval=.01, master_worker_session="ses_master", master_runner=master_runner,
                             prompt_scan_window=0)
        adapters.planner = {"id": "planner-no-block-1", "text": "No prompt one.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        adapters.planner = {"id": "planner-no-block-2", "text": "Still no prompt.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(runner.state["prompt_recovery_exhausted"], True)
        self.assertIsNone(runner.state["planner_wait_deadline"])

        # Further prose is observed, but does not trigger another prompt or
        # Master escalation. A later structured Planner prompt remains eligible.
        adapters.planner = {"id": "planner-more-prose", "text": "Still awaiting owner decision.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        runner._planner_turn()
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(len(master_calls), 1)

        recovered = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                                interval=.01, master_worker_session="ses_master", master_runner=master_runner)
        self.assertTrue(recovered.state["prompt_recovery_exhausted"])
        adapters.planner = {"id": "planner-after-restart-prose",
                            "text": "Still waiting for an owner decision.",
                            "writing_blocks": ["ambiguous one", "ambiguous two"],
                            "role": "assistant", "completed": True}
        recovered._planner_turn()
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(len(master_calls), 1)

        adapters.planner = {"id": "planner-new-block", "text": "New task.",
                            "writing_blocks": ["fresh Worker prompt"],
                            "role": "assistant", "completed": True}
        recovered._planner_turn()
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertTrue(adapters.sent_worker[0][1].endswith("fresh Worker prompt"))
        self.assertFalse(recovered.state["prompt_recovery_exhausted"])

    def test_hello10_post_baseline_opencode_prompt_receipt_confirms_once(self):
        adapters = FakeAdapters()
        payload = ("Hi, Worker! 👋\n\nPlanner here. Testing our simplified RelayX relay.\n\n"
                   "Test marker: RELAYX-HELLO-10\n\nPlease reply:\n\n"
                   "“Hello Planner! I received RELAYX-HELLO-10 successfully.”\n\n"
                   "No coding or project changes. Just testing Planner → Worker → Planner communication.")
        adapters.worker_messages = [
            {"id": "historical-hello10", "role": "user", "text": f'"{payload}"'},
            {"id": "msg_1a0ff2ca6001s06Agjwdj0D8Bh", "role": "user", "text": f'"{payload}"'},
        ]
        runner = self.make(adapters, prompt_scan_window=0)
        operation = runner._new_operation("planner_to_worker", "6e3a9b58-1e4c-41f8-aceb-b6f4040f06f6", payload)
        operation["destination_baseline_ids"] = ["historical-hello10"]
        runner._begin_operation(operation)

        receipt = runner._worker_receipt(operation)
        self.assertEqual(receipt["destination_message_id"], "msg_1a0ff2ca6001s06Agjwdj0D8Bh")
        runner.confirm_delivery(operation, receipt)
        runner.confirm_delivery(operation, receipt)

        self.assertEqual(runner.state["last_confirmed_operation_id"], operation["operation_id"])
        self.assertEqual(runner.state["expected_speaker"], "worker")
        self.assertIsNone(runner.state["pending"])
        self.assertEqual(len([row for row in runner.state["activity"] if row["kind"] == "delivery"]), 1)

    def test_worker_receipt_decodes_json_transport_with_embedded_quotes(self):
        payload = 'Use only the guarded launcher:\n\n"/private/tmp/Launch Relay Beacon QA.command"'
        self.assertTrue(RelayRunner._same_payload(payload, json.dumps(payload, ensure_ascii=False)))
        relaxed = json.dumps(payload, ensure_ascii=False).replace("\\n", "\n")
        self.assertTrue(RelayRunner._same_payload(payload, relaxed))
        self.assertFalse(RelayRunner._same_payload(payload, json.dumps(payload + " changed", ensure_ascii=False)))

    def test_worker_receipt_decodes_legacy_quote_envelope_without_collapsing_source_escape(self):
        payload = 'let bytes = (fallback + "\\n").data(using: .utf8)'
        legacy = '"' + payload.replace('"', '\\"') + '"'
        self.assertTrue(RelayRunner._same_payload(payload, legacy))
        actual_newline = '"' + payload.replace("\\n", "\n").replace('"', '\\"') + '"'
        self.assertFalse(RelayRunner._same_payload(payload, actual_newline))

    def test_worker_receipt_verification_observes_delayed_destination_message(self):
        adapters = FakeAdapters()
        adapters.delay_worker_receipt_polls = 1
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.001, receipt_timeout=.2, watermark=False)
        operation = runner._new_operation("planner_to_worker", "planner-delayed", "delayed HELLO-10")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_worker(operation)
        self.assertEqual(adapters.sent_worker, [("ses_one", "delayed HELLO-10")])
        self.assertEqual(runner.state["last_confirmed_delivery"]["receipt"]["destination_message_id"],
                         operation["prompt_message_id"])
        self.assertEqual(runner.state["expected_speaker"], "worker")
        self.assertIsNone(runner.state["unresolved"])

    def test_worker_submit_waits_while_worker_busy_then_delivers(self):
        adapters = FakeAdapters()
        calls = {"n": 0}
        orig_worker_state = adapters.worker_state
        def flaky_busy(session, cache_seconds=0.0):
            calls["n"] += 1
            if calls["n"] <= 2:
                return {"busy": True, "latest": None, "latest_completed": None}
            return orig_worker_state(session)
        adapters.worker_state = flaky_busy
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.001, receipt_timeout=.2, watermark=False)
        runner.receipt_poll_interval = 0.01
        runner.worker_wait_timeout = 30.0
        operation = runner._new_operation("planner_to_worker", "planner-busy", "busy HELLO-11")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_worker(operation)
        self.assertGreaterEqual(calls["n"], 3)
        self.assertEqual(adapters.sent_worker, [("ses_one", "busy HELLO-11")])
        self.assertIsNone(runner.state["unresolved"])

    def test_worker_submit_defers_without_attempt_when_worker_stays_busy(self):
        adapters = FakeAdapters()
        adapters.worker_state = lambda session, cache_seconds=0.0: {"busy": True, "latest": None, "latest_completed": None}
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.001, receipt_timeout=.2, watermark=False)
        runner.receipt_poll_interval = 0.01
        runner.worker_wait_timeout = 0.05
        operation = runner._new_operation("planner_to_worker", "planner-stuck", "stuck HELLO-12")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        with self.assertRaisesRegex(WorkerBusyNoProgress, "remained busy"):
            runner._submit_and_confirm_worker(operation)
        self.assertFalse(operation.get("submission_attempted"))
        self.assertNotIn("prompt_message_id", operation)
        self.assertEqual(adapters.sent_worker, [])

    def test_worker_busy_wait_progress_resets_bound_and_delivers_once(self):
        adapters = FakeAdapters()
        calls = {"n": 0}
        orig_worker_state = adapters.worker_state
        def progressing_busy(session, cache_seconds=0.0):
            calls["n"] += 1
            if calls["n"] <= 25:
                return {"busy": True, "latest": None, "latest_completed": None,
                        "progress_marker": calls["n"], "pending_question": None}
            return orig_worker_state(session)
        adapters.worker_state = progressing_busy
        runner = self.make(adapters)
        runner.receipt_poll_interval = 0.01
        runner.worker_wait_timeout = 0.25
        operation = runner._new_operation("planner_to_worker", "planner-progressing", "progressing HELLO-13")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_worker(operation)
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertEqual(runner.state["last_confirmed_operation_id"], operation["operation_id"])
        self.assertIsNone(runner.state["unresolved"])

    def test_worker_busy_wait_pause_before_submit_never_attempts(self):
        adapters = FakeAdapters()
        adapters.worker_busy = True
        runner = self.make(adapters)
        runner.receipt_poll_interval = 0.01
        runner.worker_wait_timeout = 30.0
        runner.pause_requested = True
        operation = runner._new_operation("planner_to_worker", "planner-paused", "paused HELLO-14")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_worker(operation)
        self.assertEqual(adapters.sent_worker, [])
        self.assertFalse(operation.get("submission_attempted"))
        self.assertNotIn("prompt_message_id", operation)

    def test_queued_safe_pending_admits_only_unsubmitted(self):
        runner = self.make(FakeAdapters())
        operation = runner._new_operation("planner_to_worker", "planner-safe", "safe HELLO-15")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        operation["stage"] = "prepared"
        runner._set_operation(operation, "delivering_to_worker")
        self.assertTrue(runner._queued_safe_pending(operation))
        operation["submission_attempted"] = True
        operation["prompt_message_id"] = "msg_attempted"
        runner._set_operation(operation, "submitting")
        self.assertFalse(runner._queued_safe_pending(operation))

    def test_planner_turn_reuses_prepared_pending_operation(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-ack", "text": "reuse HELLO-16",
                            "role": "assistant", "completed": True}
        runner = self.make(adapters)
        operation = runner._new_operation("planner_to_worker", "planner-ack", "reuse HELLO-16")
        runner._begin_operation(operation)
        operation["stage"] = "prepared"
        runner._set_operation(operation, "delivering_to_worker")
        runner._planner_turn()
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertIn("reuse HELLO-16", adapters.sent_worker[0][1])
        self.assertEqual(runner.state["last_confirmed_operation_id"], operation["operation_id"])
        self.assertIsNone(runner.state["pending"])
        self.assertIsNone(runner.state["unresolved"])

    def _busy_stall_runner(self, adapters, decision_text, calls, latch_seen=None):
        def master(command, **kwargs):
            calls.append(command)
            if latch_seen is not None:
                latch_seen.append(runner._read_pair_journal().get("worker_busy_stall_episode"))
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"type": "text", "sessionID": "ses_master",
                 "part": {"type": "text", "text": decision_text}}))
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             interval=.01, watermark=False,
                             master_worker_session="ses_master", master_runner=master)
        return runner

    def test_busy_stall_latch_durable_no_repeat_across_restart(self):
        calls = []
        latch_seen = []
        runner = self._busy_stall_runner(FakeAdapters(), "ACTION: CONTINUE_WORKER\nRESULT: RESOLVED", calls, latch_seen)
        operation = runner._new_operation("planner_to_worker", "planner-ack", "ack HELLO-17")
        runner._begin_operation(operation)
        operation["stage"] = "prepared"
        runner._set_operation(operation, "delivering_to_worker")
        exc = WorkerBusyNoProgress("busy", progress_marker=111, latest_completed_id="w-old")
        self.assertTrue(runner._handle_worker_busy_stall(operation, exc))
        self.assertEqual(len(calls), 1)
        self.assertEqual(latch_seen[0]["decision"], "pending")
        latch = runner._read_pair_journal()["worker_busy_stall_episode"]
        self.assertEqual(latch["decision"], "RESOLVED")
        self.assertEqual(latch["episode_no"], 1)
        self.assertEqual(runner.state.get("pending", {}).get("operation_id"), operation["operation_id"])
        self.assertIsNone(runner.state.get("unresolved"))
        # Same unchanged episode again: no second delegation, parks paused.
        self.assertTrue(runner._handle_worker_busy_stall(operation, exc))
        self.assertEqual(len(calls), 1)
        self.assertEqual(runner.state["phase"], "paused")
        self.assertTrue(runner.pause_requested)
        self.assertEqual(runner.state["pending"]["operation_id"], operation["operation_id"])
        # Restart: new runner on the same journal still refuses to re-escalate.
        runner2 = self._busy_stall_runner(FakeAdapters(), "RESULT: RESOLVED", calls)
        op2 = dict(runner2._read_pair_journal()["uncertain"])
        runner2.state["pending"] = op2
        self.assertTrue(runner2._handle_worker_busy_stall(op2, exc))
        self.assertEqual(len(calls), 1)
        self.assertEqual(runner2.state["phase"], "paused")
        self.assertEqual(runner2.state["pending"]["operation_id"], operation["operation_id"])

    def test_busy_stall_unresolved_and_stop_park_paused(self):
        for text, expected_decision in (("RESULT: UNRESOLVED", "UNRESOLVED"),
                                        ("RESULT: STOP_AUTOMATION", "STOP_AUTOMATION")):
            with tempfile.TemporaryDirectory() as tmp:
                calls = []
                def master(command, **kwargs):
                    calls.append(command)
                    return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                        {"type": "text", "sessionID": "ses_master",
                         "part": {"type": "text", "text": text}}))
                runner = RelayRunner(tmp, "https://chatgpt.com/c/planner", "ses_one", FakeAdapters(),
                                     interval=.01, watermark=False,
                                     master_worker_session="ses_master", master_runner=master)
                operation = runner._new_operation("planner_to_worker", "planner-ack", "ack HELLO-18")
                runner._begin_operation(operation)
                operation["stage"] = "prepared"
                runner._set_operation(operation, "delivering_to_worker")
                exc = WorkerBusyNoProgress("busy", progress_marker=7, latest_completed_id="w-1")
                self.assertTrue(runner._handle_worker_busy_stall(operation, exc))
                self.assertEqual(len(calls), 1)
                self.assertEqual(runner.state["phase"], "paused")
                self.assertIsNone(runner.state.get("unresolved"))
                self.assertEqual(runner.state["pending"]["operation_id"], operation["operation_id"])
                self.assertFalse(runner.state["pending"].get("submission_attempted"))
                journal = runner._read_pair_journal()
                self.assertEqual(journal["worker_busy_stall_episode"]["decision"], expected_decision)
                self.assertEqual(journal["uncertain"]["operation_id"], operation["operation_id"])
                if expected_decision == "STOP_AUTOMATION":
                    self.assertTrue(runner.master_stop_authorized)
                    self.assertTrue(runner.approve_stop()["ok"])

    def test_resume_clears_busy_stall_latch_and_preserves_pending(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-ack", "text": "resume HELLO-19",
                            "role": "assistant", "completed": True}
        runner = self.make(adapters)
        operation = runner._new_operation("planner_to_worker", "planner-ack", "resume HELLO-19")
        runner._begin_operation(operation)
        operation["stage"] = "prepared"
        runner._set_operation(operation, "delivering_to_worker")
        journal = runner._read_pair_journal()
        journal["worker_busy_stall_episode"] = {
            "operation_id": operation["operation_id"], "progress_marker": 5,
            "latest_completed_id": "w-old", "episode_no": 1,
            "decision": "RESOLVED", "escalated_at": time.time()}
        runner._write_pair_journal(journal)
        runner.state["phase"] = "paused"
        runner.state["expected_speaker"] = "planner"
        try:
            result = runner.resume(reverify=False)
            self.assertTrue(result["ok"], result)
            self.assertNotIn("worker_busy_stall_episode", runner._read_pair_journal())
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
            self.assertEqual(runner.state["last_confirmed_operation_id"], operation["operation_id"])
        finally:
            runner.stop()

    def _seed_latch_journal(self, tmp, session="ses_one", *, decision="UNRESOLVED",
                            latch_operation_id=None, corrupt_uncertain=False):
        """Persist one coherent pair journal: running resume record, matching
        original-prepared uncertain operation, and a non-RESOLVED stall latch,
        all through the runner's own journal writes before any fresh runner."""
        seed_adapters = FakeAdapters()
        first = RelayRunner(tmp, "https://chatgpt.com/c/planner", session, seed_adapters,
                            interval=.01, watermark=False)
        first.state["last_planner_id"] = "planner-prev"
        first._record_operator_intent("running")
        operation = self._prepared_planner_op(first)
        journal = first._read_pair_journal()
        self.assertEqual((journal.get("operator_intent") or {}).get("value"), "running")
        resume = journal.get("engine_resume") or {}
        self.assertEqual(resume.get("intent"), "running")
        self.assertEqual((resume.get("uncertain_ref") or {}).get("operation_id"),
                         operation["operation_id"])
        self.assertEqual((resume.get("pending_ref") or {}).get("operation_id"),
                         operation["operation_id"])
        self.assertEqual(journal["uncertain"]["operation_id"], operation["operation_id"])
        if corrupt_uncertain:
            journal["uncertain"] = {**journal["uncertain"], "stage": "preparing",
                                    "operator_redelivery_at": 123.0}
        journal["worker_busy_stall_episode"] = {
            "operation_id": latch_operation_id or operation["operation_id"],
            "progress_marker": 42, "latest_completed_id": "w-99", "episode_no": 1,
            "decision": decision, "escalated_at": time.time()}
        first._write_pair_journal(journal)
        return operation

    def _fresh_latch_runner(self, tmp, session="ses_one"):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-ack", "text": "restore HELLO-20",
                            "role": "assistant", "completed": True,
                            "all_turns": [{"id": "planner-prev"}, {"id": "planner-ack"}]}
        runner = RelayRunner(tmp, "https://chatgpt.com/c/planner", session, adapters,
                             interval=.01, watermark=False)
        return runner, adapters

    def test_nonresolved_latch_restore_zero_sends_then_resume_delivers_once(self):
        for decision in ("pending", "UNRESOLVED", "STOP_AUTOMATION"):
            with self.subTest(decision=decision), tempfile.TemporaryDirectory() as tmp:
                operation = self._seed_latch_journal(tmp, decision=decision)
                runner, adapters = self._fresh_latch_runner(tmp)
                try:
                    # Restore (in __init__): parked, reconstructed, latch and
                    # paused intent persisted, and nothing sent automatically.
                    self.assertEqual(runner.state["phase"], "paused")
                    self.assertEqual(runner.state["pending"]["operation_id"],
                                     operation["operation_id"])
                    journal = runner._read_pair_journal()
                    self.assertEqual((journal.get("operator_intent") or {}).get("value"), "paused")
                    self.assertEqual(journal["worker_busy_stall_episode"]["decision"], decision)
                    self.assertEqual(journal["worker_busy_stall_episode"]["operation_id"],
                                     operation["operation_id"])
                    self.assertEqual(adapters.sent_worker, [])
                    self.assertEqual(adapters.sent_planner, [])
                    # Explicit operator Resume delivers the same prepared
                    # operation exactly once and clears the latch.
                    result = runner.resume()
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
                finally:
                    runner.stop()
                self.assertEqual(len(adapters.sent_worker), 1)
                self.assertIn("restore HELLO-20", adapters.sent_worker[0][1])
                self.assertNotIn("worker_busy_stall_episode", runner._read_pair_journal())

    def test_nonresolved_latch_mismatched_operation_stays_parked(self):
        with tempfile.TemporaryDirectory() as tmp:
            operation = self._seed_latch_journal(
                tmp, latch_operation_id="different-operation-id")
            runner, adapters = self._fresh_latch_runner(tmp)
            self.assertEqual(runner.state["phase"], "paused")
            self.assertIsNone(runner.state.get("pending"))
            journal = runner._read_pair_journal()
            self.assertEqual((journal.get("operator_intent") or {}).get("value"), "paused")
            self.assertEqual(journal["worker_busy_stall_episode"]["operation_id"],
                             "different-operation-id")
            self.assertEqual(adapters.sent_worker, [])
            self.assertEqual(adapters.sent_planner, [])
            result = runner.resume()
            self.assertFalse(result["ok"], result)
            self.assertEqual(result.get("status"), "reconciliation_required")
            self.assertIn("worker_busy_stall_episode", runner._read_pair_journal())
            self.assertEqual(adapters.sent_worker, [])
            self.assertEqual(adapters.sent_planner, [])
            self.assertEqual(operation["operation_id"], journal["uncertain"]["operation_id"])

    def test_nonresolved_latch_invalid_prepared_evidence_stays_parked(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._seed_latch_journal(tmp, corrupt_uncertain=True)
            runner, adapters = self._fresh_latch_runner(tmp)
            self.assertEqual(runner.state["phase"], "paused")
            self.assertIsNone(runner.state.get("pending"))
            journal = runner._read_pair_journal()
            self.assertEqual((journal.get("operator_intent") or {}).get("value"), "paused")
            self.assertIn("worker_busy_stall_episode", journal)
            self.assertEqual(adapters.sent_worker, [])
            self.assertEqual(adapters.sent_planner, [])
            result = runner.resume()
            self.assertFalse(result["ok"], result)
            self.assertEqual(result.get("status"), "reconciliation_required")
            self.assertIn("worker_busy_stall_episode", runner._read_pair_journal())
            self.assertEqual(adapters.sent_worker, [])
            self.assertEqual(adapters.sent_planner, [])

    def _prepared_planner_op(self, runner, source="planner-ack", text="restore HELLO-20"):
        operation = runner._new_operation("planner_to_worker", source, text)
        operation["raw_payload_sha256"] = runner._payload_fingerprint(text)[0]
        runner._begin_operation(operation)
        operation["stage"] = "prepared"
        runner._set_operation(operation, "delivering_to_worker")
        return operation

    def test_restore_continuity_reconstructs_unsubmitted_planner_pending(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-ack", "text": "restore HELLO-20",
                            "role": "assistant", "completed": True,
                            "all_turns": [{"id": "planner-prev"}, {"id": "planner-ack"}]}
        first = self.make(adapters)
        first.state["last_planner_id"] = "planner-prev"
        first._record_operator_intent("running")
        operation = self._prepared_planner_op(first)
        # Fresh runner from the actual journal: running intent reconstructs.
        second = self.make(adapters)
        planner = {"id": "planner-ack", "role": "assistant", "completed": True,
                   "text": "restore HELLO-20"}
        worker_state = {"busy": False, "latest_completed": dict(adapters.worker)}
        self.assertTrue(second._restore_continuity(planner, worker_state))
        self.assertEqual(second.state["pending"]["operation_id"], operation["operation_id"])
        self.assertEqual(second.state["phase"], "delivering_to_worker")
        second._planner_turn()
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertEqual(second.state["last_confirmed_operation_id"], operation["operation_id"])

    def test_restore_paused_intent_reconstructs_pending_then_resume_delivers(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-ack", "text": "restore HELLO-20",
                            "role": "assistant", "completed": True,
                            "all_turns": [{"id": "planner-prev"}, {"id": "planner-ack"}]}
        first = self.make(adapters)
        first.state["last_planner_id"] = "planner-prev"
        first._record_operator_intent("paused")
        operation = self._prepared_planner_op(first)
        second = self.make(adapters)
        self.assertEqual(second.state["phase"], "paused")
        self.assertEqual(second.state["pending"]["operation_id"], operation["operation_id"])
        try:
            result = second.resume(reverify=False)
            self.assertTrue(result["ok"], result)
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
            self.assertEqual(second.state["last_confirmed_operation_id"], operation["operation_id"])
        finally:
            second.stop()

    def test_restore_stopped_intent_does_not_reconstruct_pending(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first._record_operator_intent("stopped")
        self._prepared_planner_op(first)
        second = self.make(adapters)
        self.assertEqual(second.state["phase"], "stopped")
        self.assertIsNone(second.state.get("pending"))

    def test_restore_continuity_parks_attempted_operation(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first._record_operator_intent("running")
        operation = self._prepared_planner_op(first)
        operation["submission_attempted"] = True
        operation["prompt_message_id"] = "msg_attempted_restore"
        first._set_operation(operation, "submitting")
        second = self.make(adapters)
        planner = {"id": "planner-ack", "role": "assistant", "completed": True,
                   "text": "restore HELLO-20"}
        worker_state = {"busy": False, "latest_completed": dict(adapters.worker)}
        self.assertTrue(second._restore_continuity(planner, worker_state))
        self.assertIn("attempted", second.resume_unavailable_reason)
        self.assertIsNone(second.state.get("pending"))

    def test_previous_report_completing_during_busy_wait_is_not_misattributed(self):
        adapters = FakeAdapters()
        w_old = {"id": "w-old", "role": "assistant", "completed": True, "text": "old report"}
        w_prev = {"id": "w-prev", "role": "assistant", "completed": True, "text": "previous report"}
        w_new = {"id": "w-new", "role": "assistant", "completed": True, "text": "new report"}
        sequence = [
            {"busy": True, "progress_marker": 1, "latest_completed": w_old},
            {"busy": True, "progress_marker": 2, "latest_completed": w_old},
            {"busy": False, "progress_marker": 3, "latest_completed": w_prev},
        ]
        calls = {"n": 0}
        def scripted(session, cache_seconds=0.0):
            idx = min(calls["n"], len(sequence) - 1)
            calls["n"] += 1
            return sequence[idx]
        adapters.worker_state = scripted
        runner = self.make(adapters)
        runner.receipt_poll_interval = 0.01
        runner.worker_wait_timeout = 30.0
        operation = runner._new_operation("planner_to_worker", "planner-new", "new prompt HELLO-21")
        operation["worker_response_baseline_id"] = "w-old"
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_worker(operation)
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertEqual(operation["worker_response_baseline_id"], "w-prev")
        preserved = runner._read_pair_journal().get("preserved_worker_reports") or []
        self.assertEqual([row["message_id"] for row in preserved], ["w-prev"])
        # The previous report is baseline now: _worker_turn must not forward it.
        runner._worker_turn()
        self.assertEqual(adapters.sent_planner, [])
        # The genuine response to the new prompt is forwarded exactly once.
        adapters.worker_state = lambda session: {"busy": False, "latest": dict(w_new),
                                                 "latest_completed": dict(w_new)}
        runner._worker_turn()
        self.assertTrue(any("new report" in text for _url, text in adapters.sent_planner))

    def test_resume_queued_safe_path_is_planner_to_worker_only(self):
        adapters = FakeAdapters()
        # Crafted so the OLD direction-blind check would admit: the Planner
        # latest id equals the worker_to_planner source id.
        adapters.planner = {"id": "worker-report-1", "text": "anything",
                            "role": "assistant", "completed": True}
        runner = self.make(adapters)
        operation = runner._new_operation("worker_to_planner", "worker-report-1", "report HELLO-22")
        runner._begin_operation(operation)
        operation["stage"] = "waiting_for_planner_ready"
        runner._set_operation(operation, "waiting_for_planner_ready")
        runner.state["phase"] = "paused"
        result = runner.resume(reverify=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "reconciliation_required")

    def test_previous_report_without_initial_baseline_is_preserved(self):
        adapters = FakeAdapters()
        w_prev = {"id": "w-prev", "role": "assistant", "completed": True, "text": "previous report"}
        sequence = [
            {"busy": True, "progress_marker": 1, "latest_completed": None},
            {"busy": False, "progress_marker": 2, "latest_completed": w_prev},
        ]
        calls = {"n": 0}
        def scripted(session, cache_seconds=0.0):
            idx = min(calls["n"], len(sequence) - 1)
            calls["n"] += 1
            return sequence[idx]
        adapters.worker_state = scripted
        runner = self.make(adapters)
        runner.receipt_poll_interval = 0.01
        runner.worker_wait_timeout = 30.0
        self.assertIsNone(runner.state.get("last_worker_id"))
        operation = runner._new_operation("planner_to_worker", "planner-new", "new prompt HELLO-23")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_worker(operation)
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertEqual(operation["worker_response_baseline_id"], "w-prev")
        preserved = runner._read_pair_journal().get("preserved_worker_reports") or []
        self.assertEqual([row["message_id"] for row in preserved], ["w-prev"])
        self.assertIsNone(preserved[0]["previous_baseline_id"])
        runner._worker_turn()
        self.assertEqual(adapters.sent_planner, [])

    def test_already_forwarded_report_is_not_preserved_again(self):
        adapters = FakeAdapters()
        w_old = {"id": "w-old", "role": "assistant", "completed": True, "text": "old report"}
        w_prev = {"id": "w-prev", "role": "assistant", "completed": True, "text": "previous report"}
        sequence = [
            {"busy": True, "progress_marker": 1, "latest_completed": w_old},
            {"busy": False, "progress_marker": 2, "latest_completed": w_prev},
        ]
        calls = {"n": 0}
        def scripted(session, cache_seconds=0.0):
            idx = min(calls["n"], len(sequence) - 1)
            calls["n"] += 1
            return sequence[idx]
        adapters.worker_state = scripted
        runner = self.make(adapters)
        runner.receipt_poll_interval = 0.01
        runner.worker_wait_timeout = 30.0
        # w-prev was already forwarded as a completed worker_to_planner turn.
        runner.state["last_worker_id"] = "w-prev"
        runner.state["last_confirmed_turn"] = {"worker_id": "w-prev"}
        operation = runner._new_operation("planner_to_worker", "planner-new", "new prompt HELLO-24")
        operation["worker_response_baseline_id"] = "w-old"
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_worker(operation)
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertEqual(operation["worker_response_baseline_id"], "w-prev")
        self.assertFalse(runner._read_pair_journal().get("preserved_worker_reports"))

    def test_restore_refuses_missing_or_contradictory_submission_evidence(self):
        planner = {"id": "planner-ack", "role": "assistant", "completed": True,
                   "text": "restore HELLO-20"}
        worker_state = {"busy": False, "latest_completed": {"id": "w-old"}}
        for mutate in (
                lambda op: op.pop("submission_attempted", None),
                lambda op: op.update({"submission_attempted": True}),
                lambda op: op.update({"prompt_message_id": "msg_contradiction"}),
                lambda op: op.update({"accepted_message_id": "msg_contradiction"})):
            adapters = FakeAdapters()
            adapters.planner = {"id": "planner-ack", "text": "restore HELLO-20",
                                "role": "assistant", "completed": True,
                                "all_turns": [{"id": "planner-prev"}, {"id": "planner-ack"}]}
            first = self.make(adapters)
            first.state["last_planner_id"] = "planner-prev"
            first._record_operator_intent("running")
            self._prepared_planner_op(first)
            journal = first._read_pair_journal()
            live = dict(journal["uncertain"])
            mutate(live)
            journal["uncertain"] = live
            first._write_pair_journal(journal)
            self.assertFalse(first._provably_unsubmitted(live))
            second = self.make(adapters)
            self.assertTrue(second._restore_continuity(planner, worker_state))
            self.assertIsNone(second.state.get("pending"))
            self.assertIn("attempted", second.resume_unavailable_reason)
            # Each scenario rewrites the same journal; reset it for the next.
            journal = second._read_pair_journal()
            journal["uncertain"] = None
            journal.pop("worker_busy_stall_episode", None)
            second._write_pair_journal(journal)
            second.state["pending"] = None

    def test_restore_refuses_manual_redelivery_reset_records(self):
        planner = {"id": "planner-ack", "role": "assistant", "completed": True,
                   "text": "restore HELLO-20"}
        worker_state = {"busy": False, "latest_completed": {"id": "w-old"}}
        for mode in ("crash_after_reset", "failed_redelivery_marker"):
            with tempfile.TemporaryDirectory() as tmp:
                adapters = FakeAdapters()
                adapters.planner = {"id": "planner-ack", "text": "restore HELLO-20",
                                    "role": "assistant", "completed": True,
                                    "all_turns": [{"id": "planner-prev"}, {"id": "planner-ack"}]}
                first = RelayRunner(tmp, "https://chatgpt.com/c/planner", "ses_one", adapters,
                                    interval=.01, watermark=False)
                first.state["last_planner_id"] = "planner-prev"
                first._record_operator_intent("running")
                operation = first._new_operation("planner_to_worker", "planner-ack", "restore HELLO-20")
                operation["raw_payload_sha256"] = first._payload_fingerprint("restore HELLO-20")[0]
                first._begin_operation(operation)
                # A genuine earlier attempt reached the submit boundary.
                operation["prompt_message_id"] = "msg_prior_attempt"
                operation["submission_attempted"] = True
                operation["stage"] = "submitting"
                first._set_operation(operation, "submitting")
                # Manual redelivery reset (crash before any new submission,
                # or failure which stamps operator_redelivery_at).
                reset = dict(operation)
                for stale in ("prompt_message_id", "accepted_message_id"):
                    reset.pop(stale, None)
                reset["submission_attempted"] = False
                reset["destination_baseline_ids"] = None
                if mode == "crash_after_reset":
                    reset["stage"] = "preparing"
                else:
                    reset["stage"] = "prepared"
                    reset["operator_redelivery_at"] = time.time()
                journal = first._read_pair_journal()
                journal["uncertain"] = {k: v for k, v in reset.items() if k != "original_text"}
                first._write_pair_journal(journal)
                self.assertTrue(first._provably_unsubmitted(reset))
                self.assertFalse(first._is_original_prepared_planner_operation(reset))
                second = RelayRunner(tmp, "https://chatgpt.com/c/planner", "ses_one", adapters,
                                     interval=.01, watermark=False)
                second.state["pending"] = dict(reset)
                self.assertFalse(second._queued_safe_pending(second.state["pending"]))
                second.state["phase"] = "paused"
                refused = second.resume(reverify=False)
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["status"], "reconciliation_required")
                second.state["pending"] = None
                self.assertTrue(second._restore_continuity(planner, worker_state))
                self.assertIsNone(second.state.get("pending"))
                self.assertIn("attempted", second.resume_unavailable_reason)
                self.assertEqual(adapters.sent_worker, [])

    def _early_worker_operation(self, runner, text="early HELLO-10"):
        operation = runner._new_operation("planner_to_worker", "planner-early", text)
        operation["destination_baseline_ids"] = []
        operation["worker_response_baseline_id"] = "worker-old"
        runner._begin_operation(operation)
        return operation

    def test_early_acceptance_confirms_before_execution_completes(self):
        adapters = FakeAdapters(); adapters.early_accept = True
        runner = self.make(adapters)
        operation = self._early_worker_operation(runner)
        runner._submit_and_confirm_worker(operation)
        self.assertEqual(adapters.sent_worker, [("ses_one", "early HELLO-10")])
        self.assertTrue(adapters.worker_busy)  # execution started independently
        self.assertEqual(runner.state["expected_speaker"], "worker")
        self.assertEqual(runner.state["phase"], "waiting_for_worker")
        self.assertIsNone(runner.state["pending"])
        self.assertEqual(runner.state["last_confirmed_delivery"]["receipt"]["destination_message_id"],
                         operation["prompt_message_id"])
        # Executing: the relay waits for completion, never re-dispatches.
        runner._worker_turn()
        self.assertEqual(adapters.sent_worker, [("ses_one", "early HELLO-10")])

    def test_early_acceptance_completed_report_continues_the_cycle(self):
        adapters = FakeAdapters(); adapters.early_accept = True
        runner = self.make(adapters)
        operation = self._early_worker_operation(runner)
        runner._submit_and_confirm_worker(operation)
        adapters.worker_busy = False
        runner._worker_turn()
        self.assertEqual(adapters.sent_planner[0][1], "reply:early HELLO-10")

    def test_early_acceptance_accepted_but_idle_does_not_redispatch(self):
        adapters = FakeAdapters(); adapters.early_accept = True
        runner = self.make(adapters)
        operation = self._early_worker_operation(runner)
        runner._submit_and_confirm_worker(operation)
        adapters.worker_busy = False
        adapters.worker = {"id": "worker-old", "text": "old reply", "role": "assistant",
                           "completed": True}
        runner._worker_turn()
        self.assertEqual(adapters.sent_worker, [("ses_one", "early HELLO-10")])
        self.assertEqual(adapters.sent_planner, [])
        self.assertEqual(runner.state["phase"], "waiting_for_worker")
        # Idle acceptance uses the bounded wait/recovery path.
        self.assertIsNotNone(runner.worker_wait_started_at)
        runner.worker_wait_timeout = 0.01
        runner.worker_wait_started_at -= 1
        runner._worker_turn()
        self.assertTrue(runner.worker_recovery_attempted)

    def test_early_acceptance_unverifiable_message_times_out(self):
        adapters = FakeAdapters()
        def deliver(session, text, message_id=None):
            adapters.sent_worker.append((session, text))
            return {"accepted": True, "destination_message_id": "msg_missing"}
        adapters.deliver_worker = deliver
        runner = self.make(adapters)
        runner.receipt_timeout = 0.05
        runner.receipt_poll_interval = 0.01
        operation = self._early_worker_operation(runner)
        with self.assertRaisesRegex(RuntimeError, "not verifiable"):
            runner._submit_and_confirm_worker(operation)
        self.assertTrue(operation.get("submission_attempted"))
        uncertain = runner._read_pair_journal().get("uncertain")
        self.assertIsNotNone(uncertain)
        self.assertEqual(uncertain.get("accepted_message_id"), "msg_missing")
        self.assertTrue(str(uncertain.get("prompt_message_id")).startswith("msg_"))

    def test_early_acceptance_ambiguous_message_identity_is_rejected(self):
        adapters = FakeAdapters()
        def deliver(session, text, message_id=None):
            adapters.sent_worker.append((session, text))
            adapters.worker_messages.extend([
                {"id": "worker-user-9", "text": text, "role": "user"},
                {"id": "worker-user-9", "text": text, "role": "user"},
            ])
            return {"accepted": True, "destination_message_id": "worker-user-9"}
        adapters.deliver_worker = deliver
        runner = self.make(adapters)
        operation = self._early_worker_operation(runner)
        with self.assertRaisesRegex(RuntimeError, "share the accepted identity"):
            runner._submit_and_confirm_worker(operation)

    def test_early_acceptance_payload_mismatch_is_rejected(self):
        adapters = FakeAdapters()
        def deliver(session, text, message_id=None):
            adapters.sent_worker.append((session, text))
            adapters.worker_messages.append(
                {"id": "worker-user-8", "text": "different payload", "role": "user"})
            return {"accepted": True, "destination_message_id": "worker-user-8"}
        adapters.deliver_worker = deliver
        runner = self.make(adapters)
        operation = self._early_worker_operation(runner)
        with self.assertRaisesRegex(RuntimeError, "payload does not match"):
            runner._submit_and_confirm_worker(operation)

    def test_early_acceptance_restart_keeps_evidence_and_fences_resend(self):
        adapters = FakeAdapters(); adapters.early_accept = True
        runner = self.make(adapters)
        operation = self._early_worker_operation(runner)
        runner._submit_and_confirm_worker(operation)
        restarted = self.make(adapters)
        journal = restarted._read_pair_journal()
        self.assertEqual(journal["awaiting_worker"]["worker_receipt"]["destination_message_id"],
                         operation["prompt_message_id"])
        unsafe = restarted._unsafe_operation()
        self.assertIn("awaits report/reconciliation", unsafe.get("reason", ""))
        self.assertTrue(restarted.dispatched_planner_payloads)

    def test_operation_attribution_blocks_cross_worker_or_project_delivery(self):
        adapters = FakeAdapters()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.001, receipt_timeout=.2, watermark=False)
        runner.project_id = "proj-bot"
        runner.pair_id = "pair-dev"
        op = runner._new_operation("worker_to_planner", "worker-1", "report text")
        self.assertEqual(op["attribution"], {
            "project_id": "proj-bot",
            "pair_id": "pair-dev",
            "role": "worker",
            "worker_id": "ses_one",
        })
        runner._assert_operation_attribution(op)  # matches active binding
        runner.worker_session = "ses_other"
        with self.assertRaisesRegex(RuntimeError, "attribution mismatch on worker_id"):
            runner._submit_and_confirm_planner(op)
        runner.worker_session = "ses_one"
        runner.project_id = "proj-other"
        with self.assertRaisesRegex(RuntimeError, "attribution mismatch on project_id"):
            runner._submit_and_confirm_worker(op)
        self.assertEqual(adapters.sent_worker, [])

    def test_planner_readiness_caches_planner_observation_in_status(self):
        adapters = FakeAdapters()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.001, receipt_timeout=.2, watermark=False)
        self.assertIsNone(runner.status().get("planner_observation"))
        adapters.planner = {"id": "p1", "role": "assistant", "text": "working", "completed": False}
        runner._planner_readiness()
        obs = runner.status()["planner_observation"]
        self.assertEqual(obs["state"], "busy")
        self.assertTrue(obs["busy"])
        self.assertFalse(obs["ready"])
        self.assertIsNotNone(obs["observed_at"])
        adapters.planner = {"id": "p1", "role": "assistant", "text": "done", "completed": True}
        runner._planner_readiness()
        obs2 = runner.status()["planner_observation"]
        self.assertEqual(obs2["state"], "ready")
        self.assertFalse(obs2["busy"])
        self.assertTrue(obs2["ready"])

    def test_restart_archives_uncertain_delivery_evidence_and_starts_fresh(self):
        adapters = FakeAdapters(); adapters.planner = {"id": "user-old", "text": "old", "role": "user", "completed": True}
        runner = self.make(adapters); runner.start(); runner.stop()
        restarted = self.make(adapters); restarted.start()
        self.assertEqual(adapters.sent_worker, [])
        restarted.stop()
        adapters = FakeAdapters(); adapters.ambiguous_worker = True
        adapters.planner = {"id": "user-old", "text": "old", "role": "user", "completed": True}
        runner = self.make(adapters); runner.start()
        adapters.planner = {"id": "planner-uncertain", "text": "hello", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: runner.status()["unresolved"] is not None))
        self.assertEqual(runner.state["expected_speaker"], "planner")
        self.assertEqual(runner.state["last_planner_id"], "user-old")
        runner.stop()
        recovered = self.make(adapters)
        recovered.start()  # Fresh start; prior attempt archived; nothing re-dispatched.
        self.assertEqual(len(adapters.sent_worker), 1)
        self.assertFalse(recovered._read_pair_journal().get("uncertain"))
        recovered.stop()

    def test_controller_state_is_never_written_to_disk(self):
        runner = self.make(FakeAdapters())
        runner.state["unresolved"] = {"source_id": "transient"}
        runner._save()
        restarted = self.make(FakeAdapters())
        self.assertIsNone(restarted.state["unresolved"])
        self.assertEqual(list(__import__("pathlib").Path(self.tmp.name).glob("**/*.json")), [])

    def test_new_session_does_not_discard_in_memory_uncertainty(self):
        adapters = FakeAdapters()
        first = self.make(adapters)
        first.state["unresolved"] = {"direction": "worker_to_planner", "source_id": "legacy-source",
            "stage": "submitting", "text": "uncertain payload", "reason": "old receipt failure"}
        first.state["phase"] = "unresolved"
        first._save()
        first.start()  # Synthetic in-memory-only uncertainty does not block a fresh start.
        self.assertEqual(adapters.sent_planner, [])
        journal = first._read_pair_journal()
        archived = journal.get("superseded_uncertain") or []
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0]["source_id"], "legacy-source")
        first.stop()
        restarted = self.make(adapters)
        restarted.start()
        restarted.stop()
        self.assertEqual(adapters.sent_planner, [])

    def test_connection_switching_keeps_state_isolated_and_stop_is_graceful(self):
        first = FakeAdapters(); first.planner = {"id": "user-old", "text": "old", "role": "user", "completed": True}
        one = self.make(first, "ses_one"); one.start()
        self.assertTrue(one.stop()["ok"])
        second = FakeAdapters(); second.planner = {"id": "user-old", "text": "old", "role": "user", "completed": True}
        two = self.make(second, "ses_two"); two.start()
        self.assertEqual(first.sent_worker, []); self.assertEqual(second.sent_worker, [])
        self.assertIsNone(two.state["unresolved"])
        self.assertTrue(two.stop()["ok"])

    def test_only_one_runtime_loop_and_old_ambiguous_state_stays_with_original_pair(self):
        first_adapters = FakeAdapters(); first_adapters.planner = {"id": "user-old", "text": "old", "role": "user", "completed": True}
        one = self.make(first_adapters, "ses_original")
        one.start()
        two = self.make(FakeAdapters(), "ses_replacement")
        with self.assertRaisesRegex(RuntimeError, "already owns"):
            two.start()
        first_adapters.ambiguous_worker = True
        first_adapters.planner = {"id": "planner-risk", "text": "hold me", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: one.state["unresolved"] is not None))
        one.stop()
        self.assertEqual(one.state["unresolved"]["source_id"], "planner-risk")
        two.start()
        self.assertIsNone(two.status()["unresolved"])
        two.stop()

    def test_start_baselines_historical_planner_message_without_replay(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-latest", "text": "resume this", "role": "assistant", "completed": True}
        runner = self.make(adapters)
        runner.start()
        time.sleep(.05)
        self.assertEqual(adapters.sent_worker, [])
        adapters.planner = {"id": "planner-new", "text": "new message", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertEqual(adapters.sent_worker, [("ses_one", "new message")])
        runner.stop()

    def test_start_waits_for_active_worker_then_relays_its_response(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        adapters.planner = {"id": "planner-already-sent", "text": "job", "role": "assistant", "completed": True}
        runner = self.make(adapters)
        runner.start()
        self.assertEqual(runner.state["expected_speaker"], "worker")
        adapters.worker = {"id": "worker-finished", "text": "report", "role": "assistant", "completed": True}
        adapters.worker_busy = False
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
        self.assertEqual(adapters.sent_planner[0][1], "report")
        runner.stop()

    def test_start_waits_for_active_planner_then_relays_it(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-stream", "text": "partial", "role": "assistant", "completed": False,
                            "all_turns": [{"id": "planner-previous", "text": "old"}]}
        runner = self.make(adapters)
        runner.start()
        self.assertEqual(adapters.sent_worker, [])
        adapters.planner = {"id": "planner-stream", "text": "complete job", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertEqual(adapters.sent_worker[0][1], "complete job")
        runner.stop()

    def test_idle_restart_preserves_watermark_without_replaying_same_planner_message(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        adapters.planner = {"id": "old", "text": "history", "role": "user", "completed": True}
        first = self.make(adapters); first.start()
        adapters.planner = {"id": "planner-once", "text": "one delivery", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 1))
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
        first.stop()
        restarted = self.make(adapters); restarted.start()
        time.sleep(.05)
        self.assertEqual(adapters.sent_worker, [("ses_one", "one delivery")])
        restarted.stop()

    def test_start_refuses_to_guess_when_both_sides_are_active(self):
        adapters = FakeAdapters(); adapters.worker_busy = True
        adapters.planner = {"id": "planner-stream", "text": "partial", "role": "assistant", "completed": False}
        runner = self.make(adapters)
        with self.assertRaisesRegex(RuntimeError, "both active"):
            runner.start()
        self.assertFalse(runner.running)
        self.assertEqual(adapters.sent_worker, [])
        self.assertEqual(adapters.sent_planner, [])

    def test_resume_preexisting_whole_reply_is_baselined_not_resent(self):
        """Whole-reply mode treats a preexisting completed reply like any other
        prompt: it is already dispatched evidence and must not be re-sent on
        (re)start."""
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-promptless-reply", "text": "Review complete, 05G verdict.",
                            "role": "assistant", "completed": True, "writing_blocks": []}
        runner = self.make(adapters, prompt_scan_window=0)
        runner.start()
        time.sleep(.1)
        self.assertEqual(adapters.sent_planner, [])
        self.assertEqual(adapters.sent_worker, [])
        self.assertEqual(runner.state["last_planner_id"], "planner-promptless-reply")
        runner.stop()

    def test_resume_reply_with_block_stays_bound_never_resent(self):
        """A preexisting prompt at (re)start is already dispatched evidence —
        it must not be short-circuited to the Worker just because it went unseen."""
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-with-block", "text": "prompt inside",
                            "role": "assistant", "completed": True,
                            "writing_blocks": ["dispatched Worker prompt body"]}
        runner = self.make(adapters, prompt_scan_window=0)
        runner.start()
        self.assertFalse(self.wait_for(lambda: len(adapters.sent_worker) >= 1, timeout=1))
        self.assertEqual(adapters.sent_worker, [])
        runner.stop()

    def test_idle_start_waits_indefinitely_without_nagging_planner(self):
        adapters = FakeAdapters()
        adapters.planner = {"id": "user-old", "text": "old", "role": "user", "completed": True}
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.005, planner_wait_timeout=.05)
        runner.start()
        time.sleep(.2)   # many planner_wait_timeout windows would elapse
        timeouts = [row for row in runner.state["activity"] if row["kind"] == "timeout"]
        self.assertEqual(timeouts, [])
        self.assertEqual(adapters.sent_planner, [])   # no unsolicited nudge
        self.assertEqual(runner.state["phase"], "waiting_for_planner")
        self.assertIsNone(runner.state["unresolved"])
        runner.stop()

    def test_start_kickoff_asks_planner_once_and_preserves_watermark(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = RelayRunner(self.tmp.name,
                             "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/conv",
                             "ses_one", adapters, interval=.01, watermark=False)
        runner.start(kickoff=True)
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
        sent = adapters.sent_planner[0][1]
        self.assertIn("Let's start working for bot", sent)
        self.assertIn("prompt please", sent)
        self.assertTrue(self.wait_for(lambda: runner.state["pending"] is None, timeout=5))
        self.assertEqual(runner.state["last_planner_id"], "planner-old")
        self.assertEqual(adapters.sent_worker, [])
        runner.stop()

    def test_start_kickoff_override_and_steps_visible(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = RelayRunner(self.tmp.name,
                             "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/conv",
                             "ses_one", adapters, interval=.01, watermark=False)
        runner.start(kickoff=True, kickoff_prompt="Custom kickoff hello")
        try:
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
            self.assertIn("Custom kickoff hello", adapters.sent_planner[0][1])
            self.assertTrue(self.wait_for(lambda: runner.state["pending"] is None, timeout=5))
            steps = {s["id"]: s["state"] for s in runner.status()["start_steps"]}
            self.assertEqual(steps["preflight"], "done")
            self.assertEqual(steps["planner_tab"], "done")
            self.assertEqual(steps["verify"], "done")
            self.assertEqual(steps["baselines"], "done")
            self.assertEqual(steps["kickoff"], "done")
            self.assertEqual(steps["loop"], "done")
            self.assertIn("Let's start working for bot", runner.status()["kickoff_default_prompt"])
        finally:
            runner.stop()

    def test_start_kickoff_text_is_slot_aware(self):
        url = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/conv"
        adapters = FakeAdapters()

        def kickoff(slot):
            runner = RelayRunner(self.tmp.name, url, "ses_one", adapters,
                                 interval=.01, watermark=False, slot=slot)
            return runner._startup_kickoff_text()

        development = kickoff("development")
        self.assertIn("This slot is Development", development)
        self.assertIn("Let's start working for bot", development)
        misc = kickoff("misc")
        self.assertIn("This slot is Misc works", misc)
        self.assertIn("misc scope", misc)
        reviewer = kickoff("reviewer")
        self.assertIn("This slot is Reviewer", reviewer)
        self.assertIn("review, verify, and test", reviewer)
        # No slot (standalone legacy runners) keeps the generic kickoff.
        generic = kickoff(None)
        self.assertNotIn("This slot is", generic)
        self.assertIn("Let's start working for bot", generic)

    def test_start_consumes_prompt_generating_at_fast_probe_even_if_extract_sees_completed(self):
        # Regression: extracts stability-poll, so a reply generating at Start
        # can complete during admission and look preexisting (baselined +
        # kickoff) unless the fast streaming probe captured it first.
        adapters = FakeAdapters()
        adapters.planner = {"id": "planner-inflight", "text": "in-flight prompt",
                            "role": "assistant", "completed": True,
                            "writing_blocks": ["in-flight prompt"],
                            "all_turns": [{"id": "planner-prev"}, {"id": "planner-inflight"}]}
        checks = {"n": 0}
        def readiness(url, expected_text=None):
            checks["n"] += 1
            if checks["n"] == 1:
                return {"ready": False, "busy": True, "streaming": True,
                        "latest_message_is_assistant": True}
            return {"ready": True, "busy": False, "streaming": False,
                    "latest_message_is_assistant": True}
        adapters.planner_readiness = readiness
        runner = self.make(adapters)
        runner.start(kickoff=True)
        try:
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) >= 1))
            self.assertEqual(adapters.sent_worker[0], ("ses_one", "in-flight prompt"))
            self.assertFalse(any("Let's start working for bot" in text
                                 for _, text in adapters.sent_planner))
        finally:
            runner.stop()

    def test_start_refuses_when_fast_probe_streaming_and_worker_busy(self):
        adapters = FakeAdapters()
        adapters.worker_busy = True
        adapters.planner_readiness = lambda url, expected_text=None: {
            "ready": False, "busy": True, "streaming": True,
            "latest_message_is_assistant": True}
        runner = self.make(adapters)
        with self.assertRaisesRegex(RuntimeError, "both active"):
            runner.start(kickoff=True)
        self.assertFalse(runner.running)
        self.assertEqual(adapters.sent_worker, [])

    def test_kickoff_is_deferred_when_worker_becomes_busy_after_admission(self):
        # Admission checked once; the Worker can start a turn before the
        # kickoff is actually sent. Re-check at send time and continue the
        # running Worker turn instead of asking the Planner for more work.
        adapters = FakeAdapters(); adapters.worker_busy = True
        runner = self.make(adapters)
        runner.state["expected_speaker"] = "planner"
        runner.state["phase"] = "waiting_for_planner"
        self.assertTrue(runner._defer_kickoff_for_busy_worker())
        self.assertEqual(runner.state["expected_speaker"], "worker")
        self.assertEqual(runner.state["phase"], "waiting_for_worker")
        self.assertEqual(runner.state["worker_response_baseline_id"], adapters.worker["id"])
        self.assertEqual(adapters.sent_planner, [])

    def test_kickoff_proceeds_when_worker_is_idle_at_send_time(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        self.assertFalse(runner._defer_kickoff_for_busy_worker())

    def test_start_probe_failure_falls_back_to_extract_decision(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        checks = {"n": 0}
        def broken_first(url, expected_text=None):
            checks["n"] += 1
            if checks["n"] == 1:
                raise RuntimeError("readiness unavailable")
            return {"ready": True, "busy": False, "streaming": False,
                    "latest_message_is_assistant": True}
        adapters.planner_readiness = broken_first
        runner = self.make(adapters)
        runner.start(kickoff=True)
        try:
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
            self.assertIn("Let's start working for", adapters.sent_planner[0][1])
            self.assertEqual(adapters.sent_worker, [])
        finally:
            runner.stop()

    def _journal_with_uncertain(self, runner, text):
        journal = runner._read_pair_journal()
        journal["uncertain"] = {"operation_id": "op-old-stale", "direction": "worker_to_planner",
                                "source_id": "worker-old", "text": text,
                                "payload_sha256": hashlib.sha256(text.encode("utf8")).hexdigest(),
                                "planner_url": runner.planner_url,
                                "worker_session": runner.worker_session}
        runner._write_pair_journal(journal)

    def test_deferred_log_is_rate_limited_per_reason(self):
        runner = self.make(FakeAdapters())
        op = {"operation_id": "op-deferred"}
        runner._note_deferred(op, "send disabled")
        runner._note_deferred(op, "send disabled")
        runner._note_deferred(op, "composer changed")
        messages = [row["message"] for row in runner.state["activity"]]
        self.assertEqual(sum("Submission deferred" in m for m in messages), 2)
        runner._deferred_log = (runner._deferred_log[0], time.monotonic() - 61)
        runner._note_deferred(op, "composer changed")
        messages = [row["message"] for row in runner.state["activity"]]
        self.assertEqual(sum("Submission deferred" in m for m in messages), 3)

    def test_attributed_stale_draft_cleared_once(self):
        old = "[Relay abc 2026-12-13T00:00:00Z] stale worker report payload"
        adapters = FakeAdapters()
        runner = self.make(adapters)
        self._journal_with_uncertain(runner, old)
        adapters.read_planner_draft = lambda url: old
        cleared = []
        adapters.clear_planner_draft = lambda url, sha: cleared.append((url, sha)) or True
        op = runner._new_operation("worker_to_planner", "worker-new", "fresh report")
        attempted = set()
        self.assertTrue(runner._try_clear_attributed_stale_draft(op, attempted))
        self.assertEqual(len(cleared), 1)
        self.assertEqual(len(cleared[0][1]), 64)
        self.assertFalse(runner._try_clear_attributed_stale_draft(op, attempted))
        self.assertEqual(len(cleared), 1)

    def test_unattributed_and_prefix_drafts_preserved(self):
        old = "[Relay abc 2026-12-13T00:00:00Z] stale worker report payload"
        for draft in ("Owner private words entirely.", old + " owner added more"):
            adapters = FakeAdapters()
            runner = self.make(adapters)
            self._journal_with_uncertain(runner, old)
            adapters.read_planner_draft = lambda url, d=draft: d
            cleared = []
            adapters.clear_planner_draft = lambda url, sha: cleared.append(sha) or True
            op = runner._new_operation("worker_to_planner", "worker-new", "fresh report")
            self.assertFalse(runner._try_clear_attributed_stale_draft(op, set()))
            self.assertEqual(cleared, [])

    def test_uncertain_draft_with_delivery_bubble_preserved(self):
        old = "[Relay abc 2026-12-13T00:00:00Z] stale worker report payload"
        adapters = FakeAdapters()
        runner = self.make(adapters)
        self._journal_with_uncertain(runner, old)
        adapters.read_planner_draft = lambda url: old
        adapters.planner_messages = [{"id": "m-old", "text": old, "role": "user"}]
        cleared = []
        adapters.clear_planner_draft = lambda url, sha: cleared.append(sha) or True
        op = runner._new_operation("worker_to_planner", "worker-new", "fresh report")
        self.assertFalse(runner._try_clear_attributed_stale_draft(op, set()))
        self.assertEqual(cleared, [])

    def test_stale_draft_requires_retained_evidence_integrity(self):
        old = "[Relay abc 2026-12-13T00:00:00Z] stale worker report payload"
        for tamper in ("missing_sha", "corrupt_sha", "wrong_direction", "wrong_pair"):
            adapters = FakeAdapters()
            runner = self.make(adapters)
            self._journal_with_uncertain(runner, old)
            journal = runner._read_pair_journal()
            entry = journal["uncertain"]
            if tamper == "missing_sha":
                entry.pop("payload_sha256", None)
            elif tamper == "corrupt_sha":
                entry["payload_sha256"] = "0" * 64
            elif tamper == "wrong_direction":
                entry["direction"] = "planner_to_worker"
            else:
                entry["planner_url"] = "https://chatgpt.com/c/someone-else"
            runner._write_pair_journal(journal)
            adapters.read_planner_draft = lambda url: old
            cleared = []
            adapters.clear_planner_draft = lambda url, sha: cleared.append(sha) or True
            op = runner._new_operation("worker_to_planner", "worker-new", "fresh report")
            self.assertFalse(runner._try_clear_attributed_stale_draft(op, set()), tamper)
            self.assertEqual(cleared, [], tamper)

    def test_status_reports_phase_since_and_elapsed(self):
        runner = self.make(FakeAdapters())
        runner.state["phase"] = "waiting_for_planner"
        first = runner.status()
        self.assertEqual(first["phase"], "waiting_for_planner")
        self.assertIsNotNone(first["phase_since"])
        self.assertGreaterEqual(first["phase_elapsed_seconds"], 0)
        since = first["phase_since"]
        runner.state["phase"] = "waiting_for_worker"
        second = runner.status()
        self.assertEqual(second["phase"], "waiting_for_worker")
        self.assertGreaterEqual(second["phase_since"], since)
        self.assertLess(second["phase_elapsed_seconds"], 5)

    def test_engine_start_default_sends_no_kickoff(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start()
        time.sleep(.1)
        self.assertEqual(adapters.sent_planner, [])
        steps = {s["id"]: s for s in runner.status()["start_steps"]}
        self.assertEqual(steps["kickoff"]["state"], "skipped")
        self.assertIn("disabled for this start", steps["kickoff"]["detail"])
        runner.stop()

    def test_start_heals_via_preflight_and_logs_actions(self):
        adapters = FakeAdapters()
        calls = []

        def preflight(url, session):
            calls.append((url, session))
            return ["Dedicated browser (127.0.0.1:9223) was not running; launched via launchd",
                    "Planner tab open; conversation identity and authentication verified"]

        adapters.preflight = preflight
        runner = self.make(adapters)
        runner.start(heal=True)
        try:
            self.assertEqual(len(calls), 1)
            self.assertTrue(runner.running)
            kinds = [row["kind"] for row in runner.state["activity"]]
            self.assertIn("preflight", kinds)
        finally:
            runner.stop()

    def test_preflight_failure_aborts_start_cleanly(self):
        adapters = FakeAdapters()

        def preflight(url, session):
            raise RuntimeError("Dedicated browser could not be launched via launchd: boot failed")

        adapters.preflight = preflight
        runner = self.make(adapters)
        with self.assertRaisesRegex(RuntimeError, "could not be launched"):
            runner.start(heal=True, kickoff=True)
        self.assertFalse(runner.running)
        self.assertIsNone(runner._lock_fd)
        self.assertIsNone(runner.thread)
        self.assertEqual(adapters.sent_worker, [])
        self.assertEqual(adapters.sent_planner, [])

    def test_default_start_does_not_heal(self):
        adapters = FakeAdapters()
        adapters.preflight = lambda *_a: (_ for _ in ()).throw(
            AssertionError("preflight must not run without heal=True"))
        runner = self.make(adapters)
        runner.start()   # engine default: auto-resume path stays silent
        self.assertTrue(runner.running)
        runner.stop()

    def test_delivery_fence_wins_over_heal(self):
        adapters = FakeAdapters(); adapters.ambiguous_worker = True
        adapters.planner = {"id": "user-old", "text": "old", "role": "user", "completed": True}
        runner = self.make(adapters); runner.start()
        adapters.planner = {"id": "planner-uncertain", "text": "hello",
                            "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: runner.status()["unresolved"] is not None))
        runner.stop()
        called = []
        adapters.preflight = lambda *_a: called.append(_a) or []
        restarted = self.make(adapters)
        restarted.start(heal=True)  # Fresh start runs pre-flight even with a prior unconfirmed delivery.
        self.assertTrue(called)
        restarted.stop()

    def test_project_name_from_url(self):
        self.assertEqual(RelayRunner._project_name_from_url(
            "https://chatgpt.com/g/g-p-0123456789abcdef-my-project/c/conv"), "my project")
        self.assertEqual(RelayRunner._project_name_from_url("https://chatgpt.com/c/conv"),
                         "this project")

    def test_worker_delivery_has_no_arbitrary_execution_timeout(self):
        calls = []
        options = []
        def fake_process(command, **kwargs):
            calls.append(command)
            options.append(kwargs)
            return SimpleNamespace(returncode=0, stdout='{}', stderr='')
        adapter = LiveAdapters(self.tmp.name, runner=fake_process, worker_delivery="cli")
        receipt = adapter.deliver_worker("ses_selected", "Worker response payload")
        self.assertTrue(receipt["confirmed"])
        self.assertEqual(receipt["provenance"], "opencode.run.completed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-1], "Worker response payload")
        self.assertNotIn("timeout", options[0])

    def test_worker_failure_classification_uses_provider_evidence(self):
        result = SimpleNamespace(
            returncode=1,
            stdout='{"type":"error","error":{"type":"provider.quota","message":"usage limit reached"}}',
            stderr="",
        )
        incident = LiveAdapters._classify_worker_failure(result)
        self.assertEqual(incident["classification"], "provider_quota")
        self.assertIn("quota", incident["summary"])

    def test_worker_failure_classification_does_not_infer_from_exit_130(self):
        result = SimpleNamespace(returncode=130, stdout="", stderr="")
        incident = LiveAdapters._classify_worker_failure(result)
        self.assertEqual(incident["classification"], "unknown_worker_failure")
        self.assertIn("cause is unknown", incident["summary"])

    def test_worker_delivery_failure_does_not_read_relay_state_from_adapter(self):
        def fake_process(*_args, **_kwargs):
            return SimpleNamespace(returncode=130, stdout="", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process, worker_delivery="cli")
        with self.assertRaisesRegex(RuntimeError, "Incident: unknown_worker_failure"):
            adapter.deliver_worker("ses_selected", "Worker response payload")

    @staticmethod
    def _prompt_response(session, message_id, text, **overrides):
        data = {"id": message_id, "sessionID": session, "time": {"created": 1},
                "type": "user", "payload": {"text": text}, "delivery": "queue"}
        data.update(overrides)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": data}), stderr="")

    def test_worker_prompt_message_id_is_deterministic_and_session_scoped(self):
        runner = self.make(FakeAdapters())
        operation = runner._new_operation("planner_to_worker", "planner-id", "payload")
        first = runner._worker_prompt_message_id(operation)
        self.assertEqual(first, runner._worker_prompt_message_id(dict(operation)))
        self.assertTrue(first.startswith("msg_"))
        changed = dict(operation); changed["payload_sha256"] = "0" * 64
        self.assertNotEqual(first, runner._worker_prompt_message_id(changed))
        other = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_two",
                            FakeAdapters(), watermark=False)
        self.assertNotEqual(first, other._worker_prompt_message_id(operation))

    def test_worker_prompt_http_submits_queued_deterministic_message(self):
        calls = []
        def fake_process(command, **kwargs):
            calls.append(command)
            return self._prompt_response("ses_selected", "msg_abc", "Worker response payload")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        receipt = adapter.deliver_worker("ses_selected", "Worker response payload",
                                         message_id="msg_abc")
        self.assertEqual(receipt, {"accepted": True, "destination_message_id": "msg_abc",
                                   "provenance": "opencode.session.prompt"})
        self.assertEqual(len(calls), 1)
        command = calls[0]
        self.assertEqual(command[1:4], ["api", "session.prompt", "--param"])
        self.assertIn("sessionID=ses_selected", command)
        payload = json.loads(command[command.index("--data") + 1])
        self.assertEqual(payload, {"id": "msg_abc", "text": "Worker response payload",
                                   "resume": True, "delivery": "queue"})
        self.assertNotIn("run", command)

    def test_worker_prompt_http_requires_message_id(self):
        adapter = LiveAdapters(self.tmp.name, runner=lambda *_a, **_k: None)
        with self.assertRaisesRegex(RuntimeError, "deterministic message id"):
            adapter.deliver_worker("ses_selected", "payload")

    def test_worker_prompt_http_rejects_identity_and_payload_mismatches(self):
        cases = [
            ({"sessionID": "ses_other"}, "session identity"),
            ({"id": "msg_other"}, "message identity"),
            ({"type": "assistant"}, "user message type"),
            ({"delivery": "steer"}, "queue delivery mode"),
            ({"payload": {"text": "different"}}, "payload text"),
        ]
        for overrides, label in cases:
            def fake_process(command, _overrides=overrides, **kwargs):
                return self._prompt_response("ses_selected", "msg_abc",
                                             "payload", **_overrides)
            adapter = LiveAdapters(self.tmp.name, runner=fake_process)
            with self.subTest(label=label), self.assertRaisesRegex(RuntimeError, label):
                adapter.deliver_worker("ses_selected", "payload", message_id="msg_abc")

    def test_worker_prompt_http_failure_never_falls_back_to_cli(self):
        calls = []
        def fake_process(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=1, stdout="",
                                   stderr='{"_tag":"ConflictError","message":"id already used"}')
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        with self.assertRaisesRegex(RuntimeError, "worker_prompt_http"):
            adapter.deliver_worker("ses_selected", "payload", message_id="msg_abc")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("run", calls[0])

    def test_worker_prompt_http_timeout_is_uncertain_and_not_retried(self):
        calls = []
        def fake_process(command, **kwargs):
            calls.append(command)
            raise subprocess.TimeoutExpired(command, 60)
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        with self.assertRaisesRegex(RuntimeError, "timed out after 60s; delivery is uncertain"):
            adapter.deliver_worker("ses_selected", "payload", message_id="msg_abc")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("run", calls[0])

    def test_worker_prompt_http_duplicate_id_reuses_same_identity(self):
        calls = []
        def fake_process(command, **kwargs):
            calls.append(command)
            return self._prompt_response("ses_selected", "msg_same", "same payload")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        first = adapter.deliver_worker("ses_selected", "same payload", message_id="msg_same")
        second = adapter.deliver_worker("ses_selected", "same payload", message_id="msg_same")
        self.assertEqual(first["destination_message_id"], second["destination_message_id"])
        payloads = [json.loads(command[command.index("--data") + 1]) for command in calls]
        self.assertEqual([row["id"] for row in payloads], ["msg_same", "msg_same"])

    def test_worker_delivery_mode_is_validated_and_cli_is_explicit(self):
        with self.assertRaisesRegex(ValueError, "worker_delivery"):
            LiveAdapters(self.tmp.name, worker_delivery="unknown")
        calls = []
        def fake_process(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout='{}', stderr='')
        adapter = LiveAdapters(self.tmp.name, runner=fake_process, worker_delivery="cli")
        adapter.deliver_worker("ses_selected", "payload")
        self.assertEqual(calls[0][1], "run")

    def test_worker_failure_classification_ignores_quota_discussion_in_worker_output(self):
        result = SimpleNamespace(
            returncode=1,
            stdout='{"type":"text","part":{"type":"text","text":"The report discusses quota limits."}}',
            stderr="",
        )
        incident = LiveAdapters._classify_worker_failure(result)
        self.assertEqual(incident["classification"], "unknown_worker_failure")

    def test_worker_failure_classification_reports_real_signal_when_available(self):
        result = SimpleNamespace(returncode=-15, stdout="", stderr="")
        incident = LiveAdapters._classify_worker_failure(result)
        self.assertEqual(incident["classification"], "subprocess_signal")
        self.assertIn("SIGTERM", incident["summary"])

    def test_worker_failure_classification_reports_transport_loss(self):
        result = SimpleNamespace(
            returncode=1, stderr="",
            stdout=json.dumps({"type": "error", "error": {"type": "unknown",
                "message": "Transport: The socket connection was closed unexpectedly."}}),
        )
        incident = LiveAdapters._classify_worker_failure(result)
        self.assertEqual(incident["classification"], "worker_transport_lost")
        self.assertIn("may still be running", incident["summary"])

    def test_status_survives_unreadable_pair_journal(self):
        runner = self.make(FakeAdapters())
        runner._pair_journal_path().write_text(json.dumps(
            {"planner_url": "https://chatgpt.com/c/other", "worker_session": "ses_other"}))
        value = runner.status()
        self.assertIsNotNone(value["unresolved"])
        self.assertIn("Pair journal unreadable", value["unresolved"]["reason"])

    def test_master_accepts_rich_response_with_explicit_result(self):
        result = SimpleNamespace(returncode=0, stderr="", stdout="\n".join([
            json.dumps({"type": "text", "sessionID": "ses_master",
                        "part": {"type": "text", "text": "Worker was continued and verified.\n"}}),
            json.dumps({"type": "text", "sessionID": "ses_master",
                        "part": {"type": "text", "text": "RESULT: RESOLVED"}}),
        ]))
        runner = self.make(FakeAdapters(), master_worker_session="ses_master")
        self.assertEqual(runner._master_decision(result), "RESOLVED")

    def test_singleflight_collapses_concurrent_calls_to_one(self):
        adapter = LiveAdapters(self.tmp.name, runner=lambda *_a, **_k: None)
        calls = []
        release = threading.Event()

        def fn():
            calls.append(1)
            release.wait(2)
            return {"value": len(calls)}

        results = []

        def worker():
            results.append(adapter._singleflight("k", 0.0, fn))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads: t.start()
        time.sleep(0.05)   # let followers pile up behind the leader
        release.set()
        for t in threads: t.join(5)
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["value"] for r in results], [1] * 6)

    def test_singleflight_errors_propagate_and_are_not_cached(self):
        adapter = LiveAdapters(self.tmp.name, runner=lambda *_a, **_k: None)
        attempts = []

        def fn():
            attempts.append(1)
            raise RuntimeError("boom")

        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                adapter._singleflight("k", 10.0, fn)
        self.assertEqual(len(attempts), 2)

    def test_singleflight_ttl_serves_fresh_result_without_recomputing(self):
        adapter = LiveAdapters(self.tmp.name, runner=lambda *_a, **_k: None)
        calls = []

        def fn():
            calls.append(1)
            return {"n": len(calls)}

        self.assertEqual(adapter._singleflight("k", 60.0, fn)["n"], 1)
        self.assertEqual(adapter._singleflight("k", 60.0, fn)["n"], 1)
        self.assertEqual(len(calls), 1)

    def test_worker_busy_uses_session_metadata_and_paged_assistant_window(self):
        calls = []
        updated = 10
        busy = 7
        idle = 8
        exported = {"messages": [{"type": "assistant", "info": {"id": "m1", "role": "assistant",
                    "time": {"completed": 7}}, "parts": [{"type": "text", "text": "done"}]}]}
        def fake_process(command, **kwargs):
            calls.append(command[1:3])
            if command[1] == "api":
                path = next((str(a) for a in command if str(a).startswith("/api/session/")), "")
                if path.startswith("/api/session/ses_x/message"):
                    return SimpleNamespace(returncode=0, stdout=json.dumps({"data": [
                        {"id": "m1", "type": "assistant", "time": {"completed": 7},
                         "content": [{"type": "text", "text": "done"}]}]}), stderr="")
                return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"id": "ses_x", "time": {
                    "updated": updated, "busy": busy, "idle": idle}}}), stderr="")
            kwargs["stdout"].write(json.dumps(exported))
            return SimpleNamespace(returncode=0, stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        state = adapter.worker_state("ses_x")
        self.assertFalse(state["busy"])
        self.assertEqual(state["latest"]["id"], "m1")
        adapter.worker_state("ses_x")
        self.assertNotIn(["session", "export"], calls)
        busy = 12
        self.assertTrue(adapter.worker_state("ses_x")["busy"])
        self.assertNotIn(["session", "export"], calls)

    def _worker_state_adapter(self, timing, paged):
        def fake_process(command, **kwargs):
            if command[1] == "api":
                path = next((str(a) for a in command if str(a).startswith("/api/session/")), "")
                if path.startswith("/api/session/ses_x/message"):
                    return SimpleNamespace(returncode=0, stdout=json.dumps({"data": paged}), stderr="")
                return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"id": "ses_x", "time": timing}}), stderr="")
            kwargs["stdout"].write(json.dumps({"messages": []}))
            return SimpleNamespace(returncode=0, stderr="")
        return LiveAdapters(self.tmp.name, runner=fake_process)

    def test_worker_state_keeps_busy_stamp_newer_than_terminal_assistant(self):
        # A new turn can start before the paged assistant window exposes its
        # first message. The older terminal message must not clear the newer
        # busy stamp: that sent a fresh-start kickoff into a busy Worker.
        adapter = self._worker_state_adapter(
            {"updated": 30, "busy": 25, "idle": 8},
            [{"id": "m1", "type": "assistant", "time": {"created": 5, "completed": 7},
              "finish": "stop", "content": [{"type": "text", "text": "done"}]}])
        self.assertTrue(adapter.worker_state("ses_x")["busy"])

    def test_worker_state_stale_busy_after_aborted_turn_is_not_busy(self):
        # Regression (live 2026-12-15): an aborted Worker turn left
        # busy>idle stamped forever, so a fresh run mistook an idle Worker
        # for a running turn and never sent its Planner kickoff. A terminal
        # error step is ground truth that the old turn is over.
        adapter = self._worker_state_adapter(
            {"updated": 13, "busy": 12, "idle": 8},
            [{"id": "m2", "type": "assistant", "time": {"created": 20, "completed": 21},
              "finish": "error", "error": {"type": "aborted", "message": "Step interrupted"},
              "content": []},
             {"id": "m1", "type": "assistant", "time": {"created": 6, "completed": 7},
              "finish": "stop", "content": [{"type": "text", "text": "done"}]}])
        state = adapter.worker_state("ses_x")
        self.assertFalse(state["busy"])
        self.assertEqual(state["latest"]["id"], "m1")
        self.assertEqual(state["latest_completed"]["id"], "m1")

    def test_worker_state_streaming_newest_assistant_is_busy_despite_idle_timing(self):
        adapter = self._worker_state_adapter(
            {"updated": 10, "busy": 7, "idle": 8},
            [{"id": "m2", "type": "assistant", "time": {"created": 20},
              "content": [{"type": "text", "text": "partial"}]}])
        state = adapter.worker_state("ses_x")
        self.assertTrue(state["busy"])
        self.assertIsNone(state["latest"])

    def test_worker_state_falls_back_to_full_export_when_paged_read_fails(self):
        calls = []
        exported = {"messages": [{"type": "assistant", "info": {"id": "m1", "role": "assistant",
                    "time": {"completed": 7}}, "parts": [{"type": "text", "text": "done"}]}]}
        def fake_process(command, **kwargs):
            calls.append(command[1:3])
            if command[1] == "api":
                path = next((str(a) for a in command if str(a).startswith("/api/session/")), "")
                if path.startswith("/api/session/ses_x/message"):
                    return SimpleNamespace(returncode=1, stdout="", stderr="boom")
                return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"id": "ses_x", "time": {
                    "updated": 10, "busy": 7, "idle": 8}}}), stderr="")
            kwargs["stdout"].write(json.dumps(exported))
            return SimpleNamespace(returncode=0, stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        state = adapter.worker_state("ses_x")
        self.assertEqual(state["latest"]["id"], "m1")
        self.assertIn(["session", "export"], calls)

    def test_worker_state_recovers_truncated_piped_read_via_file_capture(self):
        # Live OdareHub 2026-12-28: the opencode CLI truncates piped stdout
        # (~384KiB), corrupting a content-heavy session's paged JSON with
        # rc=0. Strict parsing + file retry must still find the report,
        # without falling back to the full export.
        calls = []
        paged = [{"id": "m1", "type": "assistant", "time": {"created": 5, "completed": 7},
                  "finish": "stop", "content": [{"type": "text", "text": "done"}]}]
        def fake_process(command, **kwargs):
            calls.append(command[1:3])
            if command[1] == "api":
                path = next((str(a) for a in command if str(a).startswith("/api/session/")), "")
                if path.startswith("/api/session/ses_x/message"):
                    if hasattr(kwargs.get("stdout"), "write"):
                        kwargs["stdout"].write(json.dumps({"data": paged}))
                        return SimpleNamespace(returncode=0, stderr="")
                    return SimpleNamespace(
                        returncode=0, stderr="",
                        stdout='{"data":[{"id":"m1","content":[{"type":"text","text":"truncated')
                return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"id": "ses_x", "time": {
                    "updated": 10, "busy": 7, "idle": 8}}}), stderr="")
            kwargs["stdout"].write(json.dumps({"messages": []}))
            return SimpleNamespace(returncode=0, stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        state = adapter.worker_state("ses_x")
        self.assertEqual(state["latest"]["id"], "m1")
        self.assertIn("file capture", state["read_error"])
        self.assertNotIn(["session", "export"], calls)

    def test_worker_state_unparseable_paged_reads_fall_back_to_export_with_read_error(self):
        calls = []
        exported = {"messages": [{"type": "assistant", "info": {"id": "m1", "role": "assistant",
                    "time": {"completed": 7}}, "parts": [{"type": "text", "text": "done"}]}]}
        def fake_process(command, **kwargs):
            calls.append(command[1:3])
            if command[1] == "api":
                path = next((str(a) for a in command if str(a).startswith("/api/session/")), "")
                if path.startswith("/api/session/ses_x/message"):
                    if hasattr(kwargs.get("stdout"), "write"):
                        kwargs["stdout"].write("not json at all")
                        return SimpleNamespace(returncode=0, stderr="")
                    return SimpleNamespace(returncode=0, stderr="", stdout='{"data":[{"id":')
                return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"id": "ses_x", "time": {
                    "updated": 10, "busy": 7, "idle": 8}}}), stderr="")
            kwargs["stdout"].write(json.dumps(exported))
            return SimpleNamespace(returncode=0, stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        state = adapter.worker_state("ses_x")
        self.assertEqual(state["latest"]["id"], "m1")
        self.assertIn("export fallback", state["read_error"])
        self.assertIn(["session", "export"], calls)

    def test_production_receipt_matcher_excludes_history_and_accepts_markdown_rendering(self):
        watermark = "[Relay 0123456789ab 2026-12-22T00:00:00Z]"
        expected = watermark + "\nSame `payload`"
        messages = [
            {"id": "history", "role": "user", "text": watermark + "\nSame `payload`"},
            {"id": "new", "role": "user", "text": watermark + "\nSame payload"},
        ]
        receipt = LiveAdapters.match_planner_receipt(messages, expected, "planner", ["history"])
        self.assertEqual(receipt["destination_message_id"], "new")
        self.assertIsNone(LiveAdapters.match_planner_receipt(messages[:1], expected, "planner", ["history"]))
        with self.assertRaisesRegex(RuntimeError, "multiple post-baseline"):
            LiveAdapters.match_planner_receipt(
                messages[1:] + [{"id": "newer", "role": "user", "text": watermark + "\nSame payload"}],
                expected, "planner", [])

    def test_production_receipt_matcher_rejects_one_new_message_with_material_text_difference(self):
        expected = "## Verification\n\n" + ("A long complete Planner report with detailed findings. " * 18)
        rendered = "Planner received this report but DOM extraction omitted its final section."
        receipt = LiveAdapters.match_planner_receipt(
            [{"id": "new-rendered", "text": rendered}], expected, "planner", [])
        self.assertIsNone(receipt)

    def test_production_receipt_matcher_accepts_rendered_link_and_table_layout(self):
        watermark = "[Relay 0123456789ab 2026-12-22T00:00:00Z]"
        expected = (f"{watermark}\n**Report**\n\n- **Run:** [42168685902](https://example.test/run)\n\n"
                    "| Assertion | Result |\n|---|---|\n" + "| Browser custody | **NOT VERIFIED** |\n" * 18)
        rendered = (f"{watermark}\n**Report**\n- **Run:** [42168685902]\\([https://example.test/run](https://example.test/run))\n"
                    "| Assertion | Result ||---|---|" + "| Browser custody | **NOT VERIFIED** |" * 18)
        receipt = LiveAdapters.match_planner_receipt(
            [{"id": "rendered-link", "role": "user", "text": rendered}], expected, "planner", [])
        self.assertEqual(receipt["destination_message_id"], "rendered-link")
        self.assertEqual(receipt["match_method"], "relay_watermark_identity")

    def test_production_receipt_matcher_rejects_one_new_materially_different_message(self):
        expected = "A long complete Planner report with detailed findings. " * 18
        different = "A different long Planner report with different findings. " * 18
        receipt = LiveAdapters.match_planner_receipt(
            [{"id": "new-different", "text": different}], expected, "planner", [])
        self.assertIsNone(receipt)

    def test_production_receipt_matcher_accepts_rendered_fenced_code_language(self):
        watermark = "[Relay 0123456789ab 2026-12-22T00:00:00Z]"
        expected = (f"{watermark}\n## Source\n\n```swift\nlet value = 1\n```\n\n"
                    + ("Verified source line.\n" * 40))
        rendered = (f"{watermark}\n## Source\n\nlet value = 1\n\n"
                    + ("Verified source line.\n" * 40))
        receipt = LiveAdapters.match_planner_receipt(
            [{"id": "rendered-code", "role": "user", "text": rendered}], expected, "planner", [])
        self.assertEqual(receipt["destination_message_id"], "rendered-code")
        self.assertEqual(receipt["match_method"], "relay_watermark_identity")

    def test_confirm_receipt_state_is_discarded_on_new_session(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = runner._new_operation("worker_to_planner", "worker-source", "one response")
        operation.update({"stage": "submitting", "submission_attempted": True,
                          "destination_baseline_ids": ["old"]})
        runner._begin_operation(operation)
        runner._set_operation(operation, "submitting")
        adapters.planner_messages.append({"id": "receipt-once", "role": "user", "text": "one response"})
        save = runner._save
        def interrupted_save(): raise OSError("simulated crash before atomic state commit")
        runner._save = interrupted_save
        with self.assertRaisesRegex(OSError, "simulated crash"):
            runner.confirm_delivery(operation, runner._planner_receipt(operation))
        runner._save = save

        recovered = self.make(adapters)
        recovered.start()
        self.assertEqual(recovered.state["last_worker_id"], "worker-old")
        self.assertIsNone(recovered.state["last_confirmed_turn"])
        self.assertEqual(adapters.sent_planner, [])
        recovered.stop()

    def test_live_planner_adapter_separates_read_only_verification_from_single_submit(self):
        calls = []
        def fake_process(command, **kwargs):
            calls.append(command)
            if command[2] == "verify":
                return SimpleNamespace(returncode=0, stdout='{"ok":true,"conversation_id":"planner","messages":[]}', stderr="")
            return SimpleNamespace(returncode=0, stdout='{"submitted":true,"conversation_id":"planner"}', stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        self.assertEqual(adapter.verify_delivery("https://chatgpt.com/c/planner"), [])
        self.assertEqual(adapter.submit_message("https://chatgpt.com/c/planner", "one payload")["submitted"], True)
        self.assertEqual(calls[0][2], "verify")
        self.assertEqual(calls[1][2], "submit")
        self.assertEqual(calls[1][-1], "one payload")

    def test_live_planner_adapter_wait_path_tolerates_delayed_message_identity(self):
        def fake_process(command, **kwargs):
            return SimpleNamespace(returncode=0, stdout='{"ok":true,"conversation_id":"planner",'
                '"messages":[{"id":null,"text":"new message"}]}', stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        self.assertIsNone(adapter.verify_delivery("https://chatgpt.com/c/planner", require_complete=False)[0]["id"])
        with self.assertRaisesRegex(RuntimeError, "incomplete message identities"):
            adapter.verify_delivery("https://chatgpt.com/c/planner", require_complete=True)

    def test_preflight_launches_browser_then_verifies_planner_and_worker(self):
        commands = []

        def fake_process(command, **kwargs):
            commands.append(command)
            joined = " ".join(str(part) for part in command)
            if "session.get" in joined:
                return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"id": "ses_x"}}), stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter.cdp_port_reachable = lambda: False
        adapter.launch_dedicated_browser = lambda *_a, **_k: commands.append(["<launch-dedicated-browser>"])
        opened = []
        adapter.open_planner = lambda url: opened.append(url) or {"opened": True}
        actions = adapter.preflight("https://chatgpt.com/c/planner", "ses_x")
        self.assertEqual(opened, ["https://chatgpt.com/c/planner"])
        self.assertIn(["<launch-dedicated-browser>"], commands)
        self.assertTrue(any("Dedicated browser" in a for a in actions))
        self.assertTrue(any("Planner tab" in a for a in actions))

    def test_launch_dedicated_browser_uses_launchd(self):
        commands = []

        def fake_process(command, **kwargs):
            commands.append(command)
            if "print" in command:
                loaded = command[-1].endswith("com.terminalbot.chrome")
                return SimpleNamespace(returncode=0 if loaded else 113,
                                       stdout="state = running\n" if loaded else "",
                                       stderr="" if loaded else "Could not find service")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter.cdp_port_reachable = lambda: True
        adapter.launch_dedicated_browser(wait_timeout=1.0)
        self.assertTrue(commands)
        self.assertEqual(commands[0][0], "launchctl")
        self.assertFalse(any("kickstart" in command for command in commands),
                         "a healthy browser is reused, never force-restarted")

    def test_launch_dedicated_browser_raises_when_port_never_comes_up(self):
        def fake_process(command, **kwargs):
            if "print" in command:
                loaded = command[-1].endswith("com.terminalbot.chrome")
                return SimpleNamespace(returncode=0 if loaded else 113,
                                       stdout="state = running\n" if loaded else "",
                                       stderr="" if loaded else "Could not find service")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter.cdp_port_reachable = lambda: False
        with self.assertRaisesRegex(RuntimeError, "never came up"):
            adapter.launch_dedicated_browser(wait_timeout=0.05)

    def _force_restart_adapter(self, commands, reachable=True, snapshot=None):
        def fake_process(command, **kwargs):
            commands.append(list(command))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        if snapshot is None:
            snapshot = {
                "loaded": ["com.terminalbot.chrome"],
                "running": {"com.terminalbot.chrome": True},
                "plists": ["com.terminalbot.chrome"],
            }
        adapter._launch_agent_snapshot = lambda: snapshot
        if callable(reachable):
            adapter.cdp_port_reachable = reachable
        else:
            adapter.cdp_port_reachable = lambda: reachable
        return adapter

    def test_force_restart_profiled_chrome_verified_single_kickstart(self):
        commands = []
        adapter = self._force_restart_adapter(commands, reachable=True)
        expected_profile = str(Path.home() / ".terminalbot" / "chrome-profile")
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=expected_profile):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=1.0, poll_interval=0.01)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outcome"], "force_restart_endpoint_verified")
        self.assertTrue(result["command_issued"])
        self.assertEqual(result["label"], "com.terminalbot.chrome")
        kickstarts = [c for c in commands if "kickstart" in c]
        self.assertEqual(len(kickstarts), 1)
        self.assertEqual(kickstarts[0][:3], ["launchctl", "kickstart", "-k"])
        self.assertTrue(kickstarts[0][3].endswith("/com.terminalbot.chrome"))
        self.assertIsNone(adapter.transport_status()["owner"])

    def test_force_restart_profiled_chrome_refuses_profile_mismatch_no_commands(self):
        commands = []
        adapter = self._force_restart_adapter(commands, reachable=True)
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value="/wrong/profile"):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=1.0, poll_interval=0.01)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "refused_profile_mismatch")
        self.assertFalse(result["command_issued"])
        self.assertEqual(commands, [])
        self.assertIsNone(adapter.transport_status()["owner"])

    def test_force_restart_profiled_chrome_not_acquired_when_cancelled(self):
        commands = []
        adapter = self._force_restart_adapter(commands, reachable=True)
        adapter.acquire_transport(
            {"project_id": "blocker", "operation": "extract",
             "coalesce_key": "blocker"}, hold_timeout=120.0)
        results = []

        def run_force_restart():
            results.append(adapter.force_restart_profiled_chrome(
                wait_timeout=1.0, poll_interval=0.01))

        thread = threading.Thread(target=run_force_restart, daemon=True)
        try:
            thread.start()
            deadline = time.time() + 5
            request_id = None
            while time.time() < deadline:
                pending = adapter.transport_status()["pending"]
                queued = [row for row in pending
                          if row.get("operation") == "chrome_restart"]
                if queued:
                    request_id = queued[0].get("request_id")
                    self.assertEqual(queued[0].get("position"), 1)
                    break
                time.sleep(0.01)
            self.assertIsNotNone(request_id)
            self.assertTrue(adapter.cancel_transport_waiter(request_id))
            thread.join(5)
        finally:
            adapter.release_transport()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "not_acquired")
        self.assertFalse(results[0]["command_issued"])
        self.assertEqual(commands, [])

    def test_force_restart_profiled_chrome_unconfirmed_when_endpoint_stays_down(self):
        commands = []
        calls = {"n": 0}

        def reachable_once():
            calls["n"] += 1
            return calls["n"] == 1

        adapter = self._force_restart_adapter(commands, reachable=reachable_once)
        expected_profile = str(Path.home() / ".terminalbot" / "chrome-profile")
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=expected_profile):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=0.05, poll_interval=0.01)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "relaunch_unconfirmed")
        self.assertTrue(result["command_issued"])
        self.assertEqual(len([c for c in commands if "kickstart" in c]), 1)
        self.assertIsNone(adapter.transport_status()["owner"])

    def test_force_restart_poll_terminates_at_monotonic_deadline(self):
        # The bounded poll must terminate at its configured deadline even
        # if the wall clock (time.time) is frozen or jumps: the deadline
        # is computed from time.monotonic, never time.time.
        commands = []
        calls = {"n": 0}

        def reachable_once():
            calls["n"] += 1
            return calls["n"] == 1

        adapter = self._force_restart_adapter(commands, reachable=reachable_once)
        expected_profile = str(Path.home() / ".terminalbot" / "chrome-profile")
        started = time.monotonic()
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=expected_profile), \
                mock.patch("relayx_runner.time.time", return_value=1000.0):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=0.2, poll_interval=0.01)
        elapsed = time.monotonic() - started
        self.assertEqual(result["outcome"], "relaunch_unconfirmed")
        self.assertTrue(result["command_issued"])
        self.assertEqual(len([c for c in commands if "kickstart" in c]), 1)
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 5.0)
        self.assertIsNone(adapter.transport_status()["owner"])

    def test_force_restart_refuses_ambiguous_and_missing_launchagent(self):
        both = {
            "loaded": ["com.terminalbot.chrome", "com.relayx.chrome"],
            "running": {"com.terminalbot.chrome": True,
                        "com.relayx.chrome": True},
            "plists": ["com.terminalbot.chrome", "com.relayx.chrome"],
        }
        commands = []
        adapter = self._force_restart_adapter(commands, snapshot=both)
        result = adapter.force_restart_profiled_chrome(
            wait_timeout=0.1, poll_interval=0.01)
        self.assertEqual(result["outcome"], "refused_ambiguous_launchagent")
        self.assertFalse(result["command_issued"])
        self.assertEqual(commands, [])

        commands = []
        adapter = self._force_restart_adapter(
            commands, snapshot={"loaded": [], "running": {}, "plists": []})
        result = adapter.force_restart_profiled_chrome(
            wait_timeout=0.1, poll_interval=0.01)
        self.assertEqual(result["outcome"], "refused_no_launchagent")
        self.assertFalse(result["command_issued"])
        self.assertEqual(commands, [])

    def test_force_restart_refuses_launchagent_inspection_failure(self):
        commands = []
        adapter = self._force_restart_adapter(commands)

        def failing_snapshot():
            raise RuntimeError("launchctl inspection failed for com.terminalbot.chrome: boom")

        adapter._launch_agent_snapshot = failing_snapshot
        result = adapter.force_restart_profiled_chrome(
            wait_timeout=0.1, poll_interval=0.01)
        self.assertEqual(result["outcome"], "refused_launchagent_inspection_failed")
        self.assertFalse(result["command_issued"])
        self.assertEqual(commands, [])

    def test_force_restart_refuses_unverified_profile_and_not_running(self):
        commands = []
        adapter = self._force_restart_adapter(commands)
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=None):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=0.1, poll_interval=0.01)
        self.assertEqual(result["outcome"], "refused_profile_unverified")
        self.assertEqual(commands, [])

        commands = []
        adapter = self._force_restart_adapter(commands, snapshot={
            "loaded": ["com.terminalbot.chrome"],
            "running": {"com.terminalbot.chrome": False},
            "plists": ["com.terminalbot.chrome"],
        })
        expected_profile = str(Path.home() / ".terminalbot" / "chrome-profile")
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=expected_profile):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=0.1, poll_interval=0.01)
        self.assertEqual(result["outcome"], "refused_service_not_running")
        self.assertFalse(result["command_issued"])
        self.assertEqual(commands, [])

    def test_force_restart_refuses_cdp_ownership_unverified_no_commands(self):
        commands = []
        adapter = self._force_restart_adapter(commands, reachable=True)
        adapter._verify_cdp_endpoint = lambda: "com.other.chrome"
        expected_profile = str(Path.home() / ".terminalbot" / "chrome-profile")
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=expected_profile):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=0.1, poll_interval=0.01)
        self.assertEqual(result["outcome"], "refused_cdp_ownership_unverified")
        self.assertFalse(result["command_issued"])
        self.assertEqual(commands, [])
        self.assertIsNone(adapter.transport_status()["owner"])

    def test_force_restart_not_acquired_on_wait_expiry(self):
        commands = []
        adapter = self._force_restart_adapter(commands, reachable=True)
        adapter.acquire_transport(
            {"project_id": "blocker", "operation": "extract",
             "coalesce_key": "blocker"}, hold_timeout=120.0)
        results = []
        thread = threading.Thread(
            target=lambda: results.append(adapter.force_restart_profiled_chrome(
                wait_timeout=0.1, poll_interval=0.01)), daemon=True)
        try:
            thread.start()
            deadline = time.time() + 5
            while time.time() < deadline:
                pending = adapter.transport_status()["pending"]
                if any(row.get("operation") == "chrome_restart" for row in pending):
                    break
                time.sleep(0.01)
            with adapter._transport._cond:
                adapter._transport._waiters[0]["wait_deadline_at"] = time.time() - 1
                adapter._transport._cond.notify_all()
            thread.join(5)
        finally:
            adapter.release_transport()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "not_acquired")
        self.assertFalse(results[0]["command_issued"])
        self.assertEqual(commands, [])

    def test_force_restart_not_acquired_when_coalesced(self):
        commands = []
        adapter = self._force_restart_adapter(commands, reachable=True)
        adapter.acquire_transport(
            {"operation": "chrome_restart", "coalesce_key": "chrome_restart"},
            hold_timeout=180.0)
        results = []
        thread = threading.Thread(
            target=lambda: results.append(adapter.force_restart_profiled_chrome(
                wait_timeout=0.1, poll_interval=0.01)), daemon=True)
        try:
            thread.start()
            thread.join(5)
        finally:
            adapter.release_transport()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "not_acquired")
        self.assertFalse(results[0]["command_issued"])
        self.assertEqual(commands, [])

    def test_force_restart_unconfirmed_when_command_fails(self):
        commands = []

        def failing_process(command, **kwargs):
            commands.append(list(command))
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")

        adapter = self._force_restart_adapter(commands, reachable=True)
        adapter.runner = failing_process
        expected_profile = str(Path.home() / ".terminalbot" / "chrome-profile")
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=expected_profile):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=0.1, poll_interval=0.01)
        self.assertEqual(result["outcome"], "relaunch_unconfirmed")
        self.assertTrue(result["command_issued"])
        self.assertEqual(len([c for c in commands if "kickstart" in c]), 1)
        self.assertIsNone(adapter.transport_status()["owner"])

    def test_force_restart_unconfirmed_when_ownership_reverification_fails(self):
        commands = []
        adapter = self._force_restart_adapter(commands, reachable=True)
        calls = {"n": 0}

        def verify_flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                return "com.terminalbot.chrome"
            raise RuntimeError("ownership gone")

        adapter._verify_cdp_endpoint = verify_flaky
        expected_profile = str(Path.home() / ".terminalbot" / "chrome-profile")
        with mock.patch("relayx_runner.planner_profile_from_plist",
                        return_value=expected_profile):
            result = adapter.force_restart_profiled_chrome(
                wait_timeout=1.0, poll_interval=0.01)
        self.assertEqual(result["outcome"], "relaunch_unconfirmed")
        self.assertTrue(result["command_issued"])
        self.assertEqual(len([c for c in commands if "kickstart" in c]), 1)
        self.assertIsNone(adapter.transport_status()["owner"])

    def test_preflight_launches_opencode_app_when_worker_unreachable(self):
        session_calls = {"count": 0}
        commands = []

        def fake_process(command, **kwargs):
            commands.append(command)
            joined = " ".join(str(part) for part in command)
            if "session.get" in joined:
                session_calls["count"] += 1
                if session_calls["count"] == 1:
                    return SimpleNamespace(returncode=1, stdout="", stderr="connection refused")
                return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"id": "ses_x"}}), stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter.cdp_port_reachable = lambda: True
        adapter.open_planner = lambda url: {"opened": True}
        actions = adapter.preflight("https://chatgpt.com/c/planner", "ses_x")
        joined = [" ".join(str(part) for part in command) for command in commands]
        self.assertTrue(any(command.startswith("open -a OpenCode") for command in joined))
        self.assertTrue(any("OpenCode.app" in action for action in actions))

    def test_production_planner_adapter_preserves_completion_and_conversation_identity(self):
        outputs = [
            '{"conversation_url":"https://chatgpt.com/c/planner","conversation_id":"planner",'
            '"message_identifier":"m1","extracted_text":"partial","latest_message_is_assistant":true,'
            '"completion_status":"streaming","diagnostics":{"rendered":true,"tab_state":{"authBlocked":false}}}',
            '{"conversation_url":"https://chatgpt.com/c/other","conversation_id":"other",'
            '"message_identifier":"m2","extracted_text":"wrong","latest_message_is_assistant":true,'
            '"completion_status":"completed","diagnostics":{"rendered":true,"tab_state":{"authBlocked":false}}}',
        ]
        def fake_process(command, **kwargs):
            return SimpleNamespace(returncode=0, stdout=outputs.pop(0), stderr="")
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        self.assertFalse(adapter.planner_latest("https://chatgpt.com/c/planner")["completed"])
        with self.assertRaisesRegex(RuntimeError, "different conversation"):
            adapter.planner_latest("https://chatgpt.com/c/planner")

    def test_delayed_planner_receipt_is_verified_without_a_second_submit(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 2
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             interval=.005, receipt_timeout=.5)
        adapters.planner = {"id": "old-user", "text": "old", "role": "user", "completed": True}
        runner.start()
        adapters.planner = {"id": "new-planner", "text": "request", "role": "assistant", "completed": True}
        adapters.worker = {"id": "worker-new", "text": "response", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
        self.assertTrue(self.wait_for(lambda: runner.state["last_confirmed_turn"] is not None))
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(runner.state["last_confirmed_turn"]["worker_id"], "worker-reply-1")
        runner.stop()

    def test_worker_report_waits_for_planner_readiness_before_submission(self):
        class PlannerBusyFake(FakeAdapters):
            def __init__(self):
                super().__init__()
                self.readiness_checks = 0
            def planner_readiness(self, url, expected_text=None):
                self.readiness_checks += 1
                busy = self.readiness_checks < 3
                return {"ready": not busy, "busy": busy,
                        "reason": "Planner is generating" if busy else ""}

        adapters = PlannerBusyFake()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             planner_ready_timeout=.5, planner_ready_poll_interval=.001,
                             receipt_timeout=.1)
        operation = runner._new_operation("worker_to_planner", "worker-ready-1", "worker report")
        runner._begin_operation(operation)
        operation["stage"] = "waiting_for_planner_ready"
        runner._set_operation(operation, "waiting_for_planner_ready")

        runner._submit_and_confirm_planner(operation)

        self.assertEqual(adapters.readiness_checks, 3)
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertEqual(runner.state["last_confirmed_delivery"]["direction"], "worker_to_planner")
        messages = [event["message"] for event in runner.state["activity"]]
        self.assertTrue(any("Planner is generating" in message and "not sent" in message for message in messages))

    def test_planner_receipt_wait_refreshes_once_then_fails_after_second_window(self):
        class RefreshFake(FakeAdapters):
            def __init__(self):
                super().__init__()
                self.refreshes = 0
            def refresh_planner(self, url):
                self.refreshes += 1
                return list(self.planner_messages)

        adapters = RefreshFake()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=.02, receipt_poll_interval=.002)
        operation = runner._new_operation("worker_to_planner", "worker-1", "one response")
        operation["destination_baseline_ids"] = []
        with self.assertRaisesRegex(RuntimeError, "two verification windows"):
            runner._wait_for_planner_receipt(operation)
        self.assertEqual(adapters.refreshes, 1)
        self.assertEqual(len(adapters.sent_planner), 0)

    def test_planner_receipt_wait_retries_transient_unhydrated_after_refresh(self):
        class TransientAfterRefresh(FakeAdapters):
            def __init__(self):
                super().__init__()
                self.refreshes = 0
                self.transient_left = 2
                self.receipt_row = None

            def refresh_planner(self, url):
                self.refreshes += 1
                return []

            def verify_delivery(self, url, require_complete=True):
                if self.refreshes and self.transient_left > 0:
                    self.transient_left -= 1
                    raise RuntimeError(
                        "No healthy Planner tab for this conversation (unhydrated)")
                if self.receipt_row and self.refreshes and self.transient_left == 0:
                    return [dict(self.receipt_row)]
                return []

        adapters = TransientAfterRefresh()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=.05, receipt_poll_interval=.002)
        operation = runner._new_operation("worker_to_planner", "worker-1", "one response")
        operation["destination_baseline_ids"] = []
        adapters.receipt_row = {"id": "late-receipt", "role": "user",
                                "text": operation["text"]}
        receipt = runner._wait_for_planner_receipt(operation)
        self.assertEqual(receipt["destination_message_id"], "late-receipt")
        self.assertEqual(adapters.refreshes, 1)
        self.assertEqual(adapters.transient_left, 0)
        self.assertEqual(len(adapters.sent_planner), 0)

    def test_planner_receipt_wait_persistent_transient_still_fences_after_refresh(self):
        class AlwaysTransient(FakeAdapters):
            def __init__(self):
                super().__init__()
                self.refreshes = 0

            def refresh_planner(self, url):
                self.refreshes += 1
                return []

            def verify_delivery(self, url, require_complete=True):
                raise RuntimeError(
                    "No healthy Planner tab for this conversation (unhydrated)")

        adapters = AlwaysTransient()
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=.02, receipt_poll_interval=.002)
        operation = runner._new_operation("worker_to_planner", "worker-1", "one response")
        operation["destination_baseline_ids"] = []
        with self.assertRaisesRegex(RuntimeError, "two verification windows"):
            runner._wait_for_planner_receipt(operation)
        self.assertEqual(adapters.refreshes, 1)
        self.assertFalse(RelayRunner._is_transient_receipt_tab_error(
            RuntimeError("Ambiguous Planner tabs for this conversation (2)")))
        self.assertFalse(RelayRunner._is_transient_receipt_tab_error(
            RuntimeError("No healthy Planner tab for this conversation (login)")))
        self.assertTrue(RelayRunner._is_transient_receipt_tab_error(
            RuntimeError("No healthy Planner tab for this conversation (unhydrated)")))

    def test_late_planner_receipt_is_reconciled_without_resending(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.fail_after_submit = True
        adapters.delay_receipt_polls = 100
        adapters.planner = {"id": "old-user", "text": "old", "role": "user", "completed": True}
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             interval=.005, receipt_timeout=.05)
        runner.start()
        adapters.planner = {"id": "new-planner", "text": "request", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: runner.status()["unresolved"] is not None))
        operation = runner.state["unresolved"]
        self.assertEqual(operation["direction"], "worker_to_planner")
        self.assertTrue(operation["submission_attempted"])
        submits = len(adapters.sent_planner)
        runner.stop()
        # Read-only reconciliation confirms the late receipt; no second submit.
        adapters.planner_messages.append({"id": "late-receipt", "text": operation["text"]})
        recovered = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                                interval=.005, receipt_timeout=.05)
        recovered.start()  # Fresh start; the late receipt is verified read-only, nothing is re-sent.
        self.assertEqual(len(adapters.sent_planner), submits)
        self.assertIsNone(recovered._unsafe_operation())
        recovered.stop()
        self.assertEqual(len(adapters.sent_planner), submits)

    def _fenced_runner(self, adapters):
        adapters.auto_ack = False
        adapters.fail_after_submit = True
        adapters.delay_receipt_polls = 100
        adapters.planner = {"id": "old-user", "text": "old", "role": "user", "completed": True}
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                             interval=.005, receipt_timeout=.05)
        runner.start()
        adapters.planner = {"id": "new-planner", "text": "request", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: runner.state["unresolved"] is not None))
        return runner, runner.state["unresolved"]

    def test_operator_deliver_confirms_existing_receipt_without_resending(self):
        adapters = FakeAdapters()
        runner, operation = self._fenced_runner(adapters)
        submits = len(adapters.sent_planner)
        runner.stop()
        adapters.planner_messages.append({"id": "late-receipt", "role": "user", "text": operation["text"]})
        result = runner.deliver_unresolved(operation["operation_id"])
        self.assertTrue(result["ok"], result)
        runner._manual_delivery_thread.join(5)
        self.assertEqual(len(adapters.sent_planner), submits)
        self.assertIsNone(runner._read_pair_journal().get("uncertain"))
        self.assertIsNone(runner._unsafe_operation())

    def test_operator_deliver_resubmits_pending_payload_and_confirms(self):
        adapters = FakeAdapters()
        runner, operation = self._fenced_runner(adapters)
        submits = len(adapters.sent_planner)
        runner.stop()
        adapters.fail_after_submit = False
        adapters.delay_receipt_polls = 0
        adapters.auto_ack = True
        result = runner.deliver_unresolved(operation["operation_id"])
        self.assertTrue(result["ok"], result)
        runner._manual_delivery_thread.join(5)
        self.assertEqual(len(adapters.sent_planner), submits + 1)
        self.assertIsNone(runner._read_pair_journal().get("uncertain"))
        confirmed_ids = {((row.get("operation") or {}).get("operation_id"))
                         for row in runner._read_pair_journal().get("confirmed_deliveries") or []}
        self.assertIn(operation["operation_id"], confirmed_ids)

    def test_operator_deliver_proceeds_when_planner_idle_unanswered(self):
        self.assertFalse(RelayRunner._readiness_idle_unanswered(
            {"busy": True, "streaming": True, "composer_visible": True,
             "composer_editable": True, "composer_count": 1}))
        self.assertTrue(RelayRunner._readiness_idle_unanswered(
            {"busy": True, "streaming": False, "composer_visible": True,
             "composer_editable": True, "composer_count": 1,
             "composer_has_draft": False, "max_length": False}))
        adapters = FakeAdapters()
        runner, operation = self._fenced_runner(adapters)
        submits = len(adapters.sent_planner)
        runner.stop()
        adapters.fail_after_submit = False
        adapters.delay_receipt_polls = 0
        adapters.auto_ack = True
        adapters.planner_readiness = lambda url, expected_text=None: {
            "ready": False, "busy": True, "streaming": False,
            "latest_message_is_assistant": False, "composer_count": 1,
            "composer_visible": True, "composer_editable": True,
            "composer_has_draft": False, "max_length": False,
            "reason": "Planner has a user query awaiting a response"}
        result = runner.deliver_unresolved(operation["operation_id"])
        self.assertTrue(result["ok"], result)
        runner._manual_delivery_thread.join(5)
        self.assertEqual(len(adapters.sent_planner), submits + 1)
        self.assertIsNone(runner._read_pair_journal().get("uncertain"))

    def test_operator_deliver_refused_while_running_and_refences_on_failure(self):
        adapters = FakeAdapters()
        fresh = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one", adapters,
                            interval=.005, receipt_timeout=.05)
        refused = fresh.deliver_unresolved()
        self.assertFalse(refused["ok"])
        self.assertIn("No unresolved delivery", refused["error"])
        runner, operation = self._fenced_runner(adapters)
        refused = runner.deliver_unresolved(operation["operation_id"])
        self.assertFalse(refused["ok"])
        self.assertIn("actively executing", refused["error"])
        runner.stop()
        result = runner.deliver_unresolved(operation["operation_id"])
        self.assertTrue(result["ok"], result)
        runner._manual_delivery_thread.join(5)
        fenced = runner._read_pair_journal().get("uncertain") or {}
        self.assertEqual(fenced.get("operation_id"), operation["operation_id"])
        self.assertIn("Manual redelivery failed", fenced.get("reason", ""))
        self.assertIsNotNone(runner.state["unresolved"])

    def test_operator_verify_receipt_confirms_without_resending(self):
        adapters = FakeAdapters()
        runner, operation = self._fenced_runner(adapters)
        submits = len(adapters.sent_planner)
        runner.stop()
        adapters.planner_messages.append({"id": "late-receipt", "role": "user", "text": operation["text"]})
        result = runner.verify_receipt(operation["operation_id"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(adapters.sent_planner), submits)
        self.assertIsNone(runner._read_pair_journal().get("uncertain"))

    def test_operator_verify_receipt_without_receipt_keeps_fence(self):
        adapters = FakeAdapters()
        runner, operation = self._fenced_runner(adapters)
        submits = len(adapters.sent_planner)
        runner.stop()
        result = runner.verify_receipt(operation["operation_id"])
        self.assertFalse(result["ok"])
        self.assertEqual(len(adapters.sent_planner), submits)
        self.assertEqual((runner._read_pair_journal().get("uncertain") or {}).get("operation_id"),
                         operation["operation_id"])

    def test_retry_now_resumes_paused_turn(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.state["phase"] = "paused"
        runner.state["expected_speaker"] = "planner"
        runner.state["last_planner_id"] = adapters.planner["id"]
        runner.state["last_worker_id"] = adapters.worker["id"]
        result = runner.retry_now()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "running")
        runner.stop()

    def test_retry_now_clears_waits_while_running(self):
        # No loop thread: a background loop could clear the parked-tab state
        # between setup and the assertions. retry_now only checks the running
        # flag, so set it directly and keep state changes under the lock.
        runner = self.make(FakeAdapters())
        with runner.lock:
            runner.running = True
            runner.state["planner_tab_unresolved"] = True
            runner.state["planner_tab_next_check"] = time.time() + 600
            runner.state["browser_failure_backoff"] = 30.0
        try:
            result = runner.retry_now()
            self.assertTrue(result["ok"], result)
            self.assertEqual(runner.state["planner_tab_next_check"], 0)
            self.assertIsNone(runner.state["browser_failure_backoff"])
            self.assertIn("parked Planner tab recheck", result["cleared"])
        finally:
            runner.running = False

    def test_retry_now_wakes_loop_resets_idle_ramp_and_clears_cooldown(self):
        adapters = FakeAdapters()
        cleared_urls = []
        adapters.clear_conversation_cooldown = lambda url: cleared_urls.append(url)
        runner = self.make(adapters)
        with runner.lock:
            runner.running = True
            runner._last_activity = time.time() - 10000
            runner.state["planner_wait_deadline"] = time.time() + 600
        try:
            result = runner.retry_now()
            self.assertTrue(result["ok"], result)
            self.assertEqual(cleared_urls, [runner.planner_url])
            self.assertIn("conversation cooldown", result["cleared"])
            self.assertIn("idle ramp", result["cleared"])
            self.assertGreater(runner._last_activity, time.time() - 5)
            self.assertTrue(runner._wake_event.is_set())
        finally:
            runner.running = False
            runner._wake_event.clear()

    def test_retry_now_clears_worker_waits_while_running(self):
        # Worker-side mirror of the Planner retry: a Worker that could not
        # finish/report (token/model trouble) sits in connection-retry and
        # stall waits; an operator retry after fixing the cause (or after
        # talking to the Worker directly) must recheck it immediately.
        runner = self.make(FakeAdapters())
        with runner.lock:
            runner.running = True
            runner.state["expected_speaker"] = "worker"
            runner.worker_connection_retry_at = time.time() + 600
            runner.worker_wait_started_at = time.time() - 7200
            runner.worker_recovery_attempted = True
        try:
            result = runner.retry_now()
            self.assertTrue(result["ok"], result)
            self.assertIsNone(runner.worker_connection_retry_at)
            self.assertIsNone(runner.worker_wait_started_at)
            self.assertFalse(runner.worker_recovery_attempted)
            self.assertIn("worker connection retry", result["cleared"])
            self.assertIn("worker stall wait", result["cleared"])
            self.assertTrue(runner._wake_event.is_set())
        finally:
            runner.running = False
            runner._wake_event.clear()

    def test_retry_now_nothing_to_retry_when_stopped_without_position(self):
        runner = self.make(FakeAdapters())
        result = runner.retry_now()
        self.assertFalse(result["ok"])
        self.assertIn("Nothing to retry", result["error"])

    def test_config_persist_failures_surface(self):
        runner = self.make(FakeAdapters())

        def failing_write(journal):
            raise OSError("journal disk full")

        runner._write_pair_journal = failing_write
        mon = runner.set_monitoring_config({"enabled": True, "action": "log_only"})
        self.assertFalse(mon["ok"])
        self.assertIn("could not be persisted", mon["error"])
        loop = runner.set_loop_detector_config({"max_bare_words": 7})
        self.assertFalse(loop["ok"])
        self.assertIn("could not be persisted", loop["error"])
        reset = runner.reset_loop_detector()
        self.assertFalse(reset["ok"])
        self.assertIn("could not be persisted", reset["error"])

    def test_set_worker_model_persist_first_and_rollback_on_setter_failure(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        # Journal failure: session setter must never be called.
        def failing_write(journal):
            raise OSError("journal disk full")

        runner._write_pair_journal = failing_write
        failed = runner.set_worker_model("openai/gpt-5")
        self.assertFalse(failed["ok"])
        self.assertIn("Could not persist", failed["error"])
        self.assertEqual(adapters.session_model_calls, [])
        self.assertIsNone(runner.worker_model)
        del runner._write_pair_journal
        # Setter failure: journal rolls back to the previous model.
        def failing_setter(session_id, model):
            adapters.session_model_calls.append((session_id, model))
            raise RuntimeError("session api down")

        adapters.set_session_model = failing_setter
        failed2 = runner.set_worker_model("openai/gpt-5")
        self.assertFalse(failed2["ok"])
        self.assertIn("Session model update failed", failed2["error"])
        restored = self.make(adapters)
        self.assertIsNone(restored.worker_model)

    def test_set_worker_model_validates_format_applies_to_session_and_persists(self):
        adapters = FakeAdapters()
        runner = self.make(adapters, approved_worker_models=("openai/gpt-5", "anthropic/claude-x"))
        self.assertFalse(runner.set_worker_model("not a model")["ok"])
        self.assertFalse(runner.set_worker_model("noslash")["ok"])
        # Operator authority: models outside the Recovery allowlist are
        # accepted (including provider tags with ':' like Ollama's).
        changed = runner.set_worker_model("ollama/qwen3-coder:30b")
        self.assertTrue(changed["ok"], changed)
        self.assertEqual(runner.worker_model, "ollama/qwen3-coder:30b")
        self.assertIn(("ses_one", "ollama/qwen3-coder:30b"), adapters.session_model_calls)
        restored = self.make(adapters, approved_worker_models=("openai/gpt-5",))
        self.assertEqual(restored.worker_model, "ollama/qwen3-coder:30b")
        cleared = restored.set_worker_model("")
        self.assertTrue(cleared["ok"], cleared)
        self.assertIsNone(restored.worker_model)
        # Clearing restores the session model captured before the override.
        self.assertIn(("ses_one", "prev/raw-default"), adapters.session_model_calls)

    def test_set_worker_model_warns_when_session_default_capture_fails(self):
        adapters = FakeAdapters()
        adapters.session_model_exception = RuntimeError("boom")
        runner = self.make(adapters)
        changed = runner.set_worker_model("openai/gpt-5")
        self.assertTrue(changed["ok"], changed)
        self.assertIn("cannot restore it", changed.get("warning") or "")
        # Without a capture failure there is no warning.
        plain = self.make(FakeAdapters())
        ok = plain.set_worker_model("openai/gpt-5")
        self.assertTrue(ok["ok"], ok)
        self.assertFalse(ok.get("warning"))

    def test_worker_delivery_uses_model_override(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        self.assertTrue(runner.set_worker_model("openai/gpt-5")["ok"])
        runner.start()
        try:
            adapters.planner = {"id": "planner-1", "text": "hello", "role": "assistant", "completed": True}
            self.assertTrue(self.wait_for(lambda: runner.state["last_confirmed_turn"] is not None))
            self.assertIn("openai/gpt-5", adapters.worker_models)
        finally:
            runner.stop()

    def test_operator_clear_awaiting_worker_archives_fence_and_pauses(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        prompt = runner._new_operation("planner_to_worker", "planner-1", "prompt-1")
        runner._begin_operation(prompt)
        runner.confirm_delivery(prompt, {"confirmed": True, "destination_message_id": "worker-dest-1"})
        self.assertIsNotNone(runner._read_pair_journal().get("awaiting_worker"))
        result = runner.clear_awaiting_worker()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "paused")
        journal = runner._read_pair_journal()
        self.assertIsNone(journal.get("awaiting_worker"))
        self.assertEqual(len(journal.get("superseded_awaiting_worker") or []), 1)
        self.assertEqual(runner.state["expected_speaker"], "planner")
        refused = runner.clear_awaiting_worker()
        self.assertFalse(refused["ok"])
        self.assertIn("No awaiting Worker delivery", refused["error"])

    def test_operator_clear_awaiting_refuses_when_uncertain_delivery_fenced(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        guard = runner._new_operation("planner_to_worker", "planner-2", "prompt-2")
        runner._begin_operation(guard)
        runner.confirm_delivery(guard, {"confirmed": True, "destination_message_id": "worker-dest-2"})
        operation = runner._new_operation("worker_to_planner", "worker-2", "reply-2")
        runner._record_attempt(operation)
        refused = runner.clear_awaiting_worker()
        self.assertFalse(refused["ok"])
        self.assertIn("Deliver pending payload", refused["error"])
        self.assertIsNotNone(runner._read_pair_journal().get("awaiting_worker"))

    def test_operator_worker_message_direct_submit_when_stopped(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        result = runner.send_operator_worker_message("hello worker", "status")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["submitted"])
        runner._manual_delivery_thread.join(5)
        self.assertEqual(adapters.sent_worker, [("ses_one", "hello worker")])
        self.assertIsNone(runner._read_pair_journal().get("uncertain"))
        self.assertEqual(runner.state["phase"], "paused")

    def test_operator_worker_message_queues_while_fenced(self):
        adapters = FakeAdapters()
        runner, _operation = self._fenced_runner(adapters)
        runner.stop()
        submits_before = len(adapters.sent_worker)
        result = runner.send_operator_worker_message("queued while fenced")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["queued"], result)
        self.assertEqual(len(adapters.sent_worker), submits_before)
        entry = runner._read_pair_journal().get("queued_operator_worker_message")
        self.assertEqual(entry["text"], "queued while fenced")
        self.assertEqual(runner.state["queued_operator_worker_message"]["text"], "queued while fenced")

    def test_pause_breaks_loop_at_fence_regardless_of_expected(self):
        adapters = FakeAdapters()
        runner, _operation = self._fenced_runner(adapters)
        self.assertTrue(runner.state.get("unresolved"))
        # Simulate the planner_to_worker fence timing (expected=worker):
        # Pause must still exit the parked loop to a paused boundary
        # without Stop, leaving the journal fence untouched for the
        # explicit Deliver -> Resume revive sequence.
        runner.state["expected_speaker"] = "worker"
        result = runner.graceful_pause()
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.wait_for(lambda: not runner.running, 5))
        journal = runner._read_pair_journal()
        self.assertEqual((journal.get("operator_intent") or {}).get("value"), "paused")
        self.assertIsNotNone(journal.get("uncertain"))
        self.assertTrue(runner.state.get("unresolved"))
        # Paused phase is landed at the fence (deliver persists resume
        # only after confirmation, never over the unresolved operation).
        self.assertEqual(runner.state.get("phase"), "paused")
        self.assertTrue(runner.state.get("paused_at"))

    def test_operator_planner_message_queues_while_stopped_and_survives_restore(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        result = runner.send_operator_planner_message("hello planner", "status")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["queued"], result)
        self.assertEqual(adapters.sent_planner, [])
        entry = runner._read_pair_journal().get("queued_operator_planner_message")
        self.assertEqual(entry["text"], "hello planner")
        with self.assertRaises(RuntimeError):
            runner.send_operator_planner_message("second message")
        # A fresh engine over the same runtime (restart) restores the queue.
        restored = self.make(adapters)
        self.assertEqual(restored.state["queued_operator_planner_message"]["text"], "hello planner")
        # Consumption stamps the operation id, begins, and clears the
        # journal entry; a further restore must not resurrect it.
        operation = restored._new_operation(
            "terminalbot_to_planner", "operator-1", "hello planner")
        operation["stage"] = "operator_message"
        restored._begin_queued_operator_operation(
            restored.state["queued_operator_planner_message"],
            "queued_operator_planner_message", operation)
        journal = restored._read_pair_journal()
        self.assertIsNone(journal.get("queued_operator_planner_message"))
        self.assertEqual((journal.get("uncertain") or {}).get("operation_id"), operation["operation_id"])
        again = self.make(adapters)
        self.assertIsNone(again.state.get("queued_operator_planner_message"))

    def test_operator_planner_message_queues_behind_pending_delivery(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = runner._new_operation("planner_to_worker", "planner-1", "prompt-1")
        runner._begin_operation(operation)
        result = runner.send_operator_planner_message("queued behind pending")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["queued"], result)
        self.assertEqual(adapters.sent_planner, [])
        self.assertEqual(
            runner._read_pair_journal()["queued_operator_planner_message"]["text"],
            "queued behind pending")

    def test_journal_copies_omit_original_text(self):
        runner = self.make(FakeAdapters())
        operation = runner._new_operation("worker_to_planner", "src-1", "hello journal")
        runner._begin_operation(operation)
        uncertain = runner._read_pair_journal().get("uncertain") or {}
        self.assertEqual(uncertain.get("text"), operation["text"])
        self.assertNotIn("original_text", uncertain)
        runner.confirm_delivery(operation, {"confirmed": True, "destination_message_id": "dest-1"})
        confirmed = (runner._read_pair_journal().get("confirmed_deliveries") or [])[-1]
        self.assertNotIn("original_text", confirmed["operation"])
        self.assertEqual(confirmed["operation"]["text"], operation["text"])

    def test_journal_read_cache_is_revision_keyed_and_isolated(self):
        runner = self.make(FakeAdapters())
        operation = runner._new_operation("worker_to_planner", "src-2", "cache journal")
        runner._begin_operation(operation)
        first = runner._read_pair_journal_cached()
        second = runner._read_pair_journal_cached()
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        first["uncertain"] = None
        third = runner._read_pair_journal_cached()
        self.assertIsNotNone(third.get("uncertain"))
        journal = runner._read_pair_journal()
        journal["worker_model"] = "x/y"
        runner._write_pair_journal(journal)
        self.assertEqual(runner._read_pair_journal_cached().get("worker_model"), "x/y")

    def test_start_resets_planner_tabs_once(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start()
        try:
            resets = [call for call in adapters.planner_tab_calls if call[0] == "reset"]
            self.assertEqual(len(resets), 1)
            self.assertEqual(resets[0][1], runner.planner_url)
        finally:
            runner.stop()

    def test_running_relay_reuses_healthy_planner_tab(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        adapters.planner = {"id": None, "text": "", "role": "other", "completed": True,
                            "diagnostics": {"tab_selection": []},
                            "error_reason": "No Planner tab for this conversation; not opening another during extraction"}
        runner._planner_turn()
        runner.state["planner_tab_next_check"] = 0
        runner._planner_turn()
        self.assertEqual([call[0] for call in adapters.planner_tab_calls], ["state"])
        self.assertEqual(adapters.opened_planner_calls, [])

    def test_missing_planner_tab_opens_once_per_run(self):
        adapters = FakeAdapters()
        adapters.planner_tab_usable = False
        runner = self.make(adapters)
        adapters.planner = {"id": None, "text": "", "role": "other", "completed": True,
                            "diagnostics": {"tab_selection": []},
                            "error_reason": "No Planner tab for this conversation; not opening another during extraction"}
        for _ in range(3):
            runner.state["planner_tab_next_check"] = 0
            runner._planner_turn()
        self.assertEqual(adapters.opened_planner_calls, [runner.planner_url])
        self.assertEqual(adapters.sent_planner, [])

    def test_load_limit_backoff_does_not_extract_every_five_seconds(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        reads = []
        original = adapters.planner_latest
        adapters.planner_latest = lambda url: (reads.append(url), original(url))[1]
        runner.state.update({"planner_backoff": True,
                             "planner_wait_deadline": time.time() + 300,
                             "phase": "waiting_for_planner",
                             "expected_speaker": "planner",
                             "last_planner_id": adapters.planner["id"]})
        runner._planner_turn()
        self.assertEqual(reads, [], "backoff must not force a full extraction")
        self.assertGreaterEqual(runner._idle_interval(), 30.0)
        # Exactly one probe when the deadline expires, then the wait path
        # fires the timeout instead of looping extractions.
        runner.state["planner_wait_deadline"] = time.time() - 1
        runner._planner_turn()
        self.assertEqual(len(reads), 1)
        self.assertEqual(runner.state["phase"], "planner_timeout")

    def test_shared_browser_queue_serializes_slots(self):
        adapters = _OverlapAdapters()
        first = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-a", "ses_a",
                            adapters, interval=.01, watermark=False)
        second = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-b", "ses_b",
                             adapters, interval=.01, watermark=False)
        for runner in (first, second):
            runner.state["last_planner_id"] = adapters.planner["id"]
        threads = [threading.Thread(target=runner._planner_turn) for runner in (first, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(adapters.max_active, 1,
                         "two slots must never drive the shared browser at once")

    def test_receipt_wait_releases_browser_queue_between_polls(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 1000
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.01, watermark=False,
                             receipt_timeout=.2, receipt_poll_interval=.05)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        outcome = []

        def wait_receipt():
            try:
                runner._wait_for_planner_receipt(operation)
                outcome.append("returned")
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcome.append(type(exc).__name__)

        thread = threading.Thread(target=wait_receipt)
        thread.start()
        try:
            record = adapters.acquire_transport({"project_id": "probe", "operation": "probe"})
            self.assertTrue(record, "the queue must be free between receipt polls")
            adapters.release_transport()
        finally:
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome, ["RuntimeError"])

    def test_stop_cancels_queued_browser_work(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.running = True
        runner.state["run_started_at"] = time.time()
        holder_ready = threading.Event()
        release_holder = threading.Event()

        def holder():
            adapters.acquire_transport({"project_id": "holder", "operation": "hold"})
            holder_ready.set()
            release_holder.wait(5)
            adapters.release_transport()

        threading.Thread(target=holder, daemon=True).start()
        self.assertTrue(holder_ready.wait(5))
        outcome = []
        executed = []

        def queued():
            try:
                with runner._browser_op("extract"):
                    executed.append("ran")
            except BrowserOperationCancelled:
                outcome.append("cancelled")

        thread = threading.Thread(target=queued)
        thread.start()
        try:
            time.sleep(0.2)  # queued behind the holder
            runner.stop_event.set()
            runner.manual_stop_requested = True
            thread.join(10)
        finally:
            release_holder.set()
        self.assertEqual(outcome, ["cancelled"])
        self.assertEqual(executed, [])

    def test_binding_change_invalidates_queued_browser_work(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.running = True
        runner.state["run_started_at"] = time.time()
        holder_ready = threading.Event()
        release_holder = threading.Event()

        def holder():
            adapters.acquire_transport({"project_id": "holder", "operation": "hold"})
            holder_ready.set()
            release_holder.wait(5)
            adapters.release_transport()

        threading.Thread(target=holder, daemon=True).start()
        self.assertTrue(holder_ready.wait(5))
        outcome = []
        executed = []

        def queued():
            try:
                with runner._browser_op("extract"):
                    executed.append("ran")
            except BrowserOperationCancelled:
                outcome.append("cancelled")

        thread = threading.Thread(target=queued)
        thread.start()
        try:
            time.sleep(0.2)
            runner.planner_url = "https://chatgpt.com/c/rotated"
            thread.join(10)
        finally:
            release_holder.set()
        self.assertEqual(outcome, ["cancelled"])
        self.assertEqual(executed, [])

    def test_separate_browser_profiles_operate_independently(self):
        first, second = FakeAdapters(), FakeAdapters()
        holder_ready = threading.Event()
        release_holder = threading.Event()

        def holder():
            first.acquire_transport({"project_id": "one", "operation": "hold"})
            holder_ready.set()
            release_holder.wait(5)
            first.release_transport()

        threading.Thread(target=holder, daemon=True).start()
        try:
            self.assertTrue(holder_ready.wait(5))
            record = second.acquire_transport({"project_id": "two", "operation": "probe"})
            self.assertTrue(record, "a separate profile must not wait on another transport")
            second.release_transport()
        finally:
            release_holder.set()

    def test_worker_operations_stay_independent_of_browser_queue(self):
        adapters = FakeAdapters()
        adapters.worker_busy = True
        runner = self.make(adapters)
        runner.state["expected_speaker"] = "worker"
        holder_ready = threading.Event()
        release_holder = threading.Event()

        def holder():
            adapters.acquire_transport({"project_id": "holder", "operation": "hold"})
            holder_ready.set()
            release_holder.wait(5)
            adapters.release_transport()

        threading.Thread(target=holder, daemon=True).start()
        try:
            self.assertTrue(holder_ready.wait(5))
            started = time.time()
            runner._worker_turn()
            self.assertLess(time.time() - started, 2.0,
                            "Worker monitoring must not wait for the browser queue")
            self.assertEqual(runner.state["phase"], "waiting_for_worker")
        finally:
            release_holder.set()

    def test_parked_tab_does_not_retry_queued_report_in_a_tight_loop(self):
        adapters = FakeAdapters()
        adapters.worker_busy = True
        runner = self.make(adapters)
        calls = []
        runner._trigger_planner_recovery = lambda reason="recovery": calls.append(reason)
        operation = runner._new_operation("worker_to_planner", "worker-report", "report")
        runner.state.update({"pending": operation,
                             "planner_tab_unresolved": True,
                             "planner_tab_next_check": time.time() + 30,
                             "planner_wait_deadline": None,
                             "expected_speaker": "worker"})
        runner.running = True
        thread = threading.Thread(target=runner._loop, daemon=True)
        thread.start()
        time.sleep(0.3)
        runner.stop_event.set()
        runner.manual_stop_requested = True
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, [], "a parked tab must not re-trigger recovery every loop")
        self.assertFalse(runner._queued_report_recovery_due(operation))
        runner.state["planner_tab_unresolved"] = False
        self.assertTrue(runner._queued_report_recovery_due(operation))

    def test_extraction_timeout_backs_off_this_conversation_without_retry(self):
        adapters = FakeAdapters()
        calls = []

        def timed_out(url):
            calls.append(url)
            raise subprocess.TimeoutExpired(cmd=["node", "extract_chatgpt.js"], timeout=75,
                                            stderr='[ChatGPT Tab State] errors="429 Too Many Requests"')

        adapters.planner_latest = timed_out
        runner = self.make(adapters)
        runner._planner_turn()
        self.assertTrue(runner.state.get("planner_backoff"))
        self.assertEqual(runner.state.get("planner_backoff_seconds"), 60.0)
        self.assertGreater(runner.state.get("planner_wait_deadline"), time.time())
        self.assertEqual(runner.state.get("phase"), "waiting_for_planner")
        self.assertEqual(len(calls), 1)
        self.assertTrue(any("429 Too Many Requests" in (row.get("message") or "")
                            for row in runner.state["activity"]))
        # No further extraction before the deadline.
        runner._planner_turn()
        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual(runner._idle_interval(), 30.0)
        # Recovery at expiry advances the cooldown instead of refreshing.
        runner.state["planner_wait_deadline"] = time.time() - 1
        refreshed = []
        adapters.refresh_planner = lambda url: refreshed.append(url)
        runner._trigger_planner_recovery()
        self.assertEqual(refreshed, [])
        self.assertEqual(runner.state.get("planner_backoff_seconds"), 120.0)

    def test_one_conversation_backoff_leaves_another_conversation_running(self):
        adapters = FakeAdapters()
        backed = RelayRunner(self.tmp.name, "https://chatgpt.com/c/backed", "ses_backed",
                             adapters, interval=.01, watermark=False)
        healthy = RelayRunner(self.tmp.name, "https://chatgpt.com/c/healthy", "ses_healthy",
                              adapters, interval=.01, watermark=False)
        reads = []
        original = adapters.planner_latest

        def planner_latest(url):
            if "backed" in url:
                raise subprocess.TimeoutExpired(cmd=["node", "extract"], timeout=75,
                                                stderr="HTTP 429 Too Many Requests")
            reads.append(url)
            return original(url)

        adapters.planner_latest = planner_latest
        backed._planner_turn()
        self.assertTrue(backed.state.get("planner_backoff"))
        healthy.state["last_planner_id"] = adapters.planner["id"]
        healthy._planner_turn()
        self.assertEqual(reads, ["https://chatgpt.com/c/healthy"])
        self.assertFalse(healthy.state.get("planner_backoff"))

    def test_verified_recovery_resets_conversation_cooldown(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 300.0,
                             "planner_wait_deadline": time.time() - 1,
                             "last_planner_id": adapters.planner["id"]})
        runner._planner_turn()
        self.assertFalse(runner.state.get("planner_backoff"))
        self.assertEqual(runner.state.get("planner_backoff_seconds"), 0.0)

    def test_normal_healthy_cycle_performs_no_planner_refresh(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start()
        try:
            adapters.planner = {"id": "planner-job", "text": "job", "role": "assistant", "completed": True}
            self.assertTrue(self.wait_for(lambda: runner.state.get("cycle_count") == 1))
            reloads = [row for row in runner.state["activity"] if row.get("kind") == "reload"]
            self.assertEqual(reloads, [], "a healthy cycle must not reload the Planner page")
            self.assertFalse(hasattr(adapters, "refreshed_planner"))
        finally:
            runner.stop()

    def test_zero_browser_operations_during_cooldown(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        calls = []
        adapters.refresh_planner = lambda url: calls.append("refresh")
        adapters.open_planner = lambda url, owner=None: calls.append("open")
        original = adapters.planner_latest
        adapters.planner_latest = lambda url: (calls.append("extract"), original(url))[1]
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 60.0,
                             "planner_wait_deadline": time.time() + 60})
        for _ in range(3):
            runner._planner_turn()
        self.assertEqual(calls, [], "cooldown must not drive the browser")

    def test_cooldown_expiry_performs_one_controlled_reload_and_health_check(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        reloads, reads = [], []
        adapters.refresh_planner = lambda url: reloads.append(url)
        original = adapters.planner_latest
        adapters.planner_latest = lambda url: (reads.append(url), original(url))[1]
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 60.0,
                             "planner_wait_deadline": time.time() - 1,
                             "last_planner_id": adapters.planner["id"]})
        runner._planner_turn()
        self.assertEqual(reloads, [runner.planner_url], "exactly one controlled reload")
        self.assertEqual(len(reads), 1, "one health verification extraction")
        self.assertFalse(runner.state.get("planner_backoff"), "verified health resets cooldown")

    def test_receipt_verification_suspends_during_cooldown(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.01, watermark=False,
                             receipt_timeout=.1, receipt_poll_interval=.02)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        polls, refreshes = [], []
        original = adapters.verify_delivery
        adapters.verify_delivery = lambda url, require_complete=True: (
            polls.append(time.time()), original(url, require_complete))[1]
        adapters.refresh_planner = lambda url: refreshes.append(url)
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 60.0,
                             "planner_wait_deadline": time.time() + 0.3})
        outcome = []

        def wait_receipt():
            try:
                outcome.append(runner._wait_for_planner_receipt(operation))
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcome.append(type(exc).__name__)

        thread = threading.Thread(target=wait_receipt)
        thread.start()
        try:
            time.sleep(0.15)
            self.assertEqual(polls, [], "no receipt poll during cooldown")
            runner.state["planner_backoff"] = False
            adapters.planner_messages.append({"id": "planner-user-1", "text": "report", "role": "user"})
            thread.join(10)
        finally:
            runner.state["planner_backoff"] = False
        self.assertFalse(thread.is_alive())
        self.assertTrue(polls)
        self.assertEqual(refreshes, [], "cooldown must not trigger a receipt refresh")
        self.assertIsInstance(outcome[0], dict)

    def test_no_duplicate_submission_across_cooldown(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = runner._new_operation("terminalbot_to_planner", "kickoff-test", "prompt please")
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 60.0,
                             "planner_wait_deadline": time.time() + 0.2})
        thread = threading.Thread(target=runner._submit_and_confirm_planner, args=(operation,))
        thread.start()
        try:
            time.sleep(0.1)
            self.assertEqual(adapters.sent_planner, [], "no submission during cooldown")
        finally:
            runner.state["planner_backoff"] = False
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(adapters.sent_planner), 1, "exactly one submission after recovery")

    def test_timeout_rate_limit_evidence_is_not_any_429_substring(self):
        runner = self.make(FakeAdapters())
        self.assertFalse(runner._timeout_is_rate_limited("turn 429 completed in 12s"))
        self.assertFalse(runner._timeout_is_rate_limited(""))
        self.assertTrue(runner._timeout_is_rate_limited("HTTP 429 Too Many Requests"))
        self.assertTrue(runner._timeout_is_rate_limited("status of 429 ()"))
        self.assertTrue(runner._timeout_is_rate_limited("rate limited by provider"))

    def test_passive_http_429_is_confirmed_but_banner_is_only_inferred(self):
        payloads = [
            {"conversation_url": "https://chatgpt.com/c/conv1",
             "message_identifier": "m1", "extracted_text": "hello",
             "writing_blocks": ["hello"], "latest_message_is_assistant": True,
             "completion_status": "completed", "conversation_id": "conv1",
             "diagnostics": {"tab_state": {"errorBanners": []},
                             "passive_http": [{"source": "response", "status": 429,
                                               "url": "https://chatgpt.com/backend-api/conversations/conv1"}]},
             "all_turns": []},
            {"conversation_url": "https://chatgpt.com/c/conv1",
             "message_identifier": "m2", "extracted_text": "hello",
             "writing_blocks": ["hello"], "latest_message_is_assistant": True,
             "completion_status": "completed", "conversation_id": "conv1",
             "diagnostics": {"tab_state": {"errorBanners": ["Too many requests, please wait."]}},
             "all_turns": []},
        ]

        def fake_process(command, **kwargs):
            return SimpleNamespace(returncode=0, stdout=json.dumps(payloads.pop(0)), stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        url = "https://chatgpt.com/c/conv1"
        confirmed = adapter.planner_latest(url)
        self.assertTrue(confirmed["rate_limited_confirmed"])
        self.assertFalse(confirmed["rate_limited_inferred"])
        inferred = adapter.planner_latest(url)
        self.assertFalse(inferred["rate_limited_confirmed"])
        self.assertTrue(inferred["rate_limited_inferred"])

    def test_http_429_during_controlled_reload_rearms_cooldown(self):
        adapters = FakeAdapters()
        adapters.last_refresh_http = [{"source": "response", "status": 429,
                                       "retry_after": "120",
                                       "url": "https://chatgpt.com/backend-api/conversations/x"}]
        runner = self.make(adapters)
        reads = []
        adapters.planner_latest = lambda url: (
            reads.append(url), {"id": None, "text": "", "role": "other", "completed": True})[1]
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 60.0,
                             "planner_wait_deadline": time.time() - 1})
        runner._planner_turn()
        self.assertEqual(reads, [], "no extraction after the reload observed HTTP 429")
        self.assertTrue(runner.state.get("planner_backoff"))
        self.assertEqual(runner.state.get("planner_backoff_evidence"), "confirmed-429")
        self.assertGreaterEqual(runner.state.get("planner_backoff_seconds"), 120.0)

    def test_retry_after_seconds_parses_seconds_and_http_date(self):
        self.assertEqual(_retry_after_seconds("90"), 90.0)
        self.assertIsNone(_retry_after_seconds(""))
        self.assertIsNone(_retry_after_seconds("garbage"))
        future = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 120))
        self.assertGreater(_retry_after_seconds(future), 100.0)

    def test_receipt_wait_performs_controlled_reload_at_cooldown_expiry(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, interval=.01, watermark=False,
                             receipt_timeout=.6, receipt_poll_interval=.02)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        reloads = []
        adapters.refresh_planner = lambda url: reloads.append(url)
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 60.0,
                             "planner_wait_deadline": time.time() + 0.1})
        outcome = []

        def wait_receipt():
            try:
                outcome.append(runner._wait_for_planner_receipt(operation))
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcome.append(type(exc).__name__)

        thread = threading.Thread(target=wait_receipt)
        thread.start()
        try:
            time.sleep(0.3)
            self.assertEqual(reloads, [runner.planner_url], "one controlled reload at expiry")
            adapters.planner_messages.append({"id": "planner-user-1", "text": "report", "role": "user"})
            thread.join(10)
        finally:
            runner.state["planner_backoff"] = False
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome[0], dict)

    def test_stop_during_cooldown_ends_wait_without_queue_leak(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 600.0,
                             "planner_wait_deadline": time.time() + 600})
        outcome = []

        def wait_receipt():
            try:
                runner._wait_for_planner_receipt(operation)
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcome.append(str(exc))

        thread = threading.Thread(target=wait_receipt)
        thread.start()
        time.sleep(0.1)
        runner.stop_event.set()
        runner.manual_stop_requested = True
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(outcome and "Stopped" in outcome[0])
        record = adapters.acquire_transport({"project_id": "probe", "operation": "probe"})
        self.assertTrue(record, "no queue ownership leaked by the stopped wait")
        adapters.release_transport()

    def test_status_exposes_planner_cooldown_reason_remaining_and_attempt(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.state.update({"planner_backoff": True, "planner_backoff_seconds": 120.0,
                             "planner_backoff_evidence": "confirmed-429",
                             "planner_backoff_attempt": 2,
                             "planner_wait_deadline": time.time() + 100})
        snapshot = runner.status().get("planner_cooldown") or {}
        self.assertEqual(snapshot.get("reason"), "confirmed-429")
        self.assertEqual(snapshot.get("attempt"), 2)
        self.assertGreater(snapshot.get("remaining_seconds"), 90)
        self.assertTrue(snapshot.get("active"))

    def test_refresh_adapter_propagates_passive_http_429_and_retry_after(self):
        def fake_process(command, **kwargs):
            if "verify-refresh" in command:
                return SimpleNamespace(returncode=0, stdout=json.dumps({
                    "ok": True, "conversation_id": "conv1", "messages": [],
                    "passive_http": [{"source": "response", "status": 429, "retry_after": "90",
                                      "url": "https://chatgpt.com/backend-api/conversations/conv1"}]}), stderr="")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        url = "https://chatgpt.com/c/conv1"
        adapter.refresh_planner(url)
        self.assertEqual([row["status"] for row in adapter.last_refresh_http], [429])
        self.assertGreater(adapter._load_limit_remaining(url), 80)

    def test_create_and_rename_planner_session_adapter_ops(self):
        calls = []

        def fake_process(command, **kwargs):
            calls.append(command)
            if "create" in command:
                return SimpleNamespace(returncode=0, stdout=json.dumps({
                    "ok": True, "materialized": True, "conversation_id": "abc",
                    "url": "https://chatgpt.com/g/g-p-x-bot/c/abc"}), stderr="")
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "ok": True, "renamed": True, "conversation_id": "abc",
                "title": "Bot-Dev-7", "previous_title": "New chat"}), stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        created = adapter.create_planner_session(
            "https://chatgpt.com/g/g-p-x-bot", "hello planner")
        self.assertEqual(created["conversation_id"], "abc")
        renamed = adapter.rename_planner_session(created["url"], "Bot-Dev-7")
        self.assertTrue(renamed["renamed"])
        self.assertEqual([call[2] for call in calls], ["create", "rename"])
        failing = LiveAdapters(self.tmp.name, runner=lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stdout=json.dumps({"ok": False, "reason": "nope"}), stderr=""))
        with self.assertRaisesRegex(RuntimeError, "nope"):
            failing.rename_planner_session("https://chatgpt.com/c/abc", "Bot-Dev-7")

    def test_list_planner_titles_adapter_op(self):
        calls = []

        def fake_process(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "ok": True, "titles": [
                    {"conversation_id": "a", "url": "https://chatgpt.com/c/a",
                     "title": "Bot-Dev-7"}]}), stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        rows = adapter.list_planner_titles("https://chatgpt.com/g/g-p-x-bot")
        self.assertEqual(rows[0]["title"], "Bot-Dev-7")
        self.assertEqual(calls[0][2], "titles")

    def test_reset_adapter_propagates_passive_http_429(self):
        def fake_process(command, **kwargs):
            if "planner_tabs.mjs" in str(command):
                return SimpleNamespace(returncode=0, stdout=json.dumps({
                    "ok": True, "conversation_id": "conv1", "closed": [],
                    "opened": "https://chatgpt.com/c/conv1", "ready": True,
                    "passive_http": [{"source": "response", "status": 429, "retry_after": "45"}]}), stderr="")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        url = "https://chatgpt.com/c/conv1"
        adapter.reset_planner_tabs(url)
        self.assertEqual(adapter.last_refresh_http[0]["status"], 429)
        self.assertGreater(adapter._load_limit_remaining(url), 40)

    def test_start_tab_open_429_aborts_before_baselines(self):
        adapters = FakeAdapters()
        adapters.last_refresh_http = [{"source": "response", "status": 429, "retry_after": "90"}]
        runner = self.make(adapters)
        with self.assertRaisesRegex(RuntimeError, "load-limited"):
            runner.start(kickoff=True)
        self.assertFalse(runner.running)
        self.assertFalse(runner._kickoff_pending)
        self.assertEqual(adapters.sent_planner, [])
        steps = {s["id"]: s for s in runner.status()["start_steps"]}
        self.assertEqual(steps["planner_tab"]["state"], "failed")
        self.assertIn("429", steps["planner_tab"]["detail"])
        self.assertEqual(steps["baselines"]["state"], "pending")

    def test_open_adapter_requests_foreground_only_when_asked(self):
        calls = []

        def fake_process(command, **kwargs):
            calls.append(list(command))
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"ok": True, "conversation_id": "conv1", "opened": False,
                 "url": "https://chatgpt.com/c/conv1"}), stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter.cdp_port_reachable = lambda: True
        adapter.open_planner("https://chatgpt.com/c/conv1")
        self.assertNotIn("--foreground", calls[-1])
        adapter.open_planner("https://chatgpt.com/c/conv1", foreground=True)
        self.assertIn("--foreground", calls[-1])

    def test_direct_adapter_ops_use_per_operation_hold_timeouts(self):
        # Direct acquire_transport call sites (open/refresh/reopen/submit)
        # must pass their per-operation hold ceilings, not the 1800s
        # default: the wait budget derives from the hold, so the default
        # made an Open-tab wait expire in ~33min next to a 5min Extract,
        # inverting queue expiry order against FIFO position order.
        grants = []

        def fake_process(command, **kwargs):
            if "submit" in command:
                payload = {"submitted": True, "submission_attempted": True}
            else:
                payload = {"ok": True, "conversation_id": "conv1",
                           "opened": False,
                           "url": "https://chatgpt.com/c/conv1"}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload),
                                   stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter.cdp_port_reachable = lambda: True
        adapter._planner_snapshot = lambda url, mode, require_complete=False: {"ok": True}
        original = adapter.acquire_transport

        def capturing(owner, valid=None, hold_timeout=None):
            record = original(owner, valid, hold_timeout)
            if record:
                grants.append((owner.get("operation"), hold_timeout,
                               record["deadline_at"] - record["started_at"]))
            return record

        adapter.acquire_transport = capturing
        url = "https://chatgpt.com/c/conv1"
        adapter.open_planner(url)
        adapter.refresh_planner(url)
        adapter.reopen_planner(url)
        adapter.submit_message(url, "hello")
        expected = [("open", BROWSER_HOLD_TIMEOUTS["open"]),
                    ("refresh", BROWSER_HOLD_TIMEOUTS["refresh"]),
                    ("reopen", BROWSER_HOLD_TIMEOUTS["reopen"]),
                    ("submit", BROWSER_HOLD_TIMEOUTS["submit"])]
        self.assertEqual([(op, hold) for op, hold, _span in grants], expected)
        for (_op, _hold, span), (_expected_op, expected_hold) in zip(grants, expected):
            self.assertAlmostEqual(span, expected_hold, places=3)

    def test_queued_open_then_extract_fifo_and_extract_deadline_not_earlier(self):
        # Observed mismatch (screenshot 2027-01-01): queued Open tab at
        # Position 1 expired in ~33min while the later Extract at
        # Position 2 expired in ~5min, because the direct open acquire
        # inherited the 1800s default hold. With per-operation holds
        # (open 120s, extract 120s) the later Extract waiter's deadline
        # must not be earlier than the earlier Open-tab waiter's.
        transport = _BrowserTransport()
        transport.acquire({"project_id": "blocker", "operation": "extract"},
                          hold_timeout=BROWSER_HOLD_TIMEOUTS["extract"])
        granted = []

        def waiter(project_id, operation):
            hold = BROWSER_HOLD_TIMEOUTS[operation]
            record = transport.acquire(
                {"project_id": project_id, "operation": operation},
                hold_timeout=hold)
            if record:
                granted.append((project_id, operation))
                transport.release()

        def wait_for_pending(count):
            deadline = time.time() + 5
            while time.time() < deadline:
                pending = transport.status()["pending"]
                if len(pending) >= count:
                    return pending
                time.sleep(0.01)
            self.fail(f"timed out waiting for {count} queued waiter(s)")

        open_thread = threading.Thread(
            target=waiter, args=("open-project", "open"), daemon=True)
        extract_thread = threading.Thread(
            target=waiter, args=("extract-project", "extract"), daemon=True)
        try:
            open_thread.start()
            # Deterministic enqueue order: only start Extract once the
            # Open-tab waiter is visibly queued at Position 1.
            wait_for_pending(1)
            extract_thread.start()
            pending = wait_for_pending(2)
            self.assertEqual(
                [(row["position"], row["project_id"], row["operation"])
                 for row in pending],
                [(1, "open-project", "open"), (2, "extract-project", "extract")])
            self.assertGreaterEqual(pending[1]["wait_deadline_at"],
                                    pending[0]["wait_deadline_at"])
        finally:
            transport.release()
            open_thread.join(5)
            extract_thread.join(5)
        self.assertFalse(open_thread.is_alive())
        self.assertFalse(extract_thread.is_alive())
        self.assertEqual(granted, [("open-project", "open"),
                                   ("extract-project", "extract")])

    def test_background_open_respects_shared_queue_across_slots(self):
        adapters = FakeAdapters()
        first = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-a", "ses_a",
                            adapters, interval=.01, watermark=False)
        second = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-b", "ses_b",
                             adapters, interval=.01, watermark=False)
        order = []
        release = threading.Event()

        def hold():
            with first._browser_op("hold"):
                order.append("hold-start")
                release.wait(5)
                order.append("hold-end")

        def queued_open():
            with second._browser_op("open"):
                order.append("open")

        holder = threading.Thread(target=hold)
        holder.start()
        time.sleep(0.1)
        opener = threading.Thread(target=queued_open)
        opener.start()
        time.sleep(0.1)
        self.assertEqual(order, ["hold-start"])
        release.set()
        holder.join(10)
        opener.join(10)
        self.assertEqual(order, ["hold-start", "hold-end", "open"])

    def test_background_submit_flag_is_opt_in(self):
        calls = []

        def fake_process(command, **kwargs):
            calls.append(list(command))
            if "submit" in command:
                return SimpleNamespace(returncode=0, stdout=json.dumps(
                    {"ok": True, "submitted": True, "submission_attempted": True,
                     "filled_verified": True, "conversation_id": "conv1"}), stderr="")
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"ok": True, "cleared": True, "conversation_id": "conv1"}), stderr="")

        url = "https://chatgpt.com/c/conv1"
        foreground = LiveAdapters(self.tmp.name, runner=fake_process)
        foreground.submit_message(url, "hello")
        self.assertNotIn("--background", calls[-1])
        foreground.clear_planner_draft(url, "sha")
        self.assertNotIn("--background", calls[-1])
        background = LiveAdapters(self.tmp.name, runner=fake_process, background_submit=True)
        background.submit_message(url, "hello")
        self.assertIn("--background", calls[-1])
        background.clear_planner_draft(url, "sha")
        self.assertIn("--background", calls[-1])

    def test_submission_attempt_is_durable_before_node_boundary(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        seen = {}
        original = adapters.submit_message

        def submit(url, text, background=None, method=None):
            seen["uncertain"] = dict(runner._read_pair_journal().get("uncertain") or {})
            return original(url, text, background=background, method=method)

        adapters.submit_message = submit
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_planner(operation)
        self.assertEqual(seen["uncertain"].get("operation_id"), operation["operation_id"])
        self.assertTrue(seen["uncertain"].get("submission_attempted"),
                        "attempt evidence must exist on disk before the Node call")

    def test_cli_crash_without_output_keeps_submission_attempted(self):
        def fake_process(command, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="segfault")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        with self.assertRaises(PlannerSubmissionError) as caught:
            adapter.submit_message("https://chatgpt.com/c/conv1", "hello")
        self.assertTrue(caught.exception.submission_attempted,
                        "a crash without a payload must stay conservative")

    def test_restart_does_not_restore_an_attempted_delivery(self):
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

    def test_enter_without_bubble_fences_without_resend(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 1000
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=.05, receipt_poll_interval=.005)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        before_worker = runner.state.get("last_worker_id")
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            runner._submit_and_confirm_planner(operation)
        self.assertEqual(len(adapters.sent_planner), 1, "exactly one submission attempt")
        self.assertEqual(runner.state.get("last_worker_id"), before_worker,
                         "watermark advances only after confirmed delivery")
        journal = runner._read_pair_journal()
        self.assertEqual((journal.get("uncertain") or {}).get("operation_id"),
                         operation["operation_id"])

    def test_stop_after_enter_before_receipt_requires_reconciliation(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 1000
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=5, receipt_poll_interval=.02)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        operation["submission_attempted"] = True
        runner._begin_operation(operation)
        outcome = []

        def wait_receipt():
            try:
                runner._wait_for_planner_receipt(operation)
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcome.append(str(exc))

        thread = threading.Thread(target=wait_receipt)
        thread.start()
        time.sleep(0.1)
        runner.stop_event.set()
        runner.manual_stop_requested = True
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(outcome and "Stopped" in outcome[0])
        journal = runner._read_pair_journal()
        self.assertEqual((journal.get("uncertain") or {}).get("operation_id"),
                         operation["operation_id"])
        runner.state.update({"phase": "paused", "pending": operation})
        self.assertEqual(runner.resume(), {"ok": False, "status": "reconciliation_required"})

    def test_in_flight_operation_keeps_its_captured_submission_mode(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        adapters.background_submit = True  # toggled after the operation captured its mode
        adapters.background_method = "dom-click"
        operation = runner._new_operation("terminalbot_to_planner", "kickoff-test", "prompt please")
        operation["submission_mode"] = "foreground"
        operation["submission_method"] = "enter"
        runner._submit_and_confirm_planner(operation)
        self.assertEqual(adapters.submitted_background, [False])
        self.assertEqual(adapters.submitted_methods, ["enter"])
        fresh = runner._new_operation("terminalbot_to_planner", "kickoff-two", "prompt again")
        runner._submit_and_confirm_planner(fresh)
        self.assertEqual(adapters.submitted_background[-1], True)
        self.assertEqual(adapters.submitted_methods[-1], "dom-click")

    def test_submission_mode_and_method_are_logged(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        original = adapters.submit_message

        def submit(url, text, background=None, method=None):
            return {**original(url, text, background=background, method=method), "method": "enter"}

        adapters.submit_message = submit
        operation = runner._new_operation("terminalbot_to_planner", "kickoff-test", "prompt please")
        runner._submit_and_confirm_planner(operation)
        messages = [row.get("message") or "" for row in runner.state["activity"]]
        self.assertTrue(any("Planner submission method: enter (foreground mode)" in m
                            for m in messages), messages)

    def test_draft_clearing_uses_the_operations_captured_mode(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        cleared = []
        adapters.background_submit = True
        adapters.clear_planner_draft = lambda url, sha, background=None: cleared.append(background) or True
        runner._attributed_stale_draft = lambda operation: ("draft-sha", "draft-sha")
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["submission_mode"] = "foreground"
        self.assertTrue(runner._try_clear_attributed_stale_draft(operation, set()))
        operation["submission_mode"] = "background"
        self.assertTrue(runner._try_clear_attributed_stale_draft(operation, set()))
        self.assertEqual(cleared, [False, True])

    def test_clear_draft_background_override(self):
        calls = []

        def fake_process(command, **kwargs):
            calls.append(list(command))
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"ok": True, "cleared": True, "conversation_id": "conv1"}), stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process, background_submit=True)
        url = "https://chatgpt.com/c/conv1"
        adapter.clear_planner_draft(url, "sha", background=False)
        self.assertNotIn("--background", calls[-1])
        adapter.clear_planner_draft(url, "sha")
        self.assertIn("--background", calls[-1])

    def test_early_send_diagnosis_reports_once_without_resubmission(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 1000
        draft_reads = []
        transport_ops = []
        original_acquire = adapters.acquire_transport

        def acquire(owner, valid=None, hold_timeout=None):
            transport_ops.append(owner.get("operation"))
            return original_acquire(owner, valid, hold_timeout)

        adapters.acquire_transport = acquire
        adapters.read_planner_draft = lambda url: (draft_reads.append(url), adapters.planner_draft)[1]
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=.05, receipt_poll_interval=.005,
                             early_diagnosis_seconds=0.0)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        adapters.planner_draft = operation["text"]
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            runner._wait_for_planner_receipt(operation)
        self.assertEqual(len(draft_reads), 1, "at most one diagnostic probe")
        self.assertIn("draft", transport_ops, "the draft probe must use the shared browser queue")
        messages = [row["message"] for row in runner.state["activity"]]
        self.assertIn("Send not observed — composer intact, no matching receipt.", messages)
        self.assertEqual(runner.state["send_diagnosis"]["message"],
                         "Send not observed — composer intact, no matching receipt.")
        requests = [r for r in runner._read_pair_journal().get("recovery_requests") or []
                    if r.get("source") == "planner-send-unconfirmed"]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get("status"), "open")
        self.assertEqual(adapters.sent_planner, [], "diagnosis never resubmits")

    def test_delayed_receipt_clears_early_send_diagnosis_without_resubmission(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 4
        draft_reads = []
        adapters.read_planner_draft = lambda url: (draft_reads.append(url), adapters.planner_draft)[1]
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=2, receipt_poll_interval=.01,
                             early_diagnosis_seconds=0.0)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        adapters.planner_draft = operation["text"]
        runner._begin_operation(operation)
        runner._submit_and_confirm_planner(operation)
        self.assertEqual(len(adapters.sent_planner), 1)
        diagnosis = runner.state.get("send_diagnosis") or {}
        self.assertEqual(diagnosis.get("state"), "confirmed")
        self.assertEqual(diagnosis.get("source"), "delayed")
        requests = [r for r in runner._read_pair_journal().get("recovery_requests") or []
                    if r.get("source") == "planner-send-unconfirmed"]
        self.assertTrue(requests and requests[-1].get("status") == "closed")
        self.assertEqual(len(draft_reads), 1)

    def test_early_diagnosis_wakes_at_threshold_not_at_receipt_poll_interval(self):
        adapters = FakeAdapters()
        adapters.auto_ack = False
        adapters.delay_receipt_polls = 1000
        reads = []
        adapters.read_planner_draft = lambda url: (reads.append(url), adapters.planner_draft)[1]
        runner = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", "ses_one",
                             adapters, receipt_timeout=5, receipt_poll_interval=5,
                             early_diagnosis_seconds=0.1)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        adapters.planner_draft = operation["text"]
        thread = threading.Thread(target=lambda: self.assertRaises(
            RuntimeError, runner._wait_for_planner_receipt, operation))
        thread.start()
        try:
            self.assertTrue(self.wait_for(lambda: len(reads) == 1, timeout=2),
                            "diagnosis must wake at its threshold, not after the 5s poll")
        finally:
            runner.stop_event.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def test_transport_metrics_count_executed_coalesced_and_waiting(self):
        transport = _BrowserTransport()
        transport.acquire({"project_id": "p1", "operation": "extract"})
        transport.release()
        metrics = transport.status()["metrics"]
        self.assertEqual(metrics["executed"].get("extract"), 1)
        holder_ready = threading.Event()
        release = threading.Event()

        def hold():
            transport.acquire({"project_id": "p2", "operation": "submit", "coalesce_key": "k1"})
            holder_ready.set()
            release.wait(5)
            transport.release()

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(holder_ready.wait(5))
        self.assertFalse(transport.acquire({"project_id": "p2", "operation": "submit", "coalesce_key": "k1"}))
        release.set()
        thread.join(5)
        self.assertEqual(transport.status()["metrics"]["coalesced"], 1)

    def _reorder_fixture(self, specs, owner_hold=10.0):
        """Owner thread plus queued waiter threads; returns fixture dict."""
        transport = _BrowserTransport()
        granted = []
        release_owner = threading.Event()
        holder_ready = threading.Event()

        def hold():
            transport.acquire({"project_id": "owner-proj",
                               "planner_url": "https://chatgpt.com/c/owner",
                               "operation": "extract", "coalesce_key": "owner"},
                              hold_timeout=owner_hold)
            holder_ready.set()
            release_owner.wait(10)
            transport.release()

        owner_thread = threading.Thread(target=hold)
        owner_thread.start()
        self.assertTrue(holder_ready.wait(5))

        def waiter(spec):
            owner = {"project_id": spec.get("project_id", "p1"),
                     "operation": spec["operation"],
                     "coalesce_key": f"wait-{spec['name']}"}
            if not spec.get("no_binding"):
                owner["planner_url"] = f"https://chatgpt.com/c/{spec['name']}"
            record = transport.acquire(owner, hold_timeout=spec.get("hold", 120.0))
            if record:
                granted.append(spec["name"])
                transport.release()

        threads = []
        for spec in specs:
            t = threading.Thread(target=waiter, args=(spec,))
            t.start()
            threads.append(t)
        self.assertTrue(self.wait_for(
            lambda: len(transport.status()["pending"]) == len(specs), timeout=5))
        return {"transport": transport, "granted": granted,
                "release_owner": release_owner, "owner_thread": owner_thread,
                "threads": threads}

    def _reorder_snapshot(self, transport):
        return [(e["request_id"], e["wait_deadline_at"], e.get("wait_cap_at"))
                for e in transport.status()["pending"]]

    def _reorder_finish(self, fx):
        fx["release_owner"].set()
        fx["owner_thread"].join(5)
        for t in fx["threads"]:
            t.join(5)
        self.assertFalse(fx["owner_thread"].is_alive())
        for t in fx["threads"]:
            self.assertFalse(t.is_alive())

    def _reorder_names(self, transport):
        return [((e.get("planner_url") or e.get("operation") or "").rsplit("/", 1)[-1])
                for e in transport.status()["pending"]]

    def _reorder_request_id(self, transport, name):
        return next(e["request_id"] for e in transport.status()["pending"]
                    if (e.get("planner_url") or "").rsplit("/", 1)[-1] == name)

    def test_transport_reorder_adjacent_moves_change_grant_order(self):
        fx = self._reorder_fixture([
            {"name": "alpha", "operation": "extract", "hold": 30.0},
            {"name": "beta", "operation": "title", "hold": 30.0},
            {"name": "gamma", "operation": "draft", "hold": 30.0},
        ], owner_hold=120.0)
        try:
            transport = fx["transport"]
            gamma = self._reorder_request_id(transport, "gamma")
            moved, reason = transport.reorder_waiter(gamma, -1)
            self.assertEqual((moved, reason), (True, "moved"))
            self.assertEqual(self._reorder_names(transport), ["alpha", "gamma", "beta"])
            moved, reason = transport.reorder_waiter(gamma, -1)
            self.assertEqual((moved, reason), (True, "moved"))
            self.assertEqual(self._reorder_names(transport), ["gamma", "alpha", "beta"])
            self.assertEqual(transport.status()["metrics"]["reordered"], 2)
        finally:
            self._reorder_finish(fx)
        self.assertEqual(fx["granted"], ["gamma", "alpha", "beta"])

    def test_transport_reorder_adjacent_swap_matrix_and_atomic_refusals(self):
        cases = [
            # (label, specs, mover, direction, expected_moved)
            ("promote submit over poll",
             [{"name": "poll", "operation": "extract"}, {"name": "deliver", "operation": "submit"}],
             "deliver", -1, True),
            ("promote receipt over poll",
             [{"name": "poll", "operation": "extract"}, {"name": "confirm", "operation": "receipt"}],
             "confirm", -1, True),
            ("demote submit refused",
             [{"name": "deliver", "operation": "submit"}, {"name": "poll", "operation": "extract"}],
             "deliver", 1, False),
            ("poll cannot cross submit upward",
             [{"name": "deliver", "operation": "submit"}, {"name": "poll", "operation": "extract"}],
             "poll", -1, False),
            ("poll cannot cross submit downward",
             [{"name": "poll", "operation": "extract"}, {"name": "deliver", "operation": "submit"}],
             "poll", 1, False),
            ("protected FIFO preserved",
             [{"name": "first", "operation": "submit"}, {"name": "second", "operation": "submit"}],
             "second", -1, False),
            ("unknown operation is a barrier",
             [{"name": "mystery", "operation": "mystery-op"}, {"name": "poll", "operation": "extract"}],
             "poll", -1, False),
            ("unknown operation cannot move",
             [{"name": "poll", "operation": "extract"}, {"name": "mystery", "operation": "mystery-op"}],
             "mystery", -1, False),
            ("unprotected swap allowed",
             [{"name": "one", "operation": "extract"}, {"name": "two", "operation": "title"}],
             "two", -1, True),
            ("binding-less global entry is a barrier",
             [{"name": "global", "operation": "chrome_restart", "no_binding": True},
              {"name": "poll", "operation": "extract"}],
             "poll", -1, False),
        ]
        for label, specs, mover, direction, expected in cases:
            with self.subTest(label=label):
                fx = self._reorder_fixture(specs)
                try:
                    transport = fx["transport"]
                    before = self._reorder_snapshot(transport)
                    moved, _reason = transport.reorder_waiter(
                        self._reorder_request_id(transport, mover), direction)
                    self.assertEqual(moved, expected)
                    if not expected:
                        self.assertEqual(self._reorder_snapshot(transport), before,
                                         "refusal must leave order and deadlines unchanged")
                finally:
                    self._reorder_finish(fx)

    def test_transport_reorder_boundaries_stale_and_owner_refused(self):
        fx = self._reorder_fixture([
            {"name": "alpha", "operation": "extract"},
            {"name": "beta", "operation": "title"},
        ])
        try:
            transport = fx["transport"]
            before = self._reorder_snapshot(transport)
            alpha = self._reorder_request_id(transport, "alpha")
            beta = self._reorder_request_id(transport, "beta")
            owner_request = transport.status()["owner"]["request_id"]
            for request_id, direction in [(alpha, -1), (beta, 1), ("missing-id", -1), (owner_request, 1)]:
                moved, _reason = transport.reorder_waiter(request_id, direction)
                self.assertFalse(moved)
                self.assertEqual(self._reorder_snapshot(transport), before)
            self.assertIsNotNone(transport.status()["owner"])
        finally:
            self._reorder_finish(fx)

    def test_transport_reorder_repeated_demotions_respect_frozen_cap(self):
        specs = [{"name": "mover", "operation": "extract", "hold": 60.0}] + [
            {"name": f"cross{i}", "operation": "tab-state", "hold": 45.0} for i in range(3)]
        fx = self._reorder_fixture(specs)
        try:
            transport = fx["transport"]
            mover = self._reorder_request_id(transport, "mover")
            previous = {rid: deadline for rid, deadline, _cap in self._reorder_snapshot(transport)}
            caps = {rid: cap for rid, _d, cap in self._reorder_snapshot(transport)}
            moves = 0
            for _ in range(6):
                before_names = self._reorder_names(transport)
                before_state = self._reorder_snapshot(transport)
                moved, reason = transport.reorder_waiter(mover, 1)
                if not moved:
                    self.assertEqual(reason, "cap_exceeded")
                    self.assertEqual(self._reorder_snapshot(transport), before_state,
                                     "cap refusal must be atomic")
                    break
                moves += 1
                self.assertEqual(self._reorder_names(transport).index("mover"),
                                 before_names.index("mover") + 1)
                for rid, deadline, cap in self._reorder_snapshot(transport):
                    self.assertGreaterEqual(deadline, previous[rid], "deadlines never decrease")
                    self.assertLessEqual(deadline, cap, "deadline never exceeds frozen cap")
                    self.assertEqual(cap, caps[rid], "cap is frozen at enqueue")
                    previous[rid] = deadline
            else:
                self.fail("repeated demotions never hit the frozen cap")
            self.assertGreaterEqual(moves, 1)
            self.assertLess(moves, 5)
        finally:
            self._reorder_finish(fx)

    def test_transport_reorder_projection_includes_grace_for_live_owner(self):
        # Owner (10s hold) is still before its deadline, yet the watchdog
        # may retain it through deadline+grace (60s). Projected grant for
        # the mover after one demotion across a 130s crosser is
        # owner_deadline + grace + 130s, beyond the mover cap
        # (original deadline ~130s + 60s allowance); without grace it
        # would appear to fit. The move must refuse atomically.
        fx = self._reorder_fixture([
            {"name": "mover", "operation": "extract", "hold": 60.0},
            {"name": "crosser", "operation": "tab-state", "hold": 130.0},
        ])
        try:
            transport = fx["transport"]
            owner = transport.status()["owner"]
            self.assertIsNotNone(owner)
            self.assertGreater(owner["deadline_at"], time.time(),
                               "owner must still be before its deadline for this boundary case")
            before = self._reorder_snapshot(transport)
            moved, reason = transport.reorder_waiter(
                self._reorder_request_id(transport, "mover"), 1)
            self.assertEqual((moved, reason), (False, "cap_exceeded"))
            self.assertEqual(self._reorder_snapshot(transport), before)
        finally:
            self._reorder_finish(fx)

    def test_transport_reorder_refused_while_fence_active(self):
        fx = self._reorder_fixture([
            {"name": "alpha", "operation": "extract"},
            {"name": "beta", "operation": "title"},
        ])
        try:
            transport = fx["transport"]
            transport.note_termination_unverified("test fence")
            before = self._reorder_snapshot(transport)
            moved, reason = transport.reorder_waiter(
                self._reorder_request_id(transport, "beta"), -1)
            self.assertEqual((moved, reason), (False, "fence_active"))
            self.assertEqual(self._reorder_snapshot(transport), before)
            transport.clear_termination_fence()
            moved, reason = transport.reorder_waiter(
                self._reorder_request_id(transport, "beta"), -1)
            self.assertEqual((moved, reason), (True, "moved"))
        finally:
            self._reorder_finish(fx)

    def test_hold_timeout_never_releases_while_owner_thread_is_alive(self):
        transport = _BrowserTransport()
        holder_ready = threading.Event()
        release = threading.Event()

        def hold():
            transport.acquire({"project_id": "p1", "operation": "submit"})
            holder_ready.set()
            release.wait(5)
            transport.release()

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(holder_ready.wait(5))
        try:
            retired = transport.enforce_timeouts(now=time.time() + TRANSPORT_HOLD_TIMEOUT + 10)
            self.assertIsNotNone(retired)
            self.assertIsNotNone(transport.status()["owner"],
                                 "a live owner thread keeps ownership past the deadline")
        finally:
            release.set()
            thread.join(5)

    def test_shared_observation_coalesces_inflight_reads(self):
        adapter = LiveAdapters(self.tmp.name)
        calls = []
        started = threading.Event()
        release = threading.Event()

        def loader():
            calls.append(1)
            started.set()
            release.wait(5)
            return "observed"

        results = []

        def call():
            results.append(adapter.shared_observation(("extract", "url"), loader))

        first = threading.Thread(target=call)
        first.start()
        self.assertTrue(started.wait(5))
        second = threading.Thread(target=call)
        second.start()
        time.sleep(0.1)
        release.set()
        first.join(5)
        second.join(5)
        self.assertEqual(len(calls), 1, "identical in-flight observation runs once")
        self.assertEqual(results, ["observed", "observed"])

    def test_concurrent_kickoff_submissions_serialize(self):
        adapters = _OverlapAdapters()
        first = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-a", "ses_a",
                            adapters, interval=.01, watermark=False)
        second = RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner-b", "ses_b",
                             adapters, interval=.01, watermark=False)
        threads = []
        for runner in (first, second):
            def kick(target=runner):
                try:
                    target._send_startup_kickoff()
                except Exception:  # noqa: BLE001 - receipt ambiguity is not the queue property under test
                    pass
            threads.append(threading.Thread(target=kick))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(adapters.max_submit_active, 1)

    def test_conversation_cooldown_is_shared_across_engines(self):
        adapters = LiveAdapters(self.tmp.name)
        one = RelayRunner(self.tmp.name, "https://chatgpt.com/c/shared", "ses_one",
                          adapters, interval=.01, watermark=False)
        two = RelayRunner(self.tmp.name, "https://chatgpt.com/c/shared", "ses_two",
                          adapters, interval=.01, watermark=False)
        one._note_planner_backoff(evidence="confirmed-429")
        self.assertTrue(two._planner_cooldown_active())
        reads = []
        adapters.planner_latest = lambda url: reads.append(url) or {
            "id": None, "text": "", "role": "other", "completed": True}
        two._planner_turn()
        self.assertEqual(reads, [], "shared conversation cooldown suspends the other slot")

    def test_draft_attribution_receipt_read_uses_queue(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        adapters.planner_draft = "draft text"
        entry = {"operation_id": "op-1", "direction": "worker_to_planner", "source_id": "w1",
                 "text": "draft text",
                 "payload_sha256": hashlib.sha256("draft text".encode("utf8")).hexdigest(),
                 "planner_url": runner.planner_url, "worker_session": runner.worker_session}
        journal = runner._read_pair_journal()
        journal["uncertain"] = dict(entry)
        runner._write_pair_journal(journal)
        ops = []
        original = adapters.acquire_transport
        adapters.acquire_transport = lambda owner, valid=None, hold_timeout=None: (
            ops.append(owner.get("operation")), original(owner, valid, hold_timeout))[1]
        current = runner._new_operation("worker_to_planner", "w2", "new payload")
        runner._attributed_stale_draft(current)
        self.assertIn("receipt", ops)

    def test_lifecycle_verify_paths_use_shared_queue(self):
        source = (Path(__file__).resolve().parent / "relayx_runner.py").read_text(encoding="utf8")
        self.assertIn('with self._browser_op("resume-verify"):', source)
        self.assertIn('with self._browser_op("resume-baseline"):', source)
        self.assertGreaterEqual(source.count('with self._browser_op("verify"):'), 2)

    def test_shared_observation_frequency_control_and_metrics(self):
        adapter = LiveAdapters(self.tmp.name)
        executed = []

        def loader(tag):
            def load():
                executed.append(tag)
                return tag
            return load

        # 10 equivalent sequential observations inside one polling interval.
        results = [adapter.shared_observation(("extract", "url"), loader("poll"), min_interval=5.0)
                   for _ in range(10)]
        self.assertEqual(executed, ["poll"])
        self.assertEqual(results, ["poll"] * 10)
        metrics = adapter.observation_metrics()
        self.assertEqual(metrics["executed"].get("extract"), 1)
        self.assertEqual(metrics["throttled"].get("extract"), 9)
        # Unrelated conversation is independent.
        adapter.shared_observation(("extract", "other-url"), loader("other"), min_interval=5.0)
        self.assertEqual(executed, ["poll", "other"])
        # Invalidation prevents reuse after submission/navigation/etc.
        adapter.invalidate_observations("submission")
        adapter.shared_observation(("extract", "url"), loader("after"), min_interval=5.0)
        self.assertEqual(executed, ["poll", "other", "after"])
        # Repeated unhealthy-tab observations are throttled per operation.
        for _ in range(5):
            adapter.shared_observation(("tab-state", "url"), loader("tab"), min_interval=10.0)
        self.assertEqual(executed.count("tab"), 1)
        # A completed Planner response is never missed: after the interval a
        # fresh observation executes and returns the new value.
        adapter.shared_observation(("extract", "url"), loader("stale"), min_interval=0.02)
        time.sleep(0.03)
        fresh = adapter.shared_observation(("extract", "url"), loader("fresh"), min_interval=0.02)
        self.assertEqual(fresh, "fresh")
        final = adapter.observation_metrics()
        self.assertEqual(final["throttled"].get("extract"), 10)
        self.assertGreaterEqual(final["executed"].get("extract"), 4)
        # Queue metrics and observation metrics stay separate.
        transport_metrics = adapter.transport_status()["metrics"]
        self.assertIn("waiting", transport_metrics)
        self.assertNotIn("throttled", transport_metrics)
        self.assertNotIn("wait_seconds_total", final)

    def test_shared_observation_discards_inflight_result_after_binding_change(self):
        adapter = LiveAdapters(self.tmp.name)
        calls = []
        started = threading.Event()
        release = threading.Event()
        counter = {"old": 0}

        def loader(tag):
            def load():
                if tag == "old":
                    counter["old"] += 1
                    label = f"old-{counter['old']}"
                    calls.append(label)
                    if counter["old"] == 1:
                        started.set()
                        release.wait(5)
                    return label
                calls.append(tag)
                return tag
            return load

        results = []
        first = threading.Thread(target=lambda: results.append(
            adapter.shared_observation(("extract", "url"), loader("old"))))
        first.start()
        self.assertTrue(started.wait(5))
        second = threading.Thread(target=lambda: results.append(
            adapter.shared_observation(("extract", "url"), loader("new"))))
        second.start()
        time.sleep(0.1)
        adapter.invalidate_observations("binding change")
        release.set()
        first.join(5)
        second.join(5)
        self.assertNotIn("old-1", results, "the stale in-flight result is never delivered")
        self.assertIn("old-2", results, "the original caller re-observes")
        self.assertIn("new", results)

    def test_queued_duplicate_observations_execute_once(self):
        adapter = LiveAdapters(self.tmp.name)
        calls = []
        started = threading.Event()
        release = threading.Event()

        def loader():
            calls.append(1)
            started.set()
            release.wait(5)
            return "shared"

        results = []

        def call():
            results.append(adapter.shared_observation(("extract", "url"), loader))

        first = threading.Thread(target=call)
        first.start()
        self.assertTrue(started.wait(5))
        followers = [threading.Thread(target=call) for _ in range(3)]
        for thread in followers:
            thread.start()
        time.sleep(0.1)
        release.set()
        first.join(5)
        for thread in followers:
            thread.join(5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, ["shared"] * 4)

    def test_bounded_runner_terminates_hung_subprocess(self):
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            _bounded_subprocess_run([sys.executable, "-c", "import time; time.sleep(30)"],
                                    timeout=0.2, capture_output=True, text=True)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("SIGTERM", str(caught.exception.stderr))

    def test_bounded_runner_kills_sigterm_resistant_subprocess(self):
        code = ("import signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('ready', flush=True); time.sleep(30)")
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            _bounded_subprocess_run([sys.executable, "-c", code], timeout=0.3,
                                    grace=0.2, reap_timeout=5,
                                    capture_output=True, text=True)
        self.assertLess(time.monotonic() - started, 10)
        evidence = str(caught.exception.stderr)
        self.assertIn("SIGKILL", evidence)
        self.assertIn("reaped", evidence)

    def test_termination_unverified_retains_ownership(self):
        class Unkillable:
            pid = 424242

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired(cmd="adapter", timeout=timeout)

        with mock.patch("relayx_runner.os.killpg") as killpg:
            killpg.return_value = None
            with self.assertRaisesRegex(BrowserTerminationUnverified, "ownership retained"):
                _terminate_owned_process_group(Unkillable(), grace=0.01, reap_timeout=0.01)
        self.assertGreaterEqual(killpg.call_count, 1)

    def test_nested_browser_operation_cannot_extend_expired_deadline(self):
        transport = _BrowserTransport()
        transport.acquire({"project_id": "p", "operation": "submit"}, hold_timeout=0.05)
        try:
            time.sleep(0.06)
            with self.assertRaises(BrowserOperationCancelled):
                transport.acquire({"project_id": "p", "operation": "receipt"})
        finally:
            transport.release()

    def test_watchdog_retires_dead_owner_and_surfaces_excessive_wait(self):
        transport = _BrowserTransport()
        transport._watchdog_interval = 0.01
        transport._excessive_wait_seconds = 0.01

        def dead_owner():
            transport.acquire({"project_id": "p", "operation": "extract"}, hold_timeout=0.05)
            # exits without releasing: simulated crashed holder

        thread = threading.Thread(target=dead_owner)
        thread.start()
        thread.join(5)
        time.sleep(0.5)
        self.assertIsNone(transport._owner_ident, "watchdog retired the dead owner")
        metrics = transport.status()["metrics"]
        self.assertGreaterEqual(metrics["expired"], 1)
        holder_ready = threading.Event()
        release = threading.Event()

        def hold():
            transport.acquire({"project_id": "q", "operation": "submit"})
            holder_ready.set()
            release.wait(5)
            transport.release()

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(holder_ready.wait(5))
        record = transport.acquire({"project_id": "r", "operation": "extract"})
        self.assertTrue(record)
        transport.release()
        release.set()
        holder.join(5)
        self.assertGreaterEqual(transport.status()["metrics"]["excessive_wait"], 1)

    def test_nested_operation_receives_only_remaining_budget(self):
        calls = []
        adapter = LiveAdapters(self.tmp.name, runner=lambda *a, **k: (
            calls.append(a), SimpleNamespace(returncode=0, stdout="{}", stderr=""))[1])
        url = "https://chatgpt.com/c/conv1"
        adapter.acquire_transport({"planner_url": url, "operation": "submit"}, hold_timeout=0.05)
        try:
            budget = adapter._transport.remaining_budget()
            self.assertIsNotNone(budget)
            self.assertLessEqual(budget, 0.05)
            with self.assertRaisesRegex(RuntimeError, "deadline is too close"):
                adapter.submit_message(url, "hello")
        finally:
            adapter.release_transport()
        self.assertEqual(calls, [], "no subprocess starts near the transaction deadline")

    def test_termination_verifies_the_group_not_only_the_leader(self):
        leader = ("import subprocess, sys, time\n"
                  "subprocess.Popen([sys.executable, '-c', "
                  "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
                  "time.sleep(30)\n")
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            _bounded_subprocess_run([sys.executable, "-c", leader], timeout=0.3,
                                    grace=0.2, reap_timeout=5,
                                    capture_output=True, text=True)
        evidence = str(caught.exception.stderr)
        self.assertIn("group-gone", evidence)
        self.assertNotIn("UNVERIFIED", evidence)

    def test_termination_fence_blocks_ownership_until_group_gone(self):
        transport = _BrowserTransport()
        transport.note_termination_unverified("group stuck", pid=424242)
        order = []

        def waiter():
            transport.acquire({"project_id": "b", "operation": "extract"})
            order.append("acquired")
            transport.release()

        def killpg(pid, sig):
            if sig == 0:
                if state["alive"]:
                    raise OSError("group still exists")
                raise ProcessLookupError()
            return None

        state = {"alive": True}
        with mock.patch("relayx_runner.os.killpg", side_effect=killpg):
            thread = threading.Thread(target=waiter)
            thread.start()
            time.sleep(0.2)
            self.assertEqual(order, [], "a dead owner cannot bypass the fence")
            state["alive"] = False
            thread.join(6)
        self.assertEqual(order, ["acquired"])
        self.assertGreaterEqual(transport.status()["metrics"]["termination_recovered"], 1)

    def test_stop_during_active_subprocess_keeps_ownership_until_release(self):
        adapters = FakeAdapters()
        first = RelayRunner(self.tmp.name, "https://chatgpt.com/c/a", "ses_a",
                            adapters, interval=.01, watermark=False)
        second = RelayRunner(self.tmp.name, "https://chatgpt.com/c/b", "ses_b",
                             adapters, interval=.01, watermark=False)
        order = []

        def running_slot():
            with first._browser_op("extract"):
                order.append("a-start")
                time.sleep(0.3)
                order.append("a-end")

        def queued_slot():
            with second._browser_op("extract"):
                order.append("b")

        a = threading.Thread(target=running_slot)
        a.start()
        time.sleep(0.05)
        b = threading.Thread(target=queued_slot)
        b.start()
        time.sleep(0.05)
        first.stop_event.set()
        first.manual_stop_requested = True
        a.join(5)
        b.join(5)
        self.assertEqual(order, ["a-start", "a-end", "b"],
                         "ownership is retained while the subprocess may still execute")

    def test_second_invalidation_during_reobservation_is_rejected(self):
        adapter = LiveAdapters(self.tmp.name)
        old_started, old_release = threading.Event(), threading.Event()
        retry_started, retry_release = threading.Event(), threading.Event()
        calls = []

        def loader(tag):
            def load():
                calls.append(tag)
                if tag == "old":
                    old_started.set()
                    old_release.wait(5)
                if tag == "retry":
                    retry_started.set()
                    retry_release.wait(5)
                return tag
            return load

        outcomes = []

        def follower():
            try:
                adapter.shared_observation(("extract", "url"), loader("retry"))
                outcomes.append("returned")
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcomes.append(type(exc).__name__)

        leader = threading.Thread(target=lambda: adapter.shared_observation(
            ("extract", "url"), loader("old")))
        leader.start()
        self.assertTrue(old_started.wait(5))
        thread = threading.Thread(target=follower)
        thread.start()
        time.sleep(0.05)
        adapter.invalidate_observations("first")
        old_release.set()
        self.assertTrue(retry_started.wait(5))
        adapter.invalidate_observations("second")
        retry_release.set()
        leader.join(5)
        thread.join(5)
        self.assertIn("retry", calls)
        self.assertEqual(outcomes, ["BrowserOperationCancelled"],
                         "a second invalidation must reject, never deliver")

    def test_browser_failure_backoff_is_bounded_and_resets(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        healthy = {"on": False}

        def planner_latest(url):
            if not healthy["on"] and url.endswith("/planner"):
                raise subprocess.TimeoutExpired(cmd="adapter", timeout=75, stderr="generic hang")
            return {"id": "planner-recovered", "text": "hello",
                    "role": "assistant", "completed": True}

        adapters.planner_latest = planner_latest
        runner._planner_turn()
        self.assertEqual(runner.state.get("browser_failure_backoff"), 15.0)
        runner.state["planner_wait_deadline"] = time.time() - 1
        runner._planner_turn()
        self.assertEqual(runner.state.get("browser_failure_backoff"), 30.0)
        runner.state["planner_wait_deadline"] = time.time() - 1
        runner._planner_turn()
        self.assertEqual(runner.state.get("browser_failure_backoff"), 60.0)
        # Documented gap: the backoff is engine-local. Another slot on the same
        # conversation can observe immediately; only the 429 cooldown is
        # conversation-scoped and shared.
        other = RelayRunner(self.tmp.name, "https://chatgpt.com/c/other", "ses_other",
                            adapters, interval=.01, watermark=False)
        other.state["last_planner_id"] = "planner-recovered"
        other._planner_turn()
        self.assertIsNone(other.state.get("browser_failure_backoff"))
        healthy["on"] = True
        runner.state["last_planner_id"] = "planner-recovered"
        runner.state["planner_wait_deadline"] = time.time() - 1
        runner._planner_turn()
        self.assertIsNone(runner.state.get("browser_failure_backoff"))

    def test_hung_extraction_releases_queue_to_other_slot(self):
        adapters = FakeAdapters()
        slot_a = RelayRunner(self.tmp.name, "https://chatgpt.com/c/a", "ses_a",
                             adapters, interval=.01, watermark=False)
        slot_b = RelayRunner(self.tmp.name, "https://chatgpt.com/c/b", "ses_b",
                             adapters, interval=.01, watermark=False)
        timings = {}

        def hung_extraction():
            started = time.monotonic()
            try:
                with slot_a._browser_op("extract"):
                    _bounded_subprocess_run(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        timeout=0.2, capture_output=True, text=True)
            except subprocess.TimeoutExpired:
                pass
            timings["a_released"] = time.monotonic() - started

        def queued_extraction():
            started = time.monotonic()
            with slot_b._browser_op("extract"):
                timings["b_acquired"] = time.monotonic() - started

        a = threading.Thread(target=hung_extraction)
        a.start()
        time.sleep(0.05)
        b = threading.Thread(target=queued_extraction)
        b.start()
        a.join(10)
        b.join(10)
        self.assertLess(timings.get("b_acquired", 99), 5.0,
                        "slot B progresses after slot A's bounded termination")
        self.assertGreaterEqual(timings.get("b_acquired", 0), 0.1)

    def test_hung_submission_releases_queue_to_other_slot(self):
        adapters = FakeAdapters()
        slot_a = RelayRunner(self.tmp.name, "https://chatgpt.com/c/a", "ses_a",
                             adapters, interval=.01, watermark=False)
        slot_b = RelayRunner(self.tmp.name, "https://chatgpt.com/c/b", "ses_b",
                             adapters, interval=.01, watermark=False)
        timings = {}

        def hung_submission():
            started = time.monotonic()
            try:
                with slot_a._browser_op("submit"):
                    _bounded_subprocess_run(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        timeout=0.2, capture_output=True, text=True)
            except subprocess.TimeoutExpired:
                pass
            timings["a_released"] = time.monotonic() - started

        def queued_extraction():
            started = time.monotonic()
            with slot_b._browser_op("extract"):
                timings["b_acquired"] = time.monotonic() - started

        a = threading.Thread(target=hung_submission)
        a.start()
        time.sleep(0.05)
        b = threading.Thread(target=queued_extraction)
        b.start()
        a.join(10)
        b.join(10)
        self.assertLess(timings.get("b_acquired", 99), 5.0)
        self.assertGreaterEqual(timings.get("b_acquired", 0), 0.1)

    def test_extraction_passes_canonical_and_legacy_url_env(self):
        seen = {}

        def fake_process(command, **kwargs):
            seen.update(kwargs.get("env") or {})
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "conversation_url": "https://chatgpt.com/c/conv1", "message_identifier": "m1",
                "extracted_text": "hi", "writing_blocks": ["hi"],
                "latest_message_is_assistant": True, "completion_status": "completed",
                "conversation_id": "conv1", "diagnostics": {}, "all_turns": []}), stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter.planner_latest("https://chatgpt.com/c/conv1")
        self.assertEqual(seen.get("RELAYX_CHATGPT_URL"), "https://chatgpt.com/c/conv1")
        self.assertEqual(seen.get("BOT_CHATGPT_URL"), "https://chatgpt.com/c/conv1")

    def test_extract_open_if_missing_omits_no_open_flag(self):
        commands = []

        def fake_process(command, **kwargs):
            commands.append(list(command))
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "conversation_url": "https://chatgpt.com/c/conv1", "message_identifier": "m1",
                "extracted_text": "hi", "writing_blocks": ["hi"],
                "latest_message_is_assistant": True, "completion_status": "completed",
                "conversation_id": "conv1", "diagnostics": {}, "all_turns": []}), stderr="")

        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        adapter._extract("https://chatgpt.com/c/conv1")
        adapter._extract("https://chatgpt.com/c/conv1", open_if_missing=True)
        self.assertIn("--no-open", commands[0])
        self.assertNotIn("--no-open", commands[1])

    def test_verify_endpoint_opens_missing_tab_and_accepts_composer_render(self):
        # Verify is operator-triggered: it must open the Planner tab when
        # closed and accept a prepared conversation that rendered its
        # composer but has no assistant turn yet. Relay polling
        # (planner_latest) keeps the no-open default.
        seen = {}

        def fake_extract(url, open_if_missing=False):
            seen["open_if_missing"] = open_if_missing
            return {"conversation_id": "conv1", "diagnostics": {
                "rendered": False,
                "tab_state": {"authBlocked": False, "composer": {"found": True}}}}

        adapter = LiveAdapters(self.tmp.name, runner=lambda *a, **k: None)
        adapter._extract = fake_extract
        result = adapter.verify_endpoint(
            {"kind": "chatgpt", "url": "https://chatgpt.com/c/conv1"})
        self.assertTrue(result["ok"])
        self.assertTrue(seen["open_if_missing"])
        adapter.planner_latest("https://chatgpt.com/c/conv1")
        self.assertFalse(seen["open_if_missing"])
        adapter._extract = lambda url, open_if_missing=False: {
            "conversation_id": "conv1", "diagnostics": {
                "rendered": False,
                "tab_state": {"authBlocked": False, "composer": {"found": False}}}}
        with self.assertRaisesRegex(RuntimeError, "not authenticated and rendered"):
            adapter.verify_endpoint(
                {"kind": "chatgpt", "url": "https://chatgpt.com/c/conv1"})

    def test_pre_send_revalidation_failure_keeps_operation_unattempted(self):
        adapters = FakeAdapters()
        calls, seen = [], {}
        original = FakeAdapters.submit_message

        def revalidated(url, text, background=None, method=None):
            calls.append(1)
            if len(calls) == 1:
                raise PlannerNotReady(
                    "Planner send control disabled immediately before submission; no send attempted")
            seen["sent_before_retry"] = len(adapters.sent_planner)
            seen["unresolved_before_retry"] = bool(runner.state.get("unresolved"))
            return original(adapters, url, text, background=background, method=method)

        adapters.submit_message = revalidated
        runner = self.make(adapters, planner_ready_poll_interval=.001)
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        runner._begin_operation(operation)
        runner._submit_and_confirm_planner(operation)
        # A definitively unattempted send is retried at readiness, never
        # classified as delivered and never left as durable uncertainty.
        self.assertEqual(len(calls), 2)
        self.assertEqual(seen.get("sent_before_retry"), 0,
                         "a definitively unattempted send is never classified as delivered")
        self.assertFalse(seen.get("unresolved_before_retry"))
        self.assertEqual(len(adapters.sent_planner), 1)
        self.assertIsNotNone(runner.state.get("last_confirmed_delivery"))

    def test_queue_operations_keep_pending_delivery_evidence(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = runner._new_operation("worker_to_planner", "worker-report", "exact report")
        runner._begin_operation(operation)
        before = runner._read_pair_journal()
        with runner._browser_op("extract"):
            adapters.planner_latest(runner.planner_url)
        self.assertEqual(runner._read_pair_journal(), before)
        self.assertEqual(runner.state["pending"]["operation_id"], operation["operation_id"])

    def test_tab_extraction_failure_never_triggers_another_planner_request(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        adapters.planner = {"id": None, "text": "", "role": "other", "completed": True,
                            "diagnostics": {"tab_selection": [{"url": "https://chatgpt.com/c/x"}]},
                            "error_reason": "Ambiguous Planner tabs for this conversation (2 equally eligible); close duplicates before extracting"}
        runner._planner_turn()
        self.assertIsNone(runner.state["planner_wait_deadline"])
        self.assertEqual(adapters.sent_planner, [])
        for _ in range(2):
            runner._planner_turn()
        self.assertEqual(adapters.sent_planner, [])
        requests = [r for r in runner._read_pair_journal().get("recovery_requests") or []
                    if r.get("source") == "planner-tab"]
        self.assertEqual(len(requests), 1)

    def test_activity_persists_in_journal_and_restores_on_reconstruction(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner._event("extract", "persisted hello")
        restored = self.make(FakeAdapters())
        messages = [row.get("message") for row in restored.state.get("activity") or []]
        self.assertIn("persisted hello", messages)

    def test_loop_detector_pauses_after_repeated_bare_short_confirms(self):
        runner = self.make(FakeAdapters(), engine_behavior={"loop_detector_enabled": True, "loop_detector_notify_ends": True})
        runner.state["cycle_count"] = 7
        op_prompt = {"operation_id": "op-p1", "direction": "planner_to_worker",
                     "text": "[Relay x 2026-01-01T00:00:00Z] Continue."}
        op_report = {"operation_id": "op-w1", "direction": "worker_to_planner",
                     "text": "[Relay y 2026-01-01T00:00:01Z] Continue."}
        op_prompt2 = {"operation_id": "op-p2", "direction": "planner_to_worker",
                      "text": "[Relay z 2026-01-01T00:00:02Z] Continue."}
        runner._observe_loopguard(op_prompt)
        self.assertFalse(runner.pause_requested)
        runner._observe_loopguard(op_report)
        runner._observe_loopguard(op_prompt2)
        self.assertTrue(runner.pause_requested)
        self.assertTrue(any(row.get("kind") == "loopguard"
                            for row in runner.state["activity"]))
        restored = self.make(FakeAdapters())
        self.assertGreaterEqual(restored.loop_detector.streak, 3)
        off = self.make(FakeAdapters(), engine_behavior={"loop_detector_enabled": False})
        off._observe_loopguard(op_prompt)
        off._observe_loopguard(op_report)
        off._observe_loopguard(op_prompt2)
        self.assertFalse(off.pause_requested)
        # Detection also notified both ends: planner queue + worker note
        # (background thread delivers to the idle fake worker promptly).
        self.assertIn("LOOPGUARD", str(runner.state.get("queued_operator_planner_message") or {}))
        adapters = runner.adapters
        deadline = time.time() + 5
        while time.time() < deadline and runner.loop_detector.pending_worker_notification:
            runner._deliver_pending_loopguard_worker_notification()
            time.sleep(0.05)
        self.assertTrue(any("LOOPGUARD-HOLD" in str(text) for _s, text in adapters.sent_worker))
        self.assertIsNone(runner.loop_detector.pending_worker_notification)
        self.assertEqual(runner.loop_detector.last_notification.get("worker"), "delivered")
        result = runner.reset_loop_detector()
        self.assertTrue(result["ok"])
        self.assertEqual(runner.loop_detector.streak, 0)
        self.assertEqual(result["loop_detector"]["recent"], [])
        self.assertTrue(runner.pause_requested)  # relay pause state untouched by reset

    def test_loop_detector_notify_manual_and_disabled_auto(self):
        runner = self.make(FakeAdapters())
        result = runner.notify_loopguard_ends(manual=True, reason="operator test", streak=3)
        self.assertTrue(result["ok"])
        self.assertEqual(result["planner"], "queued")
        self.assertEqual(result["worker"], "queued")
        deadline = time.time() + 5
        while time.time() < deadline and runner.loop_detector.pending_worker_notification:
            runner._deliver_pending_loopguard_worker_notification()
            time.sleep(0.05)
        self.assertTrue(any("operator test" in str(text) for _s, text in runner.adapters.sent_worker))
        off = self.make(FakeAdapters(), engine_behavior={"loop_detector_enabled": True, "loop_detector_notify_ends": False})
        off.state["cycle_count"] = 7
        off.state["queued_operator_planner_message"] = None  # journal shared with runner above
        for oid, direction in (("op-p1", "planner_to_worker"), ("op-w1", "worker_to_planner"),
                               ("op-p2", "planner_to_worker")):
            off._observe_loopguard({"operation_id": oid, "direction": direction,
                                    "text": "[Relay x 2026-01-01T00:00:00Z] Continue."})
        self.assertTrue(off.pause_requested)
        self.assertIsNone(off.loop_detector.pending_worker_notification)
        self.assertFalse(off.state.get("queued_operator_planner_message"))

    def test_loop_detector_action_and_ignore_settings(self):
        ops = [{"operation_id": "op-p1", "direction": "planner_to_worker",
                "text": "[Relay x 2026-01-01T00:00:00Z] Continue."},
               {"operation_id": "op-w1", "direction": "worker_to_planner",
                "text": "[Relay y 2026-01-01T00:00:01Z] Continue."},
               {"operation_id": "op-p2", "direction": "planner_to_worker",
                "text": "[Relay z 2026-01-01T00:00:02Z] Continue."}]
        warn_only = self.make(FakeAdapters(), engine_behavior={"loop_detector_enabled": True, "loop_detector_action": "warn_only"})
        warn_only.state["cycle_count"] = 7
        for op in ops:
            warn_only._observe_loopguard(op)
        self.assertFalse(warn_only.pause_requested)
        notify_only = self.make(FakeAdapters(), engine_behavior={"loop_detector_enabled": True, "loop_detector_notify_ends": True, "loop_detector_action": "notify_only"})
        notify_only.state["cycle_count"] = 7
        notify_only.state["queued_operator_planner_message"] = None
        for op in ops:
            notify_only._observe_loopguard(op)
        self.assertFalse(notify_only.pause_requested)
        self.assertIn("LOOPGUARD", str(notify_only.state.get("queued_operator_planner_message") or {}))
        ignore_worker = self.make(FakeAdapters(), engine_behavior={"loop_detector_enabled": True, "loop_detector_watch_worker_messages": False})
        ignore_worker.loop_detector.reset()  # journal shared with runners above
        ignore_worker.state["cycle_count"] = 7
        for op in ops:
            ignore_worker._observe_loopguard(op)
        self.assertLessEqual(ignore_worker.loop_detector.streak, 2)
        silent = self.make(FakeAdapters(), engine_behavior={"loop_detector_enabled": True, "loop_detector_action": "pause_silent"})
        silent.loop_detector.reset()
        silent.state["cycle_count"] = 7
        silent.state["queued_operator_planner_message"] = None
        for op in ops:
            silent._observe_loopguard(op)
        self.assertTrue(silent.pause_requested)
        self.assertFalse(silent.state.get("queued_operator_planner_message"))

    def test_per_slot_loop_detector_config_persists_and_overrides_global(self):
        runner = self.make(FakeAdapters(), engine_behavior={"loop_detector_max_bare_words": 25})
        result = runner.set_loop_detector_config({"max_bare_words": 5, "action": "warn_only"})
        self.assertTrue(result["ok"])
        self.assertEqual(runner.loop_detector_slot_config["max_bare_words"], 5)
        restored = self.make(FakeAdapters(), engine_behavior={"loop_detector_max_bare_words": 25})
        self.assertEqual(restored.loop_detector_slot_config.get("max_bare_words"), 5)
        self.assertEqual(restored._loopguard_config()["action"], "warn_only")
        self.assertEqual(restored._loopguard_config()["max_bare_words"], 5)
        restored.state["cycle_count"] = 7
        for oid, direction in (("op-p1", "planner_to_worker"), ("op-w1", "worker_to_planner"),
                               ("op-p2", "planner_to_worker")):
            restored._observe_loopguard({"operation_id": oid, "direction": direction,
                                         "text": "[Relay x 2026-01-01T00:00:00Z] Continue."})
        self.assertFalse(restored.pause_requested)  # per-slot warn_only wins
        with self.assertRaises(ValueError):
            runner.set_loop_detector_config({"bogus_key": 1})
        with self.assertRaises(ValueError):
            runner.set_loop_detector_config({"warn_streak": 99})
        off = self.make(FakeAdapters())
        off.set_loop_detector_config({"enabled": False})
        off.loop_detector.reset()  # journal shared with runners above
        off._observe_loopguard({"operation_id": "op-x", "direction": "planner_to_worker",
                                "text": "Continue."})
        self.assertEqual(off.loop_detector.streak, 0)

    def test_monitoring_tick_actions_per_slot_config(self):
        runner = self.make(FakeAdapters())
        runner.state["phase"] = "planner_timeout"
        runner.state["unresolved"] = {"reason": "test fence"}
        runner.set_monitoring_config({"enabled": True, "action": "log_only", "persistent_ticks": 2})
        runner._monitor_tick(now=1000.0, force=True)
        runner._monitor_tick(now=1030.0, force=True)
        self.assertFalse(runner.pause_requested)
        self.assertTrue(any(row.get("kind") == "monitoring"
                            for row in runner.state["activity"]))
        runner.set_monitoring_config({"enabled": True, "action": "pause_notify", "persistent_ticks": 2})
        runner.monitoring_watcher = type(runner.monitoring_watcher).from_dict({"active": {}})
        runner._monitor_tick(now=1060.0, force=True)
        self.assertFalse(runner.pause_requested)
        runner._monitor_tick(now=1090.0, force=True)
        self.assertTrue(runner.pause_requested)
        restored = self.make(FakeAdapters())
        self.assertEqual(restored.monitoring_config.get("action"), "pause_notify")
        with self.assertRaises(ValueError):
            runner.set_monitoring_config({"action": "explode"})
        with self.assertRaises(ValueError):
            runner.set_monitoring_config({"persistent_ticks": 99})
        runner.set_monitoring_config({"phase_long_seconds": 60})
        self.assertEqual(runner.monitoring_config["phase_long_seconds"], 60)
        runner.set_monitoring_config({"preset": "strict"})
        self.assertEqual(runner.monitoring_config["action"], "pause_notify")
        self.assertEqual(runner.monitoring_config["persistent_ticks"], 2)
        globals_runner = self.make(FakeAdapters(), engine_behavior={
            "monitoring_action": "notify", "monitoring_persistent_ticks": 4})
        globals_runner.monitoring_config = None  # journal shared with runner above
        self.assertEqual(globals_runner._monitoring_effective_config()["action"], "notify")
        globals_runner.set_monitoring_config({"persistent_ticks": 2})
        eff = globals_runner._monitoring_effective_config()
        self.assertEqual(eff["action"], "notify")  # global fallback kept
        self.assertEqual(eff["persistent_ticks"], 2)  # slot override wins
        with self.assertRaises(ValueError):
            runner.set_monitoring_config({"preset": "extreme"})
        runner.state["unresolved"] = None
        runner.state["phase"] = "waiting_for_planner"
        runner._monitor_tick(now=2000.0, force=True)
        # The strict preset re-enabled the watcher (was off after the
        # partial phase_long-only save), so active episodes were dropped
        # cleanly on the transition instead of resuming stale counts.
        self.assertEqual(runner.monitoring_watcher.active, {})

    def test_detection_lifecycle_transitions(self):
        runner = self.make(FakeAdapters())
        runner.set_loop_detector_config({"enabled": False})
        runner._observe_loopguard({"operation_id": "op-a", "direction": "planner_to_worker",
                                   "text": "Continue."})
        self.assertEqual(runner.loop_detector.streak, 0)
        runner.loop_detector.streak = 3  # stale state from before disable
        runner.set_loop_detector_config({"enabled": True})
        self.assertEqual(runner.loop_detector.streak, 0)  # re-enable starts clean
        # Fresh-start reset clears detector + watcher active, keeps history.
        runner.state["phase"] = "planner_timeout"
        runner.set_monitoring_config({"enabled": True, "action": "log_only", "persistent_ticks": 2})
        runner._monitor_tick(now=3000.0, force=True)
        self.assertTrue(runner.monitoring_watcher.active)
        runner._reset_detection_on_fresh_start()
        self.assertEqual(runner.loop_detector.streak, 0)
        self.assertEqual(runner.monitoring_watcher.active, {})
        # Disabled watcher tick drops frozen episodes.
        runner.set_monitoring_config({"enabled": False})
        runner.monitoring_watcher.active["x"] = {"level": "ATTENTION", "label": "x",
                                                 "first_seen": 1, "last_seen": 1,
                                                 "count": 2, "acted": True}
        runner._monitor_tick(now=3100.0, force=True)
        self.assertEqual(runner.monitoring_watcher.active, {})

    def test_slot_config_reset_to_global_defaults(self):
        runner = self.make(FakeAdapters(), engine_behavior={
            "monitoring_action": "notify", "loop_detector_max_bare_words": 30,
            "monitoring_enabled": True, "loop_detector_enabled": True})
        runner.set_loop_detector_config({"max_bare_words": 5})
        runner.set_monitoring_config({"action": "pause_notify"})
        self.assertEqual(runner._loopguard_config()["max_bare_words"], 5)
        self.assertEqual(runner._monitoring_effective_config()["action"], "pause_notify")
        runner.set_loop_detector_config({})
        runner.set_monitoring_config({})
        self.assertEqual(runner.loop_detector_slot_config, {})
        self.assertEqual(runner._loopguard_config()["max_bare_words"], 30)
        self.assertEqual(runner._monitoring_effective_config()["action"], "notify")

    def test_current_browser_op_and_step_events_stream(self):
        runner = self.make(FakeAdapters())
        with runner._browser_op("unit-op"):
            current = runner.status()["current_browser_op"]
            self.assertEqual(current["name"], "unit-op")
            self.assertGreater(current["started_at"], 0)
        self.assertIsNone(runner.status()["current_browser_op"])
        runner._reset_start_steps()
        runner._mark_start_step("verify", "active", "checking")
        runner._mark_start_step("verify", "active", "checking")
        runner._mark_start_step("verify", "done")
        flow_events = [row["message"] for row in runner.state["activity"]
                       if row.get("kind") == "flow"]
        self.assertEqual(flow_events, ["Verify Planner + Worker → active — checking",
                                       "Verify Planner + Worker → done"])
        runner.stop()

    def test_status_fallback_merges_live_steps_while_lock_held(self):
        runner = self.make(FakeAdapters())
        runner._reset_start_steps()
        runner._mark_start_step("preflight", "active")
        runner._starting = True
        runner.state["activity"] = [{"time": "t", "kind": "preflight",
                                     "message": "working", "level": "info"}]
        result = {}
        runner.lock.acquire()
        try:
            thread = threading.Thread(
                target=lambda: result.update(runner.status()), daemon=True)
            thread.start()
            thread.join(5)
        finally:
            runner.lock.release()
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["status"], "starting")
        steps = {s["id"]: s["state"] for s in result["start_steps"]}
        self.assertEqual(steps["preflight"], "active")
        self.assertEqual(result["activity"][-1]["message"], "working")

    def test_fresh_start_clears_stale_resume_ordering_park(self):
        from relayx_runner import PARKED_ORDERING_REASON
        adapters = FakeAdapters(); adapters.auto_ack = False
        runner = RelayRunner(self.tmp.name,
                             "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/conv-park",
                             "ses_one", adapters, interval=.01, watermark=False)
        runner._boundary_guard = True
        runner.resume_unavailable_reason = PARKED_ORDERING_REASON
        runner.state["parked_ordering_next_check"] = time.time() + 300
        runner.start(kickoff=True)
        try:
            self.assertFalse(runner._boundary_guard)
            self.assertIsNone(runner.resume_unavailable_reason)
            self.assertIsNone(runner.state.get("parked_ordering_next_check"))
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
        finally:
            runner.stop()

    def test_start_consume_existing_prompt_dispatches_first_reply(self):
        adapters = FakeAdapters(); adapters.auto_ack = False
        adapters.planner = {"id": "planner-new", "text": "Do the thing",
                            "writing_blocks": ["Do the thing"], "role": "assistant",
                            "completed": True,
                            "all_turns": [{"id": "planner-old"}, {"id": "planner-new"}]}
        runner = RelayRunner(self.tmp.name,
                             "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/conv-new",
                             "ses_one", adapters, interval=.01, watermark=False)
        runner.start(kickoff=False, consume_existing_prompt=True)
        try:
            self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) >= 1, timeout=5))
            self.assertIn("Do the thing", adapters.sent_worker[0][1])
        finally:
            runner.stop()

    def test_start_with_unverified_fresh_tab_aborts_before_baselines(self):
        adapters = FakeAdapters()
        adapters.planner_reset_ready = False
        runner = self.make(adapters)
        with self.assertRaisesRegex(RuntimeError, "aborted before baselines"):
            runner.start(kickoff=True)
        self.assertFalse(runner.running)
        self.assertFalse(runner._kickoff_pending)
        self.assertEqual(adapters.sent_planner, [])
        steps = {s["id"]: s for s in runner.status()["start_steps"]}
        self.assertEqual(steps["planner_tab"]["state"], "failed")
        self.assertIn("open the Planner conversation tab", steps["planner_tab"]["detail"])
        self.assertEqual(steps["verify"]["state"], "pending")
        self.assertEqual(steps["baselines"]["state"], "pending")
        self.assertEqual(steps["kickoff"]["state"], "skipped")
        self.assertIn("aborted at Planner tab", steps["kickoff"]["detail"])
        self.assertEqual(steps["loop"]["state"], "pending")

    def test_start_with_load_limited_fresh_tab_aborts_before_baselines(self):
        adapters = FakeAdapters()
        adapters.planner_reset_ready = False
        adapters.last_refresh_http = [{"source": "response", "status": 429}]
        runner = self.make(adapters)
        with self.assertRaisesRegex(RuntimeError, "load-limited \\(HTTP 429\\)"):
            runner.start(kickoff=True)
        self.assertFalse(runner.running)
        self.assertFalse(runner._kickoff_pending)
        self.assertEqual(adapters.sent_planner, [])
        steps = {s["id"]: s for s in runner.status()["start_steps"]}
        self.assertEqual(steps["planner_tab"]["state"], "failed")
        self.assertIn("Planner is load-limited (HTTP 429), wait for it to clear, then Start again",
                      steps["planner_tab"]["detail"])
        self.assertEqual(steps["verify"]["state"], "pending")
        self.assertEqual(steps["baselines"]["state"], "pending")
        self.assertEqual(steps["kickoff"]["state"], "skipped")
        self.assertIn("aborted at Planner tab", steps["kickoff"]["detail"])
        self.assertEqual(steps["loop"]["state"], "pending")

    def test_start_with_shared_planner_conversation_skips_tab_cleanup(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start(shared_planner=True)
        try:
            self.assertEqual([call for call in adapters.planner_tab_calls if call[0] == "reset"], [])
            self.assertEqual([call[0] for call in adapters.planner_tab_calls], ["state"])
        finally:
            runner.stop()

    def test_planner_tab_lifecycle_preserves_prepared_delivery_evidence(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        operation = runner._new_operation("planner_to_worker", "planner-task", "TASK: exact payload")
        journal = runner._read_pair_journal()
        journal["uncertain"] = {**operation, "reason": "prepared"}
        runner._write_pair_journal(journal)
        before = runner._read_pair_journal()["uncertain"]
        runner._reset_planner_tabs()
        adapters.planner_tab_usable = False
        runner._ensure_planner_tab()
        self.assertEqual(runner._read_pair_journal()["uncertain"], before)

    # -- idle recovery correction ---------------------------------------

    def test_idle_interval_ramps_thirty_sixty_and_120(self):
        runner = self.make(FakeAdapters())
        now = time.time()
        runner._last_activity = now - 130
        self.assertEqual(runner._idle_interval(), 30.0)
        runner._last_activity = now - 310
        self.assertEqual(runner._idle_interval(), 60.0)
        runner._last_activity = now - 700
        self.assertEqual(runner._idle_interval(), 120.0)

    def test_duplicate_suppression_does_not_restart_response_deadline(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        adapters.planner = {"id": "planner-dup", "text": "job", "role": "assistant",
                            "completed": True, "writing_blocks": ["job"]}
        runner.state.update({"last_planner_id": "planner-dup",
                             "planner_wait_deadline": time.time() + 300})
        runner.dispatched_planner_payloads.add(runner._payload_fingerprint("job")[0])
        runner._trigger_planner_recovery()
        self.assertIsNone(runner.state["planner_wait_deadline"],
                          "a suppressed duplicate leaves no outstanding response")
        self.assertEqual(runner.state["phase"], "waiting_for_planner")

    def test_idle_timeout_recovers_once_then_parks_without_prompt(self):
        adapters = FakeAdapters()
        refreshes = []
        adapters.refresh_planner = lambda url, owner=None: refreshes.append(url)
        adapters.planner = {"id": "planner-idle", "text": "done turn", "role": "assistant",
                            "completed": True, "writing_blocks": []}
        runner = self.make(adapters)
        runner.state.update({"last_planner_id": "planner-idle", "phase": "planner_timeout"})
        runner._trigger_planner_recovery()
        self.assertEqual(len(refreshes), 1, "one bounded refresh for the boundary")
        self.assertIsNone(runner.state["planner_wait_deadline"],
                          "idle park removes the deadline (no reload loop)")
        self.assertEqual(adapters.sent_planner, [], "no unnecessary recovery prompt")


if __name__ == "__main__": unittest.main()
