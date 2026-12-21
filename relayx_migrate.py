#!/usr/bin/env python3
"""Offline runtime-directory migration for RelayX (R4).

Moves the runtime from the legacy path to the canonical RelayX path and leaves
a compatibility symlink at the legacy path, so every launcher - including
older binaries that know nothing about redirect markers - keeps sharing one
lock domain and one set of journals.

The tool is offline by design: it refuses to run while a relay process or the
runtime lock is active, holds the migration lock before any check, and never
touches the Chrome profile or LaunchAgent.

Usage:
  python3 relayx_migrate.py --report     # read-only classification
  python3 relayx_migrate.py --dry-run    # classification + planned steps
  python3 relayx_migrate.py --apply      # perform/resume the migration
  python3 relayx_migrate.py --rollback   # atomically move back, keeping all changes
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from relayx_dashboard import (
    DEFAULT_RUNTIME,
    LEGACY_RUNTIME,
    MIGRATION_LOCK_PATH,
    MIGRATION_STATE_PATH,
    RUNTIME_LOCK_NAME,
)

MIGRATION_VERSION = 1
PROVENANCE_NAME = ".runtime-migration.json"
FINAL_PHASES = ("verified", "rolled_back")
EXCLUDED_TOP = ("adapters", "node_modules", "__pycache__", ".git")


class MigrationError(RuntimeError):
    """A migration precondition or safety check failed."""


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_json(path, default=None):
    try:
        value = json.loads(Path(path).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return default
    return value if isinstance(value, dict) else default


def _write_json_atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf8") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _identity(path):
    """(device, inode) of the object a path resolves to."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return {"dev": info.st_dev, "ino": info.st_ino}


def _kind(path):
    path = Path(path)
    try:
        info = os.lstat(path)
    except OSError:
        return "missing"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    return "file"


def _manifest(root):
    """Content manifest of durable relay state (excludes runtime support)."""
    root = Path(root)
    rows = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in EXCLUDED_TOP)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            relative = str(path.relative_to(root))
            if name.endswith(".lock") or name == ".DS_Store":
                continue
            try:
                payload = path.read_bytes()
            except OSError:
                continue
            rows.append({"path": relative, "size": len(payload),
                         "sha256": hashlib.sha256(payload).hexdigest()})
    return rows


def _manifest_digest(manifest):
    encoded = json.dumps(manifest, sort_keys=True).encode("utf8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_runtime(root, label):
    root = Path(root)
    if _kind(root) != "directory":
        raise MigrationError(f"{label} is not a directory: {root}")
    settings = root / "settings.json"
    if settings.exists():
        try:
            json.loads(settings.read_text(encoding="utf8"))
        except (OSError, ValueError) as exc:
            raise MigrationError(f"{label} settings.json is unreadable: {exc}") from None


def _running_relay_processes():
    """Processes that look like a relay launcher (never the migration itself)."""
    try:
        output = subprocess.run(  # noqa: S603 - fixed argv, no shell, no user input
            [shutil.which("ps") or "ps", "-axo", "pid=,command="],
            capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pattern = re.compile(r"(?:^|/)(?:relayx|terminalbot)(?:\.py|_dashboard\.py|_runner\.py)(?:\s|$)")
    rows = []
    for line in output.splitlines():
        pid, _, command = line.strip().partition(" ")
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        if "relayx_migrate" in command:
            continue
        if pattern.search(command):
            rows.append({"pid": int(pid), "command": command[:200]})
    return rows


def _open_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_CREAT | os.O_RDWR, 0o600)


def _acquire_migration_lock(lock_path):
    """First action of any mutating mode: one migration at a time."""
    descriptor = _open_lock(lock_path)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise MigrationError(f"another RelayX migration holds {lock_path}") from None
    return descriptor


def _acquire_runtime_lock(runtime):
    """Exclusive ownership of the existing runtime lock for the whole run."""
    lock_path = Path(runtime) / RUNTIME_LOCK_NAME
    if not Path(runtime).is_dir():
        return None
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise MigrationError(
            "the relay runtime lock is held (automation is running); stop it before migrating")
    return descriptor


def _release(descriptor):
    if descriptor is None:
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _read_state(state_path):
    state = _read_json(state_path) if state_path else None
    if state and state.get("version") != MIGRATION_VERSION:
        return None
    return state


def _write_state(state_path, state):
    state = {**state, "version": MIGRATION_VERSION, "updated_at": _now()}
    _write_json_atomic(state_path, state)
    return state


def _read_provenance(destination):
    destination = Path(destination)
    if _kind(destination) != "directory":
        return None
    return _read_json(destination / PROVENANCE_NAME)


def _write_provenance(destination, state):
    _write_json_atomic(Path(destination) / PROVENANCE_NAME, {
        "version": MIGRATION_VERSION,
        "from": state["source"], "to": state["destination"],
        "mode": "symlink", "migrated_at": _now(),
        "manifest_sha256": state["manifest_sha256"],
        "source_identity": state["source_identity"],
    })


def classify(source, destination, state_path=None):
    """Read-only runtime classification shared by --report and --dry-run."""
    source, destination = Path(source), Path(destination)
    state = _read_state(state_path) if state_path else None
    source_kind, destination_kind = _kind(source), _kind(destination)
    target = os.readlink(source) if source_kind == "symlink" else None
    provenance = _read_provenance(destination)
    processes = _running_relay_processes()
    info = {
        "source": str(source), "destination": str(destination),
        "source_kind": source_kind, "destination_kind": destination_kind,
        "source_symlink_target": target, "state": state, "provenance": provenance,
        "running_processes": processes,
        "source_settings": (source / "settings.json").exists() if source_kind == "directory" else None,
        "destination_settings": (destination / "settings.json").exists() if destination_kind == "directory" else None,
    }
    if source_kind == "symlink" and destination_kind == "directory":
        resolved = Path(os.path.realpath(source))
        if resolved == destination.resolve() and provenance:
            info["status"] = "migrated"
            return info
        info["status"] = "incomplete-migration"
        return info
    if source_kind == "directory" and destination_kind == "directory":
        info["status"] = "dual-runtime-conflict"
        return info
    if state and state.get("phase") not in FINAL_PHASES:
        info["status"] = "incomplete-migration"
        return info
    if source_kind == "directory":
        info["status"] = "legacy-unmigrated"
        return info
    if destination_kind == "directory":
        info["status"] = "canonical"
        return info
    info["status"] = "fresh"
    return info


def _same_filesystem(source, destination):
    try:
        return os.stat(source).st_dev == os.stat(Path(destination).parent).st_dev
    except OSError:
        return True


def _ensure_clear(process_scan):
    processes = process_scan()
    if processes:
        details = ", ".join(f"pid {row['pid']}: {row['command'][:80]}" for row in processes[:5])
        raise MigrationError(
            "a RelayX/TerminalBot launcher is running; stop it before migrating "
            f"({details})")


def _describe(destination):
    return f"{destination} exists without valid migration provenance; refusing to adopt it"


def apply(source, destination, state_path, lock_path, *, process_scan=_running_relay_processes,
          report=print, now=_now):
    """Perform or resume the migration. Returns the final state dict."""
    source, destination = Path(source), Path(destination)
    # The migration lock is acquired BEFORE any check.
    migration_fd = _acquire_migration_lock(lock_path)
    runtime_fd = None
    try:
        _ensure_clear(process_scan)
        state = _read_state(state_path)
        view = classify(source, destination, state_path)
        if view["status"] == "migrated":
            report("already migrated (idempotent no-op)")
            return _write_state(state_path, {**state, "phase": "verified"}) if state else view
        if view["status"] == "dual-runtime-conflict":
            raise MigrationError(
                f"both {source} and {destination} contain a runtime; refusing to choose. "
                "Run --report for the diagnostic; resolve manually.")
        runtime_target = source if source.is_dir() and not source.is_symlink() else destination
        runtime_fd = _acquire_runtime_lock(runtime_target)
        resumed = False
        if (not source.exists() and not source.is_symlink() and destination.is_dir()
                and state and state.get("phase") == "started"):
            # Crash after the atomic rename but before the moved marker: the
            # recorded identity and manifest prove this is our runtime.
            if _identity(destination) != state.get("source_identity"):
                raise MigrationError(
                    "destination identity does not match the interrupted migration; run --report")
            if _manifest_digest(_manifest(destination)) != state.get("manifest_sha256"):
                raise MigrationError(
                    "destination content does not match the interrupted migration; run --report")
            state = _write_state(state_path, {**state, "phase": "moved"})
            report("resumed after rename (identity and manifest verified)")
            resumed = True
        if not resumed and source.is_dir() and not source.is_symlink():
            _validate_runtime(source, "source runtime")
            if destination.exists() and any(destination.iterdir()):
                raise MigrationError(_describe(destination))
            if not _same_filesystem(source, destination):
                raise MigrationError(
                    "source and destination are on different filesystems; cross-filesystem "
                    "copy is intentionally unsupported because it would create independent "
                    "writable runtime copies. Choose a destination on the same filesystem.")
            identity = _identity(source)
            manifest = _manifest(source)
            state = _write_state(state_path, {
                "phase": "started", "source": str(source), "destination": str(destination),
                "source_identity": identity, "manifest_sha256": _manifest_digest(manifest),
                "manifest_files": len(manifest), "started_at": now()})
            if _identity(source) != identity:
                raise MigrationError("source runtime changed during migration checks; retry")
            os.rename(source, destination)
            report(f"moved {source} -> {destination}")
            _write_state(state_path, {**state, "phase": "moved"})
        elif not resumed and destination.is_dir() and not source.is_symlink():
            # Resume only with verified provenance.
            provenance = _read_provenance(destination)
            if not state or not provenance or state.get("phase") not in ("moved", "linked"):
                raise MigrationError(_describe(destination))
            if provenance.get("manifest_sha256") != state.get("manifest_sha256"):
                raise MigrationError("destination provenance does not match the recorded migration")
            if _identity(destination) != state.get("source_identity"):
                raise MigrationError("destination identity changed since migration started")
        # Symlink transition: source must be absent; never overwrite a
        # directory recreated by another process.
        if not os.path.lexists(source):
            try:
                os.symlink(destination, source)
            except FileExistsError:
                raise MigrationError(
                    f"{source} was recreated by another process during migration; refusing "
                    "to overwrite it. Both paths are preserved; run --report.") from None
            except OSError as exc:
                # Compensate: move the runtime back so no launcher observes a
                # half-migrated state with the legacy path missing.
                try:
                    os.rename(destination, source)
                except OSError:
                    raise MigrationError(
                        f"symlink creation failed ({exc}) and compensation failed; "
                        "run --report before starting anything") from None
                raise MigrationError(
                    f"symlink creation failed ({exc}); runtime moved back") from None
            report(f"linked {source} -> {destination}")
        elif not source.is_symlink():
            raise MigrationError(
                f"{source} was recreated by another process during migration; refusing to "
                "overwrite it. Both paths are preserved; run --report.")
        if Path(os.path.realpath(source)) != destination.resolve():
            raise MigrationError("compatibility symlink does not resolve to the destination")
        state = _read_state(state_path) or {}
        if state.get("source_identity") and _identity(destination) != state["source_identity"]:
            raise MigrationError("destination identity verification failed after linking")
        _write_provenance(destination, state)
        report(f"verified {source} -> {destination}")
        return _write_state(state_path, {**state, "phase": "verified"})
    finally:
        _release(runtime_fd)
        _release(migration_fd)


def rollback(source, destination, state_path, lock_path, *,
             process_scan=_running_relay_processes, report=print):
    """Atomically move the runtime back, preserving post-migration changes."""
    source, destination = Path(source), Path(destination)
    migration_fd = _acquire_migration_lock(lock_path)
    runtime_fd = None
    try:
        _ensure_clear(process_scan)
        state = _read_state(state_path)
        if not state:
            raise MigrationError("no migration state recorded; nothing to roll back")
        if state.get("phase") == "rolled_back":
            report("already rolled back (idempotent no-op)")
            return state
        if state.get("phase") == "rolling_back":
            # Resume an interrupted rollback without ever losing the runtime.
            if _kind(source) == "directory" and _kind(destination) == "missing":
                report("rollback already moved the runtime back; recording the final state")
                return _write_state(state_path, {**state, "phase": "rolled_back"})
            if _kind(source) == "missing" and _kind(destination) == "directory":
                provenance = _read_provenance(destination)
                if not provenance or provenance.get("manifest_sha256") != state.get("manifest_sha256"):
                    raise MigrationError("destination provenance does not match; run --report")
                if _identity(destination) != state.get("source_identity"):
                    raise MigrationError("destination identity changed; refusing to roll back")
                runtime_fd = _acquire_runtime_lock(destination)
                os.rename(destination, source)
                report(f"resumed rollback {destination} -> {source}")
                return _write_state(state_path, {**state, "phase": "rolled_back"})
        if _kind(source) == "directory" and _kind(destination) == "missing":
            report("already rolled back (source is a directory, destination absent)")
            return _write_state(state_path, {**state, "phase": "rolled_back"})
        if _kind(source) != "symlink" or Path(os.path.realpath(source)) != destination.resolve():
            raise MigrationError(
                f"{source} is not the migration symlink; refusing to roll back over a "
                "recreated path. Run --report.")
        provenance = _read_provenance(destination)
        if not provenance or provenance.get("manifest_sha256") != state.get("manifest_sha256"):
            raise MigrationError("destination provenance does not match the recorded migration")
        if _identity(destination) != state.get("source_identity"):
            raise MigrationError("destination identity changed; refusing to roll back")
        runtime_fd = _acquire_runtime_lock(destination)
        # The directory cannot be renamed over a symlink on every platform, so
        # the link is removed first. The state marker makes compatible
        # launchers refuse to start during this window (the resolver treats a
        # non-final phase as incomplete), and the runtime lock is held. All
        # post-migration changes travel with the directory.
        _write_state(state_path, {**state, "phase": "rolling_back"})
        os.unlink(source)
        try:
            os.rename(destination, source)
        except OSError as exc:
            try:
                os.symlink(destination, source)
            except OSError:
                pass
            raise MigrationError(
                f"rollback failed ({exc}); inspect both paths with --report") from None
        report(f"rolled back {destination} -> {source}")
        if _kind(source) != "directory" or _kind(destination) != "missing":
            raise MigrationError("rollback verification failed; inspect both paths")
        return _write_state(state_path, {**state, "phase": "rolled_back"})
    finally:
        _release(runtime_fd)
        _release(migration_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline RelayX runtime migration (R4)")
    parser.add_argument("--source", default=str(LEGACY_RUNTIME))
    parser.add_argument("--destination", default=str(DEFAULT_RUNTIME))
    parser.add_argument("--state-file", default=str(MIGRATION_STATE_PATH))
    parser.add_argument("--lock-file", default=str(MIGRATION_LOCK_PATH))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--report", action="store_true", help="read-only classification")
    mode.add_argument("--dry-run", action="store_true", help="classification plus planned steps")
    mode.add_argument("--apply", action="store_true", help="perform or resume the migration")
    mode.add_argument("--rollback", action="store_true", help="move the runtime back")
    args = parser.parse_args(argv)
    source, destination = Path(args.source), Path(args.destination)
    state_path, lock_path = Path(args.state_file), Path(args.lock_file)
    try:
        if args.report or args.dry_run:
            view = classify(source, destination, state_path)
            printable = {key: value for key, value in view.items() if key != "state"}
            printable["state_phase"] = (view.get("state") or {}).get("phase")
            print(json.dumps(printable, indent=2, sort_keys=True, default=str))
            if args.dry_run:
                print("planned: acquire migration+runtime locks, verify, rename, link, verify")
            return 0
        if args.apply:
            final = apply(source, destination, state_path, lock_path)
            print(f"migration phase: {final.get('phase') if isinstance(final, dict) else 'verified'}")
            return 0
        final = rollback(source, destination, state_path, lock_path)
        print(f"migration phase: {final.get('phase') if isinstance(final, dict) else 'rolled_back'}")
        return 0
    except MigrationError as exc:
        print(f"migration refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
