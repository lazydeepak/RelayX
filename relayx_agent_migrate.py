#!/usr/bin/env python3
"""Offline LaunchAgent migration for RelayX (R5).

Moves the dedicated-Chrome agent from the legacy label to the canonical one
while preserving the Chrome profile, arguments, RunAtLoad/KeepAlive behavior
and the authenticated session.

  python3 relayx_agent_migrate.py --report
  python3 relayx_agent_migrate.py --dry-run
  python3 relayx_agent_migrate.py --apply
  python3 relayx_agent_migrate.py --rollback

It never runs two agents at once, never bootstraps both labels, and refuses
ambiguous ownership instead of recovering destructively.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from relayx_runner import (
    CDP_PORT,
    LAUNCH_AGENT_CANONICAL_LABEL,
    LAUNCH_AGENT_LEGACY_LABEL,
    configured_chrome_profile,
    launch_agent_plist_path,
    planner_profile_from_plist,
)

BACKUP_ROOT = Path.home() / ".local/state/relayx/agent-migration"
STATE_PATH = Path.home() / ".local/state/relayx-agent-migration-state.json"
LOCK_PATH = Path.home() / ".local/state/relayx-agent-migration.lock"
PHASES = ("started", "booted-out", "plist-moved", "bootstrapped", "verified",
          "rolling-back", "rolled-back")


class MigrationError(RuntimeError):
    """A migration precondition or safety check failed."""


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _default_runner(command, **kwargs):
    return subprocess.run(command, **kwargs)  # noqa: S603 - fixed argv from this tool, no shell


def _cdp_reachable(port=CDP_PORT, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_state(state_path):
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_state(state_path, state):
    state = {**state, "updated_at": _now()}
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf8")
    os.replace(temporary, path)
    return state


def _acquire_lock(lock_path):
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise MigrationError(f"another RelayX agent migration holds {lock_path}") from None
    return descriptor


def _launchctl(runner, *args, timeout=30):
    return runner(["launchctl", *args], capture_output=True, text=True, timeout=timeout)


def _agent_state(runner, label):
    result = _launchctl(runner, "print", f"gui/{os.getuid()}/{label}")
    returncode = getattr(result, "returncode", 1)
    stdout = getattr(result, "stdout", "") or ""
    stderr = getattr(result, "stderr", "") or ""
    if returncode == 0:
        return True, "state = running" in stdout
    message = (stderr or stdout).lower()
    if returncode == 113 or "could not find service" in message or "no such process" in message:
        return False, False
    # An inspection failure is not proof that the agent is absent.
    raise MigrationError(
        f"launchctl inspection failed for {label}: {(stderr or stdout).strip()[-300:]}")


def _snapshot(runner):
    labels = (LAUNCH_AGENT_LEGACY_LABEL, LAUNCH_AGENT_CANONICAL_LABEL)
    loaded, running = [], {}
    for label in labels:
        present, is_running = _agent_state(runner, label)
        if present:
            loaded.append(label)
            running[label] = is_running
    return {"loaded": loaded, "running": running,
            "plists": [label for label in labels if launch_agent_plist_path(label).exists()]}


def _read_plist(path):
    try:
        with open(path, "rb") as stream:
            data = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise MigrationError(f"LaunchAgent plist is missing or malformed: {path} ({exc})") from None
    if not isinstance(data, dict):
        raise MigrationError(f"LaunchAgent plist is not a dictionary: {path}")
    return data


def _write_plist_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "wb") as stream:
        plistlib.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _wait_endpoint(cdp_reachable, wait_timeout, expect):
    deadline = time.time() + wait_timeout
    while time.time() < deadline:
        if bool(cdp_reachable()) is expect:
            return True
        time.sleep(0.25)
    return bool(cdp_reachable()) is expect


def classify(runner=_default_runner, state_path=STATE_PATH):
    snapshot = _snapshot(runner)
    state = _read_state(state_path)
    legacy, canonical = LAUNCH_AGENT_LEGACY_LABEL, LAUNCH_AGENT_CANONICAL_LABEL
    loaded, plists = set(snapshot["loaded"]), set(snapshot["plists"])
    if legacy in loaded and canonical in loaded:
        status = "both-loaded-conflict"
    elif canonical in loaded:
        status = "canonical-loaded"
    elif legacy in loaded:
        status = "legacy-loaded"
    elif canonical in plists and legacy in plists:
        status = "both-plists-conflict"
    elif canonical in plists:
        status = "canonical-installed"
    elif legacy in plists:
        status = "legacy-installed"
    else:
        status = "none-installed"
    return {"status": status, "loaded": snapshot["loaded"], "running": snapshot["running"],
            "plists": snapshot["plists"],
            "state_phase": (state or {}).get("phase"),
            "legacy_profile": planner_profile_from_plist(launch_agent_plist_path(legacy)),
            "canonical_profile": planner_profile_from_plist(launch_agent_plist_path(canonical)),
            "configured_profile": str(configured_chrome_profile())}


def apply(runner=_default_runner, state_path=STATE_PATH, backup_root=BACKUP_ROOT,
          lock_path=LOCK_PATH, cdp_reachable=_cdp_reachable, report=print,
          wait_timeout=15.0):
    lock = _acquire_lock(lock_path)
    try:
        legacy_plist = launch_agent_plist_path(LAUNCH_AGENT_LEGACY_LABEL)
        canonical_plist = launch_agent_plist_path(LAUNCH_AGENT_CANONICAL_LABEL)
        state = _read_state(state_path)
        snapshot = _snapshot(runner)
        loaded = set(snapshot["loaded"])
        uid = os.getuid()
        if LAUNCH_AGENT_LEGACY_LABEL in loaded and LAUNCH_AGENT_CANONICAL_LABEL in loaded:
            raise MigrationError("both Chrome LaunchAgents are loaded; refusing to act")
        if state and state.get("phase") == "verified":
            report("already migrated (idempotent no-op)")
            return state
        if not state:
            if LAUNCH_AGENT_CANONICAL_LABEL in loaded and not legacy_plist.exists():
                report("canonical agent already active (no migration needed)")
                return _write_state(state_path, {"phase": "verified", "prior_loaded": False,
                                                 "prior_running": False, "backup": None})
            if not legacy_plist.exists():
                raise MigrationError("no legacy Chrome LaunchAgent is installed; nothing to migrate")
            data = _read_plist(legacy_plist)
            if data.get("Label") != LAUNCH_AGENT_LEGACY_LABEL:
                raise MigrationError("legacy plist label does not match its path")
            profile = planner_profile_from_plist(legacy_plist)
            if profile and Path(profile).expanduser() != configured_chrome_profile():
                raise MigrationError(
                    f"legacy agent profile {profile!r} does not match the configured profile")
            if canonical_plist.exists():
                raise MigrationError(
                    "canonical plist exists while the legacy plist is still installed; "
                    "resolve manually (run --report)")
            backup = Path(backup_root) / time.strftime("%Y%m%d-%H%M%S")
            backup.mkdir(parents=True, exist_ok=False)
            shutil.copy2(legacy_plist, backup / legacy_plist.name)
            state = _write_state(state_path, {
                "phase": "started", "backup": str(backup),
                "legacy_plist_sha256": _sha256(legacy_plist),
                "prior_loaded": LAUNCH_AGENT_LEGACY_LABEL in loaded,
                "prior_running": bool(snapshot["running"].get(LAUNCH_AGENT_LEGACY_LABEL)),
                "started_at": _now()})
        backup = Path(state["backup"])
        if not (backup / launch_agent_plist_path(LAUNCH_AGENT_LEGACY_LABEL).name).exists():
            raise MigrationError(f"migration backup is missing: {backup}")
        if legacy_plist.exists() and _sha256(legacy_plist) != state.get("legacy_plist_sha256"):
            raise MigrationError(
                "legacy plist changed since the migration backup; refusing to continue")
        if canonical_plist.exists():
            data = _read_plist(canonical_plist)
            if data.get("Label") != LAUNCH_AGENT_CANONICAL_LABEL:
                raise MigrationError(
                    "canonical plist was replaced unexpectedly; refusing to continue")
        if state.get("phase") == "started" and LAUNCH_AGENT_LEGACY_LABEL in loaded:
            result = _launchctl(runner, "bootout", f"gui/{uid}/{LAUNCH_AGENT_LEGACY_LABEL}")
            if getattr(result, "returncode", 1) != 0:
                detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
                raise MigrationError(f"legacy agent could not be stopped: {detail[-500:]}")
            state = _write_state(state_path, {**state, "phase": "booted-out"})
        if state.get("phase") in ("started", "booted-out"):
            if not _wait_endpoint(cdp_reachable, wait_timeout, expect=False):
                raise MigrationError(
                    f"CDP endpoint on 127.0.0.1:{CDP_PORT} is still reachable after stopping the "
                    "legacy agent (an unrelated Chrome may own it); refusing to start the canonical agent")
            if not canonical_plist.exists():
                data = _read_plist(backup / launch_agent_plist_path(LAUNCH_AGENT_LEGACY_LABEL).name)
                data["Label"] = LAUNCH_AGENT_CANONICAL_LABEL
                _write_plist_atomic(canonical_plist, data)
            if legacy_plist.exists():
                # Removing it from LaunchAgents prevents the next login from
                # reloading the old agent. The content stays in the backup.
                os.replace(legacy_plist, backup / legacy_plist.name)
            state = _write_state(state_path, {**state, "phase": "plist-moved"})
        snapshot = _snapshot(runner)
        if LAUNCH_AGENT_CANONICAL_LABEL not in snapshot["loaded"]:
            result = _launchctl(runner, "bootstrap", f"gui/{uid}", str(canonical_plist))
            if getattr(result, "returncode", 1) != 0:
                detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
                raise MigrationError(f"canonical agent could not be bootstrapped: {detail[-500:]}")
        result = _launchctl(runner, "kickstart", f"gui/{uid}/{LAUNCH_AGENT_CANONICAL_LABEL}")
        if getattr(result, "returncode", 1) != 0:
            detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
            raise MigrationError(f"canonical agent could not be started: {detail[-500:]}")
        state = _write_state(state_path, {**state, "phase": "bootstrapped"})
        if not _wait_endpoint(cdp_reachable, wait_timeout, expect=True):
            raise MigrationError(f"CDP endpoint on 127.0.0.1:{CDP_PORT} did not come up under the canonical agent")
        snapshot = _snapshot(runner)
        if LAUNCH_AGENT_CANONICAL_LABEL not in snapshot["loaded"]:
            raise MigrationError("canonical agent is not loaded after activation")
        profile = planner_profile_from_plist(canonical_plist)
        if profile and Path(profile).expanduser() != configured_chrome_profile():
            raise MigrationError(f"canonical agent profile {profile!r} is not the configured profile")
        report(f"migrated to {LAUNCH_AGENT_CANONICAL_LABEL}")
        return _write_state(state_path, {**state, "phase": "verified"})
    finally:
        os.close(lock)


def rollback(runner=_default_runner, state_path=STATE_PATH, lock_path=LOCK_PATH,
             cdp_reachable=_cdp_reachable, report=print, wait_timeout=15.0):
    lock = _acquire_lock(lock_path)
    try:
        state = _read_state(state_path)
        if not state:
            raise MigrationError("no agent migration state recorded; nothing to roll back")
        if state.get("phase") == "rolled-back":
            report("already rolled back (idempotent no-op)")
            return state
        snapshot = _snapshot(runner)
        loaded = set(snapshot["loaded"])
        if LAUNCH_AGENT_LEGACY_LABEL in loaded and LAUNCH_AGENT_CANONICAL_LABEL in loaded:
            raise MigrationError("both Chrome LaunchAgents are loaded; refusing to act")
        backup = Path(state["backup"])
        legacy_backup = backup / launch_agent_plist_path(LAUNCH_AGENT_LEGACY_LABEL).name
        if not legacy_backup.exists():
            raise MigrationError(f"rollback backup is missing: {legacy_backup}")
        state = _write_state(state_path, {**state, "phase": "rolling-back"})
        uid = os.getuid()
        if LAUNCH_AGENT_CANONICAL_LABEL in loaded:
            result = _launchctl(runner, "bootout", f"gui/{uid}/{LAUNCH_AGENT_CANONICAL_LABEL}")
            if getattr(result, "returncode", 1) != 0:
                detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
                raise MigrationError(f"canonical agent could not be stopped: {detail[-500:]}")
            if not _wait_endpoint(cdp_reachable, wait_timeout, expect=False):
                raise MigrationError("CDP endpoint is still reachable after stopping the canonical agent")
        canonical_plist = launch_agent_plist_path(LAUNCH_AGENT_CANONICAL_LABEL)
        if canonical_plist.exists():
            archived = backup / "rolled-back"
            archived.mkdir(parents=True, exist_ok=True)
            os.replace(canonical_plist, archived / canonical_plist.name)
        legacy_plist = launch_agent_plist_path(LAUNCH_AGENT_LEGACY_LABEL)
        if not legacy_plist.exists():
            shutil.copy2(legacy_backup, legacy_plist)
        if state.get("prior_loaded"):
            result = _launchctl(runner, "bootstrap", f"gui/{uid}", str(legacy_plist))
            if getattr(result, "returncode", 1) != 0:
                detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
                raise MigrationError(f"legacy agent could not be bootstrapped: {detail[-500:]}")
            if state.get("prior_running"):
                _launchctl(runner, "kickstart", f"gui/{uid}/{LAUNCH_AGENT_LEGACY_LABEL}")
                if not _wait_endpoint(cdp_reachable, wait_timeout, expect=True):
                    raise MigrationError("CDP endpoint did not come back under the legacy agent")
        report("rolled back to the legacy agent")
        return _write_state(state_path, {**state, "phase": "rolled-back"})
    finally:
        os.close(lock)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline RelayX Chrome LaunchAgent migration (R5)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--report", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.report or args.dry_run:
            print(json.dumps(classify(), indent=2, sort_keys=True))
            if args.dry_run:
                print("planned: lock, back up plist, bootout legacy, verify endpoint release, "
                      "install canonical plist, remove legacy plist, bootstrap+start canonical, verify")
            return 0
        final = apply() if args.apply else rollback()
        print(f"agent migration phase: {final.get('phase')}")
        return 0
    except MigrationError as exc:
        print(f"agent migration refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
