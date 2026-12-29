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


if __name__ == "__main__":
    unittest.main()
