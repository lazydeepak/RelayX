import json
import tempfile
import unittest
from pathlib import Path

from relayx_store import (
    RelayxStore,
    apply_staged_import,
    list_backups,
    stage_import,
    validate_database_file,
)


class RelayxStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip_settings_journal_ledger_and_revision(self):
        store = RelayxStore(self.runtime)
        self.assertIsNone(store.get_settings())
        store.put_settings({"schema": 6, "projects": []})
        self.assertEqual(store.get_settings(), {"schema": 6, "projects": []})

        self.assertIsNone(store.read_journal("abc123"))
        self.assertIsNone(store.journal_revision("abc123"))
        store.write_journal("abc123", {"uncertain": {"text": "one"}})
        self.assertEqual(store.read_journal("abc123"), {"uncertain": {"text": "one"}})
        rev1 = store.journal_revision("abc123")
        self.assertIsNotNone(rev1)
        store.write_journal("abc123", {"uncertain": {"text": "two"}})
        rev2 = store.journal_revision("abc123")
        self.assertNotEqual(rev1, rev2)
        self.assertEqual(store.read_journal("abc123")["uncertain"]["text"], "two")
        self.assertTrue(store.has_journal("abc123"))

        store.write_ledger("led1", {"total_cycle_count": 3})
        self.assertEqual(store.read_ledger("led1"), {"total_cycle_count": 3})
        self.assertTrue(store.has_ledger("led1"))
        store.close()

    def test_migrates_existing_json_files_once(self):
        (self.runtime / "settings.json").write_text(
            json.dumps({"schema": 6, "projects": [{"id": "p1"}]}), encoding="utf8")
        (self.runtime / "pair-deadbeef.json").write_text(
            json.dumps({"planner_url": "u", "worker_session": "s", "uncertain": {"text": "hi"}}),
            encoding="utf8")
        (self.runtime / "planner-cycles-cafe.json").write_text(
            json.dumps({"key": "k", "total_cycle_count": 7, "counted_operation_ids": []}),
            encoding="utf8")
        store = RelayxStore(self.runtime)
        self.assertEqual(store.get_settings()["projects"][0]["id"], "p1")
        self.assertEqual(store.read_journal("deadbeef")["uncertain"]["text"], "hi")
        self.assertEqual(store.read_ledger("cafe")["total_cycle_count"], 7)
        # Newer SQLite writes win over the frozen JSON files on reopen.
        store.write_journal("deadbeef", {"planner_url": "u", "worker_session": "s",
                                         "uncertain": {"text": "newer"}})
        store.close()
        reopened = RelayxStore(self.runtime)
        self.assertEqual(reopened.read_journal("deadbeef")["uncertain"]["text"], "newer")
        reopened.close()

    def test_status_verify_backup_roundtrip_and_vacuum(self):
        store = RelayxStore(self.runtime)
        store.put_settings({"schema": 6, "projects": []})
        store.write_journal("abc123", {"uncertain": {"text": "one"}})
        store.write_ledger("led1", {"total_cycle_count": 3})
        snapshot = store.status_snapshot()
        self.assertTrue(snapshot["initialized"])
        self.assertEqual(snapshot["journal_mode"], "wal")
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertIsNotNone(snapshot["migrated_at"])
        self.assertEqual(snapshot["counts"], {"settings": 1, "journals": 1, "ledgers": 1})
        self.assertTrue(store.integrity_check()["ok"])
        store.vacuum()
        self.assertEqual(store.read_journal("abc123")["uncertain"]["text"], "one")
        backup_path = self.runtime / "copies" / "relayx.db"
        info = store.backup_to(backup_path)
        self.assertGreater(info["size_bytes"], 0)
        store.close()
        check = validate_database_file(backup_path)
        self.assertTrue(check["ok"], check)
        self.assertEqual(check["counts"]["journals"], 1)
        copied = RelayxStore(backup_path.parent)
        self.assertEqual(copied.read_ledger("led1")["total_cycle_count"], 3)
        copied.close()

    def test_export_import_bundle_roundtrip_and_atomic_reject(self):
        store = RelayxStore(self.runtime)
        store.put_settings({"schema": 6, "projects": [{"id": "p1"}]})
        store.write_journal("j1", {"uncertain": {"text": "evidence"}})
        store.write_ledger("l1", {"total_cycle_count": 7})
        bundle = store.export_bundle()
        store.close()
        with tempfile.TemporaryDirectory() as other:
            target = RelayxStore(Path(other))
            target.write_journal("stale", {"old": True})
            counts = target.import_bundle(bundle)
            self.assertEqual(counts, {"settings": 1, "journals": 1, "ledgers": 1})
            self.assertIsNone(target.read_journal("stale"))
            self.assertEqual(target.read_journal("j1")["uncertain"]["text"], "evidence")
            self.assertEqual(target.get_settings()["projects"][0]["id"], "p1")
            with self.assertRaises(ValueError):
                target.import_bundle({"format": "something-else"})
            # A rejected bundle never partially replaces existing rows.
            self.assertEqual(target.read_journal("j1")["uncertain"]["text"], "evidence")
            target.close()

    def test_staged_database_import_applies_and_backs_up_current(self):
        store = RelayxStore(self.runtime)
        store.write_journal("current", {"version": "old"})
        with tempfile.TemporaryDirectory() as other:
            source = RelayxStore(Path(other))
            source.write_journal("incoming", {"version": "new"})
            source_path = Path(other) / "incoming.db"
            source.backup_to(source_path)
            source.close()
            payload = source_path.read_bytes()
        store.close()
        staged = stage_import(self.runtime, "database", payload)
        self.assertEqual(staged["counts"]["journals"], 1)
        result = apply_staged_import(self.runtime)
        self.assertTrue(result["applied"])
        self.assertEqual(result["kind"], "database")
        self.assertIsNotNone(result["backup"])
        reopened = RelayxStore(self.runtime)
        self.assertEqual(reopened.read_journal("incoming")["version"], "new")
        self.assertIsNone(reopened.read_journal("current"))
        reopened.close()
        backups = [name for entry in list_backups(self.runtime) for name in [entry["name"]]]
        self.assertTrue(any(path.is_file() for path in
                            (self.runtime / "backups").rglob("relayx.db")))
        self.assertEqual(backups, [])

    def test_staged_invalid_database_is_rejected_current_db_intact(self):
        store = RelayxStore(self.runtime)
        store.write_journal("current", {"version": "keep"})
        store.close()
        (self.runtime / "staged-import.db").write_bytes(b"not a sqlite database")
        result = apply_staged_import(self.runtime)
        self.assertFalse(result["applied"])
        self.assertTrue(result["rejected"])
        self.assertFalse((self.runtime / "staged-import.db").exists())
        self.assertTrue(list((self.runtime / "backups").rglob("staged-import.db")))
        reopened = RelayxStore(self.runtime)
        self.assertEqual(reopened.read_journal("current")["version"], "keep")
        reopened.close()

    def test_staged_export_import_applies_at_boot(self):
        store = RelayxStore(self.runtime)
        store.write_journal("before", {"version": "old"})
        bundle = {
            "format": "relayx-export-v1",
            "settings": {"schema": 6, "projects": []},
            "journals": {"imported": {"uncertain": {"text": "from export"}}},
            "ledgers": {},
        }
        store.close()
        stage_import(self.runtime, "export", json.dumps(bundle).encode())
        result = apply_staged_import(self.runtime)
        self.assertTrue(result["applied"])
        self.assertEqual(result["kind"], "export")
        self.assertFalse((self.runtime / "staged-import.json").exists())
        reopened = RelayxStore(self.runtime)
        self.assertEqual(reopened.read_journal("imported")["uncertain"]["text"], "from export")
        self.assertIsNone(reopened.read_journal("before"))
        reopened.close()
