#!/usr/bin/env python3
"""Loopback-only dashboard for the independent single-pair relay."""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlparse, urlunparse

import yaml

from relayx_runner import (
    LiveAdapters,
    RelayRunner,
    _binding_id,
    _planner_cycle_key,
    browser_operation,
    pair_binding_key,
)
from relayx_store import (
    RelayxStore,
    apply_staged_import,
    backups_dir,
    list_backups,
    request_repair,
    stage_import,
    staged_import_pending,
)

ROOT = Path(__file__).resolve().parent
ARCHIVE = ROOT / "controller/releases/47bb3b7/safeguarded-cli.tar.gz"
CHECKSUM = ROOT / "controller/releases/47bb3b7/safeguarded-cli.tar.gz.sha256"
DEFAULT_RUNTIME = Path.home() / ".local/state/relayx/standalone"
#: Pre-rename runtime location. Kept as a compatibility path, never written
#: automatically: an existing installation continues using it until the Owner
#: runs the offline migration tool.
LEGACY_RUNTIME = Path.home() / ".local/state/terminalbot/standalone"
#: Migration bookkeeping lives OUTSIDE both runtime directories.
MIGRATION_STATE_PATH = Path.home() / ".local/state/relayx-migration-state.json"
MIGRATION_LOCK_PATH = Path.home() / ".local/state/relayx-migration.lock"
RUNTIME_LOCK_NAME = "automation.lock"


def runtime_migration_state():
    """Read-only view of the offline migration phase record, if any."""
    try:
        data = json.loads(MIGRATION_STATE_PATH.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def resolve_runtime_path(explicit=None):
    """Resolve the runtime directory without ever migrating or initializing.

    - explicit ``--runtime`` is honored as configured;
    - an incomplete migration refuses startup (no silent fresh runtime);
    - fresh installations use the canonical RelayX path;
    - an existing legacy installation keeps using its current runtime;
    - both paths present without a verified symlink is ambiguous and refused.
    """
    if explicit not in (None, ""):
        path = Path(explicit).expanduser().resolve()
        # An explicit path does not bypass an in-progress migration state for
        # the managed runtime paths; ownership locks still apply regardless.
        state = runtime_migration_state()
        if state and state.get("phase") not in ("verified", "rolled_back"):
            canonical = DEFAULT_RUNTIME.expanduser().resolve()
            try:
                legacy = LEGACY_RUNTIME.expanduser().resolve()
            except OSError:
                legacy = LEGACY_RUNTIME.expanduser()
            if path in (canonical, legacy):
                raise RuntimeError(
                    "RelayX runtime migration is incomplete (%s); refusing to start on "
                    "%s. Run relayx_migrate.py --report." % (state.get("phase") or "unknown", path))
        return path
    state = runtime_migration_state()
    if state and state.get("phase") not in ("verified", "rolled_back"):
        raise RuntimeError(
            "RelayX runtime migration is incomplete (%s); refusing to start a new "
            "runtime. Run relayx_migrate.py --report." % (state.get("phase") or "unknown"))
    canonical = DEFAULT_RUNTIME.expanduser()
    legacy = LEGACY_RUNTIME.expanduser()
    canonical_exists = canonical.is_dir()
    legacy_exists = legacy.is_dir() or legacy.is_symlink()
    if canonical_exists and legacy_exists:
        try:
            if legacy.resolve() == canonical.resolve():
                return canonical.resolve()
        except OSError:
            pass
        raise RuntimeError(
            "Ambiguous RelayX runtime: both %s and %s exist; refusing to choose. "
            "Run relayx_migrate.py --report." % (legacy, canonical))
    if canonical_exists:
        return canonical.resolve()
    if legacy_exists:
        return legacy.resolve()
    return canonical.resolve()
DEFAULT_PORT = 5555
DEFAULT_DEV_ROOT = Path.home() / "dev"
DEFAULTS = {
    "planner_url": "https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/6ae4d33a-bee0-83ec-9308-7d48b781c915",
    "worker_session": "ses_e68a35de3ffep9JYScN5236MsG",
}


def _endpoint_descriptor(entry, role):
    """Normalize one pair endpoint without rewriting stored settings.

    Legacy ``planner_url`` / ``worker_session`` stay authoritative when no
    descriptor is stored, so existing bindings, journal identities and resume
    evidence are untouched. ``planner.kind == 'opencode'`` puts an independent
    OpenCode session in the Planner seat (Any Agent, Any Role).
    """
    entry = entry or {}
    raw = entry.get(role) if isinstance(entry.get(role), dict) else {}
    kind = str(raw.get("kind") or "").strip().lower()
    if role == "planner":
        if not kind:
            kind = "opencode" if str(entry.get("planner_session") or "").strip() else "chatgpt"
        if kind == "opencode":
            return {"kind": "opencode", "session": str(
                raw.get("session") or entry.get("planner_session") or "").strip(), "url": None}
        if kind == "chatgpt":
            return {"kind": "chatgpt", "session": None,
                    "url": str(raw.get("url") or entry.get("planner_url") or "").strip()}
        return {"kind": kind or None, "session": None, "url": None}
    if not kind:
        kind = "opencode" if str(entry.get("worker_session") or "").strip() else (
            "chatgpt" if str(entry.get("worker_url") or "").strip() else "opencode")
    if kind == "opencode":
        return {"kind": "opencode", "session": str(
            raw.get("session") or entry.get("worker_session") or "").strip(), "url": None}
    return {"kind": kind, "session": None,
            "url": str(raw.get("url") or entry.get("worker_url") or "").strip() or None}


def _valid_session_id(value):
    return bool(value) and not any(c.isspace() for c in value)


_GLOBAL_SETTINGS_FIELDS = ("model_allowlist", "model_fallback_enabled", "model_test_session", "history_retention_days", "auto_resume",
                           "background_submission", "background_method", "runtime_tuning", "transport_queue_tuning",
                           "engine_behavior", "transport_queue_default", "engine_behavior_default")
# (minimum, maximum, default) in seconds; defaults match RelayRunner.
RUNTIME_TUNING_LIMITS = {
    "interval": (1.0, 300.0, 5.0),
    "planner_wait_timeout": (30.0, 3600.0, 300.0),
    "receipt_timeout": (60.0, 3600.0, 600.0),
    "early_diagnosis_seconds": (0.0, 600.0, 30.0),
}


def _validate_runtime_tuning(value):
    """Complete timing dict; missing keys take their defaults, unknown keys fail."""
    if value is None or value == "":
        value = {}
    if not isinstance(value, dict):
        raise ValueError("Runtime timing must be an object of seconds")
    unknown = sorted(str(key) for key in value if key not in RUNTIME_TUNING_LIMITS)
    if unknown:
        raise ValueError("Unknown runtime timing field(s): " + ", ".join(unknown))
    result = {}
    for key, (low, high, default) in RUNTIME_TUNING_LIMITS.items():
        raw = value.get(key)
        if raw in (None, ""):
            result[key] = default
            continue
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be a number of seconds")
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number of seconds")
        if not (low <= number <= high):
            raise ValueError(f"{key} must be between {low:g} and {high:g} seconds")
        result[key] = number
    return result
def _validate_transport_queue_tuning(value):
    """Complete transport-queue tuning dict; unknown keys fail closed.

    Only bounded operator knobs are exposed: the per-project fairness
    cap, the excessive-wait reporting threshold, the default owner
    hold timeout for operations without an explicit ceiling, the
    terminating grace before watchdog retirement, and duplicate
    coalescing. Per-operation hold ceilings stay fixed in the runner.
    """
    if value is None or value == "":
        value = {}
    if not isinstance(value, dict):
        raise ValueError("Transport queue tuning must be an object")
    limits = {"max_waiters_per_project": (1, 20, 6),
              "excessive_wait_seconds": (10.0, 600.0, 60.0),
              "hold_timeout_seconds": (300.0, 3600.0, 1800.0),
              "terminating_grace_seconds": (10.0, 300.0, 60.0)}
    unknown = sorted(str(key) for key in value if key not in limits and key != "coalesce_duplicates")
    if unknown:
        raise ValueError("Unknown transport queue tuning field(s): " + ", ".join(unknown))
    result = {}
    for key, (low, high, default) in limits.items():
        raw = value.get(key)
        if raw in (None, ""):
            result[key] = default
            continue
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be a number")
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number")
        if key == "max_waiters_per_project":
            if number != int(number):
                raise ValueError("max_waiters_per_project must be a whole number")
            number = int(number)
        if not low <= number <= high:
            raise ValueError(f"{key} must be between {low:g} and {high:g}")
        result[key] = number
    coalesce = value.get("coalesce_duplicates", True)
    if coalesce in (None, ""):
        coalesce = True
    if not isinstance(coalesce, bool):
        raise ValueError("coalesce_duplicates must be true or false")
    result["coalesce_duplicates"] = coalesce
    return result


def _validate_engine_behavior(value):
    """Complete engine-behavior dict; defaults preserve current behavior.

    Toggles are the flow switches (start heal/kickoff, resume reverify,
    stop clear-paused, recovery delegation, planner local recovery,
    retry cooldown clearing); timers are the Worker stall wait and
    Planner stall timeouts. Unknown keys fail closed.
    """
    bool_keys = ("start_heal_preflight", "start_kickoff_enabled", "resume_reverify",
                 "stop_clear_paused_position", "recovery_delegate_master",
                 "planner_local_recovery", "retry_clear_cooldowns", "loop_detector_enabled",
                 "loop_detector_notify_ends", "loop_detector_use_near_duplicate",
                 "loop_detector_use_no_progress", "loop_detector_require_both",
                 "loop_detector_exempt_stop_hold", "loop_detector_watch_planner_messages",
                 "loop_detector_watch_worker_messages", "monitoring_enabled")
    result = {key: True for key in bool_keys}
    result["kickoff_prompt_text"] = ""
    result["worker_wait_timeout_seconds"] = 3600.0
    result["planner_stall_timeout_seconds"] = 1800.0
    result.update({
        "loop_detector_max_bare_chars": 200,
        "loop_detector_max_bare_words": 25,
        "loop_detector_near_duplicate_jaccard": 0.8,
        "loop_detector_warn_streak": 2,
        "loop_detector_pause_streak": 2,
        "loop_detector_exempt_phrases": "",
        "loop_detector_action": "pause_notify",
        "loop_detector_enabled": False,
        "loop_detector_notify_ends": False,
        "monitoring_enabled": False,
        "monitoring_action": "log_only",
        "monitoring_persistent_ticks": 3,
        "monitoring_phase_long_seconds": 1800,
        "monitoring_pending_long_seconds": 600,
        "monitoring_browser_op_long_seconds": 120,
        "monitoring_worker_idle_seconds": 300,
    })
    if value is None or value == "":
        return result
    if not isinstance(value, dict):
        raise ValueError("Engine behavior must be an object")
    unknown = sorted(str(key) for key in value if key not in result)
    if unknown:
        raise ValueError("Unknown engine behavior field(s): " + ", ".join(unknown))
    for key in bool_keys:
        if key in value:
            if not isinstance(value[key], bool):
                raise ValueError(f"{key} must be true or false")
            result[key] = value[key]
    if "kickoff_prompt_text" in value:
        text = value["kickoff_prompt_text"]
        if not isinstance(text, str) or len(text.strip()) > 4000:
            raise ValueError("kickoff_prompt_text must be text of at most 4000 characters")
        result["kickoff_prompt_text"] = text.strip()
    for key in ("worker_wait_timeout_seconds", "planner_stall_timeout_seconds"):
        if key in value:
            raw = value[key]
            if isinstance(raw, bool):
                raise ValueError(f"{key} must be a number of seconds")
            try:
                number = float(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a number of seconds")
            if not 60.0 <= number <= 86400.0:
                raise ValueError(f"{key} must be between 60 and 86400 seconds")
            result[key] = number
    int_ranges = {
        "loop_detector_max_bare_chars": (50, 1000),
        "loop_detector_max_bare_words": (5, 100),
        "loop_detector_warn_streak": (1, 10),
        "loop_detector_pause_streak": (1, 10),
    }
    for key, (low, high) in int_ranges.items():
        if key in value:
            raw = value[key]
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError(f"{key} must be a number")
            if not low <= int(raw) <= high:
                raise ValueError(f"{key} must be between {low} and {high}")
            result[key] = int(raw)
    if "loop_detector_near_duplicate_jaccard" in value:
        raw = value["loop_detector_near_duplicate_jaccard"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError("loop_detector_near_duplicate_jaccard must be a number")
        if not 0.5 <= float(raw) <= 1.0:
            raise ValueError("loop_detector_near_duplicate_jaccard must be between 0.5 and 1.0")
        result["loop_detector_near_duplicate_jaccard"] = float(raw)
    if "loop_detector_exempt_phrases" in value:
        phrases = value["loop_detector_exempt_phrases"]
        if not isinstance(phrases, str) or len(phrases.strip()) > 500:
            raise ValueError("loop_detector_exempt_phrases must be text of at most 500 characters")
        result["loop_detector_exempt_phrases"] = phrases.strip()
    mon_int_ranges = {
        "monitoring_persistent_ticks": (1, 20),
        "monitoring_phase_long_seconds": (0, 86400),
        "monitoring_pending_long_seconds": (0, 86400),
        "monitoring_browser_op_long_seconds": (0, 86400),
        "monitoring_worker_idle_seconds": (0, 86400),
    }
    for key, (low, high) in mon_int_ranges.items():
        if key in value:
            raw = value[key]
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError(f"{key} must be a number")
            if not low <= int(raw) <= high:
                raise ValueError(f"{key} must be between {low} and {high}")
            result[key] = int(raw)
    if "monitoring_action" in value:
        m_action = value["monitoring_action"]
        if m_action not in ("log_only", "notify", "pause_notify"):
            raise ValueError("monitoring_action must be one of log_only, notify, pause_notify")
        result["monitoring_action"] = m_action
    if "loop_detector_action" in value:
        action = value["loop_detector_action"]
        if action not in ("warn_only", "notify_only", "pause_silent", "pause_notify"):
            raise ValueError("loop_detector_action must be one of warn_only, notify_only, pause_silent, pause_notify")
        result["loop_detector_action"] = action
    return result


def _valid_engine_behavior_backups(value):
    """Stored backup snapshots, newest last, capped at ten."""
    backups = []
    if not isinstance(value, list):
        return backups
    for entry in value:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or len(name) > 40:
            continue
        try:
            behavior = _validate_engine_behavior(entry.get("behavior"))
        except ValueError:
            continue
        saved_at = entry.get("saved_at")
        backups = [b for b in backups if b.get("name") != name]
        backups.append({"name": name,
                        "saved_at": saved_at if isinstance(saved_at, (int, float)) and not isinstance(saved_at, bool) else None,
                        "behavior": behavior})
    return backups[-10:]


def _valid_runtime_default(value, value_key, validator):
    """Stored 'my default' baseline for one Runtime section, or None.

    Shape: {"saved_at": epoch or None, value_key: complete validated dict}.
    None means Reset falls back to factory defaults. Invalid stored
    baselines fail soft to None (factory) rather than blocking boot.
    """
    if not isinstance(value, dict) or value.get(value_key) is None:
        return None
    try:
        complete = validator(value.get(value_key))
    except ValueError:
        return None
    saved_at = value.get("saved_at")
    return {"saved_at": saved_at if isinstance(saved_at, (int, float)) and not isinstance(saved_at, bool) else None,
            value_key: complete}


_ENDPOINT_SETTINGS_FIELDS = ("planner", "worker", "planner_url", "worker_url",
                             "planner_session", "worker_session")
_SETTINGS_FIELDS = frozenset(("project_id", "pair_id", "master_worker_session",
                              *_GLOBAL_SETTINGS_FIELDS, *_ENDPOINT_SETTINGS_FIELDS))
_PINNED_ACTIONS = {"start", "start_new_session", "loop_detector_reset", "loop_detector_notify",
                   "loop_detector_config_save", "monitoring_config_save", "stop", "pause", "resume",
                   "refresh_planner", "open_planner", "reopen_planner", "close_planner_tabs", "allow_duplicate",
                   "send_planner_message", "emergency_stop", "release_emergency_stop",
                   "approve_stop", "recovery_dismiss", "deliver_unresolved", "verify_receipt",
                   "retry_now", "change_worker_model", "clear_awaiting_worker",
                   "feed_awaiting_report", "send_worker_message", "answer_worker_question",
                   "cancel_transport_waiter", "retire_transport_owner", "clear_termination_fence",
                   "reorder_transport_waiter"}
_MASTER_TOKEN_ACTIONS = frozenset(_PINNED_ACTIONS | {"verify"})


def _validate_history_retention(value):
    """None clears the setting; otherwise a whole number of days, 0 or more."""
    if value is None or value == "":
        return None
    message = "History retention must be a whole number of days, 0 or more"
    if isinstance(value, bool):
        raise ValueError(message)
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"\s*\d+\s*", value):
        number = int(value)
    else:
        raise ValueError(message)
    if number < 0:
        raise ValueError(message)
    return number


def validate_settings(data):
    data = data or {}
    planner = _endpoint_descriptor(data, "planner")
    worker = _endpoint_descriptor(data, "worker")
    errors = {}
    if planner["kind"] == "chatgpt":
        parsed = urlparse(planner["url"] or "")
        if (parsed.scheme.lower() not in ("http", "https") or not parsed.netloc
                or "/c/" not in parsed.path
                or not parsed.path.split("/c/", 1)[1].strip("/")):
            errors["planner_url"] = "Planner URL must be an http(s) conversation URL"
    elif planner["kind"] == "opencode":
        if not _valid_session_id(planner["session"]):
            errors["planner_session"] = "Planner session ID is required and may not contain spaces"
    else:
        errors["planner"] = "Planner Agent must be ChatGPT or OpenCode"
    if worker["kind"] == "opencode":
        if not _valid_session_id(worker["session"]):
            errors["worker_session"] = "Worker session ID is required and may not contain spaces"
    elif worker["kind"] == "chatgpt":
        parsed = urlparse(worker["url"] or "")
        if (parsed.scheme.lower() not in ("http", "https") or not parsed.netloc
                or "/c/" not in parsed.path
                or not parsed.path.split("/c/", 1)[1].strip("/")):
            errors["worker_url"] = "Worker URL must be an http(s) conversation URL"
    else:
        errors["worker"] = "Worker Agent must be ChatGPT or OpenCode"
    if (planner["kind"] == "opencode" and worker["kind"] == "opencode"
            and planner["session"] == worker["session"]):
        errors["planner_session"] = "Planner and Worker must be different OpenCode sessions"
    if (planner["kind"] == "chatgpt" and worker["kind"] == "chatgpt"
            and normalize_planner_url(planner["url"]) == normalize_planner_url(worker["url"])):
        errors["worker_url"] = "Planner and Worker must be different ChatGPT conversations"
    if errors:
        raise PairValidationError(errors)
    return {"planner": planner, "worker": worker,
            "planner_kind": planner["kind"], "planner_url": planner.get("url") or "",
            "planner_session": planner.get("session") or "",
            "worker_kind": worker["kind"], "worker_session": worker["session"],
            "worker_url": worker.get("url") or ""}


def normalize_planner_url(value):
    parsed = urlparse(str(value).strip())
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/").lower(), "", "", ""))


DEFAULT_PROJECT_NAME = "Core plus plugin architecture"

# Every project owns the same three fixed pair slots. Slot titles are
# constants (never derived from conversation/worker titles); only the
# binding (Planner URL + Worker session) inside a slot rotates.
PAIR_SLOTS = (("development", "Development"),
              ("misc", "Misc works"),
              ("reviewer", "Reviewer"))
PAIR_SLOT_KEYS = {slot for slot, _name in PAIR_SLOTS}


def _pair_is_configured(pair):
    if not isinstance(pair, dict):
        return False
    planner = _endpoint_descriptor(pair, "planner")
    worker = _endpoint_descriptor(pair, "worker")
    planner_ok = ((planner["kind"] == "chatgpt" and planner["url"])
                  or (planner["kind"] == "opencode" and planner["session"]))
    worker_ok = ((worker["kind"] == "chatgpt" and worker["url"])
                 or (worker["kind"] == "opencode" and worker["session"]))
    return bool(planner_ok and worker_ok)


def _active_pair_for_project(project):
    pairs = (project or {}).get("pairs") or []
    active_id = (project or {}).get("active_pair_id")
    for pair in pairs:
        if pair.get("id") == active_id and _pair_is_configured(pair):
            return pair
    for pair in pairs:
        if pair.get("slot") == "development":
            if _pair_is_configured(pair):
                return pair
            development = pair
            break
    else:
        development = None
    for pair in pairs:
        if _pair_is_configured(pair):
            return pair
    return development or (pairs[0] if pairs else {})


def _pair_slot_entry(entry, slot, name):
    if not isinstance(entry, dict) or not (
            entry.get("planner_url") or entry.get("planner_session")
            or entry.get("worker_session") or entry.get("worker_url")
            or entry.get("planner") or entry.get("worker")):
        return {"id": str((entry or {}).get("id") or secrets.token_urlsafe(18)),
                "slot": slot, "name": name, "title": None, "conversation_title": None,
                "worker_title": None, "planner_kind": None, "planner_session": None,
                "planner_url": None, "worker_kind": "opencode", "worker_session": None,
                "auto_resume": ((entry or {}).get("auto_resume")
                                if isinstance((entry or {}).get("auto_resume"), bool) else None)}
    base = _project_pair_entry(entry)
    return {"id": base["id"], "slot": slot, "name": name,
            "title": base["title"], "conversation_title": base["title"],
            "worker_title": base.get("worker_title"),
            "planner_kind": base["planner_kind"],
            "planner_session": base["planner_session"],
            "planner_url": base["planner_url"],
            "worker_kind": base["worker_kind"],
            "worker_url": base["worker_url"],
            "worker_session": base["worker_session"],
            "auto_resume": base.get("auto_resume")}


def _fixed_pair_slots(raw_pairs):
    """Normalize legacy/new pair lists into the three fixed slots.

    Returns (slots, legacy_archived_raw_entries). Slot-tagged files map
    by slot; untagged legacy lists keep the old newest-valid semantics
    (latest becomes Development, older entries become history).
    """
    slots_by_key = {}
    custom_by_key = {}
    custom_order = []
    extras = []
    if any(isinstance(item, dict) and item.get("slot") in PAIR_SLOT_KEYS
           for item in raw_pairs):
        for item in raw_pairs:
            slot = item.get("slot") if isinstance(item, dict) else None
            if slot in PAIR_SLOT_KEYS and slot not in slots_by_key:
                slots_by_key[slot] = item
            elif (isinstance(item, dict) and isinstance(slot, str)
                  and slot.strip() and slot.strip() not in PAIR_SLOT_KEYS
                  and slot.strip() not in custom_by_key):
                clean_slot = slot.strip()
                custom_by_key[clean_slot] = item
                custom_order.append(clean_slot)
            else:
                extras.append(item)
    elif len(raw_pairs) == 1:
        slots_by_key["development"] = raw_pairs[0]
    elif len(raw_pairs) > 1:
        slots_by_key["development"] = raw_pairs[-1]
        extras = list(raw_pairs[:-1])
    slots = [_pair_slot_entry(slots_by_key.get(slot), slot, name)
             for slot, name in PAIR_SLOTS]
    for slot in custom_order:
        item = custom_by_key[slot]
        name = str(item.get("name") or slot).strip() or slot
        slots.append(_pair_slot_entry(item, slot, name))
    return slots, extras


def _project_pair_entry(entry):
    """Validate one configured pair binding entry."""
    if not isinstance(entry, dict):
        raise ValueError("Pair entries must be objects")
    settings = validate_settings(entry)
    pair_id = str(entry.get("id") or secrets.token_urlsafe(18))
    return {"id": pair_id, "planner_kind": settings["planner_kind"],
            "planner_url": settings["planner_url"],
            "planner_session": settings["planner_session"],
            "worker_kind": settings["worker_kind"],
            "worker_url": settings["worker_url"],
            "worker_session": settings["worker_session"],
            "title": _usable_conversation_title(entry.get("title")),
            "worker_title": _usable_conversation_title(entry.get("worker_title")),
            "auto_resume": entry.get("auto_resume") if isinstance(entry.get("auto_resume"), bool) else None}


def _planner_project(url):
    """Derive the ChatGPT project (GPT) identity from a Planner URL.

    Returns {"id", "slug", "conversation_id"} for gizmo conversations,
    None for short /c/ URLs that carry no project binding.
    """
    match = re.search(r"/g/(g-p-[0-9a-fA-F]+)-([^/?#]+)/c/([0-9a-fA-F-]{36})", str(url or ""))
    if not match:
        return None
    gizmo_id, slug, conversation_id = match.groups()
    return {"id": gizmo_id, "slug": slug, "conversation_id": conversation_id}


_GENERIC_CONVERSATION_TITLES = {"chatgpt", "new chat"}

_MAX_CONVERSATION_TITLE = 200


def _usable_conversation_title(title):
    """Keep only real conversation titles for pair naming.

    Drops empties and generic placeholders ("ChatGPT", "New chat") so a
    pair never takes a non-name; strips a trailing site suffix; caps length
    at 200 characters with an ellipsis.
    """
    text = " ".join(str(title or "").split())
    lowered = text.lower()
    for suffix in (" - chatgpt", " – chatgpt", " | chatgpt"):
        if lowered.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)].strip()
            lowered = text.lower()
            break
    if not text or lowered in _GENERIC_CONVERSATION_TITLES:
        return None
    if len(text) > _MAX_CONVERSATION_TITLE:
        # A pasted multi-paragraph prompt can become a conversation title;
        # store only a bounded preview so it can never flood slot rows or
        # status payloads again. The full conversation stays in ChatGPT.
        text = text[: _MAX_CONVERSATION_TITLE - 1].rstrip() + "…"
    return text


def _gpt_base_url(planner_url):
    """GPT base URL for a bound conversation URL (project-aware creation).

    Session generation must stay inside the project GPT the current binding
    already uses, so the base is derived from that binding: everything in
    the path before the conversation segment.
    """
    parsed = urlparse(str(planner_url or ""))
    parts = [part for part in parsed.path.split("/") if part]
    if not parsed.scheme or not parsed.netloc or "c" not in parts:
        raise ValueError("Planner URL must identify a GPT conversation")
    base_parts = parts[:parts.index("c")]
    if not any(part.startswith("g-p-") for part in base_parts):
        raise ValueError("Planner URL is not inside a GPT")
    return f"{parsed.scheme}://{parsed.netloc}/{'/'.join(base_parts)}"


_SLOT_TITLE_CODES = {"development": "Dev", "misc": "Misc",
                     "reviewer": "Rev", "master": "Master"}


def _slot_title_code(slot, name=None):
    code = _SLOT_TITLE_CODES.get(str(slot or "").strip().lower())
    if code:
        return code
    words = re.findall(r"[A-Za-z0-9]+", str(name or slot or ""))
    if not words:
        return "Slot"
    token = words[0]
    return token[:1].upper() + token[1:]


def next_session_title(project_name, slot, slot_name, used_titles, current_title=None):
    """Next dash-pattern session title for one project+slot.

    Pattern: <Project>-<SlotCode>-<N> (e.g. Bot-Dev-7). Numbering rule
    (owner, 2026-12-30): the candidate is the CURRENTLY BOUND session
    number + 1, not max+1 over every title ever seen. The owner often
    pre-creates and prepares that next-numbered conversation in
    ChatGPT; the start flow reuses it when present in the sidebar
    instead of creating yet another beyond the maximum. Without a
    parseable current title, fall back to max(used)+1. Titles already
    bound in used_titles (stored current/archived) are skipped.
    """
    words = re.findall(r"[A-Za-z0-9]+", str(project_name or ""))
    project_token = "-".join(words) or "Project"
    prefix = f"{project_token}-{_slot_title_code(slot, slot_name)}"
    used_numbers = set()
    used_folded = set()
    for used in used_titles or []:
        clean = _usable_conversation_title(used) or ""
        if not clean:
            continue
        used_folded.add(clean.casefold())
        match = re.fullmatch(re.escape(prefix) + r"-(\d+)", clean, re.IGNORECASE)
        if match:
            used_numbers.add(int(match.group(1)))
    number = None
    current_match = re.fullmatch(re.escape(prefix) + r"-(\d+)",
                                 _usable_conversation_title(current_title) or "",
                                 re.IGNORECASE)
    if current_match:
        number = int(current_match.group(1)) + 1
    elif used_numbers:
        number = max(used_numbers) + 1
    else:
        number = 1
    while f"{prefix}-{number}".casefold() in used_folded:
        number += 1
    return f"{prefix}-{number}"


_SLOT_ROLE_LINES = {
    "development": "This slot is Development: the main implementation work stream for this project.",
    "misc": "This slot is Misc works: miscellaneous, non-core tasks for this project as defined in this conversation. Keep to misc scope unless the owner directs otherwise.",
    "reviewer": "This slot is Reviewer: the review work stream for this project. Direct the worker to review, verify, and test changes; do not start new implementation work unless the owner directs it here.",
}


def _new_session_kickoff_text(user_message, project_name, slot, slot_label,
                              previous_title, previous_total, worker_label):
    """Kickstart text for a brand-new planner session.

    The operator's own message goes first, verbatim; RelayX appends the
    dynamic context a fresh conversation cannot know on its own (project,
    slot, where the previous session left off, the unchanged worker, the
    slot role line, and the relay rules — mirroring the generated kickoff).
    """
    lines = []
    message = str(user_message or "").strip()
    if message:
        lines.append(message)
        lines.append("")
    lines.append("[RelayX new-session handoff]")
    lines.append(f"Project: {project_name or 'this project'} · "
                 f"Slot: {slot_label or 'slot'} ({_slot_title_code(slot, slot_label)})")
    if previous_title:
        total = previous_total if isinstance(previous_total, int) else 0
        lines.append(f"Previous planner session: {previous_title} ({total} exchanges recorded there). "
                     "This is a fresh conversation continuing the same slot work; "
                     "do not repeat completed work unless asked.")
    if worker_label:
        lines.append(f"Worker session is unchanged: {worker_label}.")
    role_line = _SLOT_ROLE_LINES.get(str(slot or "").strip().lower())
    if role_line:
        lines.append(role_line)
    lines += [
        "Follow rules for being in relay automation with worker.",
        "1. Don't fall into loops with worker.",
        "2. Answer with prompt only for worker report.",
        "3. Manage job queues and priorities.",
        "4. Decide git handling and time to commit and push.",
        "5. Working folder and permissions assign to worker as per your contract with owner.",
        "6. Don't try to invent unnecessary features or subsystems that does not solve the real problems.",
        "7. Keep aligned to goal and milestones.",
        "",
        "Based on priorities and queue, prompt please.",
    ]
    return "\n".join(lines)


def _archive_pair_binding(project, reason, pair=None):
    """Move one slot's binding into read-only history.

    Archived bindings are never restored, never validated, and never
    consulted by duplicate checks (configured slots are the inventory):
    a worker session or planner URL may freely be reused by a later
    binding. Each entry keeps its full worker + planner snapshot.
    """
    pair = pair if isinstance(pair, dict) else _active_pair_for_project(project)
    if not _pair_is_configured(pair):
        return None
    entry = {"id": secrets.token_urlsafe(18),
             "slot": pair.get("slot"), "name": pair.get("name"),
             "title": pair.get("title"),
             "conversation_title": pair.get("conversation_title") or pair.get("title"),
             "worker_title": pair.get("worker_title"),
             "planner_url": pair["planner_url"],
             "worker_session": pair["worker_session"],
             "archived_at": time.time(), "reason": reason}
    history = [row for row in (project.get("archived_pairs") or []) if isinstance(row, dict)]
    history.append(entry)
    project["archived_pairs"] = history[-50:]
    return entry


def _pair_journal_identity(planner_kind, planner_url, planner_session, worker_session,
                           worker_kind=None, worker_url=None):
    planner_value = planner_session if str(planner_kind or "").lower() == "opencode" else planner_url
    worker_value = (worker_session if str(worker_kind or "opencode").lower() == "opencode"
                    else worker_url)
    return hashlib.sha256(pair_binding_key(
        planner_kind, planner_value, worker_kind, worker_value).encode()).hexdigest()


def _pair_cycle_identity(planner_kind, planner_url, planner_session):
    if str(planner_kind or "").lower() == "opencode":
        return f"session:{planner_session or ''}"
    return _planner_cycle_key(planner_url)


_store_cache = {}
_store_cache_lock = threading.Lock()


def _store_for(runtime):
    """Shared RelayxStore per runtime dir (created/migrated on first use)."""
    key = str(Path(runtime).expanduser())
    with _store_cache_lock:
        store = _store_cache.get(key)
        if store is None:
            store = RelayxStore(runtime)
            _store_cache[key] = store
        return store


def _read_journal_dict(runtime, identity):
    """Journal dict from SQLite store, falling back to the frozen JSON file."""
    try:
        data = _store_for(runtime).read_journal(identity)
    except Exception:
        data = None
    if isinstance(data, dict):
        return data
    try:
        loaded = json.loads((Path(runtime) / f"pair-{identity}.json").read_text(encoding="utf8"))
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        return None


def _read_ledger_dict(runtime, identity):
    try:
        data = _store_for(runtime).read_ledger(identity)
    except Exception:
        data = None
    if isinstance(data, dict):
        return data
    try:
        loaded = json.loads((Path(runtime) / f"planner-cycles-{identity}.json").read_text(encoding="utf8"))
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        return None


def _pair_journal_summary(runtime, planner_url, worker_session,
                          planner_kind=None, planner_session=None,
                          worker_kind=None, worker_url=None):
    """Lightweight per-binding activity read from its pair journal.

    Read-only and total-failure-tolerant: anything unreadable counts as
    never active. Returns the last confirmed timestamp (seconds) and
    the dispatched-journal entry count used as activity volume.
    """
    summary = {"last_confirmed_at": 0, "journal_entries": 0, "exchanges": 0}
    try:
        identity = _pair_journal_identity(planner_kind, planner_url, planner_session,
                                          worker_session, worker_kind, worker_url)
        data = _read_journal_dict(runtime, identity) or {}
        confirmed = (data.get("last_confirmed") or {}).get("confirmed_at") or 0
        dispatched = data.get("dispatched_raw_hashes")
        summary["last_confirmed_at"] = confirmed if isinstance(confirmed, (int, float)) else 0
        summary["journal_entries"] = len(dispatched) if isinstance(dispatched, list) else 0
    except Exception:
        pass
    try:
        cycle_key = _pair_cycle_identity(planner_kind, planner_url, planner_session)
        ledger_identity = hashlib.sha256(cycle_key.encode()).hexdigest()
        ledger = _read_ledger_dict(runtime, ledger_identity) or {}
        total = ledger.get("total_cycle_count")
        summary["exchanges"] = total if isinstance(total, int) and not isinstance(total, bool) and total >= 0 else 0
    except Exception:
        pass
    return summary


def _journal_unresolved_detail(runtime, planner_url, worker_session,
                               planner_kind=None, planner_session=None,
                               worker_kind=None, worker_url=None):
    """Persisted uncertain operation for a binding, or None.

    Lets status surface a held delivery for a project whose engine has
    not been created in this process yet (lazy engines after restart),
    instead of presenting it as cleanly stopped.
    """
    try:
        identity = _pair_journal_identity(planner_kind, planner_url, planner_session,
                                          worker_session, worker_kind, worker_url)
        data = _read_journal_dict(runtime, identity) or {}
        uncertain = data.get("uncertain") or data.get("unresolved")
        if isinstance(uncertain, dict) and uncertain:
            return uncertain
        return {"reason": str(uncertain)} if uncertain else None
    except Exception:
        return None


def _journal_last_message_detail(runtime, planner_url, worker_session,
                                 planner_kind=None, planner_session=None,
                                 worker_kind=None, worker_url=None):
    """Last confirmed delivered message for a binding, or None.

    Mirrors _journal_unresolved_detail: reads the pair journal's
    last_confirmed entry so the UI can show exactly what was last
    delivered (and confirmed) without opening either destination.
    """
    try:
        identity = _pair_journal_identity(planner_kind, planner_url, planner_session,
                                          worker_session, worker_kind, worker_url)
        data = _read_journal_dict(runtime, identity) or {}
        entry = data.get("last_confirmed") or {}
        operation = entry.get("operation") or {}
        receipt = entry.get("receipt") or {}
        text = operation.get("text")
        if not isinstance(text, str) or not text:
            return None
        return {
            "direction": operation.get("direction"),
            "text": text,
            "payload_bytes": operation.get("payload_bytes"),
            "payload_sha256": operation.get("payload_sha256"),
            "operation_id": operation.get("operation_id"),
            "confirmed_at": entry.get("confirmed_at"),
            "destination_message_id": receipt.get("destination_message_id") if isinstance(receipt, dict) else None,
        }
    except Exception:
        return None


def _journal_worker_model(runtime, planner_url, worker_session,
                          planner_kind=None, planner_session=None,
                          worker_kind=None, worker_url=None):
    """Persisted operator Worker-model override for a binding, or None."""
    try:
        identity = _pair_journal_identity(planner_kind, planner_url, planner_session,
                                          worker_session, worker_kind, worker_url)
        data = _read_journal_dict(runtime, identity) or {}
        model = data.get("worker_model")
        return str(model) if model else None
    except Exception:
        return None


def _dedupe_slot_bindings(project):
    """Retire within-project duplicate configured bindings on load.

    Keeps the first slot (fixed order) for each planner/worker, moves
    later duplicates to archived history, and repoints the current
    pair at a configured slot. Returns True when anything changed.
    """
    seen_planners = set()
    seen_workers = set()
    changed = False
    pairs = project.get("pairs") or []
    ordered = sorted(pairs, key=lambda pair: [slot for slot, _n in PAIR_SLOTS].index(pair.get("slot"))
                     if pair.get("slot") in PAIR_SLOT_KEYS else len(PAIR_SLOTS))
    for pair in ordered:
        if not _pair_is_configured(pair):
            continue
        planner_key = normalize_planner_url(pair.get("planner_url") or "")
        worker_key = str(pair.get("worker_session") or "").strip()
        if planner_key in seen_planners or worker_key in seen_workers:
            entry = {"id": secrets.token_urlsafe(18), "slot": pair.get("slot"),
                     "name": pair.get("name"), "title": pair.get("title"),
                     "conversation_title": pair.get("conversation_title") or pair.get("title"),
                     "worker_title": pair.get("worker_title"),
                     "planner_url": pair["planner_url"], "worker_session": pair["worker_session"],
                     "archived_at": time.time(),
                     "reason": "duplicate pair binding removed on load"}
            history = [row for row in (project.get("archived_pairs") or []) if isinstance(row, dict)]
            existing = {(normalize_planner_url(row.get("planner_url") or ""),
                         str(row.get("worker_session") or "").strip()) for row in history}
            if (planner_key, worker_key) not in existing:
                history.append(entry)
                project["archived_pairs"] = history[-50:]
            pair.update({"planner_url": None, "worker_session": None, "title": None,
                         "conversation_title": None, "worker_title": None})
            changed = True
        else:
            seen_planners.add(planner_key)
            seen_workers.add(worker_key)
    if changed:
        active = _active_pair_for_project(project)
        project["active_pair_id"] = active.get("id")
    return changed


def _stored_project_gpt_id(project):
    detail = project.get("detail") if isinstance(project.get("detail"), dict) else {}
    chatgpt = detail.get("chatgpt_project") if isinstance(detail.get("chatgpt_project"), dict) else {}
    if chatgpt.get("id"):
        return str(chatgpt["id"]).lower()
    for pair in project.get("pairs") or []:
        if _pair_is_configured(pair):
            parsed = _planner_project(pair.get("planner_url"))
            if parsed:
                return parsed["id"].lower()
    return ""


def _consolidate_projects(projects, selected_id, runtime):
    """Merge duplicate entries that are the same project.

    Project identity for merging is the ChatGPT project (GPT) plus the
    folder name: live duplicate Bot entries (same GPT, same folder)
    become one project owning the fixed slots. The binding with the
    most recent journal activity becomes Development (the current
    pair); other configured bindings keep their slot when free or fill
    the remaining slots in order. Entries without a GPT binding, or a
    different folder, stay separate projects. Same-conversation
    duplicate files still collapse bindings into history via the
    archived merge below. Returns (projects, selected_id).
    """
    groups = {}
    order = []
    for project in projects:
        gpt_id = _stored_project_gpt_id(project)
        name_key = str(project.get("name") or "").strip().lower()
        key = (("gpt-name", gpt_id, name_key) if gpt_id and name_key
               and name_key != "untitled project"
               else ("project", project.get("id")))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(project)
    consolidated = []
    selected = selected_id
    for key in order:
        members = groups[key]
        if len(members) == 1:
            _dedupe_slot_bindings(members[0])
            consolidated.append(members[0])
            continue
        canonical = next((m for m in members if m.get("id") == selected_id), None)
        configured = []
        for member_index, member in enumerate(members):
            for pair in member.get("pairs") or []:
                if _pair_is_configured(pair):
                    configured.append({"member_index": member_index, "member": member,
                                       "pair": pair})
        def _activity(item):
            return _pair_journal_summary(
                runtime, item["pair"].get("planner_url"), item["pair"].get("worker_session"),
                item["pair"].get("planner_kind"), item["pair"].get("planner_session"),
                item["pair"].get("worker_kind"), item["pair"].get("worker_url"))
        winner = None
        if configured:
            winner = max(configured, key=lambda item: (
                _activity(item)["journal_entries"],
                _activity(item)["last_confirmed_at"],
                1 if item["member"].get("id") == selected_id else 0,
                item["member_index"]))
        if canonical is None:
            canonical = winner["member"] if winner else members[0]
        assigned = {}
        assigned_items = set()
        # Preserve non-Development slot assignments first (excluding winner).
        for item in configured:
            slot = item["pair"].get("slot")
            if item is winner or slot not in ("misc", "reviewer"):
                continue
            if slot not in assigned:
                assigned[slot] = item
                assigned_items.add(id(item))
        if winner is not None:
            assigned["development"] = winner
            assigned_items.add(id(winner))
        extras = []
        for item in configured:
            if id(item) in assigned_items:
                continue
            free_slot = next((slot for slot, _n in PAIR_SLOTS if slot not in assigned), None)
            if free_slot is None:
                extras.append(item)
            else:
                assigned[free_slot] = item
                assigned_items.add(id(item))
        # Unique Planner-per-worker invariant: a binding whose planner
        # URL or worker duplicates an already-assigned slot is retired
        # to history instead of becoming a second configured pair.
        seen_planners = set()
        seen_workers = set()
        for slot, _slot_name in PAIR_SLOTS:
            item = assigned.get(slot)
            if item is None:
                continue
            planner_key = normalize_planner_url(item["pair"].get("planner_url") or "")
            worker_key = str(item["pair"].get("worker_session") or "").strip()
            if planner_key in seen_planners or worker_key in seen_workers:
                extras.append(item)
                del assigned[slot]
            else:
                seen_planners.add(planner_key)
                seen_workers.add(worker_key)
        canonical_slots = {pair.get("slot"): pair for pair in canonical.get("pairs") or []}
        merged_slots = []
        for slot, slot_name in PAIR_SLOTS:
            base = canonical_slots.get(slot) or {}
            item = assigned.get(slot)
            source = item["pair"] if item else {}
            merged_slots.append({
                "id": str(base.get("id") or secrets.token_urlsafe(18)),
                "slot": slot, "name": slot_name,
                "title": source.get("title"),
                "conversation_title": source.get("conversation_title") or source.get("title"),
                "worker_title": source.get("worker_title"),
                "planner_url": source.get("planner_url"),
                "worker_session": source.get("worker_session")})
        custom_merged = {}
        custom_order = []
        for member in [canonical] + [m for m in members if m is not canonical]:
            for pair in member.get("pairs") or []:
                slot = str(pair.get("slot") or "").strip()
                if not slot or slot in PAIR_SLOT_KEYS:
                    continue
                if slot not in custom_merged:
                    custom_merged[slot] = pair
                    custom_order.append(slot)
                elif (not _pair_is_configured(custom_merged[slot])
                      and _pair_is_configured(pair)):
                    custom_merged[slot] = pair
        for slot in custom_order:
            pair = custom_merged[slot]
            name = str(pair.get("name") or slot).strip() or slot
            merged_slots.append(_pair_slot_entry(pair, slot, name))
        canonical["pairs"] = merged_slots
        active_slot = next((s for s in merged_slots if s.get("slot") == "development"
                            and _pair_is_configured(s)), None) or next(
            (s for s in merged_slots if _pair_is_configured(s)), merged_slots[0])
        canonical["active_pair_id"] = active_slot.get("id")
        if winner is not None:
            canonical["detail"] = winner["member"].get("detail") or canonical.get("detail")
        final_bindings = set()
        for s in merged_slots:
            if not _pair_is_configured(s):
                continue
            planner = _endpoint_descriptor(s, "planner")
            planner_key = (f"opencode:{planner['session']}" if planner["kind"] == "opencode"
                           else normalize_planner_url(planner["url"]))
            final_bindings.add((planner_key, str(s.get("worker_session") or "").strip()))
        merged_history = []
        seen = set()
        def _push_history(row):
            binding_key = (normalize_planner_url(row.get("planner_url") or ""),
                           str(row.get("worker_session") or "").strip())
            if binding_key in seen or binding_key in final_bindings:
                return
            seen.add(binding_key)
            merged_history.append(row)
        for member in members:
            for stale in member.get("archived_pairs") or []:
                if isinstance(stale, dict) and stale.get("planner_url") and stale.get("worker_session"):
                    _push_history({"id": str(stale.get("id") or secrets.token_urlsafe(18)),
                                   "slot": stale.get("slot"), "name": stale.get("name"),
                                   "title": stale.get("title"),
                                   "conversation_title": stale.get("conversation_title") or stale.get("title"),
                                   "worker_title": stale.get("worker_title"),
                                   "planner_url": stale["planner_url"],
                                   "worker_session": stale["worker_session"],
                                   "archived_at": stale.get("archived_at"),
                                   "reason": stale.get("reason") or "archived"})
        for item in extras:
            pair = item["pair"]
            _push_history({"id": str(pair.get("id") or secrets.token_urlsafe(18)),
                           "slot": pair.get("slot"), "name": pair.get("name"),
                           "title": pair.get("title"),
                           "conversation_title": pair.get("conversation_title") or pair.get("title"),
                           "worker_title": pair.get("worker_title"),
                           "planner_url": pair["planner_url"],
                           "worker_session": pair["worker_session"],
                           "archived_at": time.time(),
                           "reason": "consolidated duplicate project"})
        canonical["archived_pairs"] = merged_history[-50:]
        consolidated.append(canonical)
    return consolidated, selected


def _synthesize_project_detail(pair, stored=None):
    """Build the stored project detail from a pair record.

    The ChatGPT project side is a pure URL parse. The worker side comes
    from a previous identity lookup; without one the identity is
    incomplete rather than guessed.
    """
    stored = stored if isinstance(stored, dict) else {}
    chatgpt = _planner_project(pair.get("planner_url"))
    worker = stored.get("worker") if isinstance(stored.get("worker"), dict) else None
    if worker and worker.get("session_id") != (pair.get("worker_session") or "").strip():
        worker = None
    status = "verified"
    if not chatgpt or not worker or not worker.get("opencode_project_id"):
        status = "incomplete"
    if worker and worker.get("directory") and not os.path.isdir(worker["directory"]):
        status = "stale"
    stored_chatgpt = stored.get("chatgpt_project") if isinstance(stored.get("chatgpt_project"), dict) else None
    if stored_chatgpt and chatgpt and stored_chatgpt.get("id") != chatgpt.get("id"):
        status = "stale"
    return {"chatgpt_project": chatgpt, "worker": worker, "identity_status": status,
            "verified_at": stored.get("verified_at") if status != "verified" else time.time()}


def _coerce_project(entry):
    if not isinstance(entry, dict):
        raise ValueError("Project entries must be objects")
    # Tolerate a missing name on load (older/hand-edited files); saving
    # still requires one.
    name = str(entry.get("name") or "").strip() or "Untitled project"
    pairs = entry.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        raise ValueError("Project entries must be objects")
    if any(not isinstance(item, dict) for item in pairs):
        raise ValueError("Pair entries must be objects")
    slots, legacy_archived = _fixed_pair_slots(pairs)
    stored_detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else None
    history = []
    for stale in legacy_archived:
        try:
            old = _project_pair_entry(stale)
        except ValueError:
            continue
        history.append({"id": old["id"], "slot": stale.get("slot"),
                        "name": stale.get("name"), "title": stale.get("title"),
                        "conversation_title": old.get("title"),
                        "worker_title": old.get("worker_title"),
                        "planner_url": old["planner_url"], "worker_session": old["worker_session"],
                        "archived_at": None, "reason": "consolidated from multi-pair record"})
    for stale in entry.get("archived_pairs") or []:
        if isinstance(stale, dict) and stale.get("planner_url") and stale.get("worker_session"):
            history.append({"id": str(stale.get("id") or secrets.token_urlsafe(18)),
                            "slot": stale.get("slot"), "name": stale.get("name"),
                            "title": stale.get("title"),
                            "conversation_title": stale.get("conversation_title") or stale.get("title"),
                            "worker_title": stale.get("worker_title"),
                            "planner_url": stale["planner_url"],
                            "worker_session": stale["worker_session"],
                            "archived_at": stale.get("archived_at"), "reason": stale.get("reason") or "archived"})
    project = {"id": str(entry.get("id") or secrets.token_urlsafe(18)), "name": name,
               "auto_resume": bool(entry.get("auto_resume")),
               "pairs": slots, "archived_pairs": history[-50:],
               "detail": None}
    active = _active_pair_for_project({**entry, "pairs": slots})
    # active_pair_id may reference a slot id from the file; resolve it
    # against the normalized slots (ids are preserved when present).
    wanted = entry.get("active_pair_id") or entry.get("active_pair")
    by_id = next((s for s in slots if s.get("id") == wanted), None)
    by_slot = next((s for s in slots if s.get("slot") == entry.get("active_slot")), None)
    chosen = None
    for candidate in (by_id, by_slot, active):
        if candidate is not None and _pair_is_configured(candidate):
            chosen = candidate
            break
    if chosen is None:
        chosen = active
    project["active_pair_id"] = chosen.get("id")
    project["detail"] = _synthesize_project_detail(
        chosen if _pair_is_configured(chosen) else {}, stored_detail)
    return project


def _migrate_pairs_to_projects(saved):
    """Convert a schema-2 (or legacy flat) settings payload to schema-3 projects.

    Old pair IDs are preserved as project IDs so the selected reference
    survives migration; each pair becomes its project's single pair entry.
    Raises ValueError when nothing valid can be recovered.
    """
    raw_pairs = list(saved.get("pairs") or [])
    if not raw_pairs:
        raw_pairs = [{**validate_settings(saved), "name": DEFAULT_PROJECT_NAME}]
    projects = []
    for pair in raw_pairs:
        if not isinstance(pair, dict):
            raise ValueError("Pair entries must be objects")
        entry = _coerce_project({"id": pair.get("id"), "name": pair.get("name"),
                                 "auto_resume": pair.get("auto_resume"),
                                 "pairs": [pair]})
        projects.append(entry)
    selected = saved.get("selected_pair_id")
    if not any(project["id"] == selected for project in projects):
        selected = projects[0]["id"]
    return projects, selected


def _patch_extractor_source(text):
    # Duplicate tabs for one conversation accumulate after verify/open
    # cycles. Selection is shared with send_chatgpt.js: identity first, then
    # page health, exact saved URL, visibility; equally eligible tabs are
    # reported as ambiguous instead of picking an arbitrary one. A broken tab
    # is never eligible even when its URL matches exactly.
    dom_import = "from './chatgpt_dom.js';"
    if dom_import not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported module import format")
    text = text.replace(
        dom_import,
        dom_import + "\nimport { createPlannerTab, observePassiveHttp, selectPlannerTab } from './chatgpt_composer.mjs';",
        1)
    tab_anchor = """  let page = null;
  for (const ctx of browser.contexts()) {
    for (const p of ctx.pages()) {
      try {
        if (convId && exactConversationMatch(p.url(), convId)) page = p;
      } catch {}
    }
  }
"""
    tab_patch = """  const pageCandidates = [];
  for (const ctx of browser.contexts()) {
    for (const p of ctx.pages()) {
      try {
        if (convId && exactConversationMatch(p.url(), convId)) pageCandidates.push(p);
      } catch {}
    }
  }
  const selection = await selectPlannerTab(pageCandidates, TARGET_URL);
  let page = selection.page;
  if (!page && pageCandidates.length) {
    fail(selection.reason, { tab_selection: selection.probed });
    return;
  }
  const passiveHttp = [];
"""
    if tab_anchor not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported duplicate-tab selection format")
    text = text.replace(tab_anchor, tab_patch, 1)
    # Extraction never opens tabs on its own: the engine's tab lifecycle owns
    # opens (Start reset, then at most one open while running), so a failed
    # navigation can never accumulate a new tab every poll.
    flags_anchor = "const REFRESH_IF_IDLE_FLAG = process.argv.includes('--refresh-if-idle');"
    url_anchor = "process.env.BOT_CHATGPT_URL || ''"
    if url_anchor not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported default URL format")
    text = text.replace(
        url_anchor,
        "process.env.RELAYX_CHATGPT_URL || process.env.BOT_CHATGPT_URL || ''",
        1)
    if flags_anchor not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported flag list")
    text = text.replace(flags_anchor, flags_anchor + "\nconst NO_OPEN_FLAG = process.argv.includes('--no-open');", 1)
    open_anchor = """    if (!page) {
      const ctx = browser.contexts()[0] || (await browser.newContext());
      page = await ctx.newPage();
      await page.goto(TARGET_URL, { waitUntil: 'domcontentloaded', timeout: 45000 });
      openedNew = true;
    }"""
    open_patch = """    if (!page) {
      if (NO_OPEN_FLAG) {
        fail('No Planner tab for this conversation; not opening another during extraction', { tab_selection: [] });
        return;
      }
      const ctx = browser.contexts()[0] || (await browser.newContext());
      const created = await createPlannerTab({ browser, context: ctx, foreground: false });
      page = created.page;
      await page.goto(TARGET_URL, { waitUntil: 'domcontentloaded', timeout: 45000 });
      openedNew = true;
    }"""
    if open_anchor not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported tab-open format")
    text = text.replace(open_anchor, open_patch, 1)
    # Passive HTTP observation for THIS conversation only: listen to responses
    # and console errors the page itself produces (no request is generated).
    # Bounded to this CLI invocation: a 429 that happened before we attached is
    # not replayed, so absence is not evidence of health.
    ready_anchor = "    let readiness = await pageReadiness(page, convId);"
    passive_observer = "    passiveHttp.push(...observePassiveHttp(page, convId));\n"
    if ready_anchor not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported readiness entry point")
    text = text.replace(ready_anchor, passive_observer + ready_anchor, 1)
    diagnostics_anchor = "      opened_new_tab: openedNew,"
    if diagnostics_anchor not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported diagnostics format")
    text = text.replace(diagnostics_anchor,
                        diagnostics_anchor + "\n      passive_http: passiveHttp,", 1)
    text = text.replace("conversation_url: page.url(),", "conversation_url: page.url(),\n        conversation_id: convId,\n        latest_message_is_assistant: snap?.latest_message_is_assistant === true,")
    prompt_anchor = "        extracted_text: snap.text,"
    prompt_field = '''        extracted_text: snap.text,
        max_length: await page.evaluate(() => /reached the maximum length/i.test(document.body.innerText || '')),
        writing_blocks: await page.evaluate((messageId) => {
          const roots = [...document.querySelectorAll('[data-content-search-unit-key*="assistant"], [data-message-author-role="assistant"], [data-dil-message-id], [data-message-id]')];
          const root = roots.find((node) => {
            const ids = (node.getAttribute('data-chatgpt-search-message-ids') || '').split(/\\s+/);
            return ids.includes(messageId) || node.getAttribute('data-dil-message-id') === messageId
              || node.getAttribute('data-message-id') === messageId;
          });
          if (!root) return [];
          return [...root.querySelectorAll('[data-client-defined-widget="writing_block"]')].map((widget) => {
            const surface = widget.querySelector('[data-markdown-copy-text]');
            return surface?.getAttribute('data-markdown-copy-text') || '';
          }).filter((value) => value.trim());
        }, snap.message_identifier),'''
    if prompt_anchor not in text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported success-output format")
    return text.replace(prompt_anchor, prompt_field, 1)


def _patch_cdp_port_source(text):
    """Point the pinned extractor at RelayX's dedicated CDP port (9223).

    RelayX always uses its own dedicated automation browser; Agent's
    automation Chrome occupies 9222, so the two must never share a port.
    """
    patched = text.replace("9222", "9223")
    if patched == text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported CDP port format")
    return patched


def _patch_profile_source(text):
    """Point the pinned extractor at RelayX's own browser profile.

    The pinned adapter predates the split from Agent and still names the
    shared ``.agent-relay`` directory, which reads as if the profile belonged
    to Agent. RelayX's profile lives in ``.terminalbot``; ownership
    verification compares this path against the CDP browser's
    ``--user-data-dir``, so the extractor and LaunchAgent must agree.
    """
    patched = text.replace(".agent-relay", ".terminalbot")
    if patched == text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported profile path format")
    return patched


def _patch_cdp_defaults_source(text):
    """Avoid unsupported browser-context defaults on Chrome's CDP endpoint."""
    patched = text.replace(
        "chromium.connectOverCDP('http://localhost:9223/json/version')",
        "chromium.connectOverCDP('http://localhost:9223/json/version', { noDefaults: true })",
    ).replace(
        "chromium.connectOverCDP('http://127.0.0.1:9223')",
        "chromium.connectOverCDP('http://127.0.0.1:9223', { noDefaults: true })",
    )
    if patched == text:
        raise RuntimeError("pinned ChatGPT extractor has unsupported CDP connection format")
    return patched


def _patch_chatgpt_dom_source(text):
    """Accept node-level assistant identity and never double-count user turns.

    Current ChatGPT can render the newest assistant turn without a descendant
    identity element, putting ``data-chatgpt-search-message-ids`` on the turn
    container instead. grabSnapshot's identity() already reads that attribute,
    but its candidate filter only searched descendants and therefore dropped
    the newest reply, leaving the relay on an older watermark.

    The same drift can leave a legacy user wrapper and its current bubble both
    matching the user selectors. They are ONE message: only the innermost
    element is counted, so transcript ordering and latest-user detection do
    not see a phantom duplicate.
    """
    anchor = ("Boolean(node.querySelector('[data-chatgpt-selection-message-id], "
              "[data-chatgpt-search-message-ids]'))")
    replacement = ("(Boolean(node.querySelector('[data-chatgpt-selection-message-id], "
                   "[data-chatgpt-search-message-ids]'))"
                   " || node.hasAttribute('data-chatgpt-selection-message-id')"
                   " || node.hasAttribute('data-chatgpt-search-message-ids'))")
    if anchor not in text:
        raise RuntimeError("pinned ChatGPT DOM snapshot has an unsupported assistant identity format")
    text = text.replace(anchor, replacement, 1)
    user_anchor = ("  const users = Array.from(document.querySelectorAll("
                   "'[data-user-message-bubble], [data-message-author-role=\"user\"]'));")
    user_patch = ("  const userMatches = Array.from(document.querySelectorAll("
                  "'[data-user-message-bubble], [data-message-author-role=\"user\"]'));\n"
                  "  // Nested wrappers are ONE message: keep the innermost element.\n"
                  "  const users = userMatches.filter((node) => !userMatches.some("
                  "(other) => other !== node && node.contains(other)));")
    if user_anchor not in text:
        raise RuntimeError("pinned ChatGPT DOM snapshot has an unsupported user-message format")
    return text.replace(user_anchor, user_patch, 1)


def _prepare_runtime(runtime):
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    adapter_dir = runtime / "adapters"
    adapter_dir.mkdir(exist_ok=True, mode=0o700)
    expected = CHECKSUM.read_text().split()[0]
    if hashlib.sha256(ARCHIVE.read_bytes()).hexdigest() != expected:
        raise RuntimeError("pinned extraction adapter archive checksum mismatch")
    wanted = {"relay-beacon-cli/extract_chatgpt.js", "relay-beacon-cli/chatgpt_dom.js", "relay-beacon-cli/chatgpt_tab_state.js"}
    with tarfile.open(ARCHIVE, "r:gz") as archive:
        for member in archive.getmembers():
            if member.name not in wanted: continue
            if not member.isfile(): raise RuntimeError("unsafe adapter archive member")
            target = adapter_dir / Path(member.name).name
            source = archive.extractfile(member)
            text = source.read().decode("utf8")
            if target.name == "extract_chatgpt.js":
                text = _patch_extractor_source(text)
                text = _patch_cdp_port_source(text)
                text = _patch_profile_source(text)
                text = _patch_cdp_defaults_source(text)
            elif target.name == "chatgpt_dom.js":
                text = _patch_chatgpt_dom_source(text)
            target.write_text(text, encoding="utf8")
    shutil.copy2(ROOT / "send_chatgpt.js", adapter_dir / "send_chatgpt.js")
    shutil.copy2(ROOT / "chatgpt_composer.mjs", adapter_dir / "chatgpt_composer.mjs")
    shutil.copy2(ROOT / "planner_tabs.mjs", adapter_dir / "planner_tabs.mjs")
    package = runtime / "package.json"
    if not package.exists():
        package.write_text(json.dumps({"private": True, "type": "module", "dependencies": {"playwright": "1.65.1"}}, indent=2) + "\n")
        os.chmod(package, 0o600)
    if not (runtime / "node_modules/playwright").exists():
        result = subprocess.run(["npm", "install", "--omit=dev", "--no-audit", "--no-fund"],
                                cwd=runtime, capture_output=True, text=True, timeout=300)
        if result.returncode:
            raise RuntimeError("RelayX adapter dependency installation failed: " + (result.stderr or result.stdout)[-1200:])
    return adapter_dir


def _delivery_texts(pending, unresolved, phase):
    """Extraction/delivery summaries shared by selected and per-engine status."""
    if unresolved:
        extraction = "Delivery unresolved — held"
    elif pending and pending.get("direction") == "worker_to_planner" and pending.get("stage") in (
            "waiting_for_planner_ready", "planner_ready_timeout", "planner_readiness_error"):
        extraction = "Worker report queued; Planner delivery was not attempted"
    elif pending and pending.get("direction") == "planner_to_worker":
        extraction = "Planner message extracted"
    elif pending and pending.get("direction") == "worker_to_planner":
        extraction = "Worker response extracted"
    elif pending and pending.get("direction") == "terminalbot_to_planner":
        extraction = "Requesting a Worker prompt from Planner"
    elif phase == "worker_prompt_unavailable":
        extraction = "Worker prompt not available"
    elif phase == "waiting_for_worker":
        extraction = "Waiting for Worker completion"
    elif phase == "waiting_for_planner_completion":
        extraction = "Planner response is still generating"
    elif phase == "waiting_for_planner":
        extraction = "Waiting for a new completed Planner message"
    elif phase == "planner_timeout":
        extraction = "Planner response window expired"
    else:
        extraction = "Idle"
    if unresolved:
        delivery = unresolved.get("stage") or "Delivery unresolved — held"
    elif pending:
        delivery = pending.get("stage") or "No pending delivery"
    elif phase == "worker_prompt_unavailable":
        delivery = "Worker prompt not available"
    elif phase == "planner_timeout":
        delivery = "Planner response timed out"
    else:
        delivery = "No pending delivery"
    return extraction, delivery


class App:
    def __init__(self, runtime=None, runner=None, adapters=None, dev_root=None,
                 defer_auto_resume=False):
        self.runtime = resolve_runtime_path(runtime)
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._sweep_stale_journal_temps()
        self._staged_import_result = None
        try:
            # A staged database import/repair applies here, before any store
            # connection opens; invalid stages fail closed (see relayx_store).
            self._staged_import_result = apply_staged_import(self.runtime)
        except Exception as exc:
            self._staged_import_result = {"applied": False, "kind": None,
                                          "rejected": str(exc), "backup": None}
        try:
            self.store = RelayxStore(self.runtime)
        except Exception:
            self.store = None
        self.settings_store_degraded = False
        self.settings_store_error = None
        self.settings_path = self.runtime / "settings.json"
        self.dev_root = Path(dev_root).expanduser() if dev_root else DEFAULT_DEV_ROOT
        self.lock = threading.RLock()
        self._model_test_lock = threading.Lock()
        self._database_import_lock = threading.Lock()
        self._job_queue_lock = threading.Lock()
        self.progress_path = ROOT / "docs" / "progress.yaml"
        self._worker_models_lock = threading.Lock()
        self.operation_busy = False
        self._shutting_down = False
        # Pair-keyed engine registry: every configured slot (pair) of a
        # project owns its own engine, so several slots of one project can
        # run at once (each with its own lock file) alongside other
        # projects. self.relay always mirrors the selected project's
        # active-pair engine; _engine_for(project_id) resolves that same
        # active pair for legacy single-pair call sites. Status keeps a
        # legacy per-project summary (active pair) under "engines" and
        # adds the full per-pair map under "pair_engines".
        self.engines = {}
        # MP-02B: per-project operation state. operation_busy is retained
        # for structural guards; lifecycle concurrency is tracked per
        # project so one project's operation never blocks another's, and
        # per pair (_busy_pairs) so two slots of one project can be
        # started/stopped in parallel too.
        self._busy_projects = set()
        self._busy_pairs = set()
        self._project_errors = {}
        self._pair_errors = {}
        # Fallback identity for transport snapshots when the adapters object
        # cannot produce one (t2b unavailable representation).
        self._transport_boot_id = secrets.token_hex(16)
        self._transport_seq = 0
        # Process-level runtime ownership (the legacy automation.lock file).
        # Held while any engine runs or an admission is in flight; released
        # only when every engine is quiesced, so a competing process can
        # never overlap this one on the same runtime. Admissions are tracked
        # per pair (key = pair_id) so one slot's admission never blocks
        # another slot's or project's.
        self._host_lock_fd = None
        self._host_admissions = set()
        self.csrf = secrets.token_urlsafe(32)
        self._live_event_subscribers = []
        self._live_subscribers_lock = threading.Lock()
        self.last_error = None
        self.master_worker_session = "ses_e34da61ecffe4PcKzQQtuYp64P"
        self._proc_runner = runner
        self.adapter_dir = _prepare_runtime(self.runtime) if adapters is None else self.runtime / "adapters"
        self.adapters = adapters or LiveAdapters(self.adapter_dir, runner=self._proc_runner)
        self.projects = []
        self.selected_project_id = None
        self.model_allowlist = []
        self.model_fallback_enabled = False
        self.model_test_session = ""
        self.history_retention_days = None
        # Global Planner interaction mode: background submission never brings
        # Chrome forward. Off by default for existing installations.
        self.background_submission = False
        # Background submission method: 'enter' (default) or 'dom-click'
        # (experimental, only meaningful when background submission is on).
        self.background_method = "dom-click"
        # Engine timing applied when a pair engine is next built. Running
        # engines keep the timing they were built with.
        self.runtime_tuning = _validate_runtime_tuning(None)
        self.transport_queue_tuning = _validate_transport_queue_tuning(None)
        self.transport_queue_default = None
        self.engine_behavior = _validate_engine_behavior(None)
        self.engine_behavior_default = None
        self.engine_behavior_backups = []
        settings_existed = self.settings_path.exists() or (
            getattr(self, "store", None) is not None and self.store.get_settings() is not None)
        try:
            saved = None
            if getattr(self, "store", None) is not None:
                # The SQLite row is authoritative. The settings.json mirror
                # is a derived export written after each DB commit; it is
                # consulted only when there is no DB row, or when it is
                # newer AND diverges (a mirror-ahead capture from a failed
                # DB write, or an external edit) — in that case it wins
                # once and is healed back into the DB immediately.
                saved = self.store.get_settings()
                if saved is not None:
                    try:
                        file_mtime = self.settings_path.stat().st_mtime
                    except OSError:
                        file_mtime = None
                    row_at = self.store.settings_updated_at()
                    if file_mtime is not None and row_at is not None and file_mtime > row_at:
                        try:
                            file_saved = json.loads(
                                self.settings_path.read_text(encoding="utf8"))
                        except (OSError, ValueError):
                            file_saved = None
                        if isinstance(file_saved, dict) and file_saved != saved:
                            saved = file_saved
                            try:
                                self.store.put_settings(saved)
                                self.settings_store_degraded = False
                                self.settings_store_error = None
                            except Exception as exc:
                                self.settings_store_degraded = True
                                self.settings_store_error = str(exc)
            if saved is None:
                saved = json.loads(self.settings_path.read_text(encoding="utf8"))
            if isinstance(saved, dict):
                if saved.get("master_worker_session"):
                    self.master_worker_session = str(saved.get("master_worker_session")).strip()
                self.model_allowlist = [str(item).strip() for item in (saved.get("model_allowlist") or []) if str(item).strip()]
                self.model_fallback_enabled = bool(saved.get("model_fallback_enabled"))
                self.model_test_session = str(saved.get("model_test_session") or "").strip()
                retention = saved.get("history_retention_days")
                self.history_retention_days = int(retention) if retention not in (None, "") else None
                self.background_submission = bool(saved.get("background_submission"))
                method = str(saved.get("background_method") or "dom-click")
                self.background_method = method if method in ("enter", "dom-click") else "dom-click"
                try:
                    self.runtime_tuning = _validate_runtime_tuning(saved.get("runtime_tuning"))
                except ValueError:
                    self.runtime_tuning = _validate_runtime_tuning(None)
                try:
                    self.transport_queue_tuning = _validate_transport_queue_tuning(saved.get("transport_queue_tuning"))
                except ValueError:
                    self.transport_queue_tuning = _validate_transport_queue_tuning(None)
                try:
                    self.engine_behavior = _validate_engine_behavior(saved.get("engine_behavior"))
                except ValueError:
                    self.engine_behavior = _validate_engine_behavior(None)
                self.engine_behavior_backups = _valid_engine_behavior_backups(saved.get("engine_behavior_backups"))
                self.transport_queue_default = _valid_runtime_default(
                    saved.get("transport_queue_default"), "transport_queue_tuning",
                    _validate_transport_queue_tuning)
                self.engine_behavior_default = _valid_runtime_default(
                    saved.get("engine_behavior_default"), "engine_behavior",
                    _validate_engine_behavior)
                if isinstance(saved.get("projects"), list) and saved.get("projects"):
                    projects = [_coerce_project(entry) for entry in saved["projects"]]
                    selected = saved.get("selected_project_id")
                    selected = (selected if any(p["id"] == selected for p in projects)
                                else projects[0]["id"])
                    projects, selected = _consolidate_projects(projects, selected, self.runtime)
                    self.selected_project_id = selected
                    self.projects = projects
                    needs_write = saved.get("schema") != 6 or len(projects) != len(saved.get("projects") or [])
                    if not needs_write:
                        for raw_project in saved.get("projects") or []:
                            raw_pairs = raw_project.get("pairs") if isinstance(raw_project, dict) else None
                            if not (isinstance(raw_pairs, list) and len(raw_pairs) >= 3
                                    and all(isinstance(item, dict) and isinstance(item.get("slot"), str)
                                            and bool(item.get("slot").strip())
                                            for item in raw_pairs)
                                    and PAIR_SLOT_KEYS.issubset(
                                        {item.get("slot").strip() for item in raw_pairs})):
                                needs_write = True
                                break
                    for project in self.projects:
                        if self._ensure_real_name(project):
                            needs_write = True
                    if needs_write:
                        self._write_projects(self.projects, self.selected_project_id,
                                             self.master_worker_session, self.model_allowlist,
                                             self.history_retention_days)
                else:
                    projects, selected = _migrate_pairs_to_projects(saved)
                    projects, selected = _consolidate_projects(projects, selected, self.runtime)
                    self.projects, self.selected_project_id = projects, selected
                    self._write_projects(self.projects, self.selected_project_id, self.master_worker_session,
                                         self.model_allowlist, self.history_retention_days)
                self.settings = validate_settings(self._selected_pair())
        except FileNotFoundError: pass
        except (ValueError, TypeError, OSError): self.last_error = "Saved settings are invalid; review both connection fields"
        if not hasattr(self, "settings"):
            self.settings = dict(DEFAULTS)
            default_project = _coerce_project(
                {"id": secrets.token_urlsafe(18), "name": DEFAULT_PROJECT_NAME,
                 "auto_resume": False, "pairs": [{**self.settings}]})
            self._ensure_real_name(default_project)
            self.projects = [default_project]
            self.selected_project_id = self.projects[0]["id"]
            # A load failure must never clobber the operator's saved profiles:
            # run from defaults in memory and leave the existing file as evidence.
            if not settings_existed:
                self._write_projects(self.projects, self.selected_project_id, self.master_worker_session,
                                     self.model_allowlist, self.history_retention_days)
        self.adapters.background_submit = self.background_submission
        self.adapters.background_method = self.background_method
        self._apply_transport_queue_tuning()
        self._apply_engine_behavior()
        self.relay = self._make_relay()
        self._restore_pending_runs()
        self._deferred_auto_resume_thread = None
        if defer_auto_resume:
            # main() binds the HTTP server first and starts auto-resume
            # in the background, so a slow/wedged pair admission (planner
            # tab verifies through the shared browser queue) can no
            # longer delay the dashboard becoming reachable.
            self._auto_resume_deferred = True
        else:
            self._auto_resume_deferred = False
            self._maybe_auto_resume()

    def start_deferred_auto_resume(self):
        """Run the startup auto-resume pass on a background thread."""
        thread = getattr(self, "_deferred_auto_resume_thread", None)
        if thread is not None and thread.is_alive():
            return False
        thread = threading.Thread(target=self._maybe_auto_resume,
                                  name="relayx-auto-resume", daemon=True)
        self._deferred_auto_resume_thread = thread
        thread.start()
        return True

    def _register_master_token(self, token, project_id):
        """Register a per-delegation Master token scoped to one project.

        FH-CLOSE-02: the escalating engine registers its delegation issue
        id against its own project_id when a Master delegation launches.
        Dashboard calls carrying X-RelayX-Master-Token must pin that
        exact project or are rejected (403) before any mutation. Calls
        without the header are Owner calls and keep the existing explicit
        project_id requirement from App.mutate.
        """
        if not token or not project_id:
            return
        tokens = getattr(self, "_master_tokens", None)
        if tokens is None:
            tokens = self._master_tokens = {}
        with self.lock:
            tokens[token] = (project_id, time.time() + 1800)

    def _validate_master_token(self, token, project_id):
        tokens = getattr(self, "_master_tokens", {}) or {}
        with self.lock:
            entry = tokens.get(token)
            if entry and entry[1] <= time.time():
                tokens.pop(token, None)
                entry = None
            return bool(entry and project_id and entry[0] == project_id)

    def _restore_pending_runs(self):
        """Restart loops for journal-preserved, never-submitted reports.

        Every configured slot is checked independently: a queued report
        preserved by one pair (active or standby) restarts only that
        pair's loop, exactly once, under that pair's own lock file.
        """
        for project in list(self.projects):
            for pair in list(project.get("pairs") or []):
                if not _pair_is_configured(pair):
                    continue
                try:
                    relay = self._engine_for(project["id"], pair_id=pair.get("id"))
                except Exception:
                    continue
                if getattr(relay, "_restored_pending", None):
                    try:
                        relay.restore_pending_run()
                    except Exception as exc:
                        self.last_error = f"Pending report restore failed; staying paused: {exc}"

    def _maybe_auto_resume(self):
        """Resume automation after a dashboard restart, but only with the
        operator's opt-in AND a verified clean boundary.

        Opt-in is per slot: a pair's own auto_resume flag when set, else
        the project's flag for its active pair. An explicit pair opt-out
        (flag False) wins over a "running" journal intent, so the slot
        stays down after restart; with no explicit pair flag, a pair
        whose intent was "running" resumes as before (it never received
        a Stop/Pause). Each configured pair is evaluated independently:
        one pair's doubt never blocks another pair's resume, and slots
        of one project resume in parallel. Any doubt leaves that relay
        paused and records a warning; nothing is re-sent or retried.
        Stop/Pause remain the operator's escape hatch and reset that
        pair's opt-in."""
        for project in list(self.projects):
            active_pair = self._active_pair(project)
            for pair in list(project.get("pairs") or []):
                if not _pair_is_configured(pair):
                    continue
                pair_key = pair.get("id") or project["id"]
                is_active = pair.get("id") == active_pair.get("id")
                pair_optin = pair.get("auto_resume")
                opted_in = bool(pair_optin) if pair_optin is not None else bool(
                    project.get("auto_resume") and is_active)
                relay = None
                try:
                    relay = self._engine_for(project["id"], pair_id=pair_key)
                except Exception as exc:
                    if opted_in:
                        self.last_error = f"Auto-resume skipped; staying paused: pair engine unavailable ({exc})"
                    continue
                if relay.running:
                    continue
                try:
                    journal = relay._read_pair_journal()
                except Exception as exc:
                    if opted_in:
                        relay._event("auto_resume", f"Auto-resume skipped; staying paused: pair journal unreadable ({exc})", "warning")
                    continue
                intent = (journal.get("operator_intent") or {}).get("value")
                if intent in ("paused", "stopped"):
                    # Operator intent is authoritative across restarts: a
                    # requested/completed Pause or a Stop is never undone by
                    # auto-resume, even with opt-in.
                    continue
                if pair_optin is False:
                    # Explicit slot opt-out wins over a running intent:
                    # the operator turned this slot's auto-resume off, so
                    # it stays down after restart until manually started.
                    continue
                if not opted_in and intent != "running":
                    continue
                if bool(journal.get("emergency_stopped")) or relay.emergency_stopped:
                    relay._event("auto_resume", "Auto-resume skipped; staying paused: an Emergency Stop hold is in place", "warning")
                    continue
                if relay._unsafe_operation() or relay.state.get("pending") or relay.state.get("unresolved"):
                    relay._event("auto_resume",
                                 "Auto-resume skipped; staying paused: an operation or delivery is unreconciled",
                                 "warning")
                    continue
                try:
                    self._host_begin_admission(pair_key)
                    try:
                        relay.start(shared_planner=self._planner_shared_with_other_pair(project["id"], pair_key),
                                    restore=True)
                    finally:
                        self._host_end_admission(pair_key)
                except Exception as exc:
                    relay._event("auto_resume", f"Auto-resume could not start automation; staying paused: {exc}", "error")
                    continue
                relay._event("auto_resume", "Auto-resume: automation restarted on dashboard startup (boundary verified clean)")

    def _selected_project(self):
        return next(p for p in self.projects if p.get("id") == self.selected_project_id)

    def _active_pair(self, project):
        return _active_pair_for_project(project)

    def _pair_for(self, project, pair_id=None, slot=None):
        pairs = (project or {}).get("pairs") or []
        if pair_id:
            return next((pair for pair in pairs if pair.get("id") == pair_id), None)
        if slot:
            wanted = str(slot).strip().lower()
            return next((pair for pair in pairs if str(pair.get("slot") or "").lower() == wanted), None)
        return None

    def _first_unconfigured_pair(self, project):
        pairs = (project or {}).get("pairs") or []
        for wanted in ("misc", "reviewer", "development"):
            pair = next((p for p in pairs if p.get("slot") == wanted), None)
            if pair is not None and not _pair_is_configured(pair):
                return pair
        return None

    @staticmethod
    def _planner_conversation_key(url):
        match = re.search(r"/c/([^/?#]+)", str(url or ""))
        return match.group(1).lower() if match else None

    def _planner_shared_with_other_pair(self, project_id, pair_id):
        """True when another configured slot uses this Planner conversation.

        Tabs cannot be attributed to a slot, so Start tab cleanup must not
        close a conversation another slot may be driving.
        """
        target = None
        for project in self.projects:
            for pair in project.get("pairs") or []:
                if project.get("id") == project_id and pair.get("id") == pair_id:
                    target = pair
        key = self._planner_conversation_key((target or {}).get("planner_url"))
        if not key:
            return False
        for project in self.projects:
            for pair in project.get("pairs") or []:
                if project.get("id") == project_id and pair.get("id") == pair_id:
                    continue
                if (_pair_is_configured(pair)
                        and self._planner_conversation_key(pair.get("planner_url")) == key):
                    return True
        return False

    def _find_project_for_new_pair(self, typed_name, settings):
        """Existing project a no-id save should add a pair to, if any.

        Same folder name plus the same GPT (when the URL carries one)
        means the project already exists; the save configures its first
        free fixed slot instead of creating a duplicate project.
        """
        new_gpt = _planner_project(settings["planner_url"]) or {}
        wanted_name = str(typed_name or "").strip().lower()
        for project in self.projects:
            if str(project.get("name") or "").strip().lower() != wanted_name:
                continue
            if not new_gpt:
                return project
            if self._project_gpt_id(project) == str(new_gpt.get("id") or "").lower():
                return project
        return None

    def _selected_pair(self):
        pair = self._active_pair(self._selected_project())
        if not _pair_is_configured(pair):
            raise ValueError("Selected project has no configured current pair")
        return pair

    def _apply_engine_behavior(self):
        behavior = _validate_engine_behavior(getattr(self, "engine_behavior", None))
        self.engine_behavior = behavior
        for engine in (getattr(self, "engines", {}) or {}).values():
            try:
                engine.engine_behavior = dict(behavior)
                engine.worker_wait_timeout = behavior["worker_wait_timeout_seconds"]
                engine.planner_stall_timeout = behavior["planner_stall_timeout_seconds"]
            except Exception:
                pass

    def _apply_transport_queue_tuning(self):
        transport = getattr(getattr(self, "adapters", None), "_transport", None)
        configure = getattr(transport, "configure", None)
        if callable(configure):
            try:
                configure(**dict(getattr(self, "transport_queue_tuning", None)
                                 or _validate_transport_queue_tuning(None)))
            except Exception:
                pass

    def _write_projects(self, projects, selected_id, master_worker_session=None, model_allowlist=None, history_retention_days=None, background_submission=None, background_method=None):
        selected = next(p for p in projects if p["id"] == selected_id)
        pair = _active_pair_for_project(selected)
        if master_worker_session is None:
            master_worker_session = getattr(self, "master_worker_session", None)
        if model_allowlist is None:
            model_allowlist = getattr(self, "model_allowlist", [])
        if history_retention_days is None:
            history_retention_days = getattr(self, "history_retention_days", None)
        if background_submission is None:
            background_submission = getattr(self, "background_submission", False)
        if background_method is None:
            background_method = getattr(self, "background_method", "enter")
        runtime_tuning = getattr(self, "runtime_tuning", None) or _validate_runtime_tuning(None)
        transport_queue_tuning = (getattr(self, "transport_queue_tuning", None)
                                  or _validate_transport_queue_tuning(None))
        engine_behavior = (getattr(self, "engine_behavior", None)
                           or _validate_engine_behavior(None))
        engine_behavior_backups = getattr(self, "engine_behavior_backups", []) or []
        transport_queue_default = getattr(self, "transport_queue_default", None)
        engine_behavior_default = getattr(self, "engine_behavior_default", None)
        payload = {"schema": 6, "projects": projects, "selected_project_id": selected_id,
                   "planner_url": pair.get("planner_url"), "worker_session": pair.get("worker_session"),
                   "master_worker_session": master_worker_session,
                   "model_allowlist": model_allowlist,
                   "model_fallback_enabled": bool(getattr(self, "model_fallback_enabled", False)),
                   "model_test_session": str(getattr(self, "model_test_session", "") or ""),
                   "history_retention_days": history_retention_days,
                   "background_submission": bool(background_submission),
                   "background_method": background_method,
                   "runtime_tuning": dict(runtime_tuning),
                   "transport_queue_tuning": dict(transport_queue_tuning),
                   "engine_behavior": dict(engine_behavior),
                   "engine_behavior_backups": engine_behavior_backups,
                   "transport_queue_default": (dict(transport_queue_default)
                                                if isinstance(transport_queue_default, dict) else None),
                   "engine_behavior_default": (dict(engine_behavior_default)
                                                if isinstance(engine_behavior_default, dict) else None)}
        store = getattr(self, "store", None)
        db_ok = False
        if store is not None:
            try:
                store.put_settings(payload)
                db_ok = True
                self.settings_store_degraded = False
                self.settings_store_error = None
            except Exception as exc:
                self.settings_store_degraded = True
                self.settings_store_error = str(exc)
        # settings.json is a derived mirror written after the DB commit.
        # When the DB is unavailable/failed it instead acts as fallback
        # capture; the next load heals the DB from a newer diverging
        # mirror (see the App load path).
        try:
            fd, temporary = tempfile.mkstemp(prefix=".settings-", dir=self.runtime)
            try:
                with os.fdopen(fd, "w", encoding="utf8") as stream:
                    json.dump(payload, stream, indent=2); stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
                os.chmod(temporary, 0o600); os.replace(temporary, self.settings_path)
            finally:
                try: os.unlink(temporary)
                except FileNotFoundError: pass
        except Exception as exc:
            if db_ok:
                self.settings_store_error = f"settings mirror write failed: {exc}"
            else:
                raise

    def _make_relay(self):
        # All engines are built through the pair registry so every relay
        # carries its own slot's lock file and is reachable by pair id.
        # The mirror relay is the selected project's active pair.
        return self._engine_for(self.selected_project_id, rebuild=True)

    def _project_lock_path(self, project_id):
        return self.runtime / f"automation-{project_id}.lock"

    def _pair_lock_path(self, project_id, pair_id=None):
        # One flock file per configured slot: two slots of the same
        # project (or a slot and another project) must never contend on
        # one lock file, because flock is per file, not per process.
        if pair_id:
            return self.runtime / f"automation-{pair_id}.lock"
        return self._project_lock_path(project_id)

    def _engine_for(self, project_id, rebuild=False, pair_id=None):
        """Locked get-or-create of a project's engine (active pair).

        Legacy single-pair entry point: resolves the project's active
        pair (or the explicitly named pair) and delegates to
        _engine_for_pair, so existing call sites keep working while
        slots run independently underneath.
        """
        return self._engine_for_pair(project_id, pair_id=pair_id, rebuild=rebuild)

    def _engine_for_pair(self, project_id, pair_id=None, rebuild=False):
        """Locked get-or-create of one slot's engine.

        Creation only reads local journal/ledger files — no provider I/O —
        so holding App.lock here is safe. Revalidates the pair before
        registering; refuses to rebuild a running engine (use swap).
        """
        with self.lock:
            project = next((p for p in self.projects if p.get("id") == project_id), None)
            if project is None:
                raise ValueError("Unknown project")
            if pair_id:
                pair = self._pair_for(project, pair_id=pair_id)
                if pair is None:
                    raise ValueError("Unknown pair for this project")
            else:
                pair = self._active_pair(project)
            if not _pair_is_configured(pair):
                raise ValueError("Pair slot is not configured")
            settings = validate_settings(pair)
            key = pair.get("id") or project_id
            engine = self.engines.get(key)
            candidate_planner = (settings["planner_session"] if settings["planner_kind"] == "opencode"
                                 else settings["planner_url"])
            candidate_worker = (settings["worker_session"] if settings["worker_kind"] == "opencode"
                                else settings["worker_url"])
            if engine is None and not pair_id and project_id in self.engines:
                # Adoption fallback: a manually injected legacy
                # project-keyed engine (tests/tools) with a matching
                # binding is re-keyed to its pair instead of replaced.
                legacy = self.engines.get(project_id)
                legacy_planner = (getattr(legacy, "planner_session", None)
                                  if getattr(legacy, "planner_kind", "chatgpt") == "opencode"
                                  else getattr(legacy, "planner_url", None))
                legacy_worker = (getattr(legacy, "worker_session", None)
                                 if getattr(legacy, "worker_kind", "opencode") == "opencode"
                                 else getattr(legacy, "worker_url", None))
                if ((legacy_planner, legacy_worker) == (candidate_planner, candidate_worker)):
                    engine = legacy
                    self.engines[key] = engine
                    del self.engines[project_id]
            engine_planner = (getattr(engine, "planner_session", None)
                              if getattr(engine, "planner_kind", "chatgpt") == "opencode"
                              else getattr(engine, "planner_url", None)) if engine is not None else None
            engine_worker = (getattr(engine, "worker_session", None)
                             if getattr(engine, "worker_kind", "opencode") == "opencode"
                             else getattr(engine, "worker_url", None)) if engine is not None else None
            if (engine is not None and not rebuild
                    and (engine_planner, engine_worker)
                    == (candidate_planner, candidate_worker)):
                engine.project_id = project_id
                engine.pair_id = key
                engine.slot = pair.get("slot")
                behavior = _validate_engine_behavior(getattr(self, "engine_behavior", None))
                engine.engine_behavior = dict(behavior)
                engine.worker_wait_timeout = behavior["worker_wait_timeout_seconds"]
                engine.planner_stall_timeout = behavior["planner_stall_timeout_seconds"]
                self._attach_live_events(engine)
                return engine
            if rebuild and engine is not None and key in self._host_admissions:
                raise ValueError("Admission in progress for this pair; retry")
            if engine is not None and engine.running:
                raise ValueError("Pair engine is running; replace the binding instead of rebuilding")
            engine = RelayRunner(self.runtime, settings["planner_url"], settings["worker_session"],
                                 self.adapters, on_event=self._record_event,
                                 master_worker_session=self.master_worker_session,
                                 approved_worker_models=self.model_allowlist,
                                 model_fallback_enabled=self.model_fallback_enabled,
                                 lock_path=self._pair_lock_path(project_id, key),
                                 project_id=project_id,
                                 master_token_hook=self._register_master_token,
                                 pair_id=key, slot=pair.get("slot"),
                                 planner_kind=settings["planner_kind"],
                                 planner_session=settings["planner_session"],
                                  worker_kind=settings["worker_kind"],
                                  worker_url=settings["worker_url"],
                                  model_test_callback=self.test_worker_model,
                                  engine_behavior=dict(_validate_engine_behavior(
                                       getattr(self, "engine_behavior", None))),
                                   **dict(self.runtime_tuning))
            self.engines[key] = engine
            self._attach_live_events(engine)
            return engine

    def _host_lock_path(self):
        return self.runtime / "automation.lock"

    def _host_begin_admission(self, admission_key):
        """Claim process-level runtime ownership for an execution admission.

        Short critical section (non-blocking flock only): safe under
        App.lock. Raises if another RelayX process owns the runtime,
        including a legacy single-pair process holding the same file.
        Admissions are tracked per pair key so concurrent slots/projects
        each hold their own admission."""
        with self.lock:
            if self._host_lock_fd is None:
                fd = os.open(self._host_lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(fd)
                    raise ValueError("Another RelayX automation loop already owns this runtime")
                self._host_lock_fd = fd
            self._host_admissions.add(admission_key)

    def _host_end_admission(self, admission_key):
        with self.lock:
            self._host_admissions.discard(admission_key)
            self._host_release_if_idle()

    def _engine_quiesced(self, engine):
        """True only when the loop thread is gone AND the running flag is
        clear. A set flag with a dead thread (or vice versa) still holds
        host ownership: quiescence means no execution anywhere, not merely
        a cleared flag (MP-02B carry-forward)."""
        try:
            thread = engine.thread
            alive = thread is not None and thread.is_alive()
        except Exception:
            alive = True
        return not bool(getattr(engine, "running", False)) and not alive

    def _host_release_if_idle(self):
        """Release process ownership, but only when no engine runs and no
        admission is in flight. A live thread, a set running flag, a stuck
        or timed-out stop, and in-flight admissions all retain the hold."""
        with self.lock:
            if (self._host_lock_fd is not None and not self._host_admissions
                    and all(self._engine_quiesced(e) for e in self.engines.values())):
                try:
                    fcntl.flock(self._host_lock_fd, fcntl.LOCK_UN)
                finally:
                    try:
                        os.close(self._host_lock_fd)
                    finally:
                        self._host_lock_fd = None

    def _record_event(self, row):
        if row.get("level") == "error": self.last_error = row.get("message")

    @staticmethod
    def _live_event_payload(project_id, pair_id, row):
        return {"project_id": project_id, "pair_id": pair_id,
                "time": row.get("time"), "kind": row.get("kind"),
                "message": row.get("message"), "level": row.get("level")}

    def _subscribe_live_events(self):
        subscriber = queue.Queue(maxsize=2000)
        with self._live_subscribers_lock:
            if len(self._live_event_subscribers) >= 32:
                return None
            self._live_event_subscribers.append(subscriber)
        return subscriber

    def _unsubscribe_live_events(self, subscriber):
        with self._live_subscribers_lock:
            try:
                self._live_event_subscribers.remove(subscriber)
            except ValueError:
                pass

    def _publish_live_event(self, project_id, pair_id, row):
        payload = self._live_event_payload(project_id, pair_id, row)
        with self._live_subscribers_lock:
            subscribers = list(self._live_event_subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(payload)
            except queue.Full:
                pass
        return payload

    def _on_engine_event(self, engine, row):
        self._record_event(row)
        self._publish_live_event(getattr(engine, "project_id", None),
                                 getattr(engine, "pair_id", None), row)
        # A successful cycle event supersedes a stale dashboard-action
        # error recorded for this pair by mutate(): without this, an old
        # failure (e.g. ambiguous tabs during a verify) sticks in the
        # status summary forever while the loop keeps cycling fine,
        # because _pair_errors is otherwise cleared only when the next
        # dashboard action for the pair runs.
        kind = row.get("kind") if isinstance(row, dict) else None
        message = str(row.get("message") or "") if isinstance(row, dict) else ""
        successful_cycle = (
            isinstance(row, dict) and row.get("level") == "info" and (
                (kind == "delivery" and "delivery confirmed" in message)
                or (kind == "extract" and "extracted" in message
                    and "failed" not in message.lower())))
        if successful_cycle:
            pair_id = getattr(engine, "pair_id", None)
            project_id = getattr(engine, "project_id", None)
            pair_errors = getattr(self, "_pair_errors", None)
            popped = pair_errors.pop(pair_id, None) if isinstance(pair_errors, dict) and pair_id else None
            if popped is not None:
                project_errors = getattr(self, "_project_errors", None)
                if isinstance(project_errors, dict) and project_errors.get(project_id) == popped:
                    project_errors.pop(project_id, None)
                if getattr(self, "last_error", None) == popped:
                    self.last_error = None

    def _attach_live_events(self, engine):
        def _publish(row, _engine=engine):
            self._on_engine_event(_engine, row)
        try:
            engine.on_event = _publish
        except Exception:
            pass

    def _live_event_seed(self, limit=5):
        seeded = []
        for pair_id, engine in list((getattr(self, "engines", {}) or {}).items()):
            try:
                activity = list((getattr(engine, "state", None) or {}).get("activity") or [])[-limit:]
            except Exception:
                continue
            for row in activity:
                if isinstance(row, dict):
                    seeded.append(self._live_event_payload(
                        getattr(engine, "project_id", None), pair_id, row))
        return seeded

    def _binding_fields(self, project_id, engine=None, pair=None):
        """Binding identity + execution generation for t2b correlation.

        Historical-vs-current labeling compares a transport outcome's
        (binding_id, generation) against these live values. The pair is
        resolved explicitly first, then via the engine's own pair_id,
        then the project's active pair (legacy).
        """
        project = next((p for p in self.projects if p.get("id") == project_id), None)
        if pair is None and engine is not None and getattr(engine, "pair_id", None):
            pair = self._pair_for(project, pair_id=engine.pair_id) if project else None
        if pair is None:
            pair = _active_pair_for_project(project) if project else {}
        pair_fields = {"pair_id": pair.get("id"), "pair_slot": pair.get("slot"),
                       "pair_name": pair.get("name")}
        if engine is not None:
            planner_url = getattr(engine, "planner_url", "") or ""
            worker_session = getattr(engine, "worker_session", "") or ""
            generation = getattr(engine, "_master_epoch", 0)
            if (normalize_planner_url(planner_url) != normalize_planner_url(pair.get("planner_url") or "")
                    or worker_session.strip() != (pair.get("worker_session") or "").strip()):
                pair_fields = {"pair_id": None, "pair_slot": None, "pair_name": None}
        else:
            planner_url = pair.get("planner_url") or ""
            worker_session = pair.get("worker_session") or ""
            generation = 0
        return {"generation": generation, "planner_url": planner_url,
                "worker_session": worker_session,
                **pair_fields,
                "binding_id": _binding_id(planner_url, worker_session)}


    def _worker_observation(self, worker_session):
        """Cached per-session Worker observation for summaries.

        Reuses the adapter singleflight cache (10s freshness): dashboard
        polling must not multiply live provider reads by project count, and
        a stale observation is reported as unknown rather than current.
        """
        unknown = {"state": "unknown", "busy": None, "latest_completed_id": None,
                   "pending_question": None, "observation_error": None}
        fn = getattr(self.adapters, "worker_state", None)
        if not callable(fn) or not worker_session:
            return unknown
        try:
            try:
                observed = fn(worker_session, cache_seconds=10.0)
            except TypeError:
                observed = fn(worker_session)
        except Exception as exc:
            return {**unknown, "observation_error": str(exc)[:200]}
        if not isinstance(observed, dict):
            return unknown
        latest = observed.get("latest_completed") or observed.get("latest")
        pending_question = observed.get("pending_question")
        read_error = observed.get("read_error")
        return {"state": "busy" if observed.get("busy") else "idle",
                "busy": bool(observed.get("busy")),
                "latest_completed_id": latest.get("id") if isinstance(latest, dict) else None,
                "pending_question": (pending_question
                                       if isinstance(pending_question, dict) else None),
                "observation_error": (str(read_error)[:200] if read_error else None)}

    def _engine_detail_fields(self, engine, reported=None):
        """Per-engine detail for project cards (UI-02A); additive only."""
        if engine is None:
            return {"worker_observation": {"state": "unknown", "busy": None,
                                            "latest_completed_id": None,
                                            "pending_question": None,
                                            "observation_error": None},
                    "submission_mode": ("background" if getattr(self.adapters, "background_submit", False)
                                        else "foreground"),
                    "pending_detail": None, "expected_speaker": None,
                    "last_planner_id": None, "last_worker_id": None,
                    "last_confirmed_delivery": None,
                    "recent_activity": [], "recovery_history": [],
                    "master_issues": [], "unresolved_detail": None,
                    "last_message_detail": None, "worker_model": None,
                    "planner_wait_seconds_remaining": None,
                    "start_steps": [], "kickoff_prompt": None,
                    "kickoff_default_prompt": None, "kickoff_pending": False,
                    "kickoff_override": False,
                    "extraction": "Idle", "delivery": "No pending delivery"}
        reported = reported or {}
        pending = reported.get("pending") if isinstance(reported.get("pending"), dict) else None
        unresolved = reported.get("unresolved")
        phase = "unresolved" if unresolved else (reported.get("phase") or "stopped")
        extraction, delivery = _delivery_texts(pending, unresolved, phase)
        confirmed = reported.get("last_confirmed_delivery")
        receipt_ref = None
        if isinstance(confirmed, dict):
            receipt = confirmed.get("receipt") if isinstance(confirmed.get("receipt"), dict) else {}
            receipt_ref = {
                "direction": confirmed.get("direction"),
                "destination_message_id": receipt.get("destination_message_id"),
                "confirmed_at": confirmed.get("confirmed_at"),
            }
        wait_deadline = reported.get("planner_wait_deadline")
        wait_remaining = (max(0, int(wait_deadline - time.time()))
                          if isinstance(wait_deadline, (int, float)) else None)
        activity = reported.get("activity") or []
        recent_activity = [
            {"time": row.get("time"), "kind": row.get("kind"),
             "level": row.get("level"), "message": row.get("message")}
            for row in activity[:6] if isinstance(row, dict)
        ]
        master_issues = getattr(engine, "master_issues", []) or []
        recovery_all = [dict(r) for r in (getattr(engine, "recovery_requests", []) or [])
                        if isinstance(r, dict)][-20:]
        unresolved_detail = None
        if unresolved:
            unresolved_detail = {
                "direction": unresolved.get("direction") if isinstance(unresolved, dict) else None,
                "stage": unresolved.get("stage") if isinstance(unresolved, dict) else None,
                "reason": unresolved.get("reason") if isinstance(unresolved, dict) else str(unresolved),
                "operation_id": unresolved.get("operation_id") if isinstance(unresolved, dict) else None,
                # The preserved payload itself, so the operator can inspect
                # exactly what Deliver pending payload would send.
                "text": unresolved.get("text") if isinstance(unresolved, dict) else None,
                "payload_bytes": unresolved.get("payload_bytes") if isinstance(unresolved, dict) else None,
                "payload_sha256": unresolved.get("payload_sha256") if isinstance(unresolved, dict) else None,
            }
        last_message_detail = _journal_last_message_detail(
            self.runtime, getattr(engine, "planner_url", None), getattr(engine, "worker_session", None),
            getattr(engine, "planner_kind", None), getattr(engine, "planner_session", None),
            getattr(engine, "worker_kind", None), getattr(engine, "worker_url", None))
        return {
            "last_message_detail": last_message_detail,
            "worker_model": getattr(engine, "worker_model", None),
            "planner_wait_seconds_remaining": wait_remaining,
            "submission_mode": ("background" if getattr(self.adapters, "background_submit", False)
                                else "foreground"),
            "recent_activity": recent_activity,
            "recovery_history": recovery_all,
            "master_issues": [dict(m) for m in master_issues[-5:] if isinstance(m, dict)],
            "unresolved_detail": unresolved_detail,
            "worker_observation": self._worker_observation(getattr(engine, "worker_session", None)),
            "planner_observation": (dict(reported.get("planner_observation"))
                                    if isinstance(reported.get("planner_observation"), dict)
                                    else {"state": "unknown", "busy": None, "ready": None, "observed_at": None}),
            "pending_detail": ({"direction": pending.get("direction"),
                                "stage": pending.get("stage"),
                                "submission_attempted": bool(pending.get("submission_attempted"))}
                               if pending else None),
            "expected_speaker": reported.get("expected_speaker"),
            "last_planner_id": reported.get("last_planner_id"),
            "last_worker_id": reported.get("last_worker_id"),
            "last_confirmed_delivery": receipt_ref,
            "start_steps": [dict(s) for s in (reported.get("start_steps") or []) if isinstance(s, dict)],
            "flow_kind": reported.get("flow_kind"),
            "flow_steps": [dict(s) for s in (reported.get("flow_steps") or []) if isinstance(s, dict)],
            "kickoff_prompt": reported.get("kickoff_prompt"),
            "kickoff_default_prompt": reported.get("kickoff_default_prompt"),
            "kickoff_pending": bool(reported.get("kickoff_pending")),
            "current_browser_op": (dict(reported.get("current_browser_op"))
                                   if isinstance(reported.get("current_browser_op"), dict) else None),
            "loop_detector": (dict(reported.get("loop_detector"))
                              if isinstance(reported.get("loop_detector"), dict) else None),
            "monitoring": (dict(reported.get("monitoring"))
                           if isinstance(reported.get("monitoring"), dict) else None),
            "kickoff_override": bool(reported.get("kickoff_override")),
            "extraction": extraction,
            "delivery": delivery,
        }

    def _engine_summary(self, project_id, pair_id=None):
        """Compact per-pair lifecycle snapshot for the status fan-out.

        With pair_id omitted this is the project's active-pair summary
        (the legacy "engines" entry). Never raises: one broken engine
        must not break status.
        """
        project = next((entry for entry in self.projects if entry.get("id") == project_id), None)
        pair = None
        if project is not None:
            pair = (self._pair_for(project, pair_id=pair_id) if pair_id
                    else _active_pair_for_project(project))
        pair = pair if isinstance(pair, dict) else {}
        pair_key = pair.get("id") or pair_id or project_id
        is_active = bool(project is not None and pair.get("id")
                         and pair.get("id") == _active_pair_for_project(project).get("id"))
        busy = pair_key in getattr(self, "_busy_pairs", set()) or (
            project_id in self._busy_projects and is_active)
        error = self._pair_errors.get(pair_key) if getattr(self, "_pair_errors", None) else None
        if error is None and is_active:
            error = self._project_errors.get(project_id)
        try:
            engine = self.engines.get(pair_key)
            if engine is None and not pair_id:
                # Legacy project-keyed injection fallback (manual/test).
                legacy = self.engines.get(project_id)
                if legacy is not None and (
                        getattr(legacy, "planner_url", None) == pair.get("planner_url")
                        and getattr(legacy, "worker_session", None) == pair.get("worker_session")):
                    engine = legacy
            if engine is None:
                activity = (_pair_journal_summary(
                    self.runtime, pair.get("planner_url"), pair.get("worker_session"),
                    pair.get("planner_kind"), pair.get("planner_session"),
                    pair.get("worker_kind"), pair.get("worker_url"))
                            if _pair_is_configured(pair) else
                            {"last_confirmed_at": 0, "journal_entries": 0, "exchanges": 0})
                unresolved_detail = (_journal_unresolved_detail(
                    self.runtime, pair.get("planner_url"), pair.get("worker_session"),
                    pair.get("planner_kind"), pair.get("planner_session"),
                    pair.get("worker_kind"), pair.get("worker_url"))
                    if _pair_is_configured(pair) else None)
                journal_intent = None
                if _pair_is_configured(pair):
                    try:
                        journal_intent = ((_read_journal_dict(
                            self.runtime,
                            _pair_journal_identity(pair.get("planner_kind"), pair.get("planner_url"),
                                                   pair.get("planner_session"), pair.get("worker_session"),
                                                   pair.get("worker_kind"), pair.get("worker_url")))
                            or {}).get("operator_intent") or {}).get("value")
                    except Exception:
                        journal_intent = None
                return {"project_id": project_id, "pair_id": pair.get("id"), "status": "stopped",
                        "phase": "unresolved" if unresolved_detail else "stopped",
                        "phase_since": None, "phase_elapsed_seconds": None,
                        "busy": busy, "pending": None,
                        "unresolved": bool(unresolved_detail), "recovery_open": 0,
                        "counters": {"run_elapsed_seconds": None, "paused_seconds": 0.0,
                                     "paused": False, "cycle_count": 0,
                                     "total_cycle_count": activity["exchanges"], "turn_count": 0,
                                     "turn_elapsed_seconds": None},
                        "recovery_requests": [],
                        "planner_cooldown": None,
                        "send_diagnosis": None,
                        "resume": None,
                        "operator_intent": journal_intent,
                        "error": error,
                        **self._binding_fields(project_id, pair=pair),
                        **self._engine_detail_fields(None),
                        "last_message_detail": (_journal_last_message_detail(
                            self.runtime, pair.get("planner_url"), pair.get("worker_session"),
                            pair.get("planner_kind"), pair.get("planner_session"),
                            pair.get("worker_kind"), pair.get("worker_url"))
                            if _pair_is_configured(pair) else None),
                        "worker_model": (_journal_worker_model(
                            self.runtime, pair.get("planner_url"), pair.get("worker_session"),
                            pair.get("planner_kind"), pair.get("planner_session"),
                            pair.get("worker_kind"), pair.get("worker_url"))
                            if _pair_is_configured(pair) else None),
                        "unresolved_detail": unresolved_detail}
            reported = engine.status()
            pending = reported.get("pending") or {}
            open_recovery = [r for r in (engine.recovery_requests or [])
                             if isinstance(r, dict) and r.get("status") == "open"]
            counters = reported.get("counters") or {}
            return {"project_id": project_id, "pair_id": pair.get("id"), "status": reported.get("status"),
                    "phase": reported.get("phase"),
                    "phase_since": reported.get("phase_since"),
                    "phase_elapsed_seconds": reported.get("phase_elapsed_seconds"),
                    "busy": busy,
                    "pending": pending.get("direction"),
                    "unresolved": bool(reported.get("unresolved")),
                    "recovery_open": len(open_recovery),
                    "counters": {
                        "run_elapsed_seconds": counters.get("run_elapsed_seconds"),
                        "paused_seconds": counters.get("paused_seconds"),
                        "paused": bool(counters.get("paused")),
                        "cycle_count": counters.get("cycle_count"),
                        "total_cycle_count": counters.get("total_cycle_count"),
                        "turn_count": counters.get("turn_count"),
                        "turn_elapsed_seconds": counters.get("turn_elapsed_seconds"),
                    },
                    "recovery_requests": [dict(r) for r in open_recovery],
                    "planner_cooldown": reported.get("planner_cooldown"),
                    "send_diagnosis": reported.get("send_diagnosis"),
                    "resume": reported.get("resume"),
                    "operator_intent": reported.get("operator_intent"),
                    "error": error,
                    **self._binding_fields(project_id, engine, pair=pair),
                    **self._engine_detail_fields(engine, reported)}
        except Exception as exc:
            engine = self.engines.get(pair_key) or self.engines.get(project_id)
            return {"project_id": project_id, "pair_id": pair.get("id"), "status": "unknown",
                    "phase": None, "phase_since": None, "phase_elapsed_seconds": None,
                    "busy": busy,
                    "error": error or str(exc),
                    **self._binding_fields(project_id, engine, pair=pair),
                    **self._engine_detail_fields(engine)}

    def _transport_snapshot(self):
        """t2b transport snapshot; never raises, never fakes availability."""
        fn = getattr(self.adapters, "transport_status", None)
        error = None
        if callable(fn):
            try:
                snap = fn()
                if isinstance(snap, dict) and "boot_id" in snap:
                    return snap
                error = "transport introspection unavailable"
            except Exception as exc:
                error = str(exc) or "transport introspection unavailable"
        self._transport_seq += 1
        return {"available": False, "snapshot_seq": self._transport_seq,
                "snapshot_at": time.time(), "boot_id": self._transport_boot_id,
                "owner": None, "pending": [], "last_outcome": None,
                "error": error or "transport introspection unavailable"}

    def _chrome_restart_counts(self):
        running = unresolved = 0
        for engine in list(getattr(self, "engines", {}).values()):
            if getattr(engine, "running", False):
                running += 1
            state = getattr(engine, "state", None)
            if isinstance(state, dict) and state.get("unresolved"):
                unresolved += 1
        return running, unresolved

    def chrome_restart_preflight(self):
        """Read-only confirmation data for the profiled-Chrome force restart."""
        fn = getattr(self.adapters, "chrome_restart_preflight", None)
        if callable(fn):
            result = fn()
        else:
            result = {"label": None, "profile": None, "plist_profile": None,
                      "cdp_port": 9223, "endpoint_reachable": False,
                      "service_running": False, "ownership_verified": False,
                      "refusal_reason": "refused_unavailable"}
        running, unresolved = self._chrome_restart_counts()
        return {**result, "running_count": running,
                "unresolved_count": unresolved}

    def force_restart_chrome(self):
        """Execute the global FIFO chrome_restart operation (operator-confirmed)."""
        running, unresolved = self._chrome_restart_counts()
        fn = getattr(self.adapters, "force_restart_profiled_chrome", None)
        if callable(fn):
            result = fn()
        else:
            result = {"ok": False, "operation": "chrome_restart",
                      "outcome": "refused_unavailable", "label": None,
                      "profile": None, "plist_profile": None, "cdp_port": 9223,
                      "command_issued": False,
                      "detail": "profiled-Chrome force restart is unavailable"}
        return {**result, "running_count": running,
                "unresolved_count": unresolved}

    def timeline(self):
        return self.relay.status()["activity"]

    def project_activity(self, project_id, limit=100, pair_id=None):
        """Complete retained activity for one pair, on demand (UI-03).

        Routine polling carries only bounded recent previews in summaries;
        full history is fetched here on operator request and never
        truncated in storage. pair_id omitted = the active pair (legacy).
        """
        engine = self._engine_for(project_id, pair_id=pair_id)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(limit, 500))
        activity = engine.status().get("activity") or []
        return {"ok": True, "project_id": project_id,
                "activity": activity[:limit]}

    def _projects_with_pair_activity(self):
        """Status projects with lightweight per-slot journal activity."""
        annotated = []
        for project in self.projects:
            copied = json.loads(json.dumps(project))
            for pair in copied.get("pairs") or []:
                if _pair_is_configured(pair):
                    pair["activity"] = _pair_journal_summary(
                        self.runtime, pair.get("planner_url"), pair.get("worker_session"),
                        pair.get("planner_kind"), pair.get("planner_session"),
                    pair.get("worker_kind"), pair.get("worker_url"))
            annotated.append(copied)
        return annotated

    def status(self):
        # Prefetch per-session worker observations concurrently: status
        # otherwise pays each session's live read sequentially (several
        # seconds across all configured pairs, and the 5s observation
        # cache expires mid-request). The adapter singleflight dedupes
        # same-session calls, so builders below hit the warmed cache.
        observation_sessions = []
        seen_sessions = set()
        for candidate in [self.settings.get("worker_session")]:
            if candidate and candidate not in seen_sessions:
                seen_sessions.add(candidate)
                observation_sessions.append(candidate)
        for project in self.projects:
            for pair in project.get("pairs") or []:
                candidate = pair.get("worker_session")
                if candidate and _pair_is_configured(pair) and candidate not in seen_sessions:
                    seen_sessions.add(candidate)
                    observation_sessions.append(candidate)
        if len(observation_sessions) > 1:
            with ThreadPoolExecutor(max_workers=min(6, len(observation_sessions))) as pool:
                list(pool.map(self._worker_observation, observation_sessions))
        relay = self.relay.status()
        worker_observation = self._worker_observation(self.settings["worker_session"])
        pending = relay["pending"]
        if isinstance(pending, dict) and isinstance(pending.get("text"), str) and len(pending["text"]) > 256:
            pending = {**pending, "text": pending["text"][:256] + "…"}
        unresolved = relay["unresolved"]
        phase = "unresolved" if unresolved else (relay.get("phase") or "stopped")
        extraction, delivery = _delivery_texts(pending, unresolved, phase)
        deadline = relay.get("planner_wait_deadline")
        wait_remaining = max(0, int(deadline - time.time())) if deadline else None
        turn = {
            "phase": phase,
            "expected_speaker": relay["expected_speaker"],
            "pending_direction": pending.get("direction") if pending else None,
            "pending_source_id": pending.get("source_id") if pending else None,
            "pending_stage": pending.get("stage") if pending else None,
            "last_planner_id": relay["last_planner_id"],
            "last_worker_id": relay["last_worker_id"],
            "last_confirmed_delivery": relay["last_confirmed_delivery"],
            "last_confirmed_turn": relay["last_confirmed_turn"],
            "planner_wait_seconds_remaining": wait_remaining,
            "phase_since": relay.get("phase_since"),
            "phase_elapsed_seconds": relay.get("phase_elapsed_seconds"),
        }
        return {"status": relay["status"], "expected_turn": relay["expected_speaker"],
                "worker_observation": worker_observation,
                "planner_observation": (dict(relay.get("planner_observation"))
                                        if isinstance(relay.get("planner_observation"), dict)
                                        else {"state": "unknown", "busy": None, "ready": None, "observed_at": None}),
                "pending": pending, "phase": phase, "turn": turn,
                "unresolved": unresolved,
                "last_confirmed_delivery": relay["last_confirmed_delivery"],
                "last_confirmed_turn": relay["last_confirmed_turn"],
                "last_planner_id": relay["last_planner_id"], "last_worker_id": relay["last_worker_id"],
                "counters": relay.get("counters") or {},
                "master_worker_session": self.master_worker_session,
                "master_approved_stop": relay.get("master_approved_stop", False),
                "emergency_stopped": relay.get("emergency_stopped", False),
                "operator_intent": relay.get("operator_intent", "unknown"),
                "master_issues": relay.get("master_issues", []),
                "master_chat": relay.get("master_chat", []),
                "recovery_requests": relay.get("recovery_requests", []),
                "extraction": extraction,
                "delivery": delivery,
                # Errors and holds belong only to this process/session.
                "error": self.last_error,
                "settings_store_degraded": bool(getattr(self, "settings_store_degraded", False)),
                "settings_store_error": getattr(self, "settings_store_error", None),
                "timeline": relay["activity"], "projects": self._projects_with_pair_activity(), "selected_project_id": self.selected_project_id,
                # Legacy per-project map: the active pair's summary.
                "engines": {p["id"]: self._engine_summary(p["id"]) for p in self.projects},
                # Full per-slot map keyed by pair_id: every configured
                # slot of every project, running independently.
                "pair_engines": {pair["id"]: self._engine_summary(p["id"], pair.get("id"))
                                   for p in self.projects
                                   for pair in (p.get("pairs") or [])
                                   if _pair_is_configured(pair) and pair.get("id")},
                "transport": self._transport_snapshot(),
                # Shared-observation counters are separate from queue wait.
                "observation_metrics": (self.adapters.observation_metrics()
                                         if callable(getattr(self.adapters, "observation_metrics", None))
                                         else None),
                "runtime": str(self.runtime),
                "database": self._database_light(),
                "settings": self.settings, "model_allowlist": self.model_allowlist,
                "model_fallback_enabled": bool(getattr(self, "model_fallback_enabled", False)),
                "model_test_session": str(getattr(self, "model_test_session", "") or ""),
                "history_retention_days": self.history_retention_days,
                "background_submission": bool(getattr(self, "background_submission", False)),
                "background_method": getattr(self, "background_method", "enter"),
                "runtime_tuning": dict(self.runtime_tuning),
                "transport_queue_tuning": dict(getattr(self, "transport_queue_tuning", None)
                                                or _validate_transport_queue_tuning(None)),
                "engine_behavior": dict(getattr(self, "engine_behavior", None)
                                         or _validate_engine_behavior(None)),
                "engine_behavior_backups": [
                    {"name": b.get("name"), "saved_at": b.get("saved_at")}
                    for b in (getattr(self, "engine_behavior_backups", []) or []) if isinstance(b, dict)],
                "transport_queue_default": (dict(getattr(self, "transport_queue_default", None))
                                            if isinstance(getattr(self, "transport_queue_default", None), dict) else None),
                "engine_behavior_default": (dict(getattr(self, "engine_behavior_default", None))
                                            if isinstance(getattr(self, "engine_behavior_default", None), dict) else None),
                "agent_runtime": self._agent_runtime_info(),
                "now": time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime())}

    def _agent_runtime_info(self):
        """Read-only adapter runtime facts for the Agents tab."""
        try:
            from relayx_runner import (
                CDP_PORT,
                LAUNCH_AGENT_CANONICAL_LABEL,
                LAUNCH_AGENT_LEGACY_LABEL,
                configured_chrome_profile,
            )
            cdp_port = CDP_PORT
            profile = str(configured_chrome_profile())
            launch_agent = LAUNCH_AGENT_CANONICAL_LABEL
            legacy_launch_agent = LAUNCH_AGENT_LEGACY_LABEL
        except Exception:
            cdp_port = 9223
            profile = "~/.terminalbot/chrome-profile"
            launch_agent = "com.relayx.chrome"
            legacy_launch_agent = "com.terminalbot.chrome"
        return {
            "chatgpt": {
                "cdp_port": cdp_port,
                "profile": profile,
                "launch_agent": launch_agent,
                "legacy_launch_agent": legacy_launch_agent,
            },
            "opencode": {
                "bin": getattr(self.adapters, "opencode_bin", "opencode"),
                "worker_delivery": getattr(self.adapters, "worker_delivery", "http_prompt"),
            },
        }

    def _restore_settings_snapshot(self, snap):
        self.master_worker_session = snap["master_worker_session"]
        self.background_submission = snap["background_submission"]
        self.background_method = snap["background_method"]
        if self.adapters is not None:
            self.adapters.background_submit = self.background_submission
            self.adapters.background_method = self.background_method
        self.model_allowlist = list(snap["model_allowlist"])
        self.model_fallback_enabled = snap["model_fallback_enabled"]
        self.model_test_session = snap["model_test_session"]
        for _eng in (self.engines or {}).values():
            _eng.approved_worker_models = tuple(self.model_allowlist or ())
            _eng.model_fallback_enabled = bool(self.model_fallback_enabled)
            _eng.master_worker_session = self.master_worker_session
        if self.relay is not None:
            self.relay.master_worker_session = self.master_worker_session
        self.history_retention_days = snap["history_retention_days"]
        self.runtime_tuning = dict(snap["runtime_tuning"])
        self.transport_queue_tuning = dict(snap["transport_queue_tuning"])
        self._apply_transport_queue_tuning()
        self.engine_behavior = dict(snap["engine_behavior"])
        self._apply_engine_behavior()
        restored = json.loads(json.dumps(snap["projects"]))
        self.projects.clear()
        self.projects.extend(restored)

    def save(self, data):
        data = data or {}
        # Fail closed: only a payload naming an endpoint may reach the
        # connection-replace path. Anything else must name known fields, so a
        # UI/backend mismatch is reported instead of validated as a binding.
        names_endpoint = any(key in data for key in _ENDPOINT_SETTINGS_FIELDS)
        if not names_endpoint:
            unknown = sorted(str(key) for key in data if key not in _SETTINGS_FIELDS)
            if unknown:
                raise ValueError("Unknown settings field(s): " + ", ".join(unknown))
            if not any(key in data for key in _SETTINGS_FIELDS):
                raise ValueError("No settings fields supplied")
        retention = (_validate_history_retention(data.get("history_retention_days"))
                     if "history_retention_days" in data else None)
        tuning = (_validate_runtime_tuning(data.get("runtime_tuning"))
                  if "runtime_tuning" in data else None)
        transport_tuning = (_validate_transport_queue_tuning(data.get("transport_queue_tuning"))
                            if "transport_queue_tuning" in data else None)
        behavior_tuning = (_validate_engine_behavior(data.get("engine_behavior"))
                           if "engine_behavior" in data else None)
        if "background_method" in data and str(data.get("background_method") or "enter") not in ("enter", "dom-click"):
            raise ValueError("background_method must be 'enter' or 'dom-click'")
        _endpointish = sorted({"planner", "worker", "planner_session", "worker_url"} & set(data))
        if _endpointish:
            raise ValueError("Binding fields belong to /api/projects/save, not /api/settings: " + ", ".join(_endpointish))
        master_only = ("master_worker_session" in data
                       and "planner_url" not in data and "worker_session" not in data
                       and "model_allowlist" not in data and "history_retention_days" not in data
                       and "auto_resume" not in data and "background_submission" not in data
                       and "runtime_tuning" not in data and "transport_queue_tuning" not in data
                       and "engine_behavior" not in data)
        global_only = (("model_allowlist" in data or "model_fallback_enabled" in data or "model_test_session" in data
                        or "history_retention_days" in data
                        or "auto_resume" in data or "background_submission" in data
                        or "background_method" in data or "runtime_tuning" in data
                        or "transport_queue_tuning" in data or "engine_behavior" in data)
                       and "planner_url" not in data and "worker_session" not in data)
        with self.lock:
            _settings_snapshot = {
                "master_worker_session": self.master_worker_session,
                "background_submission": self.background_submission,
                "background_method": self.background_method,
                "model_allowlist": list(self.model_allowlist or []),
                "model_fallback_enabled": bool(getattr(self, "model_fallback_enabled", False)),
                "model_test_session": str(getattr(self, "model_test_session", "") or ""),
                "history_retention_days": self.history_retention_days,
                "runtime_tuning": dict(self.runtime_tuning),
                "transport_queue_tuning": dict(self.transport_queue_tuning),
                "engine_behavior": dict(self.engine_behavior),
                "projects": json.loads(json.dumps(self.projects)),
            }
            if "master_worker_session" in data:
                self.master_worker_session = str(data.get("master_worker_session") or "").strip()
            if "background_submission" in data:
                # Runtime-configurable: applied to the shared adapters at once,
                # so every applicable slot uses it without a restart. An
                # operation already in flight keeps the mode it captured.
                self.background_submission = bool(data.get("background_submission"))
                if self.adapters is not None:
                    self.adapters.background_submit = self.background_submission
            if "background_method" in data:
                value = str(data.get("background_method") or "enter")
                if value not in ("enter", "dom-click"):
                    raise ValueError("background_method must be 'enter' or 'dom-click'")
                # Applies at the next operation boundary: each operation
                # captures its method once when it starts.
                self.background_method = value
                if self.adapters is not None:
                    self.adapters.background_method = value
            if "model_allowlist" in data:
                value = data.get("model_allowlist")
                if isinstance(value, str):
                    self.model_allowlist = [line.strip() for line in value.splitlines() if line.strip()]
                elif isinstance(value, list):
                    self.model_allowlist = [str(item).strip() for item in value if str(item).strip()]
            if "model_fallback_enabled" in data:
                self.model_fallback_enabled = bool(data.get("model_fallback_enabled"))
            if "model_test_session" in data:
                self.model_test_session = str(data.get("model_test_session") or "").strip()
            if "model_allowlist" in data or "model_fallback_enabled" in data:
                for _eng in (self.engines or {}).values():
                    _eng.approved_worker_models = tuple(self.model_allowlist or ())
                    _eng.model_fallback_enabled = bool(getattr(self, "model_fallback_enabled", False))
            if "history_retention_days" in data:
                self.history_retention_days = retention
            if tuning is not None:
                # Stored now, applied when an engine is next built; running
                # engines keep the timing they were built with.
                self.runtime_tuning = tuning
            if transport_tuning is not None:
                # Shared transport: applied at once to queued/future
                # attempts; current owners keep their captured deadline.
                self.transport_queue_tuning = transport_tuning
                self._apply_transport_queue_tuning()
            if behavior_tuning is not None:
                self.engine_behavior = behavior_tuning
                self._apply_engine_behavior()
            auto_resume_target = None
            auto_resume_pair = None
            if "auto_resume" in data:
                # Slotwise pin first: a named pair_id sets that pair's own
                # flag (the Configuration Runtime list and the binding
                # drawer are slot-scoped). Otherwise pinned by project_id
                # when the caller names one (legacy project flag, active
                # pair fallback); unknown ids fail closed instead of
                # silently retargeting the selected project.
                pin = data.get("project_id")
                pair_pin = data.get("pair_id")
                if pin:
                    auto_resume_target = next(
                        (p for p in self.projects if p.get("id") == pin), None)
                    if auto_resume_target is None:
                        raise ValueError(f"Unknown project: {pin}")
                elif pair_pin:
                    auto_resume_target = next(
                        (p for p in self.projects
                         if any(pair.get("id") == pair_pin for pair in p.get("pairs") or [])), None)
                    if auto_resume_target is None:
                        raise ValueError(f"Unknown pair: {pair_pin}")
                else:
                    auto_resume_target = self._selected_project()
                if pair_pin:
                    auto_resume_pair = next(
                        (pair for pair in auto_resume_target.get("pairs") or []
                         if pair.get("id") == pair_pin), None)
                    if auto_resume_pair is None:
                        raise ValueError(f"Unknown pair: {pair_pin}")
                    auto_resume_pair["auto_resume"] = bool(data.get("auto_resume"))
                else:
                    auto_resume_target["auto_resume"] = bool(data.get("auto_resume"))
            if master_only:
                try:
                    self._write_projects(self.projects, self.selected_project_id, self.master_worker_session,
                                         self.model_allowlist, self.history_retention_days)
                except Exception:
                    self._restore_settings_snapshot(_settings_snapshot)
                    raise
                for _eng in (self.engines or {}).values():
                    _eng.master_worker_session = self.master_worker_session
                if self.relay is not None:
                    self.relay.master_worker_session = self.master_worker_session
                self.last_error = None
                return {"master_worker_session": self.master_worker_session}
            if global_only:
                try:
                    self._write_projects(self.projects, self.selected_project_id, self.master_worker_session,
                                         self.model_allowlist, self.history_retention_days,
                                         self.background_submission, self.background_method)
                except Exception:
                    self._restore_settings_snapshot(_settings_snapshot)
                    raise
                for _eng in (self.engines or {}).values():
                    _eng.master_worker_session = self.master_worker_session
                if self.relay is not None:
                    self.relay.master_worker_session = self.master_worker_session
                self.last_error = None
                if "auto_resume" in data:
                    message = "Auto-resume for the next restart is now " + ("ON" if bool(data.get("auto_resume")) else "OFF")
                elif "background_submission" in data:
                    message = "Background submission is now " + ("ON" if self.background_submission else "OFF")
                elif "background_method" in data:
                    message = f"Background submission method is now {self.background_method}"
                elif "transport_queue_tuning" in data:
                    message = (f"Transport queue settings saved (max queued per project: "
                               f"{self.transport_queue_tuning['max_waiters_per_project']}, hold timeout: "
                               f"{self.transport_queue_tuning['hold_timeout_seconds']:g}s)")
                elif "engine_behavior" in data:
                    message = "Engine behavior saved (toggles apply immediately; timers apply to live engines)"
                else:
                    message = "Settings saved"
                return {"model_allowlist": self.model_allowlist,
                        "model_fallback_enabled": bool(getattr(self, "model_fallback_enabled", False)),
                        "model_test_session": str(getattr(self, "model_test_session", "") or ""),
                        "history_retention_days": self.history_retention_days,
                        "background_submission": self.background_submission,
                        "background_method": self.background_method,
                        "runtime_tuning": dict(self.runtime_tuning),
                        "transport_queue_tuning": dict(self.transport_queue_tuning),
                        "engine_behavior": dict(self.engine_behavior),
                        "auto_resume": (auto_resume_pair.get("auto_resume") if auto_resume_pair is not None
                                        else (auto_resume_target or self._selected_project()).get("auto_resume", False)),
                        "pair_id": auto_resume_pair.get("id") if auto_resume_pair is not None else None,
                        "message": message}
            # Connection replace: allowed stopped (plain update + rebuild) or
            # running (live swap that re-baselines without stopping). The
            # previous binding archives as read-only history; the operator
            # picks the worker (free entry or the session chooser).
            #
            # Lock discipline (MP-02A): validate and reserve under App.lock,
            # run provider reads and the swap outside it, then commit under
            # App.lock again — so a blocked provider call never holds the
            # global mutex. Admission revalidates before mutating.
        settings = validate_settings(data)
        with self.lock:
            pid = self.selected_project_id
            project = next((p for p in self.projects if p["id"] == pid), None)
            if project is None:
                raise ValueError("Unknown project")
            pair = self._active_pair(project)
            self._check_connection_duplicate(settings, exclude_pair_id=pair.get("id"),
                                             exclude_project_id=project.get("id"))
            self._check_gpt_continuity(project, settings)
            live = self.relay.status()["status"] == "running"
            if pid in self._busy_projects or self.operation_busy:
                raise ValueError("Another dashboard operation is already in progress on this project")
            baseline = (pair.get("id"), pair.get("planner_url"), pair.get("worker_session"))
            self._busy_projects.add(pid)
        staged_title = self._obtain_conversation_title(data, settings)
        staged_detail = self._fetch_replace_detail(project.get("detail"), settings)
        staged_worker_title = ((staged_detail.get("worker") or {}).get("title")
                               or self._candidate_worker_title(data, settings))
        if live:
            self._host_begin_admission(baseline[0] or pid)
        try:
            with self.lock:
                if self.selected_project_id != pid:
                    raise ValueError("Selection changed during save; retry")
                project = next((p for p in self.projects if p["id"] == pid), None)
                if project is None:
                    raise ValueError("Unknown project")
                pair = self._active_pair(project)
                if ((pair.get("id"), pair.get("planner_url"), pair.get("worker_session")) != baseline):
                    raise ValueError("Connection changed during save; retry")
                self._check_connection_duplicate(settings, exclude_pair_id=pair.get("id"),
                                                 exclude_project_id=project.get("id"))
                self._check_gpt_continuity(project, settings)
                snapshot = json.loads(json.dumps(project))
                try:
                    changed = self._apply_connection_replace(project, settings, pair=pair,
                                                             title=staged_title, detail=staged_detail,
                                                             worker_title=staged_worker_title)
                    self._write_projects(self.projects, self.selected_project_id, self.master_worker_session,
                                         self.model_allowlist, self.history_retention_days)
                except Exception:
                    project.clear()
                    project.update(snapshot)
                    raise
                self.settings = settings
                if not live:
                    self.relay = self._make_relay()
            if live:
                swapped = self.relay.swap_connection(settings["planner_url"], settings["worker_session"])
                if not swapped.get("ok"):
                    raise RuntimeError(swapped.get("warning") or "Connection swap did not complete")
        finally:
            with self.lock:
                self._busy_projects.discard(pid)
            if live:
                self._host_end_admission(baseline[0] or pid)
        self.last_error = None
        detail = project.get("detail") or {}
        title = pair.get("title")
        note = "; previous binding archived" if changed else ""
        if title:
            note += f'; pair titled "{title}"'
        if live:
            return {**dict(settings), "message": f"Connection replaced live; relay re-baselined without stopping ({self._detail_summary(detail)}){note}"}
        return {**dict(settings), "message": f"Connection replaced ({self._detail_summary(detail)}){note}"}

    def _ensure_unlocked(self, check_busy=True):
        state = self.relay.status()
        if (check_busy and self.operation_busy) or state["status"] != "stopped":
            raise ValueError("Stop automation before switching or editing projects")

    def save_project(self, data):
        # Locking is managed in phases inside _save_project (short critical
        # sections only); no blanket lock here, or provider reads in Phase B
        # would monopolize the global mutex.
        return self._save_project(data)

    def _fetch_replace_detail(self, previous_detail, settings):
        """Provider reads for a binding replace without touching shared state.

        Runs outside App.lock: only local variables are touched, so a
        blocked Worker lookup can never monopolize the global mutex.
        """
        identity = None
        lookup = getattr(self.adapters, "worker_session_identity", None)
        if callable(lookup):
            try:
                identity = lookup(settings["worker_session"])
            except Exception:
                identity = None
        worker = None
        if isinstance(identity, dict):
            directory = identity.get("directory")
            worker = {"session_id": settings["worker_session"],
                      "title": _usable_conversation_title(identity.get("title")),
                      "opencode_project_id": identity.get("opencode_project_id"),
                      "directory": directory,
                      "directory_available": os.path.isdir(directory) if directory else None}
        previous = previous_detail if isinstance(previous_detail, dict) else {}
        return _synthesize_project_detail(settings, {**previous, "worker": worker})

    def _refresh_project_detail(self, project, settings):
        """Best-effort identity refresh for a project connection.

        Never raises: an unreachable worker session yields an incomplete
        identity rather than blocking the save.
        """
        project["detail"] = self._fetch_replace_detail(project.get("detail"), settings)
        return project["detail"]

    @staticmethod
    def _detail_summary(detail):
        detail = detail if isinstance(detail, dict) else {}
        chatgpt = detail.get("chatgpt_project") or {}
        worker = detail.get("worker") or {}
        parts = []
        if chatgpt.get("slug"): parts.append(f"GPT {chatgpt['slug']}")
        if worker.get("directory"): parts.append(worker["directory"])
        state = detail.get("identity_status") or "incomplete"
        summary = ", ".join(parts) if parts else "no provider identities"
        return f"{summary} · identity {state}"

    def _check_gpt_continuity(self, project, settings):
        """A connection replace must stay inside its ChatGPT project.

        Rotating to a fresh conversation is normal; moving the connection
        to a different GPT is a project switch in disguise and is refused
        so history, totals, and bindings keep their meaning.
        """
        previous = (project.get("detail") or {}).get("chatgpt_project") or None
        if not (previous and previous.get("id")):
            previous = _planner_project(self._active_pair(project).get("planner_url"))
        if not (previous and previous.get("id")):
            for pair in project.get("pairs") or []:
                if _pair_is_configured(pair):
                    previous = _planner_project(pair.get("planner_url"))
                    if previous:
                        break
        new = _planner_project(settings["planner_url"])
        if (previous and new
                and str(previous.get("id") or "").lower() != str(new.get("id") or "").lower()):
            raise PairValidationError({
                "planner_url": f"Conversation belongs to ChatGPT project '{new.get('slug')}', "
                               f"not this project's '{previous.get('slug')}'. Rotations must stay "
                               f"inside one project; create a new project for a different GPT."})

    def _dev_dir_names(self):
        """Top-level directory names under the dev root, or None when
        unreadable. No caching: the listing is tiny and always fresh."""
        try:
            root = Path(self.dev_root) if self.dev_root else DEFAULT_DEV_ROOT
            return sorted(entry.name for entry in os.scandir(root) if entry.is_dir(follow_symlinks=False))
        except OSError:
            return None

    def _resolve_project_name(self, project):
        """Derive the real project name, or None when it cannot be established.

        Prefers the live working directory's basename, then a
        case-insensitive match of the ChatGPT URL slug against the dev
        folder (slug "odarehub" resolves to the real "OdareHub"). Only
        real /dev folder names are ever returned.
        """
        detail = project.get("detail") if isinstance(project.get("detail"), dict) else {}
        worker = detail.get("worker") if isinstance(detail.get("worker"), dict) else {}
        directory = worker.get("directory") or ""
        if directory:
            base = os.path.basename(os.path.normpath(directory))
            if base and self._valid_dev_name(base):
                return base
        chatgpt = detail.get("chatgpt_project") if isinstance(detail.get("chatgpt_project"), dict) else {}
        if not chatgpt:
            pair = _active_pair_for_project(project)
            chatgpt = _planner_project(pair.get("planner_url") if isinstance(pair, dict) else None) or {}
        slug = (chatgpt.get("slug") or "").strip().lower()
        if slug:
            entries = self._dev_dir_names() or []
            for entry in entries:
                if entry.lower() == slug:
                    return entry
        return None

    def _ensure_real_name(self, project):
        """Adopt the derived real name when the stored one is not real.

        Stored names that already match a /dev folder are left untouched,
        so explicit picks and previous derivations are stable and never
        churn. Returns True when the name changed.
        """
        entries = self._dev_dir_names()
        if entries is None:
            return False
        if project.get("name") in entries:
            return False
        derived = self._resolve_project_name(project)
        if derived and derived != project.get("name"):
            project["name"] = derived
            return True
        return False

    def _valid_dev_name(self, name):
        """Whether a name is an actual /dev top-level directory."""
        if not name:
            return False
        entries = self._dev_dir_names()
        return entries is not None and name in entries

    def _candidate_worker_title(self, data, settings):
        """Worker session title carried from the session chooser."""
        if str((data or {}).get("worker_session") or "").strip() != settings["worker_session"]:
            return None
        return _usable_conversation_title((data or {}).get("worker_title"))

    def _candidate_conversation_title(self, data, settings):
        """Title loaded by the funnel Verify button, carried into save.

        Used only when the adapter cannot re-read the title at save time,
        and only for the exact URL that was verified."""
        title = _usable_conversation_title((data or {}).get("conversation_title"))
        if (title and normalize_planner_url((data or {}).get("planner_url") or "")
                == normalize_planner_url(settings["planner_url"])):
            return title
        return None

    def _read_conversation_title(self, url):
        """Best-effort real title for a Planner conversation.

        Returns None when the tab is unreachable or the title is generic.
        Never raises.
        """
        lookup = getattr(self.adapters, "planner_conversation_title", None)
        if not callable(lookup):
            return None
        try:
            with browser_operation(self.adapters, "title", {"planner_url": url}):
                return _usable_conversation_title(lookup(url))
        except Exception:
            return None

    def _obtain_conversation_title(self, data, settings):
        """Best-effort real Planner title for a save, verify-backed.

        Save must not depend on the operator having pressed Verify
        first: try the cheap title read (or the title carried from an
        explicit Verify for this exact URL), and when neither yields a
        real title, run the endpoint verification itself — its extract
        stability-polls the tab until rendered, after which the title
        read returns the conversation name instead of a generic
        placeholder. Never raises: a save still succeeds untitled when
        the Planner is unreachable.
        """
        url = str(settings.get("planner_url") or "")
        title = (self._read_conversation_title(url) if url else None) \
            or self._candidate_conversation_title(data, settings)
        if title:
            return title
        try:
            if (settings.get("planner_kind") == "chatgpt"
                    or settings.get("worker_kind") == "chatgpt"):
                with browser_operation(self.adapters, "verify", {
                        "planner_url": url,
                        "planner_session": settings.get("planner_session") or "",
                        "worker_url": settings.get("worker_url") or "",
                        "worker_session": settings.get("worker_session") or ""}):
                    result = self._verify_endpoint_pair(settings)
            else:
                result = self._verify_endpoint_pair(settings)
        except Exception:
            return None
        title = _usable_conversation_title(
            result.get("planner_title")) if isinstance(result, dict) else None
        if title:
            return title
        return (self._read_conversation_title(url) if url else None) \
            or self._candidate_conversation_title(data, settings)

    _MISSING = object()

    def _apply_connection_replace(self, project, settings, pair=None, title=_MISSING, detail=_MISSING, worker_title=_MISSING):
        """Install a new worker + planner binding into one pair slot.

        The slot identity (id, fixed slot, fixed title) is stable across
        rotations; only the binding changes. The previous configured
        binding archives as read-only history, but only when it actually
        changes; identical saves are no-ops for history. Archived
        bindings are exempt from every check, so old sessions and URLs
        stay reusable for rotations back. Project detail is refreshed
        only when the rotated slot is the project's current pair.
        Title/detail may be staged by the caller (fetched outside App.lock);
        when omitted they are read here for backward compatibility.
        Returns True when the binding changed.
        """
        pair = pair if isinstance(pair, dict) else self._active_pair(project)
        was_configured = _pair_is_configured(pair)
        changed = (not was_configured
                   or normalize_planner_url(settings["planner_url"]) != normalize_planner_url(pair.get("planner_url") or "")
                   or settings["worker_session"].strip() != (pair.get("worker_session") or "").strip())
        if changed:
            if was_configured:
                _archive_pair_binding(project, "connection replaced", pair=pair)
            pair.update(settings)
            invalidate = getattr(self.adapters, "invalidate_observations", None)
            if callable(invalidate):
                invalidate("binding change")
            pair["title"] = (self._read_conversation_title(settings["planner_url"])
                             if title is self._MISSING else title)
            pair["conversation_title"] = pair["title"]
            if worker_title is not self._MISSING and worker_title:
                pair["worker_title"] = worker_title
            elif isinstance(detail, dict) and isinstance(detail.get("worker"), dict) and detail["worker"].get("title"):
                pair["worker_title"] = detail["worker"]["title"]
            slot_name = next((name for key, name in PAIR_SLOTS if key == pair.get("slot")), None)
            if slot_name:
                pair["name"] = slot_name
        elif not pair.get("title") and title is not self._MISSING and title:
            # Unchanged re-save still backfills a missing title obtained
            # at save time, instead of leaving the slot name-only forever.
            pair["title"] = title
            pair["conversation_title"] = title
        if worker_title is not self._MISSING and worker_title and not changed:
            pair["worker_title"] = worker_title
        if self._active_pair(project) is pair:
            project["detail"] = (detail if detail is not self._MISSING
                                 else self._fetch_replace_detail(project.get("detail"), settings))
        self._ensure_real_name(project)
        return changed


    def _check_connection_duplicate(self, settings, exclude_pair_id=None, exclude_project_id=None):
        # Only configured slot bindings are inventory. Archived pairs are
        # history, not inventory: their sessions and URLs may be reused
        # freely. Every worker gets a unique Planner conversation and
        # vice versa, so any configured planner URL or worker session
        # already in use (any project, any slot) is blocked. Project
        # names are system-derived, not identifiers.
        errors = {}
        candidate_planner = settings["planner"]
        candidate_worker = settings["worker"]
        for project in self.projects:
            for pair in project.get("pairs") or []:
                if pair.get("id") == exclude_pair_id or not _pair_is_configured(pair):
                    continue
                # Name the matched slot + project so the operator can
                # tell a duplicate from a rotation: saving is blocked
                # (never silently retargeted to the matched slot).
                where = (f"{pair.get('name') or pair.get('slot') or 'another'} slot "
                         f"of project {project.get('name') or 'another project'}")
                for existing in (_endpoint_descriptor(pair, "planner"),
                                 _endpoint_descriptor(pair, "worker")):
                    if (existing["kind"] == "opencode"
                            and candidate_planner["kind"] == "opencode"
                            and existing["session"] == candidate_planner["session"]):
                        errors["planner_session"] = f"Planner session ID is already used by the {where}"
                    if (existing["kind"] == "opencode"
                            and candidate_worker["kind"] == "opencode"
                            and existing["session"] == candidate_worker["session"]):
                        errors["worker_session"] = f"Worker session ID is already used by the {where}"
                    if (existing["kind"] == "chatgpt"
                            and candidate_planner["kind"] == "chatgpt"
                            and normalize_planner_url(existing["url"])
                            == normalize_planner_url(candidate_planner["url"])):
                        errors["planner_url"] = f"Planner URL is already used by the {where}"
        if errors: raise PairValidationError(errors)

    @staticmethod
    def _project_gpt_id(project):
        """Stored ChatGPT project id for one project, derived when needed."""
        return _stored_project_gpt_id(project)

    def _save_project(self, data):
        data = data or {}
        if isinstance(data.get("pairs"), list) and len(data["pairs"]) != 1:
            raise ValueError("Configure one pair binding at a time")
        # Project names are system-owned and picked from real /dev folders,
        # never free-typed. A typed name is only honored at creation, and
        # only when it names a real /dev folder; afterwards the name slot
        # follows derivation and explicit picks alike are preserved.
        typed_name = str(data.get("name", "")).strip()
        settings = validate_settings(data)
        project_id = data.get("id")
        existing = next((p for p in self.projects if p["id"] == project_id), None) if project_id else None
        if project_id and not existing: raise ValueError("Unknown project")
        if existing and existing["id"] != self.selected_project_id:
            raise ValueError("Only the selected project can be updated")
        requested_pair_id = data.get("pair_id")
        requested_slot = str(data.get("slot") or "").strip().lower() or None

        def _engine_status_for(pair_key):
            engine = self.engines.get(pair_key) if pair_key else None
            if engine is None:
                return None
            try:
                return engine.status().get("status")
            except Exception:
                return "running" if getattr(engine, "running", False) else "stopped"

        # Lock discipline (MP-02A): validate and reserve under App.lock,
        # run provider reads outside it, then revalidate and commit under
        # App.lock again — so a blocked provider call never holds the
        # global mutex. The live swap runs outside the lock, bracketed by
        # host-runtime admission. Editing is per slot: a running target
        # pair live-swaps its own engine, a stopped target pair edits in
        # place, and other slots of the project keep running untouched.
        with self.lock:
            matched = None
            effective = existing
            if effective is None and typed_name and self._valid_dev_name(typed_name):
                matched = self._find_project_for_new_pair(typed_name, settings)
                effective = matched
                if effective is not None and effective["id"] != self.selected_project_id:
                    raise ValueError("Only the selected project can be updated")
            target_pair = None
            if effective is not None:
                if requested_pair_id or requested_slot:
                    target_pair = self._pair_for(effective, pair_id=requested_pair_id,
                                                 slot=requested_slot)
                    if target_pair is None:
                        raise ValueError("Unknown pair for this project")
                elif existing is not None:
                    target_pair = self._active_pair(effective)
                else:
                    target_pair = self._first_unconfigured_pair(effective)
                    if target_pair is None:
                        raise PairValidationError({
                            "planner_url": "All slots for this project are already "
                                           "configured; add a slot or rotate a binding instead."})
            target_status = (_engine_status_for(target_pair.get("id"))
                             if effective is not None and target_pair is not None else None)
            if target_status not in (None, "stopped", "running"):
                raise ValueError("Stop this pair before editing its binding")
            live = bool(effective is not None and target_status == "running")
            if live:
                if effective["id"] in self._busy_projects or self.operation_busy:
                    raise ValueError("Another dashboard operation is already in progress on this project")
            auto_resume = bool(data.get("auto_resume", effective.get("auto_resume") if effective else False))
            self._check_connection_duplicate(
                settings, exclude_pair_id=target_pair.get("id") if target_pair else None,
                exclude_project_id=effective["id"] if effective else None)
            if effective is not None:
                self._check_gpt_continuity(effective, settings)
            else:
                if not typed_name:
                    raise PairValidationError({"name": "Pick a project folder from the list."})
                if not self._valid_dev_name(typed_name):
                    raise PairValidationError({"name": "Pick a project folder from the list."})
            baseline = ((effective["id"], target_pair.get("id"), target_pair.get("planner_url"),
                         target_pair.get("worker_session"), effective.get("active_pair_id"))
                        if effective is not None and target_pair is not None else None)
            previous_detail = effective.get("detail") if effective else {}
            busy_pid = effective["id"] if effective is not None else None
            if busy_pid is not None:
                if busy_pid in self._busy_projects or self.operation_busy:
                    raise ValueError("Another dashboard operation is already in progress on this project")
                self._busy_projects.add(busy_pid)
        staged_title = self._obtain_conversation_title(data, settings)
        staged_detail = self._fetch_replace_detail(previous_detail, settings)
        staged_worker_title = ((staged_detail.get("worker") or {}).get("title")
                               or self._candidate_worker_title(data, settings))
        admission_key = (baseline[1] if baseline and baseline[1] else busy_pid)
        if live:
            self._host_begin_admission(admission_key)
        try:
            with self.lock:
                effective_id = project_id or (matched["id"] if matched else None)
                current = next((p for p in self.projects if p["id"] == effective_id), None) if effective_id else None
                if project_id and not current:
                    raise ValueError("Unknown project")
                if existing is not None and self.selected_project_id != project_id:
                    raise ValueError("Selection changed during save; retry")
                if existing is not None and current is not None and current["id"] != self.selected_project_id:
                    raise ValueError("Only the selected project can be updated")
                target_current = None
                if current is not None:
                    target_current = next((pair for pair in current.get("pairs") or []
                                           if pair.get("id") == baseline[1]), None)
                    if target_current is None:
                        raise ValueError("Unknown pair for this project")
                    if ((target_current.get("id"), target_current.get("planner_url"),
                          target_current.get("worker_session"), current.get("active_pair_id"))
                            != baseline[1:]):
                        raise ValueError("Project changed during save; retry")
                self._check_connection_duplicate(
                    settings, exclude_pair_id=target_current.get("id") if target_current else None,
                    exclude_project_id=current["id"] if current is not None else None)
                snapshot = json.loads(json.dumps(current)) if current is not None else None
                changed = False
                if current is not None:
                    self._check_gpt_continuity(current, settings)
                    try:
                        current["auto_resume"] = auto_resume
                        if target_current is not None:
                            target_current["auto_resume"] = auto_resume
                        changed = self._apply_connection_replace(
                            current, settings, pair=target_current,
                            title=staged_title, detail=staged_detail,
                            worker_title=staged_worker_title)
                        if typed_name and typed_name != current.get("name"):
                            if not self._valid_dev_name(typed_name):
                                raise PairValidationError({"name": "Pick a project folder from the list."})
                            current["name"] = typed_name
                        project = current
                    except Exception:
                        current.clear()
                        current.update(snapshot)
                        raise
                else:
                    if typed_name and self._valid_dev_name(typed_name):
                        matched_now = self._find_project_for_new_pair(typed_name, settings)
                        if matched_now is not None:
                            raise ValueError("A project for this folder/conversation was just created; retry")
                    project = _coerce_project({"name": typed_name, "auto_resume": auto_resume,
                                               "pairs": [{**settings, "title": staged_title}]})
                    project["detail"] = staged_detail
                    self._ensure_real_name(project)
                    self.projects.append(project)
                if not live:
                    selected = project["id"] if existing is None else self.selected_project_id
                    try:
                        self._write_projects(self.projects, selected, self.master_worker_session,
                                             self.model_allowlist, self.history_retention_days)
                    except Exception:
                        if current is None:
                            self.projects.remove(project)
                        else:
                            current.clear()
                            current.update(snapshot)
                        raise
                    self.selected_project_id = selected
                    self.settings = validate_settings(self._selected_pair())
                    # Rebuild only the edited slot's idle engine; other
                    # slots (running or paused) keep their engines. The
                    # mirror relay then resolves to the active pair.
                    if target_current is not None:
                        self._engine_for_pair(selected, pair_id=target_current.get("id"), rebuild=True)
                    self.relay = self._engine_for(selected)
                else:
                    try:
                        self._write_projects(self.projects, self.selected_project_id, self.master_worker_session,
                                             self.model_allowlist, self.history_retention_days)
                    except Exception:
                        current.clear()
                        current.update(snapshot)
                        raise
                    self.settings = validate_settings(self._selected_pair())
            if live:
                # Running target pair: swap ITS relay onto the new
                # destinations without rebuilding or touching selection
                # or any other slot's engine.
                detail = project.get("detail") or {}
                title = target_current.get("title") if target_current else None
                note = "; previous binding archived" if changed else ""
                if title:
                    note += f'; pair titled "{title}"'
                target_engine = self.engines.get(target_current.get("id")) if target_current else None
                if target_engine is None:
                    target_engine = self._engine_for_pair(project["id"], pair_id=target_current.get("id"))
                swapped = target_engine.swap_connection(settings["planner_url"], settings["worker_session"])
                if not swapped.get("ok"):
                    raise RuntimeError(swapped.get("warning") or "Connection swap did not complete")
                self.last_error = None
                return {"ok": True, "project": project,
                        "message": f"Connection replaced live; relay re-baselined without stopping ({self._detail_summary(detail)}){note}"}
            return {"ok": True, "project": project}
        finally:
            with self.lock:
                if busy_pid is not None:
                    self._busy_projects.discard(busy_pid)
            if live:
                self._host_end_admission(admission_key)

    def add_slot(self, project_id, name):
        """Append a user-named custom slot to a project."""
        if not project_id:
            raise ValueError("Project is required")
        clean_name = re.sub(r"\s+", " ", str(name or "")).strip()
        if not clean_name:
            raise ValueError("Slot name is required")
        if len(clean_name) > 32:
            raise ValueError("Slot name must be 32 characters or fewer")
        slug = re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-")
        if not slug:
            raise ValueError("Slot name must contain at least one letter or digit")
        canonical_aliases = {
            "dev": "development", "development": "development",
            "misc": "misc", "misc works": "misc", "misc-works": "misc",
            "rev": "reviewer", "reviewer": "reviewer",
        }
        if slug in canonical_aliases or clean_name.lower() in canonical_aliases:
            raise ValueError(f"Slot '{clean_name}' collides with a canonical slot")
        with self.lock:
            if self.operation_busy or project_id in self._busy_projects:
                raise ValueError("Another dashboard operation is already in progress on this project")
            project = next((p for p in self.projects if p.get("id") == project_id), None)
            if project is None:
                raise ValueError("Unknown project")
            existing_pairs = project.setdefault("pairs", [])
            for existing in existing_pairs:
                ex_slot = str(existing.get("slot") or "").strip().lower()
                ex_name = str(existing.get("name") or "").strip().lower()
                if slug == ex_slot or clean_name.lower() == ex_name or clean_name.lower() == ex_slot:
                    raise ValueError(f"Slot '{clean_name}' already exists for this project")
            new_entry = _pair_slot_entry({"slot": slug, "name": clean_name}, slug, clean_name)
            existing_pairs.append(new_entry)
            try:
                self._write_projects(
                    self.projects, self.selected_project_id,
                    self.master_worker_session, self.model_allowlist,
                    self.history_retention_days,
                )
            except Exception:
                existing_pairs.pop()
                raise
            return {"ok": True, "project": project, "pair": new_entry}

    def activate_pair(self, project_id, pair_id):
        """Make one configured slot the project's current (default) pair.

        Current is a default/cockpit pointer, not an exclusive run
        grant: every configured slot runs independently, so activating
        a pair never stops, pauses, or rebuilds any engine — a running
        pair keeps running and simply becomes the default. The
        previously current slot stays configured with its own engine.
        """
        if not project_id or not pair_id:
            raise ValueError("Project and pair are required")
        with self.lock:
            if self.operation_busy or project_id in self._busy_projects:
                raise ValueError("Another dashboard operation is already in progress on this project")
            project = next((p for p in self.projects if p.get("id") == project_id), None)
            if project is None:
                raise ValueError("Unknown project")
            pair = self._pair_for(project, pair_id=pair_id)
            if pair is None:
                raise ValueError("Unknown pair for this project")
            if not _pair_is_configured(pair):
                raise ValueError("Pair slot is not configured")
            if pair.get("id") == self._active_pair(project).get("id"):
                return {"ok": True, "project": project, "already_active": True}
            new_gpt = _planner_project(pair.get("planner_url"))
            established_gpt = None
            for other in project.get("pairs") or []:
                if other.get("id") != pair.get("id") and _pair_is_configured(other):
                    established_gpt = _planner_project(other.get("planner_url"))
                    if established_gpt:
                        break
            if (established_gpt and new_gpt
                    and str(established_gpt.get("id") or "").lower() != str(new_gpt.get("id") or "").lower()):
                raise ValueError(
                    f"Pair belongs to ChatGPT project '{new_gpt.get('slug')}', not this "
                    f"project's '{established_gpt.get('slug')}'.")
            baseline = (pair.get("id"), pair.get("planner_url"), pair.get("worker_session"),
                        project.get("active_pair_id"))
            self._busy_projects.add(project_id)
        staged_detail = self._fetch_replace_detail(project.get("detail"), validate_settings(pair))
        try:
            with self.lock:
                project = next((p for p in self.projects if p.get("id") == project_id), None)
                if project is None:
                    raise ValueError("Unknown project")
                pair = self._pair_for(project, pair_id=pair_id)
                if pair is None or not _pair_is_configured(pair):
                    raise ValueError("Pair changed during activation; retry")
                if ((pair.get("id"), pair.get("planner_url"), pair.get("worker_session"),
                     project.get("active_pair_id")) != baseline):
                    raise ValueError("Project changed during activation; retry")
                snapshot = json.loads(json.dumps(project))
                try:
                    project["active_pair_id"] = pair["id"]
                    project["detail"] = staged_detail
                    self._ensure_real_name(project)
                    self._write_projects(self.projects, self.selected_project_id,
                                         self.master_worker_session, self.model_allowlist,
                                         self.history_retention_days)
                except Exception:
                    project.clear()
                    project.update(snapshot)
                    raise
                if project_id == self.selected_project_id:
                    self.settings = validate_settings(self._active_pair(project))
                    # Mirror to the newly current pair's EXISTING engine
                    # (created idle if never built): a running engine for
                    # this pair keeps running; no engine is rebuilt.
                    self.relay = self._engine_for_pair(project_id, pair_id=pair.get("id"))
                self.last_error = None
                return {"ok": True, "project": project}
        finally:
            with self.lock:
                self._busy_projects.discard(project_id)

    def select_project(self, project_id):
        # Selection is a UI pointer only (MP-02B): it never stops, pauses,
        # rebuilds, or otherwise touches any engine — running or not.
        # The structural busy guard is retained for compatibility; the
        # stopped-relay requirement is gone. Provider reads run outside
        # App.lock; the commit revalidates before mutating.
        with self.lock:
            if self.operation_busy or project_id in self._busy_projects:
                raise ValueError("Another dashboard operation is already in progress")
            project = next((p for p in self.projects if p["id"] == project_id), None)
            if not project: raise ValueError("Unknown project")
            target_pair = self._active_pair(project)
            target_settings = validate_settings(target_pair)
            baseline = ((target_pair.get("id"), target_settings["planner_url"],
                         target_settings["worker_session"], project.get("active_pair_id")))
        staged_detail = self._fetch_replace_detail(project.get("detail"), target_settings)
        with self.lock:
            project = next((p for p in self.projects if p["id"] == project_id), None)
            if not project: raise ValueError("Unknown project")
            current_pair = self._active_pair(project)
            if project_id in self._busy_projects:
                raise ValueError("Another dashboard operation is already in progress")
            if ((current_pair.get("id"), current_pair.get("planner_url"),
                 current_pair.get("worker_session"), project.get("active_pair_id")) != baseline):
                raise ValueError("Project changed during select; retry")
            project["detail"] = staged_detail
            self._ensure_real_name(project)
            self._write_projects(self.projects, project_id, self.master_worker_session, self.model_allowlist, self.history_retention_days)
            self.selected_project_id = project_id
            self.settings = validate_settings(self._active_pair(project))
            # Mirror, never rebuild: the engine for this project keeps whatever
            # lifecycle state it has (or is created idle if never built).
            self.relay = self._engine_for(project_id)
            return {"ok": True, "settings": self.settings}


    def worker_sessions(self, directory=None, relayx_project=False):
        """Read-only session catalogue for the worker chooser.

        Scoped to one working directory when given, or to the RelayX
        repository when requested; newest first.
        Never raises: failures surface as an error payload, not an exception.
        """
        try:
            listing = getattr(self.adapters, "list_worker_sessions", None)
            if not callable(listing):
                return {"ok": True, "sessions": []}
            if relayx_project:
                directory = str(ROOT)
            sessions = listing(directory or None) or []
            rows = [row for row in sessions if isinstance(row, dict) and row.get("session_id")]
            rows.sort(key=lambda row: row.get("updated") or 0, reverse=True)
            return {"ok": True, "sessions": rows}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _is_dev_picker_noise(name):
        """Return True for snapshots, backups, worktrees, and hidden dirs
        that should not clutter the /dev project picker."""
        low = str(name or "").strip().lower()
        if not low or low.startswith("."):
            return True
        if low.endswith(".worktrees") or "-worktree" in low or "_worktree" in low:
            return True
        if "snapshot" in low or "backup" in low:
            return True
        return False

    def dev_projects(self):
        """Read-only catalogue of real /dev top-level folders for the
        project-name picker. Filters out snapshots, backups, worktrees, and
        hidden directories while preserving any currently configured project
        name. Never raises; an unreadable dev root yields an empty list."""
        try:
            entries = self._dev_dir_names()
            if entries is None:
                return {"ok": True, "projects": []}
            configured = {str(p.get("name") or "") for p in (self.projects or [])}
            filtered = [
                name for name in entries
                if name in configured or not self._is_dev_picker_noise(name)
            ]
            return {"ok": True, "projects": filtered}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _verify_endpoint_pair(self, settings):
        verify_endpoints = getattr(self.adapters, "verify_endpoints", None)
        if callable(verify_endpoints):
            return verify_endpoints(settings["planner"], settings["worker"])
        if settings["planner_kind"] == "opencode":
            return self.adapters.verify_sessions(
                settings["planner_session"], settings["worker_session"])
        return self.adapters.verify(settings["planner_url"], settings["worker_session"])

    def verify(self, data=None, project_id=None):
        # Title-only probe for candidate Planner URLs (draft funnel Verify
        # button): loads the conversation title without requiring a Worker
        # session, mutating nothing, and never gated on automation state.
        explicit_url = str((data or {}).get("planner_url") or "").strip()
        explicit_worker = str((data or {}).get("worker_session") or "").strip()
        explicit_planner_session = str((data or {}).get("planner_session") or "").strip()
        if explicit_url and not explicit_worker and not explicit_planner_session:
            title = self._read_conversation_title(explicit_url)
            conversation_id = explicit_url.rstrip("/").rsplit("/", 1)[-1] or None
            return {"ok": True, "conversation_title": title, "target_kind": "draft",
                    "planner_conversation_id": conversation_id}
        explicit_project_id = project_id or (data or {}).get("project_id") or None
        target_id = explicit_project_id or self.selected_project_id
        target = next((p for p in self.projects if p.get("id") == target_id), None)
        if target is None:
            return {"ok": False, "error": "Unknown project"}
        try:
            explicit = bool(data and (data.get("planner_url") or data.get("planner_session")
                                      or data.get("worker_session") or data.get("planner")))
            stored_pair = (self._pair_for(target, pair_id=(data or {}).get("pair_id"),
                                          slot=(data or {}).get("slot"))
                           or self._active_pair(target))
            settings = validate_settings(data) if explicit else validate_settings(stored_pair)
            # Stored-match (and its title backfill, which opens the stored
            # URL) applies only to an explicitly targeted project. A draft
            # candidate has no project_id and must never be compared
            # against — or spliced into — whichever project is selected.
            stored_endpoints = {
                "planner": _endpoint_descriptor(stored_pair, "planner"),
                "worker": _endpoint_descriptor(stored_pair, "worker")}
            matches_stored = bool(explicit_project_id) and _pair_is_configured(stored_pair) and (
                stored_endpoints["planner"] == settings["planner"]
                and stored_endpoints["worker"] == settings["worker"])
            if explicit and not matches_stored:
                # Candidate pair (unsaved draft edits): identity-check only.
                # No stored mutation, so no stopped-automation gate applies.
                # Operator-triggered browser work still uses the shared queue.
                if (settings["planner"]["kind"] == "chatgpt"
                        or settings["worker"]["kind"] == "chatgpt"):
                    with browser_operation(self.adapters, "verify", {
                            "project_id": target_id,
                            "planner_url": settings["planner_url"],
                            "planner_session": settings["planner_session"],
                            "worker_url": settings["worker_url"],
                            "worker_session": settings["worker_session"]}):
                        result = self._verify_endpoint_pair(settings)
                else:
                    result = self._verify_endpoint_pair(settings)
                if result.get("ok") is not True:
                    raise RuntimeError(result.get("error") or "Connection verification failed")
                return {"ok": True,
                        "conversation_title": (result.get("planner_title")
                                               or self._read_conversation_title(settings["planner_url"])
                                               if settings["planner_kind"] == "chatgpt"
                                               else result.get("planner_title")),
                        **result, "target_kind": "draft"}
            engine = self._engine_for_pair(target_id, pair_id=stored_pair.get("id"))
            if engine.status()["status"] != "stopped":
                raise ValueError("Stop this pair before verifying it")
            with engine._browser_op("verify"):
                result = self._verify_endpoint_pair(settings)
            if result.get("ok") is not True: raise RuntimeError(result.get("error") or "Connection verification failed")
            self.last_error = None
            engine._event("verify", "Planner conversation and Worker session identities verified")
            # Verifying the stored connection also refreshes its stored
            # project detail and backfills a missing pair title;
            # verifying anything else changes nothing. Provider reads run
            # outside App.lock; the file write revalidates under it.
            stored = stored_pair
            staged_detail = self._fetch_replace_detail(stored.get("detail"), stored)
            staged_title = self._obtain_conversation_title(data, settings)
            try:
                with self.lock:
                    current = next((p for p in self.projects if p["id"] == target_id), None)
                    if current is None:
                        return {"ok": True, **result}
                    current_pair = (self._pair_for(current, pair_id=stored.get("id"))
                                    or self._active_pair(current))
                    if (normalize_planner_url(settings["planner_url"]) != normalize_planner_url(current_pair.get("planner_url") or "")
                            or settings["worker_session"].strip() != (current_pair.get("worker_session") or "").strip()):
                        return {"ok": True, **result}
                    if self._active_pair(current) is current_pair:
                        current["detail"] = staged_detail
                    self._ensure_real_name(current)
                    if isinstance(current_pair, dict):
                        if staged_title and staged_title != current_pair.get("title"):
                            # External rename in ChatGPT is the truth;
                            # resync the stored title (numbering reads it).
                            current_pair["title"] = staged_title
                        current_pair["conversation_title"] = current_pair.get("title")
                        worker_title = (staged_detail.get("worker") or {}).get("title")
                        if worker_title:
                            current_pair["worker_title"] = worker_title
                    self._write_projects(self.projects, self.selected_project_id,
                                         self.master_worker_session, self.model_allowlist,
                                         self.history_retention_days)
                    engine._event("verify", f"Project detail refreshed ({self._detail_summary(current['detail'])})")
            except Exception as exc:
                # Detail refresh must never fail a verification, but the
                # persistence failure is surfaced instead of swallowed.
                self.last_error = f"Verify detail refresh failed: {exc}"
            return {"ok": True, "conversation_title": staged_title, **result, "target_kind": "stored"}
        except Exception as exc:
            self.last_error = str(exc)
            try:
                pair_hint = (data or {}).get("pair_id") if isinstance(data, dict) else None
                self._engine_for_pair(target_id, pair_id=pair_hint)._event("verify", str(exc), "error")
            except Exception:
                pass
            return {"ok": False, "error": str(exc)}

    def slot_modules_bulk_save(self, data):
        """Apply loop-detector and/or monitoring config to many slots in one call.

        Per-target results are reported independently: one slot failing
        (unknown project/pair, unconfigured slot, validation, or a
        persistence failure surfaced by the engine setter) never blocks
        the others. Monitoring is applied only after the loop config
        succeeds for that target, matching the page copy-to-all flow.
        """
        data = data or {}
        targets = data.get("targets")
        if not isinstance(targets, list) or not targets:
            raise ValueError("targets must be a non-empty list")
        if len(targets) > 64:
            raise ValueError("too many targets (max 64)")
        loop_config = data.get("loop_config")
        monitoring_config = data.get("monitoring_config")
        if loop_config is None and monitoring_config is None:
            raise ValueError("loop_config or monitoring_config is required")
        results = []
        for target in targets:
            entry = {"project_id": None, "pair_id": None, "ok": False}
            if not isinstance(target, dict):
                entry["error"] = "target must be an object with project_id/pair_id"
                results.append(entry)
                continue
            entry["project_id"] = target.get("project_id")
            entry["pair_id"] = target.get("pair_id")
            try:
                project = next((p for p in self.projects
                                if p.get("id") == entry["project_id"]), None)
                if project is None:
                    raise ValueError("Unknown project")
                pair = (self._pair_for(project, pair_id=entry["pair_id"])
                        if entry["pair_id"] else self._active_pair(project))
                if pair is None:
                    raise ValueError("Unknown pair for this project")
                entry["pair_id"] = pair.get("id")
                engine = self._engine_for_pair(entry["project_id"], pair_id=pair.get("id"))
                entry_ok = True
                if loop_config is not None:
                    loop_result = engine.set_loop_detector_config(loop_config)
                    entry["loop"] = loop_result
                    if not loop_result.get("ok"):
                        entry_ok = False
                        entry["error"] = loop_result.get("error") or "Loop detector config save failed"
                if entry_ok and monitoring_config is not None:
                    mon_result = engine.set_monitoring_config(monitoring_config)
                    entry["monitoring"] = mon_result
                    if not mon_result.get("ok"):
                        entry_ok = False
                        entry["error"] = mon_result.get("error") or "Monitoring config save failed"
                entry["ok"] = entry_ok
            except Exception as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
            results.append(entry)
        return {"ok": True, "all_ok": all(r.get("ok") for r in results), "results": results}

    def stop_all(self):
        """Stop every running slot sequentially; one failure never blocks others.

        Iterates configured pairs (not projects): several slots of one
        project in one Stop-all each stop individually. The stopped
        list carries pair ids (each entry's project is in pair_engines);
        failed entries carry both project_id and pair_id.
        """
        stopped = []
        stopped_detail = []
        failed = []
        targets = []
        for project in list(self.projects):
            for pair in list(project.get("pairs") or []):
                if not _pair_is_configured(pair):
                    continue
                engine = self.engines.get(pair.get("id"))
                if engine is None:
                    continue
                try:
                    status = engine.status().get("status")
                except Exception:
                    status = "running" if getattr(engine, "running", False) else "stopped"
                if status not in ("running", "paused", "starting"):
                    continue
                targets.append((project["id"], pair.get("id")))
        for project_id, pair_id in targets:
            try:
                result = self.mutate("stop", {"project_id": project_id, "pair_id": pair_id})
                if isinstance(result, dict) and result.get("ok") is False:
                    failed.append({"project_id": project_id, "pair_id": pair_id,
                                   "error": result.get("warning") or result.get("error") or "Stop did not complete"})
                else:
                    stopped.append(pair_id)
                    stopped_detail.append({"project_id": project_id, "pair_id": pair_id})
            except Exception as exc:
                failed.append({"project_id": project_id, "pair_id": pair_id, "error": str(exc)})
        message = f"Stopped {len(stopped)} active pair(s)"
        if failed:
            message += f"; {len(failed)} failed"
        return {"ok": not failed, "stopped": stopped, "stopped_detail": stopped_detail,
                "failed": failed, "message": message}

    def shutdown(self, wait_timeout=None):
        """Coordinated, idempotent host shutdown for every engine.

        Signals ALL engines before waiting for any one, preserves operator
        intent and delivery evidence, and never equals pressing Stop.
        """
        with self.lock:
            first = not self._shutting_down
            self._shutting_down = True
        engines = list(self.engines.values())
        if first:
            for engine in engines:
                try:
                    engine.request_shutdown()
                except Exception:  # noqa: BLE001 - one engine must not block others
                    pass
        timeout = SHUTDOWN_WAIT_TIMEOUT if wait_timeout is None else wait_timeout
        deadline = time.monotonic() + timeout
        results = []
        for engine in engines:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                results.append(engine.await_shutdown(remaining))
            except Exception as exc:  # noqa: BLE001 - recorded, never silent
                results.append({"ok": False, "error": str(exc)})
        incomplete = [row for row in results if not row.get("ok")]
        return {"ok": not incomplete, "engines": results, "incomplete": incomplete,
                "already": not first,
                "message": (None if not incomplete else
                            f"{len(incomplete)} engine(s) still terminating; runtime "
                            "ownership is retained")}

    def await_shutdown_settlement(self, poll=1.0, report_every=30.0):
        """Wait (non-destructively) until every engine loop has quiesced.

        Keeps runtime ownership while termination is unverified; reports the
        blocking pairs periodically instead of waiting silently.
        """
        last = 0.0
        while True:
            engines = [engine for engine in list(self.engines.values())
                       if getattr(engine, "thread", None) is not None and engine.thread.is_alive()]
            if not engines:
                return {"ok": True}
            if time.monotonic() - last >= report_every:
                last = time.monotonic()
                names = ", ".join(str(engine.pair_id or "pair") for engine in engines)
                print(f"Waiting for {len(engines)} browser adapter operation(s) to terminate "
                      f"({names}); runtime ownership is retained. Forced SIGKILL is outside "
                      "the graceful-shutdown guarantee.", flush=True)
            time.sleep(poll)

    def prompts(self):
        """Operator prompt files: prompts/ (to Planner) and prompts/worker/ (to Worker)."""
        def load(subdir):
            entries = []
            folder = ROOT / "prompts" / subdir if subdir else ROOT / "prompts"
            try:
                files = sorted(folder.glob("*.txt")) if folder.is_dir() else []
            except OSError:
                files = []
            for path in files:
                try:
                    text = path.read_text(encoding="utf8").strip()
                except (OSError, UnicodeDecodeError):
                    continue
                if not text:
                    continue
                stem = path.stem
                label = stem.replace("-", " ").strip()
                label = label[:1].upper() + label[1:] if label else stem
                rel_path = f"{subdir}/{path.name}" if subdir else path.name
                entries.append({"id": stem, "label": label, "path": rel_path, "text": text})
            return entries

        return {"prompts": load(""), "worker_prompts": load("worker")}

    def _job_queue_entries(self):
        text = self.progress_path.read_text(encoding="utf8")
        data = yaml.safe_load(text) or {}
        indexed = []
        for index, job in enumerate(data.get("jobs") or []):
            if not isinstance(job, dict) or job.get("status") == "fully_accepted":
                continue
            prio = job.get("priority") or {}
            val = prio.get("value") if isinstance(prio, dict) else None
            # Only Owner-recorded numeric priorities rank ahead of documented
            # order; planner-set values are proposals and null owner_direct
            # provenance carries no rank (queue-ordering agreement 2027-01-01).
            ranked = (isinstance(val, int) and not isinstance(val, bool) and val >= 1
                      and isinstance(prio, dict)
                      and prio.get("set_by") in ("user", "owner_direct"))
            indexed.append(((0, val, index) if ranked else (1, 0, index), job))
        indexed.sort(key=lambda item: item[0])
        entries = []
        for _key, job in indexed:
            prio = job.get("priority") or {}
            entries.append({
                "id": job.get("id"),
                "title": job.get("title") or job.get("id") or "",
                "status": job.get("status") or "",
                "priority_value": prio.get("value") if isinstance(prio, dict) else None,
                "priority_set_by": prio.get("set_by") if isinstance(prio, dict) else None,
            })
        return text, entries

    def job_queue(self):
        with self._job_queue_lock:
            _text, entries = self._job_queue_entries()
        return {"ok": True, "jobs": entries}

    def reorder_job_queue(self, order):
        """Persist queue order as explicit priority values (1..n, user-set).

        Targeted line edits only: each job's priority value/set_by lines
        are rewritten in place and the result is YAML-validated before an
        atomic replace, so register formatting/comments elsewhere are
        untouched. Fully accepted jobs are not listed and never edited.
        """
        if (not isinstance(order, list) or not order
                or not all(isinstance(x, str) and x.strip() for x in order)):
            raise ValueError("order must be a non-empty list of job ids")
        if len(set(order)) != len(order):
            raise ValueError("order contains duplicates")
        with self._job_queue_lock:
            text, entries = self._job_queue_entries()
            current = [entry["id"] for entry in entries]
            if set(order) != set(current):
                raise ValueError("order must list every incomplete job exactly once")
            lines = text.splitlines()
            for position, job_id in enumerate(order, start=1):
                seg = next(i for i, l in enumerate(lines) if l.strip() == f"- id: {job_id}")
                seg_end = next(
                    i for i in range(seg + 1, len(lines))
                    if lines[i].startswith("- id: ") or lines[i].startswith("blockers:"))
                pi = next(i for i in range(seg, seg_end) if lines[i].strip() == "priority:")
                vi, si = pi + 1, pi + 2
                if not lines[vi].strip().startswith("value:"):
                    raise ValueError(f"job {job_id} has no priority value field")
                lines[vi] = f"    value: {position}"
                if lines[si].strip().startswith("set_by:"):
                    lines[si] = "    set_by: user"
            new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
            yaml.safe_load(new_text)
            fd, temporary = tempfile.mkstemp(
                prefix=".progress-", dir=str(self.progress_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf8") as stream:
                    stream.write(new_text)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, self.progress_path)
            finally:
                try: os.unlink(temporary)
                except FileNotFoundError: pass
            _text2, refreshed = self._job_queue_entries()
        return {"ok": True, "jobs": refreshed}

    def prompt_save(self, data):
        """Save one prompt template; path containment enforced inside prompts/."""
        data = data or {}
        rel = str(data.get("path") or "").strip()
        text = data.get("text")
        if not rel or text is None:
            raise ValueError("path and text are required")
        rel = rel.replace("\\", "/")
        if rel.startswith("/") or ".." in rel.split("/"):
            raise ValueError("path must stay inside the prompts folder")
        folder = ROOT / "prompts"
        target = (folder / rel).resolve()
        prompts_root = folder.resolve()
        worker_root = (folder / "worker").resolve()
        allowed = target == prompts_root or prompts_root in target.parents
        allowed_worker = worker_root in target.parents or target == worker_root
        if not (allowed or allowed_worker):
            raise ValueError("path must stay inside the prompts folder")
        if target.suffix != ".txt" or not target.name:
            raise ValueError("only .txt template files can be saved")
        if not target.is_file():
            raise ValueError("template file not found")
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".txt", dir=target.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf8") as fh:
                    fh.write(text)
                os.replace(tmp_name, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            raise ValueError(f"could not write template: {exc}") from exc
        return self.prompts()

    def prompt_create(self, data):
        """Create a new .txt prompt template inside prompts/ or prompts/worker/."""
        data = data or {}
        seat = str(data.get("seat") or "planner").strip().lower()
        if seat not in ("planner", "worker"):
            raise ValueError("seat must be planner or worker")
        raw_name = str(data.get("name") or data.get("path") or "").strip()
        text_body = data.get("text")
        if text_body is None or not str(text_body).strip():
            raise ValueError("template text is required")
        if raw_name.endswith(".txt"):
            raw_name = raw_name[:-4]
        raw_name = raw_name.replace("\\", "/").split("/")[-1]
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw_name).strip("-._").lower()
        if not slug:
            raise ValueError("valid template name is required")
        folder = ROOT / "prompts" / "worker" if seat == "worker" else ROOT / "prompts"
        folder.mkdir(parents=True, exist_ok=True)
        target = (folder / f"{slug}.txt").resolve()
        root_resolved = folder.resolve()
        if root_resolved not in target.parents:
            raise ValueError("path must stay inside the prompts folder")
        try:
            with open(target, "x", encoding="utf8") as fh:
                fh.write(str(text_body))
        except FileExistsError:
            raise ValueError(f"template already exists: {slug}.txt")
        except OSError as exc:
            raise ValueError(f"could not create template: {exc}") from exc
        return self.prompts()

    def prompt_delete(self, data):
        """Delete one .txt prompt template inside prompts/ or prompts/worker/."""
        data = data or {}
        rel = str(data.get("path") or "").strip().replace("\\", "/")
        if not rel:
            raise ValueError("path is required")
        if rel.startswith("/") or ".." in rel.split("/"):
            raise ValueError("path must stay inside the prompts folder")
        folder = ROOT / "prompts"
        target = (folder / rel).resolve()
        prompts_root = folder.resolve()
        if prompts_root not in target.parents:
            raise ValueError("path must stay inside the prompts folder")
        if target.suffix != ".txt" or not target.is_file():
            raise ValueError("template file not found")
        try:
            target.unlink()
        except OSError as exc:
            raise ValueError(f"could not delete template: {exc}") from exc
        return self.prompts()

    def _sweep_stale_journal_temps(self):
        """Remove crashed-write .pair-journal-* temps older than an hour.

        _write_pair_journal unlinks its temp on clean paths; a kill or
        power loss mid-write leaves orphans behind (one reached 16MB).
        The conservative age gate never touches another live writer's
        in-flight temp.
        """
        cutoff = time.time() - 3600
        try:
            candidates = list(self.runtime.glob(".pair-journal-*"))
        except OSError:
            return
        for path in candidates:
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    def worker_models(self, project_id=None, pair_id=None, refresh=False):
        """Installed Worker models plus the selected pair's current override."""
        models = self._cached_worker_models(force=refresh)
        current = None
        if project_id:
            try:
                project = next((p for p in self.projects if p.get("id") == project_id), None)
                pair = (self._pair_for(project, pair_id=pair_id) if pair_id and project
                        else (self._active_pair(project) if project else None))
                _pair_key = pair.get("id") if pair else None
                engine = (self.engines or {}).get(_pair_key) if _pair_key else None
                current = getattr(engine, "worker_model", None)
                if not current and pair:
                    current = _journal_worker_model(
                        self.runtime, pair.get("planner_url"), pair.get("worker_session"),
                        pair.get("planner_kind"), pair.get("planner_session"),
                        pair.get("worker_kind"), pair.get("worker_url"))
            except Exception:
                current = None
        return {"models": models, "current": current,
                "allowlist": list(self.model_allowlist or [])}

    def _cached_worker_models(self, force=False):
        """Installed Worker models, cached 30s per runtime.

        `opencode models` shells out per call; the Agents tab renders once
        per slot row and per selected slot, so uncached calls multiplied.
        Single-flight under a lock; failures are not cached.
        """
        fn = getattr(self.adapters, "list_worker_models", None)
        if not callable(fn):
            return []
        now = time.time()
        cache = getattr(self, "_worker_model_cache", None)
        if not force and cache is not None and now - cache[0] < 30.0:
            return list(cache[1])
        with self._worker_models_lock:
            now = time.time()
            cache = getattr(self, "_worker_model_cache", None)
            if not force and cache is not None and now - cache[0] < 30.0:
                return list(cache[1])
            try:
                models = [str(m).strip() for m in (fn() or []) if str(m).strip()]
            except Exception:
                return []
            self._worker_model_cache = (now, models)
            return list(models)

    def test_worker_model(self, model, session_id=None):
        """Probe one provider/model[#variant] using a dedicated OpenCode session."""
        raw = str(model or "").strip()
        base, _, variant = raw.partition("#")
        base = base.strip()
        variant = variant.strip()
        parts = base.split("/")
        if len(parts) < 2 or not all(parts) or any(ch.isspace() for ch in base):
            return {"ok": False, "model": raw, "latency_ms": 0, "detail": "Expected provider/model[#variant]"}
        canonical = f"{base}#{variant}" if variant else base
        target_session = str(session_id if session_id not in (None, "") else getattr(self, "model_test_session", "") or "").strip()
        if not target_session:
            return {"ok": False, "model": canonical, "latency_ms": 0,
                    "detail": "Set a Test session ID before testing so OpenCode does not create new sessions."}
        if not _valid_session_id(target_session):
            return {"ok": False, "model": canonical, "latency_ms": 0,
                    "detail": "Test session ID must be a single session id without whitespace."}
        custom = getattr(self.adapters, "test_worker_model", None)
        if callable(custom):
            with self._model_test_lock:
                res = custom(canonical)
            if isinstance(res, dict):
                return {"ok": bool(res.get("ok")), "model": canonical,
                        "latency_ms": int(res.get("latency_ms") or 0),
                        "detail": str(res.get("detail") or ("OK" if res.get("ok") else "Failed"))[:300]}
        with self._model_test_lock:
            return self._run_model_test_session(canonical, base, variant, target_session)

    def _run_model_test_session(self, canonical, base, variant, target_session):
        """Serialize probes so every new test stops the previous test first."""
        opencode_bin = getattr(self.adapters, "opencode_bin", "opencode")
        runner = getattr(self.adapters, "runner", subprocess.run)
        interrupt_command = [
            opencode_bin, "api", "post",
            f"/api/session/{target_session}/interrupt",
        ]
        try:
            interrupted = runner(interrupt_command, capture_output=True, text=True,
                                 timeout=10, env=os.environ.copy())
        except subprocess.TimeoutExpired:
            return {"ok": False, "model": canonical, "latency_ms": 0,
                    "detail": "Could not stop the previous model test within 10s; new test was not started."}
        except Exception as exc:
            return {"ok": False, "model": canonical, "latency_ms": 0,
                    "detail": f"Could not stop the previous model test; new test was not started: {str(exc)[:220]}"}
        if getattr(interrupted, "returncode", 1) != 0:
            detail = (getattr(interrupted, "stderr", "") or getattr(interrupted, "stdout", "")
                      or f"Exit {getattr(interrupted, 'returncode', 1)}").strip()
            return {"ok": False, "model": canonical, "latency_ms": 0,
                    "detail": f"Could not stop the previous model test; new test was not started: {detail[-220:]}"}
        command = [opencode_bin, "run", "--session", target_session, "--format", "json", "-m", base]
        if variant:
            command += ["--variant", variant]
        command.append("Reply with OK")
        started = time.monotonic()
        try:
            result = runner(command, capture_output=True, text=True, timeout=120, env=os.environ.copy())
        except subprocess.TimeoutExpired:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            try:
                runner(interrupt_command, capture_output=True, text=True, timeout=10, env=os.environ.copy())
            except Exception:
                pass
            return {"ok": False, "model": canonical, "latency_ms": elapsed_ms,
                    "detail": "Timed out after 120s; the test session was interrupted."}
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {"ok": False, "model": canonical, "latency_ms": elapsed_ms, "detail": str(exc)[:300]}
        elapsed_ms = int((time.monotonic() - started) * 1000)
        rc = getattr(result, "returncode", 1)
        if rc == 0:
            return {"ok": True, "model": canonical, "latency_ms": elapsed_ms, "detail": "OK"}
        detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or f"Exit {rc}").strip()
        return {"ok": False, "model": canonical, "latency_ms": elapsed_ms, "detail": detail[-300:]}

    def _runtime_default_action(self, action, data):
        """Save/clear/reset per-section 'my default' Runtime baselines.

        Save snapshots the currently effective setting; Reset restores
        the baseline when one is saved and factory defaults otherwise.
        Both sections apply live exactly like a normal settings save.
        """
        section = str((data or {}).get("section") or "")
        sections = {
            "transport_queue_tuning": ("transport_queue_default", "transport_queue_tuning",
                                       _validate_transport_queue_tuning),
            "engine_behavior": ("engine_behavior_default", "engine_behavior",
                                _validate_engine_behavior),
        }
        if section not in sections:
            raise ValueError("Unknown runtime default section: " + (section or "(missing)"))
        default_attr, value_key, validator = sections[section]
        with self.lock:
            restored = False
            if action == "runtime_default_save":
                complete = validator(getattr(self, value_key, None))
                setattr(self, default_attr, {"saved_at": time.time(), value_key: complete})
                message = f"Current {section} saved as your default; Reset now returns to it"
            elif action == "runtime_default_clear":
                setattr(self, default_attr, None)
                message = f"Your {section} default cleared; Reset uses factory defaults again"
            elif action == "runtime_factory_reset":
                # Always available, even with a baseline saved; the
                # baseline itself is kept (Clear removes it explicitly).
                setattr(self, value_key, validator(None))
                if section == "transport_queue_tuning":
                    self._apply_transport_queue_tuning()
                else:
                    self._apply_engine_behavior()
                message = f"{section} reset to factory defaults"
            else:  # runtime_default_reset
                baseline = getattr(self, default_attr, None)
                raw = baseline.get(value_key) if isinstance(baseline, dict) else None
                setattr(self, value_key, validator(raw))
                if section == "transport_queue_tuning":
                    self._apply_transport_queue_tuning()
                else:
                    self._apply_engine_behavior()
                restored = raw is not None
                message = (f"{section} reset to your saved default" if restored
                           else f"{section} reset to factory defaults")
            self._write_projects(self.projects, self.selected_project_id,
                                 self.master_worker_session, self.model_allowlist,
                                 self.history_retention_days,
                                 self.background_submission, self.background_method)
            self.last_error = None
            baseline = getattr(self, default_attr, None)
            return {"ok": True, "section": section,
                    value_key: dict(getattr(self, value_key)),
                    default_attr: dict(baseline) if isinstance(baseline, dict) else None,
                    "restored_to_my_default": restored,
                    "message": message}

    def _engine_behavior_backup_action(self, action, data):
        name = str((data or {}).get("name") or "").strip()
        if not name or len(name) > 40:
            raise ValueError("Backup name is required (40 characters max)")
        with self.lock:
            backups = [dict(b) for b in (getattr(self, "engine_behavior_backups", []) or [])
                       if isinstance(b, dict)]
            if action == "engine_behavior_backup_save":
                behavior = _validate_engine_behavior(getattr(self, "engine_behavior", None))
                backups = [b for b in backups if b.get("name") != name]
                backups.append({"name": name, "saved_at": time.time(), "behavior": behavior})
                backups = backups[-10:]
                message = f"Engine behavior backup saved: {name}"
            elif action == "engine_behavior_backup_restore":
                found = next((b for b in backups if b.get("name") == name), None)
                if found is None:
                    raise ValueError(f"Unknown engine behavior backup: {name}")
                self.engine_behavior = _validate_engine_behavior(found.get("behavior"))
                self._apply_engine_behavior()
                message = f"Engine behavior backup restored: {name}"
            elif action == "engine_behavior_backup_delete":
                kept = [b for b in backups if b.get("name") != name]
                if len(kept) == len(backups):
                    raise ValueError(f"Unknown engine behavior backup: {name}")
                backups = kept
                message = f"Engine behavior backup deleted: {name}"
            else:
                raise ValueError(f"Unknown engine behavior backup action: {action}")
            self.engine_behavior_backups = backups
            self._write_projects(self.projects, self.selected_project_id,
                                 self.master_worker_session, self.model_allowlist,
                                 self.history_retention_days,
                                 self.background_submission, self.background_method)
            self.last_error = None
            return {"ok": True, "engine_behavior": dict(self.engine_behavior),
                    "engine_behavior_backups": [
                        {"name": b.get("name"), "saved_at": b.get("saved_at")} for b in backups],
                    "message": message}

    def _start_new_session(self, project, pair, engine, data):
        """Create the next planner session for this slot and switch to it.

        Pinned by mutate() on project+pair. The converted kickstart (the
        operator message plus dynamic RelayX context) is the created
        conversation's first message; admission then consumes its reply
        (consume_existing_prompt) instead of baselining it away. Failures
        before the binding write leave the current binding untouched; the
        created URL is named in the error either way.
        """
        project_id = project.get("id")
        pair_key = pair.get("id") or project_id
        if getattr(engine, "planner_kind", "chatgpt") != "chatgpt" or not engine.planner_url:
            raise ValueError("New session creation requires a ChatGPT planner on this slot")
        create_fn = getattr(self.adapters, "create_planner_session", None)
        rename_fn = getattr(self.adapters, "rename_planner_session", None)
        if not callable(create_fn) or not callable(rename_fn):
            raise ValueError("Planner session creation is not available in this runtime")
        if getattr(engine, "running", False):
            try:
                live_status = engine.status() or {}
            except Exception:
                live_status = {}
            if live_status.get("pending") or live_status.get("unresolved"):
                raise ValueError("Pause or stop this slot first; a running delivery must reach a safe boundary before switching sessions")
        message = str((data or {}).get("message") or "").strip()
        if len(message) > 4000:
            raise ValueError("message must be text of at most 4000 characters")
        expected_title = str((data or {}).get("expected_title") or "").strip() or None
        used_titles = []
        for entry in project.get("pairs") or []:
            if isinstance(entry, dict):
                used_titles += [entry.get("title"), entry.get("conversation_title")]
        for entry in project.get("archived_pairs") or []:
            if isinstance(entry, dict):
                used_titles += [entry.get("title"), entry.get("conversation_title")]
        gpt_base = _gpt_base_url(engine.planner_url)
        sidebar_rows = []
        list_titles_fn = getattr(self.adapters, "list_planner_titles", None)
        if callable(list_titles_fn):
            # Best-effort live sidebar scan. The owner often pre-creates
            # the next-numbered conversation and prepares it for the next
            # job; numbering is current+1 and that existing conversation
            # is REUSED (bound as-is) instead of creating a new one
            # beyond the sidebar maximum.
            try:
                with engine._browser_op("session-titles"):
                    sidebar_rows = [row for row in (list_titles_fn(gpt_base) or [])
                                    if isinstance(row, dict)]
            except Exception:
                sidebar_rows = []
        # Duplicate titles are legal in ChatGPT (titles are labels, URLs
        # are identity): keep EVERY url per title so a prepared duplicate
        # is never hidden behind the bound conversation with that name.
        sidebar_by_title = {}
        for row in sidebar_rows:
            clean = _usable_conversation_title(row.get("title"))
            url = str(row.get("url") or "")
            if clean and url:
                urls = sidebar_by_title.setdefault(clean.casefold(), [])
                if url not in urls:
                    urls.append(url)
        bound_urls = set()
        known_url_set = set()
        for proj in self.projects or []:
            for entry in proj.get("pairs") or []:
                if isinstance(entry, dict) and entry.get("planner_url"):
                    bound_urls.add(str(entry["planner_url"]))
                    known_url_set.add(str(entry["planner_url"]))
            for entry in proj.get("archived_pairs") or []:
                if isinstance(entry, dict) and entry.get("planner_url"):
                    known_url_set.add(str(entry["planner_url"]))
        current_title = _usable_conversation_title(
            pair.get("title") or pair.get("conversation_title"))
        title = next_session_title(project.get("name"), pair.get("slot"),
                                   pair.get("name"), used_titles,
                                   current_title=current_title)
        reuse_url = None
        # Prepared queue first: the lowest sidebar number for this
        # prefix whose conversation RelayX has never bound (the owner
        # pre-creates these for upcoming jobs). Reusing it beats
        # creating current+1 beyond it. Archived/bound conversations
        # are known and never reselected.
        _head, _sep, _tail = title.rpartition("-")
        prepared = []
        if _tail.isdigit():
            for clean_title, urls in sidebar_by_title.items():
                p_head, _s, p_tail = clean_title.rpartition("-")
                if p_head.casefold() == _head.casefold() and p_tail.isdigit():
                    for url in urls:
                        if url not in known_url_set:
                            prepared.append((int(p_tail), clean_title, url))
            prepared.sort()
        if prepared:
            _num, clean_title, reuse_url = prepared[0]
            title = f"{_head}-{_num}"
        else:
            for _attempt in range(50):
                title_urls = sidebar_by_title.get(title.casefold()) or []
                existing_url = next((u for u in title_urls if u not in bound_urls), None)
                if existing_url:
                    reuse_url = existing_url
                    break
                if title_urls:
                    head, _sep2, tail = title.rpartition("-")
                    if not tail.isdigit():
                        break
                    title = f"{head}-{int(tail) + 1}"
                    continue
                break
        if expected_title and expected_title != title:
            # Same prefix = same intended next session (exact number is
            # derived deterministically from current+1 and reuse/bound
            # checks); a different prefix is a genuine move to reconfirm.
            def _head(value):
                head, sep, tail = str(value).rpartition("-")
                return head if sep and tail.isdigit() else str(value)
            if _head(expected_title).casefold() != _head(title).casefold():
                raise ValueError(f"Proposed next session title changed (now {title}); retry to confirm")
        behavior = _validate_engine_behavior(getattr(self, "engine_behavior", None))
        try:
            counters = (engine.status() or {}).get("counters") or {}
        except Exception:
            counters = {}
        previous_title = _usable_conversation_title(
            pair.get("title") or pair.get("conversation_title"))
        slot_label = pair.get("name") or pair.get("slot") or "slot"
        if message:
            kickstart = _new_session_kickoff_text(
                message, project.get("name"), pair.get("slot"), slot_label,
                previous_title, counters.get("total_cycle_count"),
                pair.get("worker_title") or pair.get("worker_session"))
        elif behavior.get("kickoff_prompt_text"):
            kickstart = behavior["kickoff_prompt_text"]
        else:
            kickstart = _new_session_kickoff_text(
                "", project.get("name"), pair.get("slot"), slot_label,
                previous_title, counters.get("total_cycle_count"),
                pair.get("worker_title") or pair.get("worker_session"))
        worker_session = pair.get("worker_session") or engine.worker_session
        heal = bool(behavior.get("start_heal_preflight", True))
        self._host_begin_admission(pair_key)
        created_url = None
        rotated = False
        has_reply = True
        try:
            if reuse_url:
                created_url = reuse_url
                # Prepared conversation: if it already has an assistant
                # reply, admission consumes it; if it is still empty,
                # the converted kickstart is sent as its first message
                # (stopped: via start kickoff_prompt; running: via the
                # durable operator queue after the swap below).
                probe_fn = getattr(self.adapters, "planner_latest", None)
                has_reply = False
                if callable(probe_fn):
                    try:
                        with engine._browser_op("session-probe"):
                            latest = probe_fn(created_url)
                        rows = latest if isinstance(latest, list) else [latest]
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            blocks = row.get("writing_blocks") or []
                            if str(row.get("text") or "").strip() or any(str(b).strip() for b in blocks):
                                has_reply = True
                                break
                    except Exception:
                        has_reply = False
            else:
                with engine._browser_op("session-create"):
                    created = create_fn(gpt_base, kickstart)
                    created_url = str((created or {}).get("url") or "")
                    if not created_url:
                        raise ValueError("Planner session creation returned no conversation URL")
                    if _gpt_base_url(created_url) != gpt_base:
                        raise ValueError("Created session is outside the project GPT; binding unchanged")
                    renamed = rename_fn(created_url, title)
                    actual = _usable_conversation_title((renamed or {}).get("title"))
                    if actual != title:
                        raise ValueError(f"Session rename did not verify exact title {title} (got {actual or 'none'})")
            with self.lock:
                stored_project = next((p for p in self.projects if p.get("id") == project_id), project)
                stored_pair = self._pair_for(stored_project, pair_id=pair_key) or pair
                # Release, do not archive: the previous conversation stays
                # in the ChatGPT sidebar as a reusable prepared session
                # (owner pre-creates them for upcoming jobs). Archiving
                # it would permanently exclude its URL from the reuse
                # pool. Evidence of the release is the journal/activity
                # event recorded after the switch below.
                pass
                stored_pair["planner_url"] = created_url
                stored_pair["title"] = title
                stored_pair["conversation_title"] = title
                self._write_projects(self.projects, self.selected_project_id,
                                     self.master_worker_session, self.model_allowlist,
                                     self.history_retention_days,
                                     self.background_submission, self.background_method)
            rotated = True
            was_running = bool(engine.running)
            swap_result = engine.swap_connection(created_url, worker_session, kickoff=False,
                                   heal=heal, consume_existing_prompt=has_reply)
            if not (swap_result and swap_result.get("ok", True)):
                swap_status = (swap_result or {}).get("status") or "not ok"
                raise ValueError(f"Relay switch refused ({swap_status}); binding already rotated to the new session")
            if was_running:
                if not has_reply:
                    engine.send_operator_planner_message(kickstart)
            else:
                shared = self._planner_shared_with_other_pair(project_id, pair_key)
                engine.start(kickoff=not has_reply, heal=heal, shared_planner=shared,
                             kickoff_prompt=(kickstart if not has_reply else None),
                             consume_existing_prompt=has_reply)
        except Exception as exc:
            if created_url and not rotated:
                raise ValueError(f"New session created at {created_url} but switch failed ({exc}); binding unchanged")
            if rotated:
                raise ValueError(f"Binding rotated to {created_url or title} but relay switch failed ({exc}); press Start to admit the new session")
            raise
        finally:
            self._host_end_admission(pair_key)
        self.last_error = None
        try:
            engine._event("session",
                          f"Released previous planner session {previous_title or 'unknown'} "
                          "without archiving; conversation remains in the ChatGPT sidebar for reuse")
        except Exception:
            pass
        return {"ok": True, "status": "running", "project_id": project_id,
                "pair_id": pair_key, "session_title": title,
                "planner_url": created_url, "reused_existing": bool(reuse_url),
                "message": f"Switched to new planner session {title}"}

    def mutate(self, action, data=None):
        # Every mutating dashboard action targets one explicit project
        # and, when pair_id is given, one explicit slot of that project,
        # pinned at entry: later selection changes cannot redirect it.
        # Omitted pair_id means the project's active pair (legacy).
        # Lifecycle concurrency is tracked per pair so one slot's (or
        # project's) operation never blocks another's (MP-02B + slots).
        data = data or {}
        if action in ("start", "resume") and getattr(self, "_shutting_down", False):
            raise ValueError("Host shutdown in progress; no new relay operations")
        if action == "verify" and str(data.get("planner_url") or "").strip() and not data.get("project_id"):
            # Draft/candidate verify (Add-project funnel Verify button):
            # the entered URL is the target — never the selected project.
            # No stored read/write and no busy-pin on the selected project.
            result = self.verify(data, project_id=None)
            if not result.get("ok"):
                raise ValueError(result.get("error") or "Connection verification failed")
            return {"message": "Planner conversation and Worker session identities verified", **result}
        if action in ("engine_behavior_backup_save", "engine_behavior_backup_restore",
                      "engine_behavior_backup_delete"):
            return self._engine_behavior_backup_action(action, data)
        if action in ("runtime_default_save", "runtime_default_clear", "runtime_default_reset",
                      "runtime_factory_reset"):
            return self._runtime_default_action(action, data)
        # Automated/operational mutations must pin their target project.
        # The selected-project fallback below is retained only so unknown
        # actions keep their existing error path; it must never silently
        # retarget a mutation to whichever project is selected (observed
        # live: a Recovery Agent session acting on the selected project
        # started/stopped Bot while resolving an OdareHub escalation).
        _PINNED = _PINNED_ACTIONS
        if action in _PINNED and not data.get("project_id"):
            raise ValueError(f"project_id is required for {action}; automated mutations must pin their target project")
        if action == "verify" and not data.get("project_id"):
            raise ValueError("project_id is required to verify a stored connection")
        project_id = data.get("project_id") or self.selected_project_id
        project = next((p for p in self.projects if p.get("id") == project_id), None)
        if project is None:
            raise ValueError("Unknown project")
        requested_pair_id = data.get("pair_id") or None
        if requested_pair_id:
            pair = self._pair_for(project, pair_id=requested_pair_id)
            if pair is None:
                raise ValueError("Unknown pair for this project")
        else:
            pair = self._active_pair(project)
        pair_key = pair.get("id") or project_id
        is_active_pair = pair.get("id") == self._active_pair(project).get("id")
        with self.lock:
            # Stop/pause and transport-queue overrides are safety actions:
            # a queued or wedged operation holding the busy marker must
            # not be able to block them — setting the stop event is what
            # cancels the queued work.
            if action not in ("stop", "emergency_stop", "pause",
                              "cancel_transport_waiter", "retire_transport_owner",
                              "clear_termination_fence",
                              "send_planner_message", "send_worker_message") and (
                    pair_key in self._busy_pairs or project_id in self._busy_projects):
                # Record the rejection for per-pair/project attribution:
                # a repeated click while an operation is in flight must
                # be visible in status, not silently dropped (MP-02E.5).
                # A manually pinned project busy (save/activate in
                # flight) still blocks every slot of that project.
                message = "Another dashboard operation is already in progress on this project"
                self._pair_errors[pair_key] = message
                self._project_errors[project_id] = message
                self.last_error = message
                raise ValueError(message)
            self._busy_pairs.add(pair_key)
        self._pair_errors.pop(pair_key, None)
        if is_active_pair:
            self._project_errors.pop(project_id, None)
        try:
            # Candidate verify for an unconfigured pair must not need an
            # engine: _engine_for_pair refuses unconfigured pairs, which
            # would fail the verify before app.verify can take its
            # candidate path (and block the drawer Save gate forever).
            engine = None
            if action != "verify" or _pair_is_configured(pair):
                engine = self._engine_for_pair(project_id, pair_id=pair_key)
            if action == "verify":
                result = self.verify(data, project_id=project_id)
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "Connection verification failed")
                return {"message": "Planner conversation and Worker session identities verified", **result}
            if action == "refresh_planner":
                with engine._browser_op("refresh"):
                    self.adapters.refresh_planner(
                        engine.planner_url,
                        owner=self._transport_owner(engine, "refresh", project_id))
                engine._event("verify", "Planner tab refreshed by operator")
                return {"ok": True, "planner_refreshed": True, "project_id": project_id,
                        "pair_id": pair_key,
                        "message": "Planner tab reloaded; conversation identity re-verified"}
            if action == "open_planner":
                with engine._browser_op("open"):
                    result = self.adapters.open_planner(
                        engine.planner_url,
                        owner=self._transport_owner(engine, "open", project_id),
                        foreground=True)
                engine._event("open", "Planner tab opened by operator")
                message = ("Planner tab opened in RelayX's browser and brought to the front" if result.get("opened")
                           else "Planner tab was already open in RelayX's browser; brought to the front")
                return {"ok": True, **result, "project_id": project_id,
                        "pair_id": pair_key, "message": message}
            if action == "reopen_planner":
                # Operator recovery for a wedged Planner tab: close and
                # reopen only this pair's conversation tab, under the same
                # transport ownership and load-limit/reload budget checks
                # as refresh. ChatGPT planner endpoints only.
                if getattr(engine, "planner_kind", "chatgpt") != "chatgpt" or not engine.planner_url:
                    raise ValueError("Close & reopen requires a ChatGPT Planner endpoint on this pair")
                with engine._browser_op("reopen"):
                    self.adapters.reopen_planner(
                        engine.planner_url,
                        owner=self._transport_owner(engine, "reopen", project_id))
                engine._event("open", "Planner tab closed and reopened by operator")
                return {"ok": True, "planner_reopened": True, "project_id": project_id,
                        "pair_id": pair_key,
                        "message": "Planner tab closed and reopened; conversation identity re-verified"}
            if action == "close_planner_tabs":
                # Operator close of every tab for this pair's Planner
                # conversation (SVG node menu): server-derived URL only,
                # ChatGPT planner endpoints only, under transport
                # ownership with adapter preflight (identity/draft/
                # streaming) before any close. No reload, so no
                # load-limit check; partial results are reported as-is.
                if getattr(engine, "planner_kind", "chatgpt") != "chatgpt" or not engine.planner_url:
                    raise ValueError("Close Planner tabs requires a ChatGPT Planner endpoint on this pair")
                with engine._browser_op("close-tabs"):
                    result = self.adapters.close_planner_tabs(
                        engine.planner_url,
                        owner=self._transport_owner(engine, "close-tabs", project_id))
                if result.get("ok"):
                    message = (f"Closed {result.get('closed', 0)} Planner tab(s) "
                               "for this conversation")
                elif result.get("refused"):
                    reasons = ", ".join(sorted(set(result.get("refusals") or []))) or "unsafe tab state"
                    message = f"Close refused before any tab was closed ({reasons})"
                else:
                    message = (f"Closed {result.get('closed', 0)} of {result.get('candidates', 0)} "
                               f"Planner tab(s); {result.get('remaining', 0)} remain")
                engine._event("open", message)
                return {"ok": bool(result.get("ok")), **result, "project_id": project_id,
                        "pair_id": pair_key, "message": message}
            if action == "allow_duplicate":
                result = engine.allow_duplicate_prompt()
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "No suppressed duplicate prompt to allow")
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "send_worker_message":
                result = engine.send_operator_worker_message(
                    data.get("message"), data.get("template_id"))
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "answer_worker_question":
                result = engine.answer_pending_worker_question(
                    answers=data.get("answers"),
                    option_label=(data.get("option_label") or data.get("option")
                                  or data.get("answer_text")),
                    form_id=data.get("form_id"))
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "send_planner_message":
                result = engine.send_operator_planner_message(
                    data.get("message"), data.get("template_id"))
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "monitoring_config_save":
                result = engine.set_monitoring_config(data.get("config"))
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "Monitoring config save failed")
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "loop_detector_config_save":
                result = engine.set_loop_detector_config(data.get("config"))
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "Loop detector config save failed")
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "loop_detector_notify":
                result = engine.notify_loopguard_ends(manual=True)
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "Loop detector notify failed")
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "loop_detector_reset":
                result = engine.reset_loop_detector()
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "Loop detector reset failed")
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "start_new_session":
                return self._start_new_session(project, pair, engine, data)
            if action == "start":
                kickoff_prompt = data.get("kickoff_prompt")
                if kickoff_prompt is not None:
                    if not isinstance(kickoff_prompt, str) or len(kickoff_prompt.strip()) > 4000:
                        raise ValueError("kickoff_prompt must be text of at most 4000 characters")
                    kickoff_prompt = kickoff_prompt.strip() or None
                behavior = _validate_engine_behavior(getattr(self, "engine_behavior", None))
                if not kickoff_prompt:
                    kickoff_prompt = behavior.get("kickoff_prompt_text") or None
                shared_planner = self._planner_shared_with_other_pair(project_id, pair_key)
                self._host_begin_admission(pair_key)
                try:
                    engine.start(kickoff=bool(behavior.get("start_kickoff_enabled", True)),
                                 heal=bool(behavior.get("start_heal_preflight", True)),
                                 shared_planner=shared_planner,
                                 kickoff_prompt=kickoff_prompt)
                finally:
                    self._host_end_admission(pair_key)
                self.last_error = None
                return {"ok": True, "status": "running", "project_id": project_id,
                        "pair_id": pair_key,
                        "warning": "Live ChatGPT/OpenCode messaging is enabled"}
            if action == "stop":
                result = engine.stop()
                self._disable_pair_auto_resume(project_id, pair_key)
                if not result["ok"]: self.last_error = result.get("warning")
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "pause":
                result = engine.graceful_pause()
                self._disable_pair_auto_resume(project_id, pair_key)
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "emergency_stop":
                # Distinct from Stop: sets the journal emergency hold the
                # startup pass respects, and interrupts without joining.
                fn = getattr(engine, "emergency_stop", None) or engine.stop
                result = fn()
                self._disable_pair_auto_resume(project_id, pair_key)
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "release_emergency_stop":
                fn = getattr(engine, "resume_after_emergency_stop", None)
                if fn is None:
                    raise ValueError("Emergency-stop release is not supported by this engine")
                result = fn()
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "resume":
                behavior = _validate_engine_behavior(getattr(self, "engine_behavior", None))
                self._host_begin_admission(pair_key)
                try:
                    result = engine.resume(reverify=bool(behavior.get("resume_reverify", True)))
                finally:
                    self._host_end_admission(pair_key)
                if not result["ok"]: self.last_error = result.get("error") or result.get("status")
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "approve_stop":
                result = engine.approve_stop()
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "deliver_unresolved":
                result = engine.deliver_unresolved(data.get("id") or data.get("operation_id"))
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "verify_receipt":
                result = engine.verify_receipt(data.get("id") or data.get("operation_id"))
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "retry_now":
                result = engine.retry_now()
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "change_worker_model":
                result = engine.set_worker_model(data.get("model"))
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "clear_awaiting_worker":
                result = engine.clear_awaiting_worker()
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action in ("cancel_transport_waiter", "retire_transport_owner",
                          "clear_termination_fence", "reorder_transport_waiter"):
                fn = getattr(self.adapters, action, None)
                if not callable(fn):
                    raise RuntimeError("Transport queue override is unavailable for this endpoint")
                snapshot = self._transport_snapshot()
                binding = _binding_id(getattr(engine, "planner_url", "") or "",
                                       getattr(engine, "worker_session", "") or "")
                if action == "reorder_transport_waiter":
                    request_id = str(data.get("request_id") or "")
                    raw_direction = data.get("direction")
                    direction = {"up": -1, "down": 1}.get(raw_direction, raw_direction)
                    if direction not in (-1, 1):
                        raise ValueError("Reorder direction must be up or down")
                    entry = next((e for e in (snapshot.get("pending") or [])
                                  if e.get("request_id") == request_id), None)
                    if entry is None:
                        raise ValueError("Queue entry changed; refresh and retry")
                    if entry.get("binding_id") != binding or entry.get("project_id") != project_id:
                        raise ValueError("Queue entry does not belong to this slot")
                    result = fn(request_id, direction) or {}
                    if result.get("ok"):
                        after = self._transport_snapshot()
                        position = next((e.get("position") for e in (after.get("pending") or [])
                                         if e.get("request_id") == request_id), None)
                        message = (f"Queued transport operation moved to position {position}"
                                   if position else "Queued transport operation moved")
                    else:
                        reasons = {
                            "fence_active": "termination fence is active",
                            "protected_crossing": "protected submit/receipt ordering would change",
                            "protected_demotion": "protected submit/receipt entries cannot move backward",
                            "barrier": "entry is a protected barrier for reordering",
                            "cap_exceeded": "projected wait exceeds the frozen cap",
                            "at_boundary": "entry is already at that end of the queue",
                            "stale_entry": "queue entry changed; refresh and retry",
                        }
                        detail = reasons.get(result.get("reason"), "reorder refused")
                        message = f"Reorder refused ({detail}); queue unchanged"
                    return {"ok": bool(result.get("ok")), "moved": bool(result.get("moved")),
                            "reason": result.get("reason"), "project_id": project_id,
                            "pair_id": pair_key, "message": message}
                if action == "cancel_transport_waiter":
                    request_id = str(data.get("request_id") or "")
                    entry = next((e for e in (snapshot.get("pending") or [])
                                  if e.get("request_id") == request_id), None)
                    if entry is None:
                        raise ValueError("Queue entry changed; refresh and retry")
                    if entry.get("binding_id") != binding or entry.get("project_id") != project_id:
                        raise ValueError("Queue entry does not belong to this slot")
                    cancelled = bool(fn(request_id))
                    return {"ok": cancelled, "cancelled": cancelled,
                            "project_id": project_id, "pair_id": pair_key,
                            "message": ("Queued transport operation cancelled" if cancelled
                                        else "Queue entry already gone")}
                if action == "retire_transport_owner":
                    owner = snapshot.get("owner") or {}
                    if not owner:
                        raise ValueError("No current transport owner")
                    if owner.get("binding_id") != binding or owner.get("project_id") != project_id:
                        raise ValueError("Transport owner does not belong to this slot")
                    retired = bool(fn(attempt_id=data.get("attempt_id") or owner.get("attempt_id"),
                                      request_id=data.get("request_id") or owner.get("request_id")))
                    return {"ok": retired, "owner_retired": retired,
                            "project_id": project_id, "pair_id": pair_key,
                            "message": ("Wedged transport owner retired; queue can move" if retired
                                        else "Transport owner already gone")}
                cleared = bool(fn())
                return {"ok": cleared, "fence_cleared": cleared,
                        "project_id": project_id, "pair_id": pair_key,
                        "message": ("Termination fence cleared" if cleared
                                    else "No termination fence present")}
            if action == "feed_awaiting_report":
                result = engine.feed_awaiting_worker_report()
                return {**result, "project_id": project_id, "pair_id": pair_key}
            if action == "recovery_dismiss":
                result = engine.dismiss_recovery(data.get("id"), data.get("note"))
                return {**result, "project_id": project_id, "pair_id": pair_key,
                        "message": "Recovery request marked handled; delivery state was not changed"}
            raise ValueError("Unsupported operation")
        except Exception as exc:
            message = str(exc)
            # A rejected duplicate Start is an idempotent no-op (the engine
            # is already running), not a failure. Persisting it as an error
            # would keep a benign note on the card forever.
            benign = action == "start" and "already running" in message.lower()
            if not benign:
                self.last_error = message
                self._pair_errors[pair_key] = message
                if is_active_pair:
                    self._project_errors[project_id] = message
            raise
        finally:
            with self.lock:
                self._busy_pairs.discard(pair_key)
            # Quiescing paths (stop/pause/emergency, failed admissions) drop
            # process ownership when no engine runs; live engines retain it.
            self._host_release_if_idle()

    def _transport_owner(self, engine, operation, project_id=None):
        """t2b identity for an operator browser action on one slot."""
        planner_url = getattr(engine, "planner_url", "") or ""
        worker_session = getattr(engine, "worker_session", "") or ""
        return {"project_id": project_id or getattr(engine, "project_id", None) or self.selected_project_id,
                "pair_id": getattr(engine, "pair_id", None),
                "planner_url": planner_url, "worker_session": worker_session,
                "binding_id": _binding_id(planner_url, worker_session),
                "generation": getattr(engine, "_master_epoch", 0),
                "operation": operation, "operation_id": None, "coalesce_key": None}

    def _disable_pair_auto_resume(self, project_id, pair_id=None):
        """Stop/Pause opt-out scoped to one slot.

        Sets that pair's auto_resume flag off. The project-level flag
        (the active pair's default) turns off only when the stopped
        pair IS the active pair, so stopping a standby slot never
        disarms another slot's restart resume.
        """
        if not pair_id:
            return self._disable_project_auto_resume(project_id)
        with self.lock:
            project = next((p for p in self.projects if p.get("id") == project_id), None)
            if project is None:
                return
            is_active = pair_id == _active_pair_for_project(project).get("id")
            for pair in project.get("pairs") or []:
                if pair.get("id") == pair_id:
                    pair["auto_resume"] = False
            if is_active:
                project["auto_resume"] = False
            self._write_projects(self.projects, self.selected_project_id,
                                 self.master_worker_session, self.model_allowlist, self.history_retention_days)

    def set_project_name(self, project_id, name):
        """Rename a project by pinned id (Configuration page list).

        The target is named explicitly — never the selected project —
        so renaming from a global list cannot retarget another project.
        """
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("Project name is required")
        if len(clean) > 80:
            raise ValueError("Project name is too long")
        with self.lock:
            project = next((p for p in self.projects if p.get("id") == project_id), None)
            if project is None:
                raise ValueError("Unknown project")
            project["name"] = clean
            self._write_projects(self.projects, self.selected_project_id,
                                 self.master_worker_session, self.model_allowlist,
                                 self.history_retention_days)
        return {"ok": True, "id": project_id, "name": clean}

    def _disable_project_auto_resume(self, project_id):
        with self.lock:
            for project in self.projects:
                if project.get("id") == project_id:
                    project["auto_resume"] = False
            self._write_projects(self.projects, self.selected_project_id,
                                 self.master_worker_session, self.model_allowlist, self.history_retention_days)

    def _disable_selected_auto_resume(self):
        self._disable_project_auto_resume(self.selected_project_id)

    # --- Database management (Configuration panel + CLI parity) -------
    # The SQLite store is the primary state backend; settings.json remains
    # its dual-written mirror and pre-migration JSON files are a frozen
    # archive. Management actions never delete journal rows: imports are
    # validated and staged for the next boot (current DB backed up first),
    # and repair preserves the broken file under backups/ for rescue.
    def _database_running_count(self):
        count = 0
        for engine in getattr(self, "engines", {}).values():
            if getattr(engine, "running", False):
                count += 1
                continue
            try:
                status = (engine.status() or {}).get("status")
            except Exception:
                status = None
            if status in ("running", "starting"):
                count += 1
        return count

    def _require_database_stopped(self, action):
        if self._database_running_count():
            raise RuntimeError(f"Stop all running pairs before {action}")

    def _require_database_store(self):
        store = getattr(self, "store", None)
        if store is None:
            raise RuntimeError("Database is not initialized; run database setup first")
        return store

    def _database_light(self):
        store = getattr(self, "store", None)
        db_path = self.runtime / "relayx.db"
        light = {
            "initialized": store is not None,
            "path": str(db_path),
            "size_bytes": db_path.stat().st_size if db_path.is_file() else 0,
            "wal_bytes": 0,
            "shm_bytes": 0,
            "journal_mode": None,
            "schema_version": None,
            "migrated_at": None,
            "counts": None,
            "error": None,
            "staged_import": staged_import_pending(self.runtime),
            "last_staged_import": getattr(self, "_staged_import_result", None),
            "running_count": self._database_running_count(),
        }
        if store is not None:
            snapshot = store.status_snapshot()
            for key in ("size_bytes", "wal_bytes", "shm_bytes", "journal_mode",
                        "schema_version", "migrated_at", "counts", "error"):
                light[key] = snapshot.get(key)
        return light

    def database_status(self):
        result = self._database_light()
        result["backups_dir"] = str(backups_dir(self.runtime))
        result["backups"] = list_backups(self.runtime)
        return result

    def database_init(self):
        if getattr(self, "store", None) is not None:
            return {"ok": True, "already_initialized": True,
                    "database": self._database_light()}
        self.store = RelayxStore(self.runtime)
        return {"ok": True, "already_initialized": False,
                "database": self._database_light()}

    def database_verify(self):
        store = self._require_database_store()
        result = store.integrity_check()
        return {"ok": result["ok"], "integrity": result,
                "database": self._database_light()}

    def database_repair(self):
        self._require_database_stopped("requesting a database repair")
        request_repair(self.runtime)
        return {"ok": True, "staged": "repair", "restart_required": True,
                "message": "Repair staged: on the next dashboard start the "
                           "current database is preserved under backups/ and "
                           "re-initialized from any frozen JSON files. "
                           "Journal rows written after the JSON migration "
                           "survive only in the preserved database file.",
                "database": self._database_light()}

    def database_vacuum(self):
        self._require_database_stopped("running VACUUM")
        store = self._require_database_store()
        store.vacuum()
        return {"ok": True, "database": self._database_light()}

    def database_backup(self):
        store = self._require_database_store()
        stamp = time.strftime("%Y%m%d-%H%M%S") + ("-%06d" % (time.time_ns() % 1000000))
        name = f"relayx-{stamp}.db"
        target = backups_dir(self.runtime) / name
        suffix = 2
        while target.exists():
            name = f"relayx-{stamp}-{suffix}.db"
            target = backups_dir(self.runtime) / name
            suffix += 1
        info = store.backup_to(target)
        return {"ok": True, "name": name, "size_bytes": info["size_bytes"],
                "database": self._database_light()}

    def _backup_path(self, name):
        name = str(name or "")
        if not name or Path(name).name != name or not name.endswith(".db"):
            raise ValueError("invalid backup name")
        root = backups_dir(self.runtime).resolve()
        path = (root / name).resolve()
        if path.parent != root or not path.is_file():
            raise ValueError("backup not found")
        return path

    def database_backup_delete(self, name):
        self._backup_path(name).unlink()
        return {"ok": True, "name": name, "database": self.database_status()}

    def database_snapshot_path(self):
        store = self._require_database_store()
        fd, raw = tempfile.mkstemp(prefix=".snapshot-", suffix=".db", dir=self.runtime)
        os.close(fd)
        path = Path(raw)
        try:
            store.backup_to(path)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return path

    def database_export_bundle(self):
        return self._require_database_store().export_bundle()

    def database_import(self, data):
        with self._database_import_lock:
            return self._database_import_locked(data)

    def _database_import_locked(self, data):
        self._require_database_stopped("importing a database")
        data = data or {}
        kind = data.get("kind")
        if kind not in ("database", "export"):
            raise ValueError("import kind must be 'database' or 'export'")
        try:
            payload = base64.b64decode(str(data.get("contents_b64") or ""), validate=True)
        except ValueError as exc:
            raise ValueError("import contents are not valid base64") from exc
        if not payload:
            raise ValueError("import contents are required")
        staged = stage_import(self.runtime, kind, payload)
        return {"ok": True, "staged": staged, "restart_required": True,
                "message": "Import staged and validated. Restart the dashboard "
                           "to apply it; the current database is backed up first.",
                "database": self._database_light()}


class PairValidationError(ValueError):
    def __init__(self, errors): self.errors = errors; super().__init__("Pair validation failed")


class Handler(BaseHTTPRequestHandler):
    server_version = "RelayLoop/2.0"
    MAX_POST_BYTES = 10 * 1024 * 1024
    def app(self): return self.server.app
    def json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try: self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError): pass
    def send_bytes(self, filename, content_type, body, cleanup=None):
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try: self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError): pass
        finally:
            if cleanup is not None:
                try: Path(cleanup).unlink(missing_ok=True)
                except OSError: pass
    def _send_file(self, disk_path, filename, cleanup=None):
        path = Path(disk_path)
        size = path.stat().st_size
        safe_name = Path(str(filename)).name.replace('"', '')
        self.send_response(200)
        self.send_header("Content-Type", "application/x-sqlite3")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            if cleanup is not None:
                try:
                    Path(cleanup).unlink(missing_ok=True)
                except OSError:
                    pass

    def _stream_live_events(self):
        """SSE stream of engine activity events for the cockpit live area.

        Seeds with the latest recorded activity per pair, then pushes each
        new engine event as it happens; a comment heartbeat keeps proxies
        and browsers from timing the idle connection out.
        """
        app = self.app()
        subscriber = app._subscribe_live_events()
        if subscriber is None:
            return self.json(503, {"error": "too many live-event subscribers", "error_code": "too_many_subscribers"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            def send(payload):
                line = f"event: activity\ndata: {json.dumps(payload)}\n\n"
                self.wfile.write(line.encode())
                self.wfile.flush()
            for entry in app._live_event_seed():
                send(entry)
            last_beat = time.time()
            while True:
                try:
                    payload = subscriber.get(timeout=1.0)
                except queue.Empty:
                    if time.time() - last_beat >= 10:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_beat = time.time()
                    continue
                last_beat = time.time()
                send(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            app._unsubscribe_live_events(subscriber)
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/events": return self._stream_live_events()
            if path == "/api/status": return self.json(200, self.app().status())
            if path == "/api/chrome_restart_preflight":
                return self.json(200, self.app().chrome_restart_preflight())
            if path == "/api/worker_sessions":
                query = dict(parse_qsl(urlparse(self.path).query))
                return self.json(200, self.app().worker_sessions(
                    query.get("directory") or None, relayx_project=query.get("scope") == "relayx"))
            if path.startswith("/api/projects/") and path.endswith("/activity"):
                from urllib.parse import unquote
                project_id = unquote(path[len("/api/projects/"):-len("/activity")])
                query = dict(parse_qsl(urlparse(self.path).query))
                return self.json(200, self.app().project_activity(
                    project_id, query.get("limit", 100), pair_id=query.get("pair_id") or None))
            if path == "/api/dev_projects":
                return self.json(200, self.app().dev_projects())
            if path == "/api/csrf": return self.json(200, {"csrf": self.app().csrf})
            if path == "/api/database/status": return self.json(200, self.app().database_status())
            if path == "/api/job_queue": return self.json(200, self.app().job_queue())
            if path == "/api/database/download":
                if self.headers.get("X-CSRF-Token") != self.app().csrf:
                    return self.json(403, {"error": "CSRF token required"})
                query = dict(parse_qsl(urlparse(self.path).query))
                name = query.get("name")
                try:
                    if name:
                        return self._send_file(self.app()._backup_path(name), name)
                    snapshot = self.app().database_snapshot_path()
                    return self._send_file(snapshot, "relayx-backup.db", cleanup=snapshot)
                except ValueError as exc:
                    return self.json(400, {"error": str(exc), "error_code": "bad_request"})
            if path == "/api/database/export":
                if self.headers.get("X-CSRF-Token") != self.app().csrf:
                    return self.json(403, {"error": "CSRF token required"})
                bundle = self.app().database_export_bundle()
                filename = "relayx-export-%s.json" % time.strftime("%Y%m%d-%H%M%S")
                return self.send_bytes(filename, "application/json",
                                       json.dumps(bundle).encode())
            if path == "/api/prompts": return self.json(200, self.app().prompts())
            if path == "/api/worker_models":
                qs = dict(parse_qsl(urlparse(self.path).query))
                refresh = str(qs.get("refresh") or "").lower() in ("1", "true", "yes")
                return self.json(200, self.app().worker_models(qs.get("project_id") or None,
                                                               qs.get("pair_id") or None,
                                                               refresh=refresh))
            if path == "/": path = "/index.html"
            dashboard_scripts = (
                "/dashboard.js", "/dashboard-state.js", "/dashboard-nav.js",
                "/dashboard-transport.js", "/dashboard-config.js",
                "/dashboard-cockpit.js", "/dashboard-app.js",
            )
            if path in ("/index.html", "/dashboard.css", *dashboard_scripts):
                content_type = (
                    "text/css; charset=utf-8" if path == "/dashboard.css"
                    else "application/javascript; charset=utf-8" if path in dashboard_scripts
                    else "text/html; charset=utf-8"
                )
                body = (ROOT / path.lstrip("/")).read_bytes(); self.send_response(200)
                self.send_header("Content-Type", content_type); self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try: self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError): pass
                return
            self.send_error(404)
        except Exception as exc:
            try: self.json(500, {"error": str(exc)})
            except (BrokenPipeError, ConnectionResetError): pass
    def _is_same_origin(self):
        # Tailnet-safe CSRF check: the Origin must name the same host:port
        # the request arrived on (loopback, Tailnet IP, or MagicDNS name all
        # work without configuration). A foreign site cannot forge this in a
        # browser, which is all this check defends against; it is not access
        # control — keep the bind address private.
        from urllib.parse import urlsplit
        try:
            origin = urlsplit(self.headers.get("Origin") or "")
            if origin.scheme not in ("http", "https") or not origin.hostname:
                return False
            request_host = urlsplit("//" + (self.headers.get("Host") or ""))
            if not request_host.hostname:
                return False
            origin_port = origin.port or (443 if origin.scheme == "https" else 80)
            request_port = request_host.port or origin_port
            return (origin.hostname.lower() == request_host.hostname.lower()
                    and origin_port == request_port)
        except Exception:
            return False
    def do_POST(self):
        if not self._is_same_origin(): return self.json(403, {"error": "same-origin request required"})
        if self.headers.get("X-CSRF-Token") != self.app().csrf: return self.json(403, {"error": "CSRF token required"})
        try:
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                return self.json(400, {"error": "invalid Content-Length", "error_code": "bad_request"})
            limit = (128 * 1024 * 1024 if urlparse(self.path).path == "/api/database/import"
                     else self.MAX_POST_BYTES)
            if size < 0 or size > limit:
                return self.json(413, {"error": "request body too large", "error_code": "too_large"})
            try:
                data = json.loads(self.rfile.read(size) or b"{}")
            except ValueError:
                return self.json(400, {"error": "request body must be valid JSON", "error_code": "bad_request"})
            if not isinstance(data, dict):
                return self.json(400, {"error": "request body must be a JSON object", "error_code": "bad_request"})
            master_token = self.headers.get("X-RelayX-Master-Token")
            if master_token is not None and not self.app()._validate_master_token(master_token, data.get("project_id")):
                return self.json(403, {"error": "Master delegation token does not authorize this project"})
            path = urlparse(self.path).path
            if master_token is not None and path.rsplit("/", 1)[1] not in _MASTER_TOKEN_ACTIONS:
                return self.json(403, {"error": "Master delegation tokens cannot call this route", "error_code": "master_token_scope"})
            if path == "/api/settings": result = {"ok": True, "settings": self.app().save(data)}
            elif path == "/api/prompts/save": result = {"ok": True, "prompts": self.app().prompt_save(data)}
            elif path == "/api/prompts/create": result = {"ok": True, "prompts": self.app().prompt_create(data)}
            elif path == "/api/prompts/delete": result = {"ok": True, "prompts": self.app().prompt_delete(data)}
            elif path == "/api/job_queue/reorder": result = self.app().reorder_job_queue(data.get("order"))
            elif path == "/api/test_worker_model": result = self.app().test_worker_model(data.get("model"), session_id=data.get("session_id"))
            elif path == "/api/projects/save": result = self.app().save_project(data)
            elif path == "/api/projects/select": result = self.app().select_project(data.get("id"))
            elif path == "/api/projects/pair/activate": result = self.app().activate_pair(data.get("project_id"), data.get("pair_id"))
            elif path == "/api/projects/slot/add": result = self.app().add_slot(data.get("project_id"), data.get("name"))
            elif path == "/api/project_name": result = self.app().set_project_name(data.get("id"), data.get("name"))
            elif path == "/api/slot_modules_bulk_save": result = self.app().slot_modules_bulk_save(data)
            elif path == "/api/force_restart_chrome": result = self.app().force_restart_chrome()
            elif path == "/api/stop_all": result = self.app().stop_all()
            elif path == "/api/database/init": result = self.app().database_init()
            elif path == "/api/database/verify": result = self.app().database_verify()
            elif path == "/api/database/repair": result = self.app().database_repair()
            elif path == "/api/database/vacuum": result = self.app().database_vacuum()
            elif path == "/api/database/backup": result = self.app().database_backup()
            elif path == "/api/database/backup_delete": result = self.app().database_backup_delete(data.get("name"))
            elif path == "/api/database/import": result = self.app().database_import(data)
            elif path in ("/api/start", "/api/stop", "/api/pause", "/api/verify", "/api/refresh_planner", "/api/open_planner", "/api/reopen_planner", "/api/close_planner_tabs", "/api/allow_duplicate", "/api/send_planner_message", "/api/approve_stop", "/api/recovery_dismiss", "/api/deliver_unresolved", "/api/verify_receipt", "/api/retry_now", "/api/change_worker_model", "/api/clear_awaiting_worker", "/api/feed_awaiting_report", "/api/send_worker_message", "/api/answer_worker_question", "/api/cancel_transport_waiter", "/api/retire_transport_owner", "/api/clear_termination_fence", "/api/reorder_transport_waiter", "/api/emergency_stop", "/api/release_emergency_stop", "/api/resume",
             "/api/engine_behavior_backup_save", "/api/engine_behavior_backup_restore",
             "/api/engine_behavior_backup_delete",
             "/api/runtime_default_save", "/api/runtime_default_clear",
             "/api/runtime_default_reset",
             "/api/runtime_factory_reset",
             "/api/start_new_session",
             "/api/loop_detector_reset",
             "/api/loop_detector_notify",
             "/api/loop_detector_config_save",
             "/api/monitoring_config_save"): result = self.app().mutate(path.rsplit("/", 1)[1], data)
            else: return self.json(404, {"error": "not found"})
            return self.json(200, result)
        except Exception as exc:
            body = {"error": str(exc),
                    "error_code": "validation" if isinstance(exc, PairValidationError) else "conflict"}
            if isinstance(exc, PairValidationError):
                body["field_errors"] = exc.errors
            return self.json(409, body)
    def log_message(self, *args): pass


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

def make_server(app, port=DEFAULT_PORT, host="127.0.0.1"):
    server = _ReusableThreadingHTTPServer((host, port), Handler); server.app = app; return server


SHUTDOWN_WAIT_TIMEOUT = 200.0


def install_shutdown_handlers(app, server, signals=None):
    """Route SIGINT/SIGTERM through one coordinated, idempotent shutdown.

    The handler itself only starts a shutdown thread (no engine locks in
    signal context). ``server.shutdown()`` runs from that thread, never from
    the thread blocked in ``serve_forever``. Returns an event set once the
    coordinated shutdown finished.
    """
    stop_event = threading.Event()
    guard = threading.Lock()

    def request_shutdown(*_args):
        if not guard.acquire(blocking=False):
            return
        def run():
            try:
                app.shutdown()
            finally:
                try:
                    server.shutdown()
                except Exception:
                    pass
                stop_event.set()
        threading.Thread(target=run, name="relayx-shutdown", daemon=True).start()

    for signum in (signals or (signal.SIGINT, signal.SIGTERM)):
        signal.signal(signum, request_shutdown)
    return stop_event


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("--runtime", default=None, help="Runtime directory (omitted: resolve automatically, adopting an existing legacy runtime)"); parser.add_argument("--port", type=int, default=DEFAULT_PORT); parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default loopback only; use the Tailnet IP for tailnet access, never expose publicly — the dashboard has no login)"); parser.add_argument("--open", action="store_true")
    args = parser.parse_args(); app = App(args.runtime, defer_auto_resume=True)
    try: server = make_server(app, args.port, args.host)
    except OSError as exc: print(f"Failed to bind {args.host}:{args.port}: {exc}", flush=True); raise SystemExit(1)
    shown_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{shown_host}:{server.server_port}/"; print(url, flush=True)
    if args.open: webbrowser.open(url)
    install_shutdown_handlers(app, server)
    app.start_deferred_auto_resume()
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        # Non-destructive: never converts host shutdown into operator Stop.
        result = app.shutdown()
        if not result.get("ok"):
            print(result.get("message") or "Host shutdown incomplete", flush=True)
            app.await_shutdown_settlement()
        server.server_close()


if __name__ == "__main__": main()
