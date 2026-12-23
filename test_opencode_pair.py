"""OpenCode <-> OpenCode pair wiring: endpoint model, transport and lifecycle."""
import json
import tempfile
import unittest
from pathlib import Path

from relayx_dashboard import App, PairValidationError, _endpoint_descriptor, _pair_is_configured, validate_settings
from relayx_runner import RelayRunner, pair_binding_key
from test_dashboard import FakeAdapters

REV = "ses_rev_fixture"
DEV = "ses_dev_fixture"


class TwoSessionAdapters(FakeAdapters):
    """Session-addressable OpenCode fixture: no browser, no shared state."""

    def __init__(self):
        super().__init__()
        self.session_rows = {}

    def row(self, session):
        return self.session_rows.setdefault(session, {
            "messages": [], "busy": False,
            "latest": {"id": f"reply-{session}", "text": "idle",
                       "role": "assistant", "completed": True}})

    def worker_state(self, session, cache_seconds=0.0):
        row = self.row(session)
        return {"busy": row["busy"], "latest": None if row["busy"] else dict(row["latest"]),
                "latest_completed": dict(row["latest"])}

    def worker_destination_messages(self, session):
        return [dict(message) for message in self.row(session)["messages"]]

    def deliver_worker(self, session, text, message_id=None):
        self.sent_worker.append((session, text))
        self.row(session)["messages"].append(
            {"id": message_id, "text": text, "role": "user"})
        return {"accepted": True, "destination_message_id": message_id,
                "provenance": "test.session.prompt"}

    def verify_sessions(self, planner_session, worker_session):
        if planner_session == worker_session:
            raise RuntimeError("Planner and Worker must be different OpenCode sessions")
        return {"ok": True, "planner_session": planner_session,
                "worker_session": worker_session,
                "planner_title": "REV", "worker_title": "DEV"}

    def verify_endpoints(self, planner, worker):
        rows = {}
        for role, endpoint in (("planner", planner), ("worker", worker)):
            rows[role] = (endpoint["kind"],
                          endpoint.get("session") if endpoint["kind"] == "opencode"
                          else endpoint.get("url"))
        if rows["planner"] == rows["worker"]:
            raise RuntimeError("Planner and Worker endpoints must be different")
        return {"ok": True,
                "planner": {"ok": True, "kind": rows["planner"][0]},
                "worker": {"ok": True, "kind": rows["worker"][0]},
                "planner_session": rows["planner"][1] if rows["planner"][0] == "opencode" else None,
                "worker_session": rows["worker"][1] if rows["worker"][0] == "opencode" else None,
                "planner_conversation_id": rows["planner"][1] if rows["planner"][0] == "chatgpt" else None,
                "worker_conversation_id": rows["worker"][1] if rows["worker"][0] == "chatgpt" else None,
                "planner_title": "REV", "worker_title": "DEV"}


class TwoConversationAdapters(FakeAdapters):
    """Independent ChatGPT conversations for a ChatGPT -> ChatGPT pair."""

    def __init__(self):
        super().__init__()
        self.threads = {}
        self.pending = {}
        self.delay_receipts = False

    def thread(self, url):
        return self.threads.setdefault(url, {
            "messages": [],
            "latest": {"id": "seed-" + url.rstrip("/").split("/")[-1],
                       "text": "seed", "role": "assistant", "completed": True}})

    def planner_latest(self, url):
        return dict(self.thread(url)["latest"])

    def verify_delivery(self, url, require_complete=True):
        if url in self.pending:
            self.thread(url)["messages"].append(self.pending.pop(url))
        return [dict(message) for message in self.thread(url)["messages"]]

    def submit_message(self, url, text, owner=None, background=None, method=None):
        self.sent_planner.append((url, text))
        receipt = {"id": f"chatgpt-user-{len(self.sent_planner)}",
                   "text": text, "role": "user"}
        if self.delay_receipts:
            self.pending[url] = receipt
        else:
            self.thread(url)["messages"].append(receipt)
        return {"ok": True, "submitted": True, "submission_attempted": True,
                "filled_verified": True, "method": method or "enter",
                "conversation_id": url.rstrip("/").split("/")[-1],
                "immediate_observation": {"available": True, "elapsed_ms": 1,
                                          "rows": [] if self.delay_receipts else [receipt]}}


class OpenCodePairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name) / "runtime"
        self.runtime.mkdir()
        self.adapters = TwoSessionAdapters()

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, **kwargs):
        options = dict(interval=.01, watermark=True, pair_id="pair-1", project_id="proj-1",
                       planner_kind="opencode", planner_session=REV,
                       worker_kind="opencode", allow_opencode_dispatch=True,
                       lock_path=self.runtime / "automation-pair-1.lock")
        options.update(kwargs)
        return RelayRunner(self.runtime, "", DEV, self.adapters, **options)

    def test_endpoint_normalization_and_same_session_rejection(self):
        settings = validate_settings({
            "planner": {"kind": "opencode", "session": REV}, "worker_session": DEV})
        self.assertEqual(settings["planner_kind"], "opencode")
        self.assertEqual(settings["planner"]["session"], REV)
        self.assertEqual(settings["worker_session"], DEV)
        legacy = validate_settings({
            "planner_url": "https://chatgpt.com/c/abc", "worker_session": DEV})
        self.assertEqual(legacy["planner_kind"], "chatgpt")
        self.assertEqual(legacy["worker"]["kind"], "opencode")
        with self.assertRaises(PairValidationError) as caught:
            validate_settings({
                "planner": {"kind": "opencode", "session": DEV}, "worker_session": DEV})
        self.assertIn("planner_session", caught.exception.errors)

    def test_all_four_binding_combinations_validate(self):
        chatgpt = "https://chatgpt.com/c/abc"
        cases = [
            ("chatgpt", "opencode", {"planner_url": chatgpt, "worker_session": DEV}),
            ("opencode", "opencode",
             {"planner": {"kind": "opencode", "session": REV}, "worker_session": DEV}),
            ("opencode", "chatgpt",
             {"planner": {"kind": "opencode", "session": REV},
              "worker": {"kind": "chatgpt", "url": chatgpt}}),
            ("chatgpt", "chatgpt",
             {"planner_url": chatgpt, "worker_url": "https://chatgpt.com/c/def"}),
        ]
        for planner_kind, worker_kind, payload in cases:
            settings = validate_settings(payload)
            self.assertEqual(settings["planner_kind"], planner_kind, payload)
            self.assertEqual(settings["worker_kind"], worker_kind, payload)

    def test_same_endpoint_identities_are_rejected(self):
        with self.assertRaises(PairValidationError) as caught:
            validate_settings({
                "planner": {"kind": "opencode", "session": DEV}, "worker_session": DEV})
        self.assertIn("planner_session", caught.exception.errors)
        # Equivalent URL variants are the same ChatGPT conversation.
        with self.assertRaises(PairValidationError) as caught:
            validate_settings({
                "planner_url": "https://chatgpt.com/c/abc/",
                "worker_url": "https://ChatGPT.com/c/abc"})
        self.assertIn("worker_url", caught.exception.errors)

    def test_browser_coordination_follows_any_chatgpt_endpoint(self):
        opencode_worker = self.runner(worker_kind="chatgpt",
                                      worker_url="https://chatgpt.com/c/dev")
        self.assertTrue(opencode_worker._requires_browser())
        self.assertFalse(self.runner()._requires_browser())
        legacy = RelayRunner(self.runtime, "https://chatgpt.com/c/abc", DEV,
                             TwoSessionAdapters(), pair_id="pair-1", project_id="proj-1")
        self.assertTrue(legacy._requires_browser())

    def test_dispatch_is_gated_for_new_combinations_only(self):
        self.assertTrue(self.runner(allow_opencode_dispatch=False)._opencode_dispatch_gated())
        chatgpt_worker = self.runner(allow_opencode_dispatch=False, worker_kind="chatgpt",
                                     worker_url="https://chatgpt.com/c/dev")
        self.assertTrue(chatgpt_worker._opencode_dispatch_gated())
        legacy = RelayRunner(self.runtime, "https://chatgpt.com/c/abc", DEV,
                             TwoSessionAdapters(), pair_id="pair-1", project_id="proj-1")
        self.assertFalse(legacy._opencode_dispatch_gated())

    def test_legacy_pair_keeps_its_journal_identity(self):
        legacy = RelayRunner(self.runtime, "https://chatgpt.com/c/abc", DEV,
                             TwoSessionAdapters(), pair_id="pair-1", project_id="proj-1")
        self.assertEqual(legacy.planner_kind, "chatgpt")
        self.assertEqual(legacy._binding_key(), f"https://chatgpt.com/c/abc\0{DEV}")
        opencode = self.runner()
        self.assertEqual(opencode._binding_key(), pair_binding_key("opencode", REV, "opencode", DEV))
        self.assertNotEqual(legacy._pair_journal_path(), opencode._pair_journal_path())
        # Distinct ChatGPT Worker URLs never share a journal, and reversed
        # roles never collide either.
        first = pair_binding_key("chatgpt", "https://chatgpt.com/c/one",
                                 "chatgpt", "https://chatgpt.com/c/two")
        second = pair_binding_key("chatgpt", "https://chatgpt.com/c/one",
                                  "chatgpt", "https://chatgpt.com/c/three")
        reversed_roles = pair_binding_key("chatgpt", "https://chatgpt.com/c/two",
                                          "chatgpt", "https://chatgpt.com/c/one")
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, reversed_roles)

    def test_bidirectional_delivery_is_destination_specific(self):
        runner = self.runner()
        to_rev = runner._new_operation("planner_to_worker", "src-1", "prompt for rev")
        to_rev["destination_baseline_ids"] = []
        runner._submit_and_confirm_worker(to_rev, session=REV, seat="planner")
        self.assertEqual(self.adapters.sent_worker[-1][0], REV)
        to_dev = runner._new_operation("worker_to_planner", "src-2", "report for dev")
        to_dev["destination_baseline_ids"] = []
        runner._submit_and_confirm_worker(to_dev, session=DEV)
        self.assertEqual(self.adapters.sent_worker[-1][0], DEV)
        self.assertEqual([row[0] for row in self.adapters.sent_worker], [REV, DEV])
        # Deterministic identity is scoped by destination, never shared.
        self.assertNotEqual(runner._worker_prompt_message_id(to_rev, session=REV),
                            runner._worker_prompt_message_id(to_rev, session=DEV))

    def test_no_cross_session_receipt(self):
        runner = self.runner()
        operation = runner._new_operation("planner_to_worker", "src-1", "payload")
        operation["destination_baseline_ids"] = []
        self.adapters.row(DEV)["messages"].append(
            {"id": "msg-one", "text": operation["text"], "role": "user"})
        self.assertIsNone(runner._worker_receipt(operation, session=REV))
        receipt = runner._worker_receipt(operation, session=DEV)
        self.assertEqual(receipt["destination_message_id"], "msg-one")
        self.assertEqual(receipt["session_id"], DEV)

    def test_opencode_only_pair_never_touches_the_browser_queue(self):
        runner = self.runner()
        with runner._browser_op("receipt") as record:
            self.assertEqual(record, {"direct": True})
        self.assertEqual(runner._shared_read("extract", lambda: "ok"), "ok")
        self.assertIsNone(runner._reset_planner_tabs())
        self.assertEqual(self.adapters.planner_tab_calls, [])

    def test_new_pairing_dispatch_is_gated_by_default(self):
        runner = self.runner(allow_opencode_dispatch=False)
        operation = runner._new_operation("worker_to_planner", "src-1", "report")
        operation["destination_baseline_ids"] = []
        runner._submit_and_confirm_planner(operation)
        self.assertEqual(self.adapters.sent_worker, [])
        self.assertEqual(runner.state["phase"], "waiting_for_planner")

    def test_pause_restart_and_resume_guards_per_combination(self):
        chatgpt_one = "https://chatgpt.com/c/planner-one"
        chatgpt_two = "https://chatgpt.com/c/worker-two"

        def make(planner_kind, worker_kind, runtime, changed=False):
            adapters = (TwoSessionAdapters() if planner_kind == "opencode"
                        and worker_kind == "opencode" else TwoConversationAdapters())
            return RelayRunner(
                runtime,
                (chatgpt_one if not changed else "https://chatgpt.com/c/other")
                if planner_kind == "chatgpt" else "",
                DEV if worker_kind == "opencode" else "",
                adapters, interval=.01, watermark=True, pair_id="pair-1",
                project_id="proj-1", planner_kind=planner_kind,
                planner_session=None if planner_kind == "chatgpt" else (
                    REV if not changed else "ses_other"),
                worker_kind=worker_kind,
                worker_url=None if worker_kind == "opencode" else (
                    chatgpt_two if not changed else "https://chatgpt.com/c/other-worker"),
                allow_opencode_dispatch=False,
                lock_path=Path(runtime) / "automation-pair-1.lock")

        for planner_kind, worker_kind in (
                ("chatgpt", "opencode"), ("opencode", "opencode"),
                ("opencode", "chatgpt"), ("chatgpt", "chatgpt")):
            runtime = tempfile.mkdtemp()
            runner = make(planner_kind, worker_kind, runtime)
            self.assertEqual(runner._opencode_dispatch_gated(),
                             not (planner_kind == "chatgpt" and worker_kind == "opencode"))
            runner.state["last_planner_id"] = "planner-watermark-1"
            runner.running = True
            runner.graceful_pause()
            self.assertEqual(
                runner._read_pair_journal()["operator_intent"]["value"], "paused")
            restarted = make(planner_kind, worker_kind, runtime)
            self.assertEqual(restarted.state.get("phase"), "paused", (planner_kind, worker_kind))
            # A completed response arriving while paused is not consumed by
            # the restart: the pause-time watermark is restored.
            self.assertEqual(restarted.state.get("last_planner_id"), "planner-watermark-1")
            # Changed binding before Resume cannot continue the old turn.
            changed = make(planner_kind, worker_kind, runtime, changed=True)
            self.assertFalse(changed.resume().get("ok"), (planner_kind, worker_kind))
            # Attempted but unconfirmed delivery requires reconciliation.
            operation = restarted._new_operation("worker_to_planner", "src-1", "report")
            journal = restarted._read_pair_journal()
            journal["uncertain"] = dict(operation)
            restarted._write_pair_journal(journal)
            restarted.state["unresolved"] = operation
            self.assertEqual(restarted.resume().get("status"), "reconciliation_required")

    def _two_cycles(self, runner, set_planner, set_worker):
        for index in (1, 2):
            set_planner(index)
            runner._planner_turn()
            set_worker(index)
            runner._worker_turn()
        return runner._read_pair_journal().get("confirmed_deliveries") or []

    def _assert_two_cycles(self, runner, confirmed):
        self.assertEqual(len(confirmed), 4)
        ids = [row["operation"]["operation_id"] for row in confirmed]
        self.assertEqual(len(set(ids)), 4, "operation identities must be unique")
        self.assertEqual([row["operation"]["direction"] for row in confirmed],
                         ["planner_to_worker", "worker_to_planner"] * 2)
        self.assertEqual(runner.state.get("cycle_count"), 2)

    def test_two_cycles_chatgpt_to_opencode(self):
        adapters = TwoConversationAdapters()
        planner_url = "https://chatgpt.com/c/planner-one"
        runner = RelayRunner(self.runtime, planner_url, DEV, adapters, interval=.01,
                             watermark=True, pair_id="pair-1", project_id="proj-1")
        def planner(index):
            adapters.thread(planner_url)["latest"] = {
                "id": f"planner-instruction-{index}", "text": f"instruction {index}",
                "role": "assistant", "completed": True,
                "writing_blocks": [f"instruction {index}"]}
        def worker(index):
            adapters.worker = {"id": f"dev-report-{index}", "text": f"report {index}",
                               "role": "assistant", "completed": True}
        confirmed = self._two_cycles(runner, planner, worker)
        self._assert_two_cycles(runner, confirmed)
        self.assertEqual([session for session, _ in adapters.sent_worker], [DEV, DEV])
        self.assertEqual([url for url, _ in adapters.sent_planner], [planner_url, planner_url])

    def test_two_cycles_opencode_to_opencode(self):
        runner = self.runner()
        def planner(index):
            self.adapters.row(REV)["latest"] = {
                "id": f"rev-instruction-{index}", "text": f"instruction {index}",
                "role": "assistant", "completed": True}
        def worker(index):
            self.adapters.row(DEV)["latest"] = {
                "id": f"dev-report-{index}", "text": f"report {index}",
                "role": "assistant", "completed": True}
        confirmed = self._two_cycles(runner, planner, worker)
        self._assert_two_cycles(runner, confirmed)
        self.assertEqual([session for session, _ in self.adapters.sent_worker],
                         [DEV, REV, DEV, REV])

    def test_two_cycles_opencode_to_chatgpt(self):
        adapters = TwoConversationAdapters()
        worker_url = "https://chatgpt.com/c/worker-two"
        runner = RelayRunner(self.runtime, "", "", adapters, interval=.01,
                             watermark=True, pair_id="pair-1", project_id="proj-1",
                             planner_kind="opencode", planner_session=REV,
                             worker_kind="chatgpt", worker_url=worker_url,
                             allow_opencode_dispatch=True,
                             lock_path=self.runtime / "automation-pair-1.lock")
        def planner(index):
            # One OpenCode session in this pair: the single-slot fake serves REV.
            adapters.worker = {"id": f"rev-instruction-{index}",
                               "text": f"instruction {index}",
                               "role": "assistant", "completed": True}
        def worker(index):
            adapters.thread(worker_url)["latest"] = {
                "id": f"worker-report-{index}", "text": f"report {index}",
                "role": "assistant", "completed": True}
        confirmed = self._two_cycles(runner, planner, worker)
        self._assert_two_cycles(runner, confirmed)
        self.assertEqual([url for url, _ in adapters.sent_planner], [worker_url, worker_url])
        self.assertEqual([session for session, _ in adapters.sent_worker], [REV, REV])

    def test_two_cycles_chatgpt_to_chatgpt(self):
        adapters = TwoConversationAdapters()
        planner_url = "https://chatgpt.com/c/planner-one"
        worker_url = "https://chatgpt.com/c/worker-two"
        runner = RelayRunner(self.runtime, planner_url, "", adapters, interval=.01,
                             watermark=True, pair_id="pair-1", project_id="proj-1",
                             planner_kind="chatgpt", worker_kind="chatgpt",
                             worker_url=worker_url, allow_opencode_dispatch=True,
                             lock_path=self.runtime / "automation-pair-1.lock")
        def planner(index):
            adapters.thread(planner_url)["latest"] = {
                "id": f"planner-instruction-{index}", "text": f"instruction {index}",
                "role": "assistant", "completed": True,
                "writing_blocks": [f"instruction {index}"]}
        def worker(index):
            adapters.thread(worker_url)["latest"] = {
                "id": f"worker-report-{index}", "text": f"report {index}",
                "role": "assistant", "completed": True}
        confirmed = self._two_cycles(runner, planner, worker)
        self._assert_two_cycles(runner, confirmed)
        self.assertEqual([url for url, _ in adapters.sent_planner],
                         [worker_url, planner_url, worker_url, planner_url])

    def test_chatgpt_worker_delivery_and_cooldown_isolation(self):
        adapters = TwoConversationAdapters()
        planner_url = "https://chatgpt.com/c/planner-one"
        worker_url = "https://chatgpt.com/c/worker-two"
        runner = RelayRunner(self.runtime, planner_url, "", adapters, interval=.01,
                             watermark=True, pair_id="pair-1", project_id="proj-1",
                             planner_kind="chatgpt", worker_kind="chatgpt",
                             worker_url=worker_url, allow_opencode_dispatch=True,
                             lock_path=self.runtime / "automation-pair-1.lock")
        operation = runner._new_operation("planner_to_worker", "src-1", "implement it")
        operation["destination_baseline_ids"] = []
        runner._submit_and_confirm_planner(operation, url=worker_url, seat="worker")
        self.assertEqual([url for url, _text in adapters.sent_planner], [worker_url])
        self.assertEqual(adapters.thread(planner_url)["messages"], [])
        self.assertIsNotNone(runner._read_pair_journal().get("awaiting_worker"))
        # Endpoint-scoped cooldown: a Worker 429 never marks the Planner.
        runner._note_planner_backoff(seat="worker", url=worker_url, evidence="confirmed-429")
        self.assertTrue(runner._planner_cooldown_active("worker", worker_url))
        self.assertFalse(runner._planner_cooldown_active())
        self.assertIsNone(runner.state.get("planner_backoff"))
        runner._note_planner_backoff(seat="planner", url=planner_url, evidence="confirmed-429")
        self.assertTrue(runner._planner_cooldown_active())
        self.assertTrue(runner._planner_cooldown_active("worker", worker_url))

    def test_opencode_cycle_returns_report_to_rev(self):
        runner = self.runner()
        self.adapters.row(DEV)["latest"] = {"id": "dev-report-1", "text": "work complete",
                                            "role": "assistant", "completed": True}
        runner.state["last_worker_id"] = "seed"
        runner._worker_turn()
        self.assertEqual(self.adapters.sent_worker[-1][0], REV)
        self.assertIn("work complete", self.adapters.sent_worker[-1][1])

    def test_missing_receipt_never_resends(self):
        adapters = TwoConversationAdapters()
        worker_url = "https://chatgpt.com/c/worker-two"
        runner = RelayRunner(self.runtime, "https://chatgpt.com/c/planner-one", "",
                             adapters, interval=.01, watermark=True, pair_id="pair-1",
                             project_id="proj-1", planner_kind="chatgpt",
                             worker_kind="chatgpt", worker_url=worker_url,
                             allow_opencode_dispatch=True, receipt_timeout=0.05,
                             receipt_poll_interval=0.01,
                             lock_path=self.runtime / "automation-pair-1.lock")
        calls = []
        adapters.submit_message = lambda url, *args, **kwargs: (
            calls.append(url) or {"ok": True, "submitted": True, "filled_verified": True,
                                  "method": "enter",
                                  "immediate_observation": {"available": True, "rows": []}})
        operation = runner._new_operation("planner_to_worker", "src-1", "work")
        operation["destination_baseline_ids"] = []
        with self.assertRaises(RuntimeError):
            runner._submit_and_confirm_planner(operation, url=worker_url, seat="worker")
        self.assertEqual(calls, [worker_url])

    def test_complete_cycle_with_chatgpt_worker(self):
        adapters = TwoConversationAdapters()
        worker_url = "https://chatgpt.com/c/worker-two"
        runner = RelayRunner(self.runtime, "", "", adapters, interval=.01,
                             watermark=True, pair_id="pair-1", project_id="proj-1",
                             planner_kind="opencode", planner_session=REV,
                             worker_kind="chatgpt", worker_url=worker_url,
                             allow_opencode_dispatch=True,
                             lock_path=self.runtime / "automation-pair-1.lock")
        operation = runner._new_operation("planner_to_worker", "src-1", "implement it")
        operation["destination_baseline_ids"] = []
        runner._submit_and_confirm_planner(operation, url=worker_url, seat="worker")
        # Worker finishes; its completed report returns to the Planner seat.
        adapters.thread(worker_url)["latest"] = {
            "id": "dev-done", "text": "completed report", "role": "assistant", "completed": True}
        runner.state["last_worker_id"] = "seed"
        runner._worker_turn()
        self.assertEqual(adapters.sent_worker[-1][0], REV)
        self.assertIn("completed report", adapters.sent_worker[-1][1])

    def test_complete_cycle_chatgpt_to_chatgpt(self):
        adapters = TwoConversationAdapters()
        planner_url = "https://chatgpt.com/c/planner-one"
        worker_url = "https://chatgpt.com/c/worker-two"
        runner = RelayRunner(self.runtime, planner_url, "", adapters, interval=.01,
                             watermark=True, pair_id="pair-1", project_id="proj-1",
                             planner_kind="chatgpt", worker_kind="chatgpt",
                             worker_url=worker_url, allow_opencode_dispatch=True,
                             lock_path=self.runtime / "automation-pair-1.lock")
        operation = runner._new_operation("planner_to_worker", "src-1", "implement it")
        operation["destination_baseline_ids"] = []
        runner._submit_and_confirm_planner(operation, url=worker_url, seat="worker")
        adapters.thread(worker_url)["latest"] = {
            "id": "dev-done-2", "text": "worker report two", "role": "assistant", "completed": True}
        runner.state["last_worker_id"] = "seed"
        runner._worker_turn()
        delivered = [url for url, _text in adapters.sent_planner]
        self.assertEqual(delivered, [worker_url, planner_url])
        self.assertIn("worker report two", adapters.sent_planner[-1][1])

    def test_chatgpt_worker_delayed_receipt_confirms(self):
        adapters = TwoConversationAdapters()
        adapters.delay_receipts = True
        worker_url = "https://chatgpt.com/c/worker-two"
        runner = RelayRunner(self.runtime, "https://chatgpt.com/c/planner-one", "",
                             adapters, interval=.01, watermark=True, pair_id="pair-1",
                             project_id="proj-1", planner_kind="chatgpt",
                             worker_kind="chatgpt", worker_url=worker_url,
                             allow_opencode_dispatch=True, receipt_timeout=2,
                             receipt_poll_interval=0.01,
                             lock_path=self.runtime / "automation-pair-1.lock")
        operation = runner._new_operation("planner_to_worker", "src-1", "work")
        operation["destination_baseline_ids"] = []
        runner._submit_and_confirm_planner(operation, url=worker_url, seat="worker")
        self.assertIsNotNone(runner._read_pair_journal().get("awaiting_worker"))

    def test_restart_with_uncertain_chatgpt_worker_delivery(self):
        adapters = TwoConversationAdapters()
        planner_url = "https://chatgpt.com/c/planner-one"
        worker_url = "https://chatgpt.com/c/worker-two"
        options = dict(interval=.01, watermark=True, pair_id="pair-1", project_id="proj-1",
                       planner_kind="chatgpt", worker_kind="chatgpt",
                       worker_url=worker_url, allow_opencode_dispatch=True,
                       lock_path=self.runtime / "automation-pair-1.lock")
        runner = RelayRunner(self.runtime, planner_url, "", adapters, **options)
        operation = runner._new_operation("planner_to_worker", "src-1", "work")
        operation["destination_baseline_ids"] = []
        operation["submission_attempted"] = True
        journal = runner._read_pair_journal()
        journal["uncertain"] = dict(operation)
        runner._write_pair_journal(journal)
        # A matching bubble exists ONLY in the Planner conversation.
        adapters.thread(planner_url)["messages"].append(
            {"id": "wrong-side", "text": operation["text"], "role": "user"})
        sent_before = list(adapters.sent_planner)
        counters_before = (runner.state.get("turn_count"), runner.state.get("total_cycle_count"))
        restarted = RelayRunner(self.runtime, planner_url, "", adapters, **options)
        self.assertEqual(
            (restarted._read_pair_journal().get("uncertain") or {}).get("operation_id"),
            operation["operation_id"])
        restarted._supersede_stale_start_blockers()
        journal = restarted._read_pair_journal()
        self.assertIsNone(journal.get("uncertain"))
        self.assertEqual(journal.get("confirmed_deliveries") or [], [])
        self.assertEqual(adapters.sent_planner, sent_before)
        self.assertEqual((restarted.state.get("turn_count"),
                          restarted.state.get("total_cycle_count")), counters_before)
        self.assertEqual(
            (journal.get("superseded_uncertain") or [])[-1].get("operation_id"),
            operation["operation_id"])
        # The same evidence in the correct Worker conversation is read there.
        journal["uncertain"] = dict(operation)
        restarted._write_pair_journal(journal)
        adapters.thread(worker_url)["messages"].append(
            {"id": "right-side", "text": operation["text"], "role": "user"})
        second = RelayRunner(self.runtime, planner_url, "", adapters, **options)
        second._supersede_stale_start_blockers()
        confirmed = second._read_pair_journal().get("confirmed_deliveries") or []
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[-1]["receipt"]["destination_message_id"], "right-side")

    def test_worker_snapshot_routes_to_chatgpt_worker(self):
        runner = self.runner(worker_kind="chatgpt",
                             worker_url="https://chatgpt.com/c/dev")
        self.adapters.planner = {"id": "dev-reply", "text": "done",
                                 "role": "assistant", "completed": True}
        snapshot = runner._worker_snapshot()
        self.assertEqual(snapshot["latest_completed"]["id"], "dev-reply")
        self.assertFalse(snapshot["busy"])
        self.adapters.planner = {"id": "dev-live", "text": "partial",
                                 "role": "assistant", "completed": False}
        self.assertTrue(runner._worker_snapshot()["busy"])

    def test_four_combination_dashboard_verification(self):
        dev_root = Path(self.tmp.name) / "dev"
        (dev_root / "Pair").mkdir(parents=True)
        (self.runtime / "settings.json").write_text(json.dumps({
            "schema": 6, "selected_project_id": "p1", "projects": [{
                "id": "p1", "name": "Pair", "auto_resume": False,
                "pairs": [{"id": "pair-1", "slot": "development", "name": "Development",
                           "planner": {"kind": "opencode", "session": REV},
                           "worker_session": DEV}]}]}))
        app = App(str(self.runtime), adapters=self.adapters, dev_root=str(dev_root))
        chatgpt = "https://chatgpt.com/c/abc"
        cases = [
            {"planner_url": chatgpt, "worker_session": DEV},
            {"planner": {"kind": "opencode", "session": REV}, "worker_session": DEV},
            {"planner": {"kind": "opencode", "session": REV},
             "worker": {"kind": "chatgpt", "url": chatgpt}},
            {"planner_url": chatgpt, "worker_url": "https://chatgpt.com/c/def"},
        ]
        for payload in cases:
            result = app.verify({**payload, "project_id": "p1", "pair_id": "pair-1"})
            self.assertTrue(result.get("ok"), (payload, result))

    def test_settings_persist_and_reload_opencode_endpoint(self):
        dev_root = Path(self.tmp.name) / "dev"
        (dev_root / "Pair").mkdir(parents=True)
        settings = {"schema": 6, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Pair", "auto_resume": False,
            "pairs": [{"id": "pair-1", "slot": "development", "name": "Development",
                       "planner": {"kind": "opencode", "session": REV},
                       "worker_session": DEV}]}]}
        (self.runtime / "settings.json").write_text(json.dumps(settings))
        for _ in range(2):
            app = App(str(self.runtime), adapters=TwoSessionAdapters(), dev_root=str(dev_root))
            pair = app.projects[0]["pairs"][0]
            self.assertTrue(_pair_is_configured(pair))
            self.assertEqual(_endpoint_descriptor(pair, "planner")["session"], REV)
            self.assertEqual(_endpoint_descriptor(pair, "worker")["session"], DEV)
            stored = json.loads((self.runtime / "settings.json").read_text())
            self.assertEqual(stored["schema"], 6)

    def test_dashboard_verifies_opencode_pair_without_browser(self):
        dev_root = Path(self.tmp.name) / "dev"
        (dev_root / "Pair").mkdir(parents=True)
        self.runtime.joinpath("settings.json").write_text(json.dumps({
            "schema": 6, "selected_project_id": "p1", "projects": [{
                "id": "p1", "name": "Pair", "auto_resume": False,
                "pairs": [{"id": "pair-1", "slot": "development", "name": "Development",
                           "planner": {"kind": "opencode", "session": REV},
                           "worker_session": DEV}]}]}))
        app = App(str(self.runtime), adapters=self.adapters, dev_root=str(dev_root))
        result = app.verify({"planner": {"kind": "opencode", "session": REV},
                             "worker_session": DEV, "project_id": "p1",
                             "pair_id": "pair-1"})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("planner_session"), REV)
        self.assertEqual(self.adapters.planner_tab_calls, [])


if __name__ == "__main__":
    unittest.main()
