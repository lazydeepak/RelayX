"""SQLite-backed store for RelayX settings, pair journals, and cycle ledgers.

Phase-1 migration: existing JSON files in the runtime directory are
imported once (meta.migrated_v1) and kept as frozen archive/backups.
Settings are dual-written (SQLite primary, settings.json mirror) during
transition; journals and ledgers write SQLite only, with file reads as
fallback when no row exists (pre-migration standalone runners).

One blob row per document keeps the existing read-modify-write semantics
of the JSON store exactly, while removing whole-file temp/replace churn
and the 20MB-rewrite-per-event amplification of the file backend.
"""
import json
import sqlite3
import threading
import time
from pathlib import Path


class RelayxStore:
    def __init__(self, runtime):
        self.runtime = Path(runtime).expanduser()
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.runtime / "relayx.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=30,
                                     check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()
        self._migrate_files_once()

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_schema(self):
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS settings(
                    id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL,
                    updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS journals(
                    identity TEXT PRIMARY KEY, version INTEGER NOT NULL,
                    data TEXT NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS ledgers(
                    identity TEXT PRIMARY KEY, version INTEGER NOT NULL,
                    data TEXT NOT NULL, updated_at REAL NOT NULL);
                """)

    def _migrate_files_once(self):
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key='migrated_v1'").fetchone()
            if row:
                return
            now = time.time()
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                settings_path = self.runtime / "settings.json"
                if settings_path.is_file():
                    try:
                        raw = settings_path.read_text(encoding="utf8")
                        json.loads(raw)
                        self._conn.execute(
                            "INSERT OR IGNORE INTO settings(id, data, updated_at) VALUES(1, ?, ?)",
                            (raw, now))
                    except (OSError, ValueError):
                        pass
                for pattern, table, prefix in (("pair-*.json", "journals", "pair-"),
                                               ("planner-cycles-*.json", "ledgers", "planner-cycles-")):
                    for path in sorted(self.runtime.glob(pattern)):
                        try:
                            raw = path.read_text(encoding="utf8")
                            json.loads(raw)
                        except (OSError, ValueError):
                            continue
                        identity = path.name[len(prefix):-len(".json")]
                        self._conn.execute(
                            f"INSERT OR IGNORE INTO {table}(identity, version, data, updated_at)"
                            " VALUES(?, 1, ?, ?)", (identity, raw, now))
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('migrated_v1', ?)",
                    (str(now),))
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass

    # --- settings -----------------------------------------------------
    def get_settings(self):
        with self._lock:
            row = self._conn.execute("SELECT data FROM settings WHERE id=1").fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def settings_updated_at(self):
        with self._lock:
            row = self._conn.execute("SELECT updated_at FROM settings WHERE id=1").fetchone()
        return row[0] if row else None

    def put_settings(self, data):
        raw = json.dumps(data)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO settings(id, data, updated_at) VALUES(1, ?, ?)"
                    " ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                    (raw, time.time()))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # --- journals / ledgers ------------------------------------------
    def _read_row(self, table, identity):
        with self._lock:
            row = self._conn.execute(
                f"SELECT data FROM {table} WHERE identity=?", (identity,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return None

    def _write_row(self, table, identity, data):
        raw = json.dumps(data)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    f"INSERT INTO {table}(identity, version, data, updated_at) VALUES(?, 1, ?, ?)"
                    " ON CONFLICT(identity) DO UPDATE SET version=version+1,"
                    " data=excluded.data, updated_at=excluded.updated_at",
                    (identity, raw, time.time()))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _revision(self, table, identity):
        with self._lock:
            row = self._conn.execute(
                f"SELECT version, length(data) FROM {table} WHERE identity=?",
                (identity,)).fetchone()
        return (row[0], row[1]) if row else None

    def _has_row(self, table, identity):
        with self._lock:
            return self._conn.execute(
                f"SELECT 1 FROM {table} WHERE identity=?", (identity,)).fetchone() is not None

    def journal_identities(self):
        with self._lock:
            rows = self._conn.execute("SELECT identity FROM journals").fetchall()
        return [row[0] for row in rows]

    def read_journal(self, identity):
        return self._read_row("journals", identity)

    def write_journal(self, identity, data):
        self._write_row("journals", identity, data)

    def journal_revision(self, identity):
        return self._revision("journals", identity)

    def has_journal(self, identity):
        return self._has_row("journals", identity)

    def read_ledger(self, identity):
        return self._read_row("ledgers", identity)

    def write_ledger(self, identity, data):
        self._write_row("ledgers", identity, data)

    def has_ledger(self, identity):
        return self._has_row("ledgers", identity)

    def delete_ledger(self, identity):
        with self._lock:
            self._conn.execute("DELETE FROM ledgers WHERE identity=?", (identity,))
