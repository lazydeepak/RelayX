"""SQLite-backed store for RelayX settings, pair journals, and cycle ledgers.

Phase-1 migration: existing JSON files in the runtime directory are
imported once (meta.migrated_v1) and kept as frozen archive/backups.
Settings are DB-authoritative: put_settings commits first, and the
settings.json mirror is a derived export written afterwards (fallback
capture only when the DB write fails; load heals the DB from a newer
diverging mirror, then the DB row wins). Journals and ledgers write
SQLite only, with file reads as fallback when no row exists
(pre-migration standalone runners).

One blob row per document keeps the existing read-modify-write semantics
of the JSON store exactly, while removing whole-file temp/replace churn
and the 20MB-rewrite-per-event amplification of the file backend.
"""
import argparse
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

SCHEMA_VERSION = 1
EXPORT_FORMAT = "relayx-export-v1"
DB_FILENAME = "relayx.db"
STAGED_DB_FILENAME = "staged-import.db"
STAGED_JSON_FILENAME = "staged-import.json"
REPAIR_MARKER_FILENAME = "repair-requested.marker"
BACKUPS_DIRNAME = "backups"
_REQUIRED_TABLES = {"meta", "settings", "journals", "ledgers"}
# Literal per-table queries: table names never come from callers, and the
# whitelist keeps every statement free of string-built SQL.
_COUNT_QUERIES = {
    "settings": "SELECT COUNT(*) FROM settings",
    "journals": "SELECT COUNT(*) FROM journals",
    "ledgers": "SELECT COUNT(*) FROM ledgers",
}
_READ_QUERIES = {
    "journals": "SELECT data FROM journals WHERE identity=?",
    "ledgers": "SELECT data FROM ledgers WHERE identity=?",
}
_REVISION_QUERIES = {
    "journals": "SELECT version, length(data) FROM journals WHERE identity=?",
    "ledgers": "SELECT version, length(data) FROM ledgers WHERE identity=?",
}
_EXISTS_QUERIES = {
    "journals": "SELECT 1 FROM journals WHERE identity=?",
    "ledgers": "SELECT 1 FROM ledgers WHERE identity=?",
}
_WRITE_QUERIES = {
    "journals": (
        "INSERT INTO journals(identity, version, data, updated_at) VALUES(?, 1, ?, ?)"
        " ON CONFLICT(identity) DO UPDATE SET version=version+1,"
        " data=excluded.data, updated_at=excluded.updated_at"),
    "ledgers": (
        "INSERT INTO ledgers(identity, version, data, updated_at) VALUES(?, 1, ?, ?)"
        " ON CONFLICT(identity) DO UPDATE SET version=version+1,"
        " data=excluded.data, updated_at=excluded.updated_at"),
}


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
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),))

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
            row = self._conn.execute(_READ_QUERIES[table], (identity,)).fetchone()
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
                    _WRITE_QUERIES[table], (identity, raw, time.time()))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _revision(self, table, identity):
        with self._lock:
            row = self._conn.execute(_REVISION_QUERIES[table], (identity,)).fetchone()
        return (row[0], row[1]) if row else None

    def _has_row(self, table, identity):
        with self._lock:
            return self._conn.execute(
                _EXISTS_QUERIES[table], (identity,)).fetchone() is not None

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

    # --- management: status / verify / backup / export / vacuum -----
    def _meta_value(self, key):
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def _table_count(self, table):
        with self._lock:
            return self._conn.execute(_COUNT_QUERIES[table]).fetchone()[0]

    def status_snapshot(self):
        """Read-only health snapshot for the dashboard panel and CLI."""
        snapshot = {
            "initialized": True,
            "path": str(self.path),
            "size_bytes": _file_size(self.path),
            "wal_bytes": _file_size(self.path.with_suffix(".db-wal")),
            "shm_bytes": _file_size(self.path.with_suffix(".db-shm")),
            "journal_mode": None,
            "schema_version": None,
            "migrated_at": None,
            "counts": {},
            "error": None,
        }
        try:
            with self._lock:
                row = self._conn.execute("PRAGMA journal_mode").fetchone()
                snapshot["journal_mode"] = row[0] if row else None
            version = self._meta_value("schema_version")
            snapshot["schema_version"] = int(version) if version else None
            migrated = self._meta_value("migrated_v1")
            snapshot["migrated_at"] = float(migrated) if migrated else None
            snapshot["counts"] = {
                "settings": self._table_count("settings"),
                "journals": self._table_count("journals"),
                "ledgers": self._table_count("ledgers"),
            }
        except Exception as exc:  # a broken DB must still render a panel
            snapshot["error"] = str(exc)
        return snapshot

    def integrity_check(self):
        with self._lock:
            rows = [row[0] for row in
                    self._conn.execute("PRAGMA integrity_check").fetchall()]
        return {"ok": rows == ["ok"], "messages": rows[:20]}

    def vacuum(self):
        with self._lock:
            self._conn.execute("VACUUM")
        return self.status_snapshot()

    def backup_to(self, dest):
        dest = Path(dest).expanduser()
        if dest.resolve() == self.path.resolve():
            raise ValueError("backup destination must differ from the live database")
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = sqlite3.connect(dest, timeout=30)
        try:
            with self._lock:
                self._conn.backup(target)
            # Portable single file: clear the WAL header a backup inherits
            # from the source, so the copy opens read-only anywhere.
            target.execute("PRAGMA journal_mode=DELETE")
        finally:
            target.close()
        return {"path": str(dest), "size_bytes": _file_size(dest)}

    def export_bundle(self):
        with self._lock:
            settings_row = self._conn.execute(
                "SELECT data FROM settings WHERE id=1").fetchone()
            journals = {}
            for identity, raw in self._conn.execute(
                    "SELECT identity, data FROM journals ORDER BY identity"):
                journals[identity] = json.loads(raw)
            ledgers = {}
            for identity, raw in self._conn.execute(
                    "SELECT identity, data FROM ledgers ORDER BY identity"):
                ledgers[identity] = json.loads(raw)
        settings = json.loads(settings_row[0]) if settings_row else None
        return {
            "format": EXPORT_FORMAT,
            "exported_at": time.time(),
            "schema_version": SCHEMA_VERSION,
            "settings": settings if isinstance(settings, dict) else None,
            "journals": journals,
            "ledgers": ledgers,
        }

    def import_bundle(self, bundle):
        """Replace all rows from a validated export bundle, atomically."""
        settings, journals, ledgers = validate_export_bundle(bundle)
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM settings")
                self._conn.execute("DELETE FROM journals")
                self._conn.execute("DELETE FROM ledgers")
                if settings is not None:
                    self._conn.execute(
                        "INSERT INTO settings(id, data, updated_at) VALUES(1, ?, ?)",
                        (json.dumps(settings), now))
                for table, rows in (("journals", journals), ("ledgers", ledgers)):
                    for identity, data in rows.items():
                        self._conn.execute(
                            f"INSERT INTO {table}(identity, version, data, updated_at)"
                            " VALUES(?, 1, ?, ?)",
                            (identity, json.dumps(data), now))
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('export_imported_at', ?)",
                    (str(now),))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {"settings": 1 if settings is not None else 0,
                "journals": len(journals), "ledgers": len(ledgers)}


def _file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def validate_export_bundle(bundle):
    if not isinstance(bundle, dict) or bundle.get("format") != EXPORT_FORMAT:
        raise ValueError(f"import bundle must be a {EXPORT_FORMAT} export")
    settings = bundle.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ValueError("export bundle settings must be an object or null")
    sections = {}
    for name in ("journals", "ledgers"):
        rows = bundle.get(name)
        if not isinstance(rows, dict):
            raise ValueError(f"export bundle {name} must be an object")
        for identity, data in rows.items():
            if (not isinstance(identity, str) or not identity
                    or "/" in identity or "\\" in identity or "\x00" in identity):
                raise ValueError(f"export bundle {name} has an invalid identity")
            if not isinstance(data, dict):
                raise ValueError(f"export bundle {name}[{identity!r}] must be an object")
        sections[name] = rows
    return settings, sections["journals"], sections["ledgers"]


def validate_database_file(path):
    """Integrity- and schema-check a database file without opening a store."""
    path = Path(path).expanduser()
    result = {"ok": False, "path": str(path), "errors": [], "counts": {}}
    if not path.is_file():
        result["errors"].append("database file does not exist")
        return result
    conn = sqlite3.connect(path, timeout=30)
    try:
        messages = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        if messages != ["ok"]:
            result["errors"].append("integrity_check failed: " + "; ".join(messages[:5]))
            return result
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        missing = sorted(_REQUIRED_TABLES - tables)
        if missing:
            result["errors"].append("missing tables: " + ", ".join(missing))
            return result
        for table in ("settings", "journals", "ledgers"):
            result["counts"][table] = conn.execute(_COUNT_QUERIES[table]).fetchone()[0]
        result["ok"] = True
        return result
    except sqlite3.Error as exc:
        result["errors"].append(str(exc))
        return result
    finally:
        conn.close()


def backups_dir(runtime):
    return Path(runtime).expanduser() / BACKUPS_DIRNAME


def list_backups(runtime):
    directory = backups_dir(runtime)
    if not directory.is_dir():
        return []
    entries = []
    for path in sorted(directory.glob("*.db"), key=lambda item: item.name, reverse=True):
        entries.append({"name": path.name, "size_bytes": _file_size(path),
                        "modified_at": path.stat().st_mtime})
    return entries


def backup_current_database(runtime, label="pre-import"):
    """Snapshot the live DB (raw copy if it cannot be opened) into backups/."""
    runtime = Path(runtime).expanduser()
    live = runtime / DB_FILENAME
    if not live.is_file():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest_dir = backups_dir(runtime) / f"{label}-{stamp}"
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = dest_dir / DB_FILENAME
    try:
        # A throwaway store connection is only used for the backup API; the
        # caller's own store (boot path) is not open yet at apply time.
        store = RelayxStore(runtime)
        try:
            store.backup_to(dest)
        finally:
            store.close()
    except Exception:
        for suffix in ("", "-wal", "-shm"):
            source = runtime / (DB_FILENAME + suffix)
            if source.is_file():
                shutil.copy2(source, dest_dir / (DB_FILENAME + suffix))
    return dest


def stage_import(runtime, kind, payload):
    """Validate and stage an import for application at the next boot."""
    runtime = Path(runtime).expanduser()
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    if kind == "database":
        staged = runtime / STAGED_DB_FILENAME
        staged.write_bytes(payload)
        check = validate_database_file(staged)
        if not check["ok"]:
            staged.unlink(missing_ok=True)
            raise ValueError("imported database is invalid: " + "; ".join(check["errors"]))
        (runtime / STAGED_JSON_FILENAME).unlink(missing_ok=True)
        return {"kind": kind, "counts": check["counts"]}
    if kind == "export":
        try:
            bundle = json.loads(bytes(payload).decode("utf8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"imported export is not valid JSON: {exc}") from exc
        _settings, journals, ledgers = validate_export_bundle(bundle)
        staged = runtime / STAGED_JSON_FILENAME
        staged.write_bytes(json.dumps(bundle).encode())
        (runtime / STAGED_DB_FILENAME).unlink(missing_ok=True)
        return {"kind": kind,
                "counts": {"journals": len(journals), "ledgers": len(ledgers)}}
    raise ValueError("import kind must be 'database' or 'export'")


def apply_staged_import(runtime):
    """Apply a staged import (Settings/boot path). Fail-closed: an invalid
    stage is moved to backups/ as rejected and the live DB is untouched."""
    runtime = Path(runtime).expanduser()
    staged_db = runtime / STAGED_DB_FILENAME
    staged_json = runtime / STAGED_JSON_FILENAME
    repair_marker = runtime / REPAIR_MARKER_FILENAME
    result = {"applied": False, "kind": None, "rejected": None, "backup": None}
    if repair_marker.is_file():
        # Repair: preserve the broken DB for rescue, then re-initialize from
        # any frozen JSON files via the normal one-time migration.
        backup = backup_current_database(runtime, label="repair")
        for suffix in ("", "-wal", "-shm"):
            (runtime / (DB_FILENAME + suffix)).unlink(missing_ok=True)
        repair_marker.unlink(missing_ok=True)
        result.update({"applied": True, "kind": "repair",
                       "backup": str(backup) if backup else None})
        return result
    if staged_db.is_file():
        check = validate_database_file(staged_db)
        if not check["ok"]:
            rejected_dir = backups_dir(runtime) / (
                "rejected-" + time.strftime("%Y%m%d-%H%M%S"))
            rejected_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(str(staged_db), str(rejected_dir / STAGED_DB_FILENAME))
            result["rejected"] = "; ".join(check["errors"])
            return result
        backup = backup_current_database(runtime)
        result["backup"] = str(backup) if backup else None
        for suffix in ("-wal", "-shm"):
            (runtime / (DB_FILENAME + suffix)).unlink(missing_ok=True)
        os.replace(staged_db, runtime / DB_FILENAME)
        result.update({"applied": True, "kind": "database"})
        return result
    if staged_json.is_file():
        try:
            bundle = json.loads(staged_json.read_text(encoding="utf8"))
            validate_export_bundle(bundle)
        except (OSError, ValueError) as exc:
            rejected_dir = backups_dir(runtime) / (
                "rejected-" + time.strftime("%Y%m%d-%H%M%S"))
            rejected_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(str(staged_json), str(rejected_dir / STAGED_JSON_FILENAME))
            result["rejected"] = str(exc)
            return result
        backup = backup_current_database(runtime)
        result["backup"] = str(backup) if backup else None
        store = RelayxStore(runtime)
        try:
            store.import_bundle(bundle)
        finally:
            store.close()
        staged_json.unlink(missing_ok=True)
        result.update({"applied": True, "kind": "export"})
        return result
    return result


def staged_import_pending(runtime):
    runtime = Path(runtime).expanduser()
    if (runtime / STAGED_DB_FILENAME).is_file():
        return "database"
    if (runtime / STAGED_JSON_FILENAME).is_file():
        return "export"
    if (runtime / REPAIR_MARKER_FILENAME).is_file():
        return "repair"
    return None


def request_repair(runtime):
    runtime = Path(runtime).expanduser()
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = runtime / REPAIR_MARKER_FILENAME
    marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf8")
    return marker


def default_runtime():
    legacy = Path.home() / ".local/state/terminalbot/standalone"
    if (legacy / DB_FILENAME).is_file() or (legacy / "settings.json").is_file():
        return legacy
    return Path.home() / ".local/state/relayx/standalone"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m relayx_store",
                                     description="RelayX SQLite database management")
    parser.add_argument("--runtime", default=None,
                        help="Runtime directory (default: existing install or canonical RelayX path)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create the database and migrate any JSON files once")
    status_parser = sub.add_parser("status", help="print a read-only status snapshot")
    status_parser.add_argument("--json", action="store_true")
    sub.add_parser("verify", help="run PRAGMA integrity_check")
    sub.add_parser("vacuum", help="VACUUM the database (rows are preserved)")
    backup_parser = sub.add_parser("backup", help="consistent snapshot to PATH")
    backup_parser.add_argument("path")
    export_parser = sub.add_parser("export", help="write a JSON export bundle to PATH")
    export_parser.add_argument("path")
    import_parser = sub.add_parser(
        "import", help="stage a .db or export .json import for the next dashboard boot")
    import_parser.add_argument("path")
    import_parser.add_argument("--apply-now", action="store_true",
                               help="apply immediately; requires the dashboard to be stopped")
    args = parser.parse_args(argv)
    runtime = Path(args.runtime).expanduser() if args.runtime else default_runtime()

    if args.command == "import":
        payload = Path(args.path).read_bytes()
        kind = "database" if str(args.path).lower().endswith(".db") else "export"
        try:
            staged = stage_import(runtime, kind, payload)
        except ValueError as exc:
            print(f"import rejected: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"staged": staged, "restart_required": not args.apply_now}))
        if args.apply_now:
            applied = apply_staged_import(runtime)
            print(json.dumps(applied))
            return 0 if applied["applied"] else 1
        return 0

    store = RelayxStore(runtime)
    try:
        if args.command == "init":
            print(json.dumps(store.status_snapshot()))
            return 0
        if args.command == "status":
            snapshot = store.status_snapshot()
            snapshot["backups"] = list_backups(runtime)
            snapshot["staged_import"] = staged_import_pending(runtime)
            print(json.dumps(snapshot, indent=2) if args.json else
                  "\n".join(f"{key}: {value}" for key, value in snapshot.items()))
            return 1 if snapshot.get("error") else 0
        if args.command == "verify":
            result = store.integrity_check()
            print(json.dumps(result))
            return 0 if result["ok"] else 1
        if args.command == "vacuum":
            print(json.dumps(store.vacuum()))
            return 0
        if args.command == "backup":
            print(json.dumps(store.backup_to(args.path)))
            return 0
        if args.command == "export":
            Path(args.path).write_text(
                json.dumps(store.export_bundle()), encoding="utf8")
            print(json.dumps({"path": args.path}))
            return 0
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
