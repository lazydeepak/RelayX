"""Isolated R5 LaunchAgent migration tests (temporary dirs, fake launchctl)."""
import json
import os
import plistlib
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import relayx_agent_migrate as agent
import relayx_runner
from relayx_runner import LAUNCH_AGENT_CANONICAL_LABEL, LAUNCH_AGENT_LEGACY_LABEL, LiveAdapters, resolve_launch_agent

PROFILE = "/Users/u/.terminalbot/chrome-profile"


class FakeLaunchctl:
    def __init__(self):
        self.loaded, self.running, self.calls, self.fail = set(), set(), [], {}

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        if command[0] != "launchctl":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        action = command[1]
        if action == "print":
            label = command[2].rsplit("/", 1)[-1]
            if label in self.loaded:
                state = "state = running\n" if label in self.running else "state = waiting\n"
                return SimpleNamespace(returncode=0, stdout=state, stderr="")
            return SimpleNamespace(returncode=113, stdout="", stderr="Could not find service")
        if action == "bootstrap":
            if self.fail.get("bootstrap"):
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            self.loaded.add(Path(command[3]).stem)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if action == "bootout":
            label = command[2].rsplit("/", 1)[-1]
            if self.fail.get("bootout"):
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            self.loaded.discard(label)
            self.running.discard(label)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if action == "kickstart":
            label = command[-1].rsplit("/", 1)[-1]
            if self.fail.get("kickstart"):
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            self.loaded.add(label)
            self.running.add(label)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class AgentMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.launch_dir = self.tmp / "LaunchAgents"
        self.launch_dir.mkdir()
        self.backup_root = self.tmp / "backup"
        self.state = self.tmp / "state.json"
        self.lock = self.tmp / "lock"
        self.launchctl = FakeLaunchctl()
        self.endpoint = {"reachable": False}
        for module in (agent, relayx_runner):
            patcher = mock.patch.object(module, "launch_agent_plist_path",
                                        lambda label: self.launch_dir / f"{label}.plist")
            patcher.start()
            self.addCleanup(patcher.stop)
        profile = mock.patch.object(agent, "configured_chrome_profile", lambda: Path(PROFILE))
        profile.start()
        self.addCleanup(profile.stop)
        runner_profile = mock.patch.object(relayx_runner, "configured_chrome_profile", lambda: Path(PROFILE))
        runner_profile.start()
        self.addCleanup(runner_profile.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def write_plist(self, label, profile=PROFILE):
        path = self.launch_dir / f"{label}.plist"
        path.write_bytes(plistlib.dumps({
            "Label": label,
            "ProgramArguments": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                                 f"--user-data-dir={profile}",
                                 "--remote-debugging-address=127.0.0.1",
                                 "--remote-debugging-port=9223", "https://chatgpt.com/"],
            "RunAtLoad": False, "KeepAlive": False, "ProcessType": "Interactive"}))
        return path

    def cdp(self):
        return bool(self.launchctl.running)

    def run_apply(self):
        return agent.apply(runner=self.launchctl, state_path=self.state,
                           backup_root=self.backup_root, lock_path=self.lock,
                           cdp_reachable=self.cdp, report=lambda *_: None, wait_timeout=0.05)

    def run_rollback(self):
        return agent.rollback(runner=self.launchctl, state_path=self.state, lock_path=self.lock,
                              cdp_reachable=self.cdp, report=lambda *_: None, wait_timeout=0.05)

    def test_apply_migrates_label_and_preserves_configuration(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.running.add(LAUNCH_AGENT_LEGACY_LABEL)
        final = self.run_apply()
        self.assertEqual(final["phase"], "verified")
        canonical = self.launch_dir / f"{LAUNCH_AGENT_CANONICAL_LABEL}.plist"
        data = plistlib.loads(canonical.read_bytes())
        self.assertEqual(data["Label"], LAUNCH_AGENT_CANONICAL_LABEL)
        self.assertIn(f"--user-data-dir={PROFILE}", data["ProgramArguments"])
        self.assertFalse(data["RunAtLoad"])
        self.assertFalse(data["KeepAlive"])
        self.assertFalse((self.launch_dir / f"{LAUNCH_AGENT_LEGACY_LABEL}.plist").exists())
        self.assertIn(LAUNCH_AGENT_CANONICAL_LABEL, self.launchctl.loaded)
        self.assertNotIn(LAUNCH_AGENT_LEGACY_LABEL, self.launchctl.loaded)

    def test_apply_refuses_both_loaded(self):
        self.launchctl.loaded.update({LAUNCH_AGENT_LEGACY_LABEL, LAUNCH_AGENT_CANONICAL_LABEL})
        with self.assertRaisesRegex(agent.MigrationError, "both Chrome LaunchAgents"):
            self.run_apply()

    def test_malformed_legacy_plist_is_refused(self):
        (self.launch_dir / f"{LAUNCH_AGENT_LEGACY_LABEL}.plist").write_text("not a plist")
        with self.assertRaisesRegex(agent.MigrationError, "missing or malformed"):
            self.run_apply()

    def test_bootstrap_failure_is_recoverable(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.fail["bootstrap"] = True
        with self.assertRaisesRegex(agent.MigrationError, "could not be bootstrapped"):
            self.run_apply()
        self.launchctl.fail["bootstrap"] = False
        final = self.run_apply()
        self.assertEqual(final["phase"], "verified")

    def test_bootout_failure_is_reported(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.fail["bootout"] = True
        with self.assertRaisesRegex(agent.MigrationError, "could not be stopped"):
            self.run_apply()

    def test_endpoint_still_reachable_refuses_canonical_start(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        with mock.patch.object(agent, "_wait_endpoint", return_value=False):
            with self.assertRaisesRegex(agent.MigrationError, "still reachable"):
                self.run_apply()

    def test_interrupted_after_plist_moved_resumes(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.running.add(LAUNCH_AGENT_LEGACY_LABEL)
        self.run_apply()
        # Reconstruct an interruption right after the plist move.
        self.state.write_text(json.dumps({
            "phase": "plist-moved", "backup": json.loads(self.state.read_text())["backup"],
            "prior_loaded": True, "prior_running": True}))
        self.launchctl.loaded.clear()
        self.launchctl.running.clear()
        final = self.run_apply()
        self.assertEqual(final["phase"], "verified")

    def test_rollback_restores_legacy_plist_and_running_state(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.running.add(LAUNCH_AGENT_LEGACY_LABEL)
        self.run_apply()
        final = self.run_rollback()
        self.assertEqual(final["phase"], "rolled-back")
        legacy = self.launch_dir / f"{LAUNCH_AGENT_LEGACY_LABEL}.plist"
        self.assertTrue(legacy.exists())
        self.assertEqual(plistlib.loads(legacy.read_bytes())["Label"], LAUNCH_AGENT_LEGACY_LABEL)
        self.assertFalse((self.launch_dir / f"{LAUNCH_AGENT_CANONICAL_LABEL}.plist").exists())
        self.assertIn(LAUNCH_AGENT_LEGACY_LABEL, self.launchctl.loaded)
        self.assertNotIn(LAUNCH_AGENT_CANONICAL_LABEL, self.launchctl.loaded)

    def test_repeated_apply_and_rollback_are_idempotent(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.run_apply()
        self.run_apply()
        self.assertEqual(json.loads(self.state.read_text())["phase"], "verified")
        self.run_rollback()
        self.run_rollback()
        self.assertEqual(json.loads(self.state.read_text())["phase"], "rolled-back")

    def test_report_classifies_states(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.assertEqual(agent.classify(runner=self.launchctl, state_path=self.state)["status"],
                         "legacy-installed")
        self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        self.assertEqual(agent.classify(runner=self.launchctl, state_path=self.state)["status"],
                         "legacy-loaded")
        self.launchctl.loaded.add(LAUNCH_AGENT_CANONICAL_LABEL)
        self.assertEqual(agent.classify(runner=self.launchctl, state_path=self.state)["status"],
                         "both-loaded-conflict")


    def test_rollback_restores_all_original_states(self):
        cases = [("unloaded", False, False), ("loaded-stopped", True, False), ("running", True, True)]
        for name, prior_loaded, prior_running in cases:
            with self.subTest(name):
                for item in self.launch_dir.iterdir():
                    item.unlink()
                self.launchctl.loaded.clear()
                self.launchctl.running.clear()
                if self.state.exists():
                    self.state.unlink()
                self.backup_root = self.tmp / f"backup-{name}"
                self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
                if prior_loaded:
                    self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
                    if prior_running:
                        self.launchctl.running.add(LAUNCH_AGENT_LEGACY_LABEL)
                self.run_apply()
                self.launchctl.loaded.clear()
                self.launchctl.running.clear()
                final = self.run_rollback()
                self.assertEqual(final["phase"], "rolled-back")
                self.assertEqual(LAUNCH_AGENT_LEGACY_LABEL in self.launchctl.loaded, prior_loaded)
                self.assertEqual(LAUNCH_AGENT_LEGACY_LABEL in self.launchctl.running, prior_running)

    def test_concurrent_agent_migrations_are_excluded(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        descriptor = agent._acquire_lock(self.lock)
        try:
            with self.assertRaisesRegex(agent.MigrationError, "another RelayX agent migration"):
                self.run_apply()
        finally:
            os.close(descriptor)

    def test_report_leaves_files_and_services_unchanged(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        before = {p.name: p.read_bytes() for p in self.launch_dir.iterdir()}
        calls_before = len(self.launchctl.calls)
        view = agent.classify(runner=self.launchctl, state_path=self.state)
        self.assertEqual(view["status"], "legacy-loaded")
        self.assertEqual({p.name: p.read_bytes() for p in self.launch_dir.iterdir()}, before)
        self.assertFalse([c for c in self.launchctl.calls[calls_before:]
                          if len(c) > 1 and c[1] in ("bootstrap", "bootout", "kickstart")])
        self.assertFalse(self.state.exists())

    def test_resume_refuses_modified_legacy_plist(self):
        legacy = self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        backup = self.tmp / "backup-manual"
        backup.mkdir()
        shutil.copy2(legacy, backup / legacy.name)
        self.state.write_text(json.dumps({
            "phase": "started", "backup": str(backup),
            "legacy_plist_sha256": "deadbeef", "prior_loaded": False, "prior_running": False}))
        with self.assertRaisesRegex(agent.MigrationError, "changed since the migration backup"):
            self.run_apply()

    def test_resume_refuses_replaced_canonical_plist(self):
        legacy = self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        backup = self.tmp / "backup-manual"
        backup.mkdir()
        shutil.copy2(legacy, backup / legacy.name)
        canonical = self.launch_dir / f"{LAUNCH_AGENT_CANONICAL_LABEL}.plist"
        canonical.write_bytes(plistlib.dumps({"Label": "something.else"}))
        self.state.write_text(json.dumps({
            "phase": "plist-moved", "backup": str(backup),
            "legacy_plist_sha256": agent._sha256(legacy),
            "prior_loaded": False, "prior_running": False}))
        with self.assertRaisesRegex(agent.MigrationError, "replaced unexpectedly"):
            self.run_apply()

    def test_forced_restart_refused_when_service_not_verifiably_running(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL)
        self.launchctl.fail["kickstart"] = True
        adapter = LiveAdapters(tempfile.gettempdir(), runner=self.launchctl)
        adapter.cdp_port_reachable = lambda *a, **k: False
        with self.assertRaisesRegex(RuntimeError, "refusing a forced restart"):
            adapter.launch_dedicated_browser(wait_timeout=0.01)
        self.assertFalse([c for c in self.launchctl.calls if "-k" in c])

    def test_launchctl_inspection_failure_is_not_treated_as_absent(self):
        def failing(command, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="permission denied")

        adapter = LiveAdapters(tempfile.gettempdir(), runner=failing)
        adapter.cdp_port_reachable = lambda *a, **k: False
        with self.assertRaisesRegex(RuntimeError, "inspection failed"):
            adapter.launch_dedicated_browser(wait_timeout=0.01)

    def test_wrong_profile_endpoint_is_never_terminated_or_adopted(self):
        self.write_plist(LAUNCH_AGENT_LEGACY_LABEL, profile="/Users/u/other-profile")
        self.launchctl.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        adapter = LiveAdapters(tempfile.gettempdir(), runner=self.launchctl)
        adapter.cdp_port_reachable = lambda *a, **k: True
        with self.assertRaisesRegex(RuntimeError, "refusing to use or terminate"):
            adapter.launch_dedicated_browser()
        self.assertFalse([c for c in self.launchctl.calls
                          if len(c) > 1 and c[1] in ("kickstart", "bootout")])



class LaunchAgentResolutionTests(unittest.TestCase):
    def test_resolution_prefers_existing_install_and_refuses_conflicts(self):
        legacy, canonical = LAUNCH_AGENT_LEGACY_LABEL, LAUNCH_AGENT_CANONICAL_LABEL
        self.assertEqual(resolve_launch_agent([legacy], [legacy]), (legacy, "loaded"))
        self.assertEqual(resolve_launch_agent([canonical], [canonical]), (canonical, "loaded"))
        self.assertEqual(resolve_launch_agent([], [legacy]), (legacy, "installed"))
        self.assertEqual(resolve_launch_agent([], [canonical]), (canonical, "installed"))
        with self.assertRaisesRegex(RuntimeError, "both RelayX Chrome LaunchAgents are loaded"):
            resolve_launch_agent([legacy, canonical], [legacy, canonical])
        with self.assertRaisesRegex(RuntimeError, "plists exist"):
            resolve_launch_agent([], [legacy, canonical])
        with self.assertRaisesRegex(RuntimeError, "no RelayX Chrome LaunchAgent"):
            resolve_launch_agent([], [])

    def test_launch_reuses_healthy_browser_without_kickstart(self):
        runner = FakeLaunchctl()
        adapter = LiveAdapters(tempfile.gettempdir(), runner=runner)
        adapter.cdp_port_reachable = lambda *a, **k: True
        adapter._verify_cdp_endpoint = lambda: LAUNCH_AGENT_LEGACY_LABEL
        self.assertTrue(adapter.launch_dedicated_browser()["reused"])
        self.assertEqual([c for c in runner.calls if "kickstart" in c], [])

    def test_launch_starts_without_force_restart(self):
        runner = FakeLaunchctl()
        runner.loaded.add(LAUNCH_AGENT_LEGACY_LABEL)
        adapter = LiveAdapters(tempfile.gettempdir(), runner=runner)
        adapter.cdp_port_reachable = lambda *a, **k: LAUNCH_AGENT_LEGACY_LABEL in runner.running
        result = adapter.launch_dedicated_browser(wait_timeout=1)
        self.assertFalse(result["forced"])
        kickstarts = [c for c in runner.calls if "kickstart" in c]
        self.assertTrue(kickstarts)
        self.assertNotIn("-k", kickstarts[0])

    def test_launch_refuses_when_both_agents_loaded(self):
        runner = FakeLaunchctl()
        runner.loaded.update({LAUNCH_AGENT_LEGACY_LABEL, LAUNCH_AGENT_CANONICAL_LABEL})
        adapter = LiveAdapters(tempfile.gettempdir(), runner=runner)
        adapter.cdp_port_reachable = lambda *a, **k: False
        with self.assertRaisesRegex(RuntimeError, "both RelayX Chrome LaunchAgents"):
            adapter.launch_dedicated_browser(wait_timeout=0.01)



if __name__ == "__main__":
    unittest.main()
