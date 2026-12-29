import unittest

from relayx_loopguard import LoopDetector, is_bare_short, normalize_relay_body


class LoopDetectorTests(unittest.TestCase):
    def test_normalize_strips_relay_watermark(self):
        self.assertEqual(
            normalize_relay_body("[Relay abc123 2026-01-01T00:00:00Z] Continue please."),
            "Continue please.")
        self.assertEqual(normalize_relay_body("  plain   text "), "plain text")

    def test_bare_short_definition(self):
        self.assertTrue(is_bare_short("Continue."))
        self.assertTrue(is_bare_short(""))
        self.assertFalse(is_bare_short("word " * 30))
        self.assertFalse(is_bare_short("First sentence. Second sentence here."))
        self.assertFalse(is_bare_short("- item one\n- item two"))
        self.assertFalse(is_bare_short("```\ncode\n```"))

    def test_pauses_on_repeated_bare_short_with_no_progress(self):
        detector = LoopDetector()
        first = detector.observe(direction="planner_to_worker", message_id="p1",
                                 text="[Relay a 2026-01-01T00:00:00Z] Continue.", cycle_count=7)
        self.assertEqual(first.action, "none")
        second = detector.observe(direction="worker_to_planner", message_id="w1",
                                  text="[Relay b 2026-01-01T00:00:01Z] Continue.", cycle_count=7)
        self.assertEqual(second.action, "warn")
        third = detector.observe(direction="planner_to_worker", message_id="p2",
                                 text="[Relay c 2026-01-01T00:00:02Z] Continue.", cycle_count=7)
        self.assertEqual(third.action, "pause")
        self.assertTrue(third.near_duplicate)
        self.assertTrue(third.no_progress)

    def test_progress_prevents_pause_on_repeated_bare_short(self):
        detector = LoopDetector()
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        detector.observe(direction="worker_to_planner", message_id="w1",
                         text="Continue.", cycle_count=1)
        third = detector.observe(direction="planner_to_worker", message_id="p2",
                                 text="Continue.", cycle_count=2)
        self.assertEqual(third.action, "warn")
        self.assertFalse(third.no_progress)

    def test_stop_hold_short_message_is_exempt(self):
        detector = LoopDetector()
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        decision = detector.observe(direction="worker_to_planner", message_id="w1",
                                    text="[Relay a 2026-01-01T00:00:00Z] Stop.", cycle_count=1)
        self.assertTrue(decision.exempt_stop_hold)
        self.assertEqual(decision.action, "none")
        self.assertEqual(detector.streak, 0)

    def test_long_message_with_stop_words_is_not_bare(self):
        detector = LoopDetector()
        long_text = ("Please stop the server and hold the release while "
                     "checking the configuration files carefully today and "
                     "reviewing the deployment checklist step by step before "
                     "proceeding any further with the rollout today.")
        decision = detector.observe(direction="planner_to_worker", message_id="p1",
                                    text=long_text, cycle_count=1)
        self.assertFalse(decision.bare_short)
        self.assertFalse(decision.exempt_stop_hold)
        self.assertEqual(detector.streak, 0)

    def test_substantive_message_resets_streak(self):
        detector = LoopDetector()
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        reset = detector.observe(
            direction="worker_to_planner", message_id="w1",
            text=("Implemented the parser fix and verified it with the full "
                  "test suite. All checks pass, the change is ready, and "
                  "the remaining work is deployment monitoring in production."),
            cycle_count=1)
        self.assertEqual(reset.streak, 0)
        self.assertEqual(reset.action, "none")

    def test_snapshot_roundtrip_preserves_streak_without_content(self):
        detector = LoopDetector()
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=3)
        snapshot = detector.to_dict()
        self.assertNotIn("Continue", str(snapshot))
        restored = LoopDetector.from_dict(snapshot)
        self.assertEqual(restored.streak, 1)
        self.assertEqual(restored.last_cycle_count, 3)
        self.assertEqual(restored._streak_start_cycle, 3)

    def test_recent_ring_bounded_and_content_free(self):
        detector = LoopDetector()
        for i in range(25):
            detector.observe(direction="planner_to_worker", message_id=f"p{i}",
                             text="Continue.", cycle_count=1, timestamp=1000.0 + i)
        snapshot = detector.to_dict()
        self.assertNotIn("Continue", str(snapshot))
        self.assertEqual(len(snapshot["recent"]), 20)
        self.assertEqual(snapshot["recent"][0]["at"], 1005.0)
        self.assertEqual(snapshot["recent"][-1]["at"], 1024.0)
        self.assertEqual(snapshot["thresholds"]["max_bare_words"], 25)
        restored = LoopDetector.from_dict(snapshot)
        self.assertEqual(len(restored.to_dict()["recent"]), 20)

    def test_loopguard_acknowledgement_is_neutral(self):
        detector = LoopDetector()
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        decision = detector.observe(direction="worker_to_planner", message_id="w1",
                                    text="[Relay a 2026-01-01T00:00:00Z] LOOPGUARD-HOLD: holding position, no new work started.",
                                    cycle_count=1)
        self.assertEqual(decision.action, "none")
        self.assertEqual(detector.streak, 0)
        self.assertTrue(decision.exempt_stop_hold)

    def test_worker_notification_queue_persists_and_reset_clears(self):
        detector = LoopDetector()
        self.assertTrue(detector.queue_worker_notification("hold please"))
        self.assertFalse(detector.queue_worker_notification("again"))
        snapshot = detector.to_dict()
        self.assertEqual(snapshot["pending_worker_notification"], "hold please")
        restored = LoopDetector.from_dict(snapshot)
        self.assertEqual(restored.pending_worker_notification, "hold please")
        restored.last_notification = {"planner": "queued", "worker": "queued"}
        restored.reset()
        self.assertIsNone(restored.pending_worker_notification)
        self.assertEqual(restored.last_notification, {})

    def test_custom_thresholds_change_bare_short(self):
        detector = LoopDetector()
        detector.configure({"max_bare_words": 5})
        longish = detector.observe(direction="planner_to_worker", message_id="p1",
                                   text="One two three four five six.", cycle_count=1)
        self.assertFalse(longish.bare_short)
        short = detector.observe(direction="planner_to_worker", message_id="p2",
                                 text="One two three.", cycle_count=1)
        self.assertTrue(short.bare_short)

    def test_priority_signals_can_be_ignored(self):
        detector = LoopDetector()
        detector.configure({"use_near_duplicate": False, "use_no_progress": False,
                            "warn_streak": 2, "pause_streak": 2})
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        decision = detector.observe(direction="worker_to_planner", message_id="w1",
                                    text="Different words entirely now.", cycle_count=9)
        self.assertEqual(decision.action, "pause")

    def test_require_both_off_pauses_on_single_signal(self):
        detector = LoopDetector()
        detector.configure({"require_both": False, "pause_streak": 2, "warn_streak": 2})
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=5)
        decision = detector.observe(direction="planner_to_worker", message_id="p2",
                                    text="Continue.", cycle_count=6)
        self.assertTrue(decision.near_duplicate)
        self.assertFalse(decision.no_progress)
        self.assertEqual(decision.action, "pause")

    def test_custom_exempt_phrase_and_stop_hold_toggle_off(self):
        detector = LoopDetector()
        detector.configure({"exempt_phrases": "waiting for deploy"})
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        decision = detector.observe(direction="worker_to_planner", message_id="w1",
                                    text="Waiting for deploy.", cycle_count=1)
        self.assertEqual(decision.action, "none")
        self.assertEqual(detector.streak, 0)
        strict = LoopDetector()
        strict.configure({"exempt_stop_hold": False})
        strict.observe(direction="worker_to_planner", message_id="w1",
                       text="Stop.", cycle_count=1)
        self.assertEqual(strict.streak, 1)

    def test_reset_streak_keeps_evidence(self):
        detector = LoopDetector()
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        detector.observe(direction="planner_to_worker", message_id="p2",
                         text="Continue.", cycle_count=1)
        self.assertEqual(detector.streak, 2)
        detector.reset_streak()
        self.assertEqual(detector.streak, 0)
        self.assertEqual(detector.observations, 2)
        self.assertEqual(len(detector.to_dict()["recent"]), 2)

    def test_reset_clears_streak_and_evidence(self):
        detector = LoopDetector()
        detector.observe(direction="planner_to_worker", message_id="p1",
                         text="Continue.", cycle_count=1)
        detector.observe(direction="planner_to_worker", message_id="p2",
                         text="Continue.", cycle_count=1)
        self.assertGreaterEqual(detector.streak, 2)
        detector.reset()
        self.assertEqual(detector.streak, 0)
        self.assertEqual(detector.observations, 0)
        self.assertEqual(detector.to_dict()["recent"], [])


if __name__ == "__main__":
    unittest.main()
