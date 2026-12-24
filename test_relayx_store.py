import json
import tempfile
import unittest
from pathlib import Path

from relayx_store import RelayxStore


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
