"""Isolated R4 runtime-migration tests (temporary directories only)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import relayx_dashboard
import relayx_migrate
from relayx_migrate import MigrationError, apply, classify, rollback


class RuntimeMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state = self.tmp / "migration-state.json"
        self.lock = self.tmp / "migration.lock"

    def tearDown(self):
        self._tmp.cleanup()

    def make_runtime(self, root, settings=None, journal=None):
        root = Path(root)
        root.mkdir(parents=True)
        (root / "settings.json").write_text(json.dumps(
            settings if settings is not None else {"schema": 6, "projects": []}))
        if journal is not None:
            (root / "pair-j.json").write_text(json.dumps(journal))
        return root

    def _apply(self, source, process_scan=lambda: []):
        return apply(source, self.tmp / "dst", self.state, self.lock,
                     process_scan=process_scan, report=lambda *_: None)

    def _rollback(self, process_scan=lambda: []):
        return rollback(self.tmp / "src", self.tmp / "dst", self.state, self.lock,
                        process_scan=process_scan, report=lambda *_: None)

    def _resolve_paths(self, canonical, legacy, state):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(mock.patch.object(relayx_dashboard, "DEFAULT_RUNTIME", Path(canonical)))
        stack.enter_context(mock.patch.object(relayx_dashboard, "LEGACY_RUNTIME", Path(legacy)))
        stack.enter_context(mock.patch.object(relayx_dashboard, "MIGRATION_STATE_PATH", Path(state)))
        return stack

    # -- normal migration and rollback ------------------------------------

    def test_apply_and_rollback_preserve_settings_pending_and_watermarks(self):
        journal = {"planner_url": "https://chatgpt.com/c/x", "worker_session": "ses_x",
                   "uncertain": {"operation_id": "op-1", "submission_attempted": True},
                   "last_confirmed": {"operation": {"operation_id": "op-0"}},
                   "confirmed_deliveries": [{"operation": {"operation_id": "op-0"}}]}
        settings = {"schema": 6, "background_submission": True,
                    "projects": [{"id": "p1", "pairs": [{"id": "pair1"}]}]}
        source = self.make_runtime(self.tmp / "src", settings=settings, journal=journal)
        destination = self.tmp / "dst"
        final = self._apply(source)
        self.assertEqual(final["phase"], "verified")
        self.assertTrue(source.is_symlink())
        self.assertEqual(Path(os.path.realpath(source)), destination.resolve())
        self.assertEqual(json.loads((destination / "settings.json").read_text()), settings)
        self.assertEqual(json.loads((destination / "pair-j.json").read_text()), journal)
        self.assertTrue((destination / relayx_migrate.PROVENANCE_NAME).exists())
        # Post-migration change must survive the rollback.
        changed = {**journal, "last_confirmed": {"operation": {"operation_id": "op-2"}}}
        (destination / "pair-j.json").write_text(json.dumps(changed))
        self._rollback()
        self.assertEqual(json.loads((source / "pair-j.json").read_text()), changed)
        self.assertFalse(destination.exists())
        self.assertEqual(json.loads(self.state.read_text())["phase"], "rolled_back")

    def test_repeated_apply_and_rollback_are_idempotent(self):
        source = self.make_runtime(self.tmp / "src")
        self._apply(source)
        self._apply(source)
        self.assertEqual(json.loads(self.state.read_text())["phase"], "verified")
        self._rollback()
        self._rollback()
        self.assertEqual(json.loads(self.state.read_text())["phase"], "rolled_back")
        self.assertTrue(source.is_dir())
        self.assertFalse((self.tmp / "dst").exists())

    # -- runtime path resolution -----------------------------------------

    def test_fresh_installation_resolves_canonical(self):
        canonical = self.tmp / "canonical"
        legacy = self.tmp / "legacy"
        with self._resolve_paths(canonical, legacy, self.state):
            self.assertEqual(relayx_dashboard.resolve_runtime_path(), canonical.resolve())
            self.assertFalse(canonical.exists(), "resolving must never create a runtime")

    def test_legacy_installation_without_migration_keeps_legacy(self):
        canonical = self.tmp / "canonical"
        legacy = self.make_runtime(self.tmp / "legacy")
        with self._resolve_paths(canonical, legacy, self.state):
            self.assertEqual(relayx_dashboard.resolve_runtime_path(), legacy.resolve())
            self.assertFalse(canonical.exists(), "no automatic migration on startup")

    def test_ambiguous_dual_runtime_refuses_resolution(self):
        canonical = self.make_runtime(self.tmp / "canonical")
        legacy = self.make_runtime(self.tmp / "legacy")
        with self._resolve_paths(canonical, legacy, self.state):
            with self.assertRaisesRegex(RuntimeError, "Ambiguous RelayX runtime"):
                relayx_dashboard.resolve_runtime_path()

    def test_incomplete_migration_state_refuses_resolution(self):
        canonical = self.tmp / "canonical"
        legacy = self.make_runtime(self.tmp / "legacy")
        self.state.write_text(json.dumps({"version": 1, "phase": "moved"}))
        with self._resolve_paths(canonical, legacy, self.state):
            with self.assertRaisesRegex(RuntimeError, "migration is incomplete"):
                relayx_dashboard.resolve_runtime_path()

    # -- ownership -------------------------------------------------------

    def test_cross_process_runtime_lock_contention(self):
        source = self.make_runtime(self.tmp / "src")
        holder_code = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "time.sleep(30)\n")
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(source / "automation.lock")],
            stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            with self.assertRaisesRegex(MigrationError, "runtime lock is held"):
                self._apply(source)
        finally:
            holder.terminate()
            holder.wait(timeout=30)
        self._apply(source)
        self.assertTrue((self.tmp / "dst").is_dir())
        self.assertTrue((source / "automation.lock").exists())

    def test_running_launcher_blocks_migration(self):
        source = self.make_runtime(self.tmp / "src")
        with self.assertRaisesRegex(MigrationError, "launcher is running"):
            self._apply(source, process_scan=lambda: [{"pid": 123, "command": "python3 relayx.py"}])
        self.assertTrue(source.is_dir())
        self.assertFalse((self.tmp / "dst").exists())

    def test_migration_lock_is_exclusive_across_processes(self):
        source = self.make_runtime(self.tmp / "src")
        holder_code = (
            "import fcntl, os, sys, time\n"
            "os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "time.sleep(30)\n")
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(self.lock)],
            stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            with self.assertRaisesRegex(MigrationError, "another RelayX migration"):
                self._apply(source)
        finally:
            holder.terminate()
            holder.wait(timeout=30)

    # -- recreation / conflicts -----------------------------------------

    def test_recreated_source_is_detected_and_preserved(self):
        source = self.make_runtime(self.tmp / "src")
        self._apply(source)
        destination = self.tmp / "dst"
        os.unlink(source)
        source.mkdir()
        (source / "settings.json").write_text('{"schema": 6}')
        before = sorted(item.name for item in source.iterdir())
        with self.assertRaisesRegex(MigrationError, "refusing to choose"):
            self._apply(source)
        self.assertEqual(sorted(item.name for item in source.iterdir()), before)
        self.assertTrue((destination / "settings.json").exists())

    def test_dual_populated_runtimes_are_reported_and_untouched(self):
        source = self.make_runtime(self.tmp / "src")
        destination = self.make_runtime(self.tmp / "dst")
        before = (sorted(p.name for p in source.iterdir()), sorted(p.name for p in destination.iterdir()))
        view = classify(source, destination, self.state)
        self.assertEqual(view["status"], "dual-runtime-conflict")
        with self.assertRaises(MigrationError):
            self._apply(source)
        self.assertEqual(
            (sorted(p.name for p in source.iterdir()), sorted(p.name for p in destination.iterdir())),
            before)

    # -- crash recovery boundaries ---------------------------------------

    def test_resume_after_rename_before_moved_marker(self):
        source = self.make_runtime(self.tmp / "src")
        identity = relayx_migrate._identity(source)
        digest = relayx_migrate._manifest_digest(relayx_migrate._manifest(source))
        relayx_migrate._write_state(self.state, {
            "version": 1, "phase": "started", "source": str(source),
            "destination": str(self.tmp / "dst"),
            "source_identity": identity, "manifest_sha256": digest})
        os.rename(source, self.tmp / "dst")  # crash before the moved marker
        final = self._apply(source)
        self.assertEqual(final["phase"], "verified")
        self.assertTrue(source.is_symlink())
        self.assertEqual(relayx_migrate._identity(self.tmp / "dst"), identity)

    def test_resume_after_symlink_before_verified_state(self):
        source = self.make_runtime(self.tmp / "src")
        destination = self.tmp / "dst"
        identity = relayx_migrate._identity(source)
        digest = relayx_migrate._manifest_digest(relayx_migrate._manifest(source))
        os.rename(source, destination)
        relayx_migrate._write_state(self.state, {
            "version": 1, "phase": "moved", "source": str(source),
            "destination": str(destination),
            "source_identity": identity, "manifest_sha256": digest})
        os.symlink(destination, source)  # crash before the verified state
        final = self._apply(source)
        self.assertEqual(final["phase"], "verified")
        self.assertTrue((destination / relayx_migrate.PROVENANCE_NAME).exists())

    def test_rollback_resumes_after_symlink_removed(self):
        source = self.make_runtime(self.tmp / "src")
        self._apply(source)
        destination = self.tmp / "dst"
        state = json.loads(self.state.read_text())
        relayx_migrate._write_state(self.state, {**state, "phase": "rolling_back"})
        os.unlink(source)  # crash after removing the symlink, before rename-back
        final = self._rollback()
        self.assertEqual(final["phase"], "rolled_back")
        self.assertTrue(source.is_dir())
        self.assertFalse(destination.exists())

    def test_rollback_resume_after_rename_back(self):
        source = self.make_runtime(self.tmp / "src")
        self._apply(source)
        destination = self.tmp / "dst"
        state = json.loads(self.state.read_text())
        relayx_migrate._write_state(self.state, {**state, "phase": "rolling_back"})
        os.unlink(source)
        os.rename(destination, source)  # crash after rename-back, before rolled_back
        final = self._rollback()
        self.assertEqual(final["phase"], "rolled_back")
        self.assertTrue(source.is_dir())
        self.assertFalse(destination.exists())

    # -- install distinction / read-only safety --------------------------

    def test_fresh_canonical_only_install_remains_usable(self):
        canonical = self.make_runtime(self.tmp / "canonical")
        legacy = self.tmp / "legacy"
        with self._resolve_paths(canonical, legacy, self.state):
            for _ in range(3):
                self.assertEqual(relayx_dashboard.resolve_runtime_path(), canonical.resolve())

    def test_explicit_runtime_respects_incomplete_migration(self):
        canonical = self.tmp / "canonical"
        legacy = self.make_runtime(self.tmp / "legacy")
        self.state.write_text(json.dumps({"version": 1, "phase": "moved"}))
        with self._resolve_paths(canonical, legacy, self.state):
            with self.assertRaisesRegex(RuntimeError, "migration is incomplete"):
                relayx_dashboard.resolve_runtime_path(str(canonical))
            self.assertEqual(relayx_dashboard.resolve_runtime_path(str(self.tmp / "other")),
                             (self.tmp / "other").resolve())

    def test_report_and_dry_run_are_read_only(self):
        import contextlib
        import io
        source = self.make_runtime(self.tmp / "src")
        destination = self.tmp / "dst"
        lock = self.tmp / "migration.lock"

        def tree(root):
            root = Path(root)
            return {str(p.relative_to(root)): p.read_bytes()
                    for p in sorted(root.rglob("*")) if p.is_file()}

        before = (tree(source), json.loads(self.state.read_text()) if self.state.exists() else None)
        for mode in ("--report", "--dry-run"):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = relayx_migrate.main([
                    mode, "--source", str(source), "--destination", str(destination),
                    "--state-file", str(self.state), "--lock-file", str(lock)])
            self.assertEqual(code, 0)
            self.assertIn("legacy-unmigrated", buffer.getvalue())
        after = (tree(source), json.loads(self.state.read_text()) if self.state.exists() else None)
        self.assertEqual(after, before)
        self.assertFalse(destination.exists())
        self.assertFalse(lock.exists(), "read-only modes must not create the migration lock")

    def test_completed_migration_shares_one_lock_inode_through_both_paths(self):
        source = self.make_runtime(self.tmp / "src")
        self._apply(source)
        destination = self.tmp / "dst"
        lock_via_source = source / relayx_dashboard.RUNTIME_LOCK_NAME
        lock_via_destination = destination / relayx_dashboard.RUNTIME_LOCK_NAME
        self.assertEqual(relayx_migrate._identity(lock_via_source),
                         relayx_migrate._identity(lock_via_destination))
        view = classify(source, destination, self.state)
        self.assertEqual(view["status"], "migrated")

    def test_recreated_source_at_moved_phase_fails_closed(self):
        source = self.make_runtime(self.tmp / "src")
        destination = self.make_runtime(self.tmp / "dst")
        relayx_migrate._write_state(self.state, {
            "version": 1, "phase": "moved", "source": str(source),
            "destination": str(destination),
            "source_identity": relayx_migrate._identity(destination),
            "manifest_sha256": relayx_migrate._manifest_digest(relayx_migrate._manifest(destination))})
        (source / "recreated.json").write_text("{}")
        with self.assertRaisesRegex(MigrationError, "refusing to choose"):
            self._apply(source)
        self.assertTrue((source / "recreated.json").exists())
        self.assertTrue((destination / "settings.json").exists())

    # -- interrupted migration ------------------------------------------

    def test_resume_from_moved_and_linked_phases(self):
        for phase in ("moved", "linked"):
            with self.subTest(phase=phase):
                source = self.make_runtime(self.tmp / f"src-{phase}")
                destination = self.tmp / f"dst-{phase}"
                state_path = self.tmp / f"state-{phase}.json"
                lock_path = self.tmp / f"lock-{phase}"
                os.rename(source, destination)
                manifest = relayx_migrate._manifest(destination)
                state = {"version": 1, "phase": phase, "source": str(source),
                         "destination": str(destination),
                         "source_identity": relayx_migrate._identity(destination),
                         "manifest_sha256": relayx_migrate._manifest_digest(manifest)}
                relayx_migrate._write_provenance(destination, state)
                relayx_migrate._write_state(state_path, state)
                if phase == "linked":
                    os.symlink(destination, source)
                final = apply(source, destination, state_path, lock_path,
                              process_scan=lambda: [], report=lambda *_: None)
                self.assertEqual(final["phase"], "verified")
                self.assertTrue(source.is_symlink())

    def test_destination_without_provenance_is_not_adopted(self):
        self.make_runtime(self.tmp / "dst")
        with self.assertRaisesRegex(MigrationError, "without valid migration provenance"):
            self._apply(self.tmp / "src")

    def test_corrupt_provenance_is_not_adopted(self):
        destination = self.make_runtime(self.tmp / "dst")
        (destination / relayx_migrate.PROVENANCE_NAME).write_text("{not json")
        with self.assertRaisesRegex(MigrationError, "without valid migration provenance"):
            self._apply(self.tmp / "src")

    def test_conflicting_provenance_is_not_adopted(self):
        source = self.make_runtime(self.tmp / "src")
        destination = self.tmp / "dst"
        os.rename(source, destination)
        state = {"version": 1, "phase": "moved", "source": str(source),
                 "destination": str(destination),
                 "source_identity": relayx_migrate._identity(destination),
                 "manifest_sha256": "recorded"}
        relayx_migrate._write_provenance(destination, {**state, "manifest_sha256": "different"})
        relayx_migrate._write_state(self.state, state)
        with self.assertRaisesRegex(MigrationError, "does not match"):
            self._apply(source)

    # -- failure handling ------------------------------------------------

    def test_exdev_is_rejected_without_copying(self):
        source = self.make_runtime(self.tmp / "src")
        with mock.patch.object(relayx_migrate, "_same_filesystem", return_value=False):
            with self.assertRaisesRegex(MigrationError, "different filesystems"):
                self._apply(source)
        self.assertTrue(source.is_dir())
        self.assertFalse((self.tmp / "dst").exists())

    def test_symlink_failure_compensates_back(self):
        source = self.make_runtime(self.tmp / "src")
        with mock.patch.object(relayx_migrate.os, "symlink", side_effect=OSError("boom")):
            with self.assertRaisesRegex(MigrationError, "runtime moved back"):
                self._apply(source)
        self.assertTrue(source.is_dir())
        self.assertFalse((self.tmp / "dst").exists())

    def test_rollback_refuses_when_source_was_recreated(self):
        source = self.make_runtime(self.tmp / "src")
        self._apply(source)
        os.unlink(source)
        source.mkdir()
        (source / "recreated.json").write_text("{}")
        with self.assertRaisesRegex(MigrationError, "not the migration symlink"):
            self._rollback()
        self.assertTrue((self.tmp / "dst").is_dir())
        self.assertTrue((source / "recreated.json").exists())


if __name__ == "__main__":
    unittest.main()
