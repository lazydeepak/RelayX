import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

from terminalbot_runner import LiveAdapters, RelayRunner
from test_dashboard import FakeAdapters


class RelayRunnerTests(unittest.TestCase):
    def setUp(self): self.tmp = tempfile.TemporaryDirectory()
    def tearDown(self): self.tmp.cleanup()

    def wait_for(self, predicate, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate(): return True
            time.sleep(.01)
        return False

    def make(self, adapters, session="ses_one"):
        return RelayRunner(self.tmp.name, "https://chatgpt.com/c/planner", session, adapters, interval=.01)

    def test_complete_turn_fresh_baseline_and_ack_turn(self):
        adapters = FakeAdapters()
        runner = self.make(adapters)
        runner.start()
        self.assertEqual(adapters.sent_worker, [])  # old Planner history is baseline only
        adapters.planner = {"id": "planner-1", "text": "hello", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_planner) == 1))
        self.assertEqual(adapters.sent_worker[0], ("ses_one", "hello"))
        self.assertEqual(adapters.sent_planner[0][1], "reply:hello")
        self.assertEqual(runner.state["expected_speaker"], "planner")
        self.assertEqual(runner.state["last_confirmed_turn"]["worker_id"], "worker-reply-1")
        adapters.planner = {"id": "planner-ack", "text": "Acknowledged", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: len(adapters.sent_worker) == 2))
        self.assertEqual(adapters.sent_worker[1], ("ses_one", "Acknowledged"))
        runner.stop()

    def test_streaming_user_historical_and_duplicate_planner_turns_not_forwarded(self):
        adapters = FakeAdapters(); adapters.auto_ack = False; runner = self.make(adapters); runner.start()
        adapters.planner = {"id": "streaming", "text": "partial", "role": "assistant", "completed": False}
        time.sleep(.08); self.assertEqual(adapters.sent_worker, [])
        adapters.planner = {"id": "user-turn", "text": "operator prompt", "role": "user", "completed": True}
        time.sleep(.08); self.assertEqual(adapters.sent_worker, [])
        adapters.planner = {"id": "planner-live", "text": "fresh", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: bool(adapters.sent_worker)))
        time.sleep(.08); self.assertEqual(len(adapters.sent_worker), 1)
        runner.stop()

    def test_restart_does_not_replay_and_new_start_clears_previous_ambiguous_block(self):
        adapters = FakeAdapters(); runner = self.make(adapters); runner.start(); runner.stop()
        restarted = self.make(adapters); restarted.start()
        self.assertEqual(adapters.sent_worker, [])
        restarted.stop()
        adapters = FakeAdapters(); adapters.ambiguous_worker = True
        runner = self.make(adapters); runner.start()
        adapters.planner = {"id": "planner-uncertain", "text": "hello", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: runner.status()["unresolved"] is not None))
        self.assertEqual(runner.state["expected_speaker"], "planner")
        self.assertEqual(runner.state["last_planner_id"], "planner-old")
        runner.stop()
        recovered = self.make(adapters)
        recovered.start()
        self.assertIsNone(recovered.status()["unresolved"])
        self.assertEqual(recovered.state["last_planner_id"], "planner-uncertain")
        recovered.stop()
        self.assertEqual(len(adapters.sent_worker), 1)

    def test_connection_switching_keeps_state_isolated_and_stop_is_graceful(self):
        first = FakeAdapters(); one = self.make(first, "ses_one"); one.start()
        self.assertTrue(one.stop()["ok"])
        second = FakeAdapters(); two = self.make(second, "ses_two"); two.start()
        self.assertEqual(first.sent_worker, []); self.assertEqual(second.sent_worker, [])
        self.assertNotEqual(one.state_path, two.state_path)
        self.assertTrue(two.stop()["ok"])

    def test_only_one_runtime_loop_and_old_ambiguous_state_stays_with_original_pair(self):
        first_adapters = FakeAdapters()
        one = self.make(first_adapters, "ses_original")
        one.start()
        two = self.make(FakeAdapters(), "ses_replacement")
        with self.assertRaisesRegex(RuntimeError, "already owns"):
            two.start()
        first_adapters.ambiguous_worker = True
        first_adapters.planner = {"id": "planner-risk", "text": "hold me", "role": "assistant", "completed": True}
        self.assertTrue(self.wait_for(lambda: one.status()["unresolved"] is not None))
        one.stop()
        old_state_path = one.state_path
        old_state = json_load(old_state_path)
        self.assertEqual(old_state["unresolved"]["source_id"], "planner-risk")
        two.start()
        self.assertIsNone(two.status()["unresolved"])
        two.stop()

    def test_worker_delivery_uses_run_completion_without_export_acceptance_check(self):
        calls = []
        def fake_process(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout='{}', stderr='')
        adapter = LiveAdapters(self.tmp.name, runner=fake_process)
        receipt = adapter.deliver_worker("ses_selected", "Worker response payload")
        self.assertTrue(receipt["confirmed"])
        self.assertEqual(receipt["provenance"], "opencode.run.completed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-1], "Worker response payload")


def json_load(path):
    import json
    return json.loads(path.read_text())


if __name__ == "__main__": unittest.main()
