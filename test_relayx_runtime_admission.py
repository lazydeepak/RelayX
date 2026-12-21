"""Runtime admission through the actual CLI entry (isolated temporary HOME)."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REAL_HOME = Path.home()
REAL_RUNTIME = Path.home() / ".local/state/terminalbot/standalone"
LEGACY_REL = Path(".local/state/terminalbot/standalone")
CANONICAL_REL = Path(".local/state/relayx/standalone")
PLANNER = "https://chatgpt.com/c/fixture-conversation"


def real_worker_session():
    """An existing Worker session id, so the read-only status probe is fast."""
    try:
        data = json.loads((REAL_RUNTIME / "settings.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    for project in data.get("projects") or []:
        for pair in project.get("pairs") or []:
            if pair.get("worker_session"):
                return pair["worker_session"]
    return None


WORKER = real_worker_session() or "ses_fixture"


class RuntimeAdmissionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "dev" / "EngineA").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def seed_node_modules(self, runtime):
        runtime.mkdir(parents=True, exist_ok=True)
        link = runtime / "node_modules"
        if not link.exists():
            link.symlink_to(REAL_RUNTIME / "node_modules")

    def write_runtime(self, relative, *, background=True, projects=None):
        runtime = self.home / relative
        runtime.mkdir(parents=True, exist_ok=True)
        settings = {"schema": 6, "selected_project_id": "proj-1",
                    "background_submission": background,
                    "background_method": "enter",
                    "projects": projects or [{
                        "id": "proj-1", "name": "EngineA",
                        "pairs": [{"id": "pair-1", "slot": "development", "name": "Development",
                                   "planner_url": PLANNER, "worker_session": WORKER}]}]}
        (runtime / "settings.json").write_text(json.dumps(settings, indent=2))
        self.seed_node_modules(runtime)
        return runtime

    def env(self):
        env = {**os.environ, "HOME": str(self.home)}
        # HOME is isolated for RelayX runtime resolution only; the shared
        # OpenCode CLI keeps its real XDG directories (it hangs otherwise).
        env.update({"XDG_DATA_HOME": str(REAL_HOME / ".local/share"),
                    "XDG_STATE_HOME": str(REAL_HOME / ".local/state"),
                    "XDG_CONFIG_HOME": str(REAL_HOME / ".config"),
                    "XDG_CACHE_HOME": str(REAL_HOME / ".cache")})
        for key in ("RELAYX_CHROME_PROFILE", "BOT_CHROME_PROFILE", "TB_HOST", "RELAYX_HOST"):
            env.pop(key, None)
        return env

    def command(self, entry="relayx.py", extra=()):
        return [sys.executable, str(ROOT / entry), "--host", "127.0.0.1", "--port", "0", *extra]

    def launch(self, entry="relayx.py", extra=()):
        process = subprocess.Popen(self.command(entry, extra), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=self.env(), cwd=str(ROOT))
        line = process.stdout.readline().strip()
        self.assertTrue(line.startswith("http://127.0.0.1:"),
                        f"no dashboard URL: {line!r} {process.stderr.read() if process.poll() is not None else ''}")
        return process, line

    def status(self, line):
        with urllib.request.urlopen(line + "api/status", timeout=30) as response:
            return json.load(response)

    def finish(self, process):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)

    def refusal(self, extra=()):
        return subprocess.run(self.command(extra=extra), capture_output=True, text=True,
                              env=self.env(), cwd=str(ROOT), timeout=90)

    @unittest.skipUnless((REAL_RUNTIME / "node_modules/playwright").exists(),
                         "playwright runtime not installed")
    def test_omitted_runtime_adopts_existing_legacy_runtime(self):
        legacy = self.write_runtime(LEGACY_REL)
        identity = hashlib.sha256(f"{PLANNER}\0{WORKER}".encode()).hexdigest()
        journal_path = legacy / f"pair-{identity}.json"
        journal = {"planner_url": PLANNER, "worker_session": WORKER,
                   "operator_intent": {"value": "stopped"},
                   "uncertain": {"operation_id": "op-preserved", "direction": "worker_to_planner",
                                 "submission_attempted": True, "text": "evidence"}}
        journal_path.write_text(json.dumps(journal))
        before = journal_path.read_bytes()
        process, line = self.launch()
        try:
            data = self.status(line)
            self.assertEqual(Path(data["runtime"]), legacy.resolve())
            self.assertEqual([p["name"] for p in data["projects"]], ["EngineA"])
            self.assertTrue(data["background_submission"])
            pair = data["projects"][0]["pairs"][0]
            self.assertEqual((pair["planner_url"], pair["worker_session"]), (PLANNER, WORKER))
        finally:
            self.finish(process)
        self.assertEqual(journal_path.read_bytes(), before, "journal evidence preserved")
        self.assertFalse((self.home / CANONICAL_REL).exists(),
                         "legacy adoption must not create an empty canonical runtime")

    @unittest.skipUnless((REAL_RUNTIME / "node_modules/playwright").exists(),
                         "playwright runtime not installed")
    def test_fresh_installation_uses_canonical_runtime(self):
        self.seed_node_modules(self.home / CANONICAL_REL)
        process, line = self.launch()
        try:
            data = self.status(line)
            self.assertEqual(Path(data["runtime"]), (self.home / CANONICAL_REL).resolve())
        finally:
            self.finish(process)
        self.assertFalse((self.home / LEGACY_REL).exists())

    @unittest.skipUnless((REAL_RUNTIME / "node_modules/playwright").exists(),
                         "playwright runtime not installed")
    def test_existing_canonical_installation_uses_canonical(self):
        runtime = self.write_runtime(CANONICAL_REL)
        process, line = self.launch()
        try:
            self.assertEqual(Path(self.status(line)["runtime"]), runtime.resolve())
        finally:
            self.finish(process)

    def test_dual_populated_runtimes_refuse(self):
        self.write_runtime(LEGACY_REL)
        self.write_runtime(CANONICAL_REL)
        result = self.refusal()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Ambiguous RelayX runtime", result.stderr + result.stdout)

    def test_incomplete_migration_cannot_be_bypassed(self):
        self.write_runtime(LEGACY_REL)
        state = self.home / ".local/state/relayx-migration-state.json"
        state.write_text(json.dumps({"version": 1, "phase": "moved"}))
        result = self.refusal()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("migration is incomplete", result.stderr + result.stdout)
        # An explicit managed path cannot bypass the incomplete state either.
        result = self.refusal(extra=("--runtime", str(self.home / LEGACY_REL)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("migration is incomplete", result.stderr + result.stdout)

    @unittest.skipUnless((REAL_RUNTIME / "node_modules/playwright").exists(),
                         "playwright runtime not installed")
    def test_explicit_custom_runtime_remains_functional(self):
        custom = self.write_runtime(Path("custom-runtime"))
        process, line = self.launch(extra=("--runtime", str(custom)))
        try:
            self.assertEqual(Path(self.status(line)["runtime"]), custom.resolve())
        finally:
            self.finish(process)
        self.assertFalse((self.home / CANONICAL_REL).exists())

    @unittest.skipUnless((REAL_RUNTIME / "node_modules/playwright").exists(),
                         "playwright runtime not installed")
    def test_legacy_and_canonical_entry_points_resolve_identically(self):
        legacy = self.write_runtime(LEGACY_REL)
        resolved = []
        for entry in ("relayx.py", "terminalbot.py"):
            process, line = self.launch(entry=entry)
            try:
                resolved.append(self.status(line)["runtime"])
            finally:
                self.finish(process)
        self.assertEqual(resolved[0], resolved[1])
        self.assertEqual(Path(resolved[0]), legacy.resolve())


if __name__ == "__main__":
    unittest.main()
