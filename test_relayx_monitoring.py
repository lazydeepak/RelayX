import unittest

from relayx_monitoring import MONITORING_PRESETS, WatcherState, evaluate_signals, normalize_monitoring_config


class EvaluateSignalsTests(unittest.TestCase):
    def test_generating_planner_never_signals(self):
        signals = evaluate_signals({"status": "running",
                                    "phase": "waiting_for_planner_completion",
                                    "phase_elapsed_seconds": 7200})
        self.assertEqual(signals, [])

    def test_attention_signals(self):
        keys = {s["key"] for s in evaluate_signals(
            {"unresolved": {"x": 1}, "phase": "planner_timeout", "recovery_open": 1})}
        self.assertTrue({"unresolved", "timeout_phase", "recovery_open"} <= keys)

    def test_watch_signals(self):
        signals = evaluate_signals({
            "status": "running", "phase": "waiting_for_worker",
            "phase_elapsed_seconds": 2000,
            "worker_observation": {"state": "idle", "observation_error": "boom"},
            "loop_detector": {"streak": 3},
            "planner_cooldown": {"active": True, "reason": "load limited"},
        })
        labels = " | ".join(s["label"] for s in signals)
        self.assertIn("loop streak 3", labels)
        self.assertIn("planner cooldown: load limited", labels)
        self.assertIn("worker idle while awaiting report", labels)
        self.assertIn("worker read degraded", labels)


class WatcherStateTests(unittest.TestCase):
    SIGNAL = [{"key": "timeout_phase", "level": "ATTENTION", "label": "timeout phase"}]

    def test_action_after_persistent_ticks_once_per_episode(self):
        watcher = WatcherState()
        config = {"action": "pause_notify", "persistent_ticks": 3}
        events, actions, _cleared = watcher.observe(self.SIGNAL, config, now=100.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(actions, [])
        watcher.observe(self.SIGNAL, config, now=130.0)
        _events, actions, _cleared = watcher.observe(self.SIGNAL, config, now=160.0)
        self.assertEqual(len(actions), 1)
        _events, actions, _cleared = watcher.observe(self.SIGNAL, config, now=190.0)
        self.assertEqual(actions, [])  # once per episode

    def test_log_only_never_actions(self):
        watcher = WatcherState()
        config = {"action": "log_only", "persistent_ticks": 1}
        _events, actions, _cleared = watcher.observe(self.SIGNAL, config, now=100.0)
        self.assertEqual(actions, [])

    def test_episode_resets_when_signal_clears(self):
        watcher = WatcherState()
        config = {"action": "notify", "persistent_ticks": 2}
        watcher.observe(self.SIGNAL, config, now=100.0)
        watcher.observe([], config, now=130.0)
        _events, actions, _cleared = watcher.observe(self.SIGNAL, config, now=160.0)
        self.assertEqual(actions, [])
        _events, actions, _cleared = watcher.observe(self.SIGNAL, config, now=190.0)
        self.assertEqual(len(actions), 1)

    def test_snapshot_roundtrip(self):
        watcher = WatcherState()
        watcher.observe(self.SIGNAL, {"persistent_ticks": 3}, now=100.0)
        restored = WatcherState.from_dict(watcher.to_dict())
        self.assertEqual(restored.active["timeout_phase"]["count"], 1)
        self.assertEqual(restored.snapshot()["active"][0]["key"], "timeout_phase")

    def test_episode_history_and_clear(self):
        watcher = WatcherState()
        config = {"action": "log_only", "persistent_ticks": 2}
        watcher.observe(self.SIGNAL, config, now=100.0)
        _events, _actions, cleared = watcher.observe([], config, now=130.0)
        self.assertEqual(len(cleared), 1)
        self.assertEqual(cleared[0]["ticks"], 1)
        self.assertEqual(len(watcher.history), 1)
        restored = WatcherState.from_dict(watcher.to_dict())
        self.assertEqual(len(restored.history), 1)
        self.assertEqual(restored.snapshot()["history"][0]["key"], "timeout_phase")

    def test_custom_thresholds(self):
        signals = evaluate_signals(
            {"status": "running", "phase": "waiting_for_worker",
             "phase_elapsed_seconds": 400},
            thresholds={"phase_long_seconds": 300, "worker_idle_seconds": 9999})
        labels = [s["key"] for s in signals]
        self.assertIn("phase_long", labels)
        self.assertNotIn("worker_idle_awaited", labels)

    def test_presets_are_complete_and_valid(self):
        for name in ("strict", "balanced", "quiet"):
            self.assertIn(name, MONITORING_PRESETS)
            cfg = normalize_monitoring_config(MONITORING_PRESETS[name])
            self.assertEqual(cfg["action"], MONITORING_PRESETS[name]["action"])
        self.assertEqual(MONITORING_PRESETS["strict"]["action"], "pause_notify")
        self.assertEqual(MONITORING_PRESETS["quiet"]["action"], "log_only")

    def test_config_normalization_bounds(self):
        self.assertEqual(normalize_monitoring_config({"persistent_ticks": 99})["persistent_ticks"], 20)
        self.assertEqual(normalize_monitoring_config({"action": "bogus"})["action"], "log_only")


if __name__ == "__main__":
    unittest.main()
