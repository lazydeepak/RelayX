"""Small, single-pair Planner <-> OpenCode relay with disposable session state."""
from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import inspect
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

from relayx_loopguard import LoopDetector
from relayx_monitoring import MONITORING_PRESETS, WatcherState, evaluate_signals, normalize_monitoring_config
from relayx_store import RelayxStore


class PlannerNotReady(RuntimeError):
    """A pre-submit check found Planner busy; no send was attempted."""


class PlannerSubmissionError(RuntimeError):
    def __init__(self, message, submission_attempted):
        self.submission_attempted = bool(submission_attempted)
        super().__init__(message)


class PlannerReadinessTimeout(RuntimeError):
    pass


class WorkerBusyNoProgress(RuntimeError):
    """Busy-before-submit stall bound expired with no observable progress.

    Raised only from the pre-submission Worker busy wait: the pending
    operation was provably never submitted, so handlers must preserve it
    queued rather than fence it. Carries the last observed progress tuple
    for the durable escalation latch.
    """

    def __init__(self, message, progress_marker=None, latest_completed_id=None):
        super().__init__(message)
        self.progress_marker = progress_marker
        self.latest_completed_id = latest_completed_id


class BrowserOperationCancelled(RuntimeError):
    """A queued browser operation was invalidated before it could execute.

    Raised instead of running a stale operation after Stop, a binding
    change, or a new execution generation.
    """


class _ChromeRestartRefused(Exception):
    """Fail-closed pre-command refusal for the profiled-Chrome force restart.

    Carries the taxonomy reason suffix (``refused_<reason>``); raised only
    before any terminate command is issued.
    """

    def __init__(self, reason, detail=None):
        super().__init__(detail or reason)
        self.reason = reason


def _markdown_content_stream(value):
    """Canonical content stream for comparing raw Markdown with rendered text.

    Deterministic and order-preserving: strips presentation-only Markdown
    syntax so the COMPLETE expected content can be compared with what ChatGPT
    rendered. Never used for substring, percentage or sampled-anchor matching.
    """
    text = unicodedata.normalize("NFC", str(value or ""))
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"```[^\n]*\n", "\n", text).replace("```", "")
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s{0,3}>\s?", "", text)
    text = re.sub(r"(?m)^\s*(?:[-*+]|[\u2022\u00b7])\s+", "", text)
    text = re.sub(r"(?m)^\s*\d+[.)]\s+", "", text)
    # Table separator rows render as nothing in ChatGPT; remove them
    # symmetrically wherever they appear (line-aligned or inline).
    text = re.sub(r"(?:\|\s*:?-{3,}:?\s*)+\|?", " ", text)
    text = text.replace("|", " ")
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<!_)_([^_\n]+)_(?!_)", r"\1", text)
    text = text.replace("\\", "")
    return re.sub(r"\s+", " ", text).strip()


def _retry_after_seconds(value):
    """Parse an HTTP Retry-After value (delta-seconds or HTTP-date)."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        return max(0.0, float(text))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, when.timestamp() - time.time())


def _planner_cycle_key(url):
    """Identity for the cumulative per-Planner-URL cycle counter.

    The same conversation reached through a short ``/c/<id>`` URL or a
    gizmo-prefixed URL is the same Planner session, so key by conversation
    ID when one is present; fall back to the normalized URL otherwise.
    """
    parsed = urlparse(str(url or "").strip())
    parts = [part for part in parsed.path.split("/") if part]
    for index, part in enumerate(parts[:-1]):
        if part == "c":
            return f"conversation:{parts[index + 1]}"
    normalized = urlunparse((parsed.scheme.lower(), parsed.netloc.lower(),
                             parsed.path.rstrip("/").lower(), "", "", ""))
    return f"url:{normalized}"


#: Version of the additive durable-resume record stored in the pair journal.
RESUME_SCHEMA = 1


def _resume_binding(planner_url, worker_session, pair_id=None, project_id=None,
                    planner_identity=None, worker_identity=None):
    """Exact continuity binding for one pair.

    Identity is the project, the pair, the Planner endpoint identity
    (conversation or OpenCode session) and the exact Worker session. The
    fingerprint changes on any rotation.
    """
    planner_key = planner_identity or _planner_cycle_key(planner_url)
    fingerprint = hashlib.sha256("\0".join([
        str(project_id or ""), str(pair_id or ""),
        planner_key, str(worker_identity or worker_session or ""),
    ]).encode("utf8")).hexdigest()
    return {"project_id": project_id, "pair_id": pair_id,
            "planner_url": planner_url, "planner_key": planner_key,
            "worker_session": worker_session, "fingerprint": fingerprint}


def _empty_state(url, session):
    return {
        "planner_url": url, "worker_session": session,
        "last_planner_id": None, "last_worker_id": None,
        "expected_speaker": "planner", "pending": None,
        "last_confirmed_turn": None, "unresolved": None,
        "queued_operator_worker_message": None,
        "queued_operator_planner_message": None,
        "prompt_recovery_attempted": False,
        "prompt_recovery_exhausted": False,
        "prompt_recovery_source_id": None,
        "worker_acceptance": None,
        "phase": "stopped", "planner_wait_deadline": None,
        "run_started_at": None, "paused_at": None, "paused_seconds": 0.0, "run_ended_at": None,
        "cycle_count": 0, "total_cycle_count": 0, "turn_count": 0, "cycle_leg": None, "turn_started_at": None,
        "updated_at": time.time(), "activity": [],
    }


_master_session_states = {}
_master_session_states_guard = threading.Lock()


def _master_session_state(session):
    """Coordination slot for one shared Recovery Agent session (MP-02D).

    Serializes delegations that share a master session so concurrent
    projects can never interleave invocations: the value a delegation
    attributes is always the return value of its own synchronous
    subprocess call, made while holding this lock. Also holds the bounded
    set of already-applied provider message ids, so a replayed stream is
    rejected even under a fresh attempt, in any project sharing the
    session. In-process only; competing OS processes remain excluded by
    the runtime lock. No response content is retained here.
    """
    key = session or ""
    with _master_session_states_guard:
        entry = _master_session_states.get(key)
        if entry is None:
            entry = {"lock": threading.Lock(), "applied_ids": []}
            _master_session_states[key] = entry
        return entry


def _binding_id(planner_url, worker_session):
    """Stable binding identity for one Planner/Worker pair."""
    return hashlib.sha256(
        f"{planner_url or ''}\0{worker_session or ''}".encode()).hexdigest()


def pair_binding_key(planner_kind, planner_value, worker_kind="opencode", worker_value=""):
    """Stable journal identity for one pair.

    Both endpoint Agent kinds and canonical identities participate, so two
    ChatGPT Worker conversations never share a journal and reversing the roles
    never collides. The exact legacy ChatGPT -> OpenCode key is preserved, and
    OpenCode -> OpenCode keeps its existing ``opencode:<id>`` form.
    """
    planner_kind = str(planner_kind or "chatgpt")
    worker_kind = str(worker_kind or "opencode")
    if planner_kind == "chatgpt" and worker_kind == "opencode":
        return f"{planner_value or ''}\0{worker_value or ''}"
    return f"{planner_kind}:{planner_value or ''}\0{worker_kind}:{worker_value or ''}"


#: Park reason for an ordering-only resume block. Unlike journal conflict
#: parks this one is re-evaluated on a bounded cadence, because the rendered
#: transcript can become authoritative after the park (for example once the
#: Planner finishes a reply that was still generating during restore).
PARKED_ORDERING_REASON = ("Planner transcript does not establish that the latest message "
                          "follows the saved boundary")


#: Maximum seconds one transport ownership may be held before it is
#: treated as wedged. Bounds the worst case (submit subprocess timeout +
#: two bounded receipt windows + refresh) with wide margin.
TRANSPORT_HOLD_TIMEOUT = 1800.0

#: Per-operation hold ceilings. A short read must never inherit the long
#: submission transaction's ceiling, and the submission transaction must
#: cover the entire baseline -> send -> immediate receipt span.
BROWSER_HOLD_TIMEOUTS = {
    "extract": 120.0, "readiness": 120.0, "receipt": 120.0, "draft": 60.0,
    "clear-draft": 60.0, "tab-state": 90.0, "tab-open": 120.0, "open": 120.0,
    "title": 60.0, "verify": 120.0, "start-verify": 120.0, "start-baseline": 120.0,
    "resume-verify": 120.0, "resume-baseline": 120.0, "start-tabs": 240.0,
    "refresh": 180.0, "reopen": 180.0, "submit": 240.0, "close-tabs": 120.0,
    "chrome_restart": 180.0,
}

#: Operation classes whose entries are barriers for operator reorder:
#: submit/receipt are the protected transactional delivery classes;
#: every other known class is unprotected, and any operation outside
#: QUEUE_KNOWN_OPS (or an entry without binding identity) is a barrier.
QUEUE_PROTECTED_OPS = frozenset({"submit", "receipt"})
QUEUE_KNOWN_OPS = frozenset(BROWSER_HOLD_TIMEOUTS) | {
    "session-create", "session-probe", "session-titles"}

#: Hard termination budget for one owned adapter subprocess group.
BROWSER_TERMINATION_GRACE = 5.0
BROWSER_REAP_TIMEOUT = 10.0
#: A queue wait beyond this is surfaced as excessive.
BROWSER_EXCESSIVE_WAIT = 60.0
#: Per-project queued-waiter cap: one project's slot loops plus dashboard
#: actions may not monopolize the shared queue. Attempts beyond the cap
#: return False immediately (callers read it as cancelled/coalesced and
#: retry on their normal backoff cadence).
BROWSER_MAX_WAITERS_PER_PROJECT = 6
#: Grace after an owner's hold deadline before the watchdog escalates:
#: the terminating owner is retired and any unverified termination
#: process group is SIGKILLed, so one wedged thread cannot fence the
#: shared browser queue forever.
BROWSER_TERMINATING_GRACE = 60.0


class BrowserTerminationUnverified(RuntimeError):
    """The owned adapter process group could not be proven gone."""

    def __init__(self, message, pid=None):
        self.pid = pid
        super().__init__(message)


def _terminate_owned_process_group(process, grace=BROWSER_TERMINATION_GRACE,
                                   reap_timeout=BROWSER_REAP_TIMEOUT):
    """Terminate ONLY the process group this adapter subprocess owns.

    SIGTERM, grace, SIGKILL, then bounded reaping. Raises
    BrowserTerminationUnverified when the group cannot be proven gone; the
    caller must then retain browser ownership. Never touches Chrome itself.
    """
    pid = process.pid
    note = []
    try:
        os.killpg(pid, signal.SIGTERM)
        note.append("SIGTERM")
    except ProcessLookupError:
        note.append("group-already-gone")
    try:
        process.wait(timeout=grace)
        note.append("leader-exited")
    except subprocess.TimeoutExpired:
        note.append(f"leader-alive-after-{int(grace)}s")
        try:
            os.killpg(pid, signal.SIGKILL)
            note.append("SIGKILL")
        except ProcessLookupError:
            note.append("group-gone-before-SIGKILL")
        try:
            process.wait(timeout=reap_timeout)
            note.append("leader-reaped")
        except subprocess.TimeoutExpired:
            note.append("REAP-UNVERIFIED")
            raise BrowserTerminationUnverified(
                "Owned adapter process group could not be terminated and reaped; "
                "browser ownership retained: " + " ".join(note), pid=pid) from None
    # The leader can be gone while its group still holds children. Verify the
    # GROUP, not just the leader, and force it if needed.
    deadline = time.time() + reap_timeout
    while True:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            note.append("group-gone")
            return " ".join(note)
        except OSError:
            pass
        if time.time() >= deadline:
            note.append("GROUP-UNVERIFIED")
            raise BrowserTerminationUnverified(
                "Owned adapter process group still exists after SIGKILL; "
                "browser ownership retained: " + " ".join(note), pid=pid)
        try:
            os.killpg(pid, signal.SIGKILL)
            note.append("group-SIGKILL")
        except ProcessLookupError:
            note.append("group-gone")
            return " ".join(note)
        time.sleep(0.05)


def _bounded_subprocess_run(command, timeout=None, grace=BROWSER_TERMINATION_GRACE,
                            reap_timeout=BROWSER_REAP_TIMEOUT, **kwargs):
    """subprocess.run-compatible default runner for adapter CLI processes.

    Owns the child's session/process group and, on timeout, terminates that
    group only (never Chrome or unrelated processes) with verified reaping.
    """
    if kwargs.pop("capture_output", False):
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)
    process = subprocess.Popen(command, start_new_session=True, **kwargs)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        note = _terminate_owned_process_group(process, grace=grace, reap_timeout=reap_timeout)
        try:
            stdout, stderr = process.communicate(timeout=BROWSER_REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        raise subprocess.TimeoutExpired(
            command, timeout, output=stdout,
            stderr=f"{stderr or ''} [{note}]") from None
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


class _BrowserTransport:
    """Exclusive ownership of the shared Planner browser transport.

    Independent RelayRunner projects share one automation browser (one CDP
    session, one focused tab at a time). A per-project lock cannot protect
    a focus → refresh → feed → submit → verify sequence, so ownership is
    coordinated here, on the shared adapters object, and held across the
    whole delivery transaction by the delegating engine thread.

    Locking discipline (deadlock audit): the internal condition variable
    is only ever held transiently for queue bookkeeping — never across a
    subprocess call, never across engine-lock acquisition. Ownership while
    a subprocess runs is tracked state, not a held mutex. Callers must
    never invoke acquire/release while holding the engine lock; validity
    callbacks therefore use lock-free reads only.
    """

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._owner_ident = None
        self._owner = None
        self._owner_thread = None
        self._depth = 0
        self._waiters = []
        self._last_outcome = None
        self._boot_id = uuid.uuid4().hex
        self._snapshot_seq = 0
        # Traffic-control metrics (in-memory, additive): how often identical
        # requests were coalesced or cancelled, and how long grants waited.
        self._metrics = {"executed": {}, "coalesced": 0, "cancelled": 0,
                         "waited": 0, "wait_seconds_total": 0.0,
                         "expired": 0, "excessive_wait": 0, "termination_unverified": 0,
                         "termination_recovered": 0, "fairness_rejected": 0,
                         "reordered": 0}
        self._termination_unverified = None
        self._termination_fence = None
        self._retired_idents = set()
        self._watchdog = None
        self._watchdog_interval = 5.0
        self._excessive_wait_seconds = BROWSER_EXCESSIVE_WAIT
        self._max_waiters_per_project = BROWSER_MAX_WAITERS_PER_PROJECT
        self._hold_timeout = TRANSPORT_HOLD_TIMEOUT
        self._terminating_grace = BROWSER_TERMINATING_GRACE
        self._coalesce_enabled = True
        self._expired_attempt = None

    def configure(self, max_waiters_per_project=None, excessive_wait_seconds=None,
                  hold_timeout_seconds=None, terminating_grace_seconds=None,
                  coalesce_duplicates=None):
        """Apply bounded operator tuning for the shared queue.

        Bounds are enforced here as defense in depth (the dashboard
        validator mirrors them): the fairness cap, excessive-wait
        reporting threshold, default hold timeout for operations without
        an explicit ceiling, terminating grace, and duplicate coalescing.
        Per-operation hold ceilings stay fixed safety invariants.
        """
        with self._cond:
            if max_waiters_per_project is not None:
                if isinstance(max_waiters_per_project, bool):
                    raise ValueError("max_waiters_per_project must be a whole number")
                value = int(max_waiters_per_project)
                if value != max_waiters_per_project or not 1 <= value <= 20:
                    raise ValueError("max_waiters_per_project must be between 1 and 20")
                self._max_waiters_per_project = value
            if excessive_wait_seconds is not None:
                if isinstance(excessive_wait_seconds, bool):
                    raise ValueError("excessive_wait_seconds must be a number of seconds")
                value = float(excessive_wait_seconds)
                if not 10.0 <= value <= 600.0:
                    raise ValueError("excessive_wait_seconds must be between 10 and 600 seconds")
                self._excessive_wait_seconds = value
            if hold_timeout_seconds is not None:
                if isinstance(hold_timeout_seconds, bool):
                    raise ValueError("hold_timeout_seconds must be a number of seconds")
                value = float(hold_timeout_seconds)
                if not 300.0 <= value <= 3600.0:
                    raise ValueError("hold_timeout_seconds must be between 300 and 3600 seconds")
                self._hold_timeout = value
            if terminating_grace_seconds is not None:
                if isinstance(terminating_grace_seconds, bool):
                    raise ValueError("terminating_grace_seconds must be a number of seconds")
                value = float(terminating_grace_seconds)
                if not 10.0 <= value <= 300.0:
                    raise ValueError("terminating_grace_seconds must be between 10 and 300 seconds")
                self._terminating_grace = value
            if coalesce_duplicates is not None:
                if not isinstance(coalesce_duplicates, bool):
                    raise ValueError("coalesce_duplicates must be true or false")
                self._coalesce_enabled = coalesce_duplicates

    @staticmethod
    def _dedup_key(entry):
        binding = entry.get("binding_id") or ""
        coalesce = entry.get("coalesce_key")
        if coalesce is None:
            coalesce = entry.get("operation_id")
        if coalesce is None:
            coalesce = entry.get("request_id")
        return (entry.get("project_id"), binding,
                entry.get("generation"), entry.get("operation"), coalesce)

    def acquire(self, owner, valid=None, hold_timeout=None):
        """Block until this thread owns the transport, or return False.

        ``owner`` carries the delegation identity (project/binding/
        generation/operation; the coordinator mints request/attempt ids,
        timestamps and the deadline). ``valid`` is a zero-arg callable
        re-checked while queued: a falsy result aborts the attempt (returns
        False) instead of launching a stale transport. A duplicate of an
        already-queued or owned request is coalesced, not re-queued (also
        returns False: the caller must not launch a second copy). Reentrant
        for the owning thread (nested adapter calls during an owned
        sequence must not self-deadlock); the nested call returns the live
        attempt record without minting a new one.
        """
        ident = threading.get_ident()
        self._ensure_watchdog()
        with self._cond:
            if self._owner_ident == ident:
                owner = self._owner or {}
                deadline = owner.get("deadline_at")
                if deadline is not None and time.time() > deadline:
                    # Deadlines propagate into nested operations of the same
                    # thread: a nested call may not extend an expired hold.
                    raise BrowserOperationCancelled(
                        "Browser operation deadline expired during nested call")
                self._depth += 1
                return dict(self._owner)
            stored = dict(owner)
            stored["request_id"] = uuid.uuid4().hex
            if not stored.get("binding_id") and (
                    stored.get("planner_url") or stored.get("worker_session")):
                stored["binding_id"] = _binding_id(
                    stored.get("planner_url"), stored.get("worker_session"))
            enqueued_at = time.time()
            own_hold = hold_timeout or getattr(self, "_hold_timeout", TRANSPORT_HOLD_TIMEOUT)
            # Dynamic wait budget: grant must happen within the worst-case
            # ahead-of-queue time (owner remaining + capped ahead holds)
            # plus terminating grace and this attempt's own hold — but
            # never looser than the legacy max(300, 2*own_hold) bound, and
            # never tighter than 120s. A waiter must never park forever
            # behind a wedged owner; expiry withdraws the attempt
            # (callers read False as cancelled/coalesced and must not
            # launch a second copy).
            ahead = 0.0
            if self._owner is not None:
                owner_deadline = self._owner.get("deadline_at")
                ahead += max(0.0, owner_deadline - enqueued_at) if owner_deadline else 300.0
            for queued in self._waiters:
                ahead += min(queued.get("hold_timeout") or getattr(self, "_hold_timeout", TRANSPORT_HOLD_TIMEOUT), 300.0)
            wait_budget = max(120.0, min(
                max(300.0, 2.0 * own_hold),
                ahead + getattr(self, "_terminating_grace", BROWSER_TERMINATING_GRACE) + own_hold))
            entry = {"owner": stored, "enqueued_at": enqueued_at,
                     "valid": valid, "hold_timeout": hold_timeout,
                     "granted": False,
                     "wait_deadline_at": enqueued_at + wait_budget,
                     # Frozen reorder cap: original deadline plus a tied
                     # allowance, fixed here at enqueue and never
                     # recalculated from current time afterwards.
                     "wait_cap_at": enqueued_at + wait_budget + min(own_hold, 300.0)}
            live = []
            if self._owner is not None:
                live.append(self._owner)
            live.extend(w["owner"] for w in self._waiters)
            if getattr(self, "_coalesce_enabled", True) and any(self._dedup_key(e) == self._dedup_key(stored) for e in live):
                # Identical live transport already queued or owned: coalesce
                # instead of launching a duplicate.
                self._metrics["coalesced"] += 1
                return False
            project_id = stored.get("project_id")
            if project_id:
                queued_for_project = sum(
                    1 for w in self._waiters
                    if (w.get("owner") or {}).get("project_id") == project_id)
                if queued_for_project >= getattr(self, "_max_waiters_per_project", BROWSER_MAX_WAITERS_PER_PROJECT):
                    self._metrics["fairness_rejected"] += 1
                    return False
            self._waiters.append(entry)
        try:
            while True:
                with self._cond:
                    self._enforce_expired(time.time())
                    if entry.get("cancelled"):
                        self._withdraw(entry)
                        return False
                    check = entry.get("valid")
                    if check is not None:
                        try:
                            current = bool(check())
                        except Exception:
                            current = False
                        if not current:
                            self._withdraw(entry)
                            self._metrics["cancelled"] += 1
                            return False
                    if time.time() > entry.get("wait_deadline_at", float("inf")):
                        self._withdraw(entry)
                        self._metrics["expired"] += 1
                        return False
                    if (self._owner_ident is None and self._waiters
                            and self._waiters[0] is entry
                            and not self._fence_blocks()):
                        self._waiters.pop(0)
                        self._owner_ident = ident
                        timeout = entry.get("hold_timeout") or getattr(self, "_hold_timeout", TRANSPORT_HOLD_TIMEOUT)
                        self._owner = dict(entry["owner"])
                        self._owner["attempt_id"] = uuid.uuid4().hex
                        self._owner["enqueued_at"] = entry["enqueued_at"]
                        self._owner["started_at"] = time.time()
                        self._owner["deadline_at"] = self._owner["started_at"] + timeout
                        self._owner.setdefault("stage", "executing")
                        if not self._owner.get("binding_id") and (
                                self._owner.get("planner_url") or self._owner.get("worker_session")):
                            self._owner["binding_id"] = _binding_id(
                                self._owner.get("planner_url"), self._owner.get("worker_session"))
                        self._owner_thread = threading.current_thread()
                        self._depth = 1
                        entry["granted"] = True
                        operation = str(self._owner.get("operation") or "unknown")
                        executed = self._metrics["executed"]
                        executed[operation] = int(executed.get(operation) or 0) + 1
                        waited = max(0.0, self._owner["started_at"] - entry["enqueued_at"])
                        self._metrics["wait_seconds_total"] += waited
                        if waited >= 1.0:
                            self._metrics["waited"] += 1
                        if waited >= self._excessive_wait_seconds:
                            self._metrics["excessive_wait"] += 1
                        return dict(self._owner)
                    self._cond.wait(timeout=1.0)
        finally:
            with self._cond:
                if not entry["granted"] and entry in self._waiters:
                    try:
                        self._waiters.remove(entry)
                    except ValueError:
                        pass

    def cancel_waiter(self, request_id):
        """Operator override: withdraw one queued attempt by request id.

        The waiter thread observes `cancelled` on its next loop pass
        (≤1s) and returns False without ever launching its operation,
        which also releases any dashboard busy marker its caller holds.
        """
        if not request_id:
            return False
        with self._cond:
            for entry in list(self._waiters):
                if (entry.get("owner") or {}).get("request_id") == request_id:
                    entry["cancelled"] = True
                    self._withdraw(entry)
                    self._record_outcome_locked(
                        "cancelled", "operator_override_cancel_waiter", entry["owner"])
                    self._metrics["cancelled"] += 1
                    self._cond.notify_all()
                    return True
            return False

    @staticmethod
    def _queue_class(entry):
        """Classify a waiter for reorder: protected, unprotected, barrier."""
        owner = entry.get("owner") or {}
        operation = str(owner.get("operation") or "")
        if not owner.get("binding_id") or operation not in QUEUE_KNOWN_OPS:
            return "barrier"
        return "protected" if operation in QUEUE_PROTECTED_OPS else "unprotected"

    def reorder_waiter(self, request_id, direction):
        """Adjacently move one queued waiter up (-1) or down (+1).

        Returns (moved, reason). The active owner is never movable (it is
        not in the waiters list). Submit/receipt entries are protected:
        they may move forward across known unprotected entries, never
        backward, and preserve FIFO among themselves; unprotected
        entries reorder only within protected-entry gaps; unknown
        operation classes and binding-less global entries are barriers.
        All projections are computed before any mutation: expiry
        enforcement runs first under the lock, then fence, identity,
        barrier, and frozen-cap checks refuse atomically (order and
        every deadline unchanged). Deadlines only extend toward each
        entry's frozen cap (original deadline + min(own_hold, 300s)).
        """
        if direction not in (-1, 1) or not request_id:
            return False, "invalid_request"
        with self._cond:
            now = time.time()
            self._enforce_expired(now)
            if self._fence_blocks():
                return False, "fence_active"
            index = next((i for i, e in enumerate(self._waiters)
                          if (e.get("owner") or {}).get("request_id") == request_id), None)
            if index is None:
                return False, "stale_entry"
            other = index + direction
            if other < 0 or other >= len(self._waiters):
                return False, "at_boundary"
            mover = self._waiters[index]
            crossed = self._waiters[other]
            mover_class = self._queue_class(mover)
            crossed_class = self._queue_class(crossed)
            if mover_class == "barrier" or crossed_class == "barrier":
                return False, "barrier"
            if crossed_class == "protected":
                return False, "protected_crossing"
            if direction == 1 and mover_class == "protected":
                return False, "protected_demotion"
            if direction == -1 and mover_class == "protected" and crossed_class != "unprotected":
                return False, "protected_crossing"
            grace = getattr(self, "_terminating_grace", BROWSER_TERMINATING_GRACE)
            default_hold = getattr(self, "_hold_timeout", TRANSPORT_HOLD_TIMEOUT)
            if self._owner is not None:
                owner_deadline = self._owner.get("deadline_at")
                if owner_deadline:
                    owner_remaining = max(0.0, owner_deadline - now)
                    # Grace only applies on the terminating/retirement path;
                    # a live executing owner normally finishes by deadline.
                    if self._owner.get("stage") == "terminating" or owner_deadline <= now:
                        owner_remaining += grace
                else:
                    owner_remaining = 300.0 + grace
            else:
                owner_remaining = 0.0
            new_order = list(self._waiters)
            new_order[index], new_order[other] = new_order[other], new_order[index]
            ahead = owner_remaining
            projections = []
            for entry in new_order:
                cap = entry.get("wait_cap_at")
                if cap is None:
                    return False, "cap_missing"
                projected = now + ahead
                if projected > cap:
                    return False, "cap_exceeded"
                projections.append(projected)
                ahead += min(entry.get("hold_timeout") or default_hold, 300.0)
            self._waiters[index], self._waiters[other] = self._waiters[other], self._waiters[index]
            for entry, projected in zip(new_order, projections):
                entry["wait_deadline_at"] = max(entry.get("wait_deadline_at", projected),
                                                min(projected, entry["wait_cap_at"]))
            self._metrics["reordered"] = self._metrics.get("reordered", 0) + 1
            self._cond.notify_all()
            return True, "moved"

    def retire_owner(self, attempt_id=None, request_id=None):
        """Operator override: retire the current owner immediately.

        Used when the owner thread is wedged in `terminating` past its
        deadline. A live holder is recorded retired so its late release
        is a tolerated no-op, and any unverified termination process
        group is SIGKILLed so the fence can clear.
        """
        with self._cond:
            owner = self._owner
            if owner is None:
                return False
            if attempt_id and owner.get("attempt_id") != attempt_id:
                return False
            if request_id and owner.get("request_id") != request_id:
                return False
            thread = self._owner_thread
            if thread is not None and thread.is_alive() and thread.ident is not None:
                self._retired_idents.add(thread.ident)
            fence = self._termination_fence
            if fence and fence.get("pid"):
                try:
                    os.killpg(fence["pid"], signal.SIGKILL)
                except OSError:
                    pass
            retired = dict(owner)
            self._record_outcome_locked("timeout", "operator_override_retire_owner", retired)
            self._owner_ident = None
            self._owner = None
            self._owner_thread = None
            self._depth = 0
            self._cond.notify_all()
            return True

    def clear_termination_fence(self):
        """Operator override: kill the fenced process group and clear it."""
        with self._cond:
            fence = self._termination_fence
            if not fence:
                return False
            if fence.get("pid"):
                try:
                    os.killpg(fence["pid"], signal.SIGKILL)
                except OSError:
                    pass
            self._termination_fence = None
            self._metrics["termination_recovered"] += 1
            self._cond.notify_all()
            return True

    def _withdraw(self, entry):
        try:
            self._waiters.remove(entry)
        except ValueError:
            pass

    def _enforce_expired(self, now):
        """Apply the hold deadline (call with the condition lock held).

        Past the deadline the owner is marked ``terminating`` but keeps
        ownership while its thread is alive — ownership is only cleared
        once the holder is actually gone (dead thread), so a live browser
        operation is never traded away mid-flight. Returns the owner
        record when the deadline has passed, else None.
        """
        # Escalate a stale termination fence: after the grace period the
        # unverified process group is SIGKILLed so _fence_blocks can clear
        # instead of fencing every later grant forever.
        fence = self._termination_fence
        grace = getattr(self, "_terminating_grace", BROWSER_TERMINATING_GRACE)
        if fence and fence.get("pid") and now - (fence.get("since") or now) > grace:
            try:
                os.killpg(fence["pid"], signal.SIGKILL)
            except OSError:
                pass
        owner = self._owner
        if owner is None:
            return None
        deadline = owner.get("deadline_at")
        if deadline is None or now <= deadline:
            return None
        owner["stage"] = "terminating"
        thread = self._owner_thread
        if thread is not None and thread.is_alive() and now <= deadline + grace:
            return dict(owner)
        if thread is not None and thread.is_alive() and thread.ident is not None:
            # Grace exceeded with the holder still alive (wedged outside
            # its subprocess timeouts): retire ownership anyway so the
            # queue can move. The retired thread's later release() is a
            # tolerated no-op (see _retired_idents), never a steal-back.
            self._retired_idents.add(thread.ident)
        retired = dict(owner)
        self._record_outcome_locked("timeout", "owner_hold_timeout", retired)
        self._owner_ident = None
        self._owner = None
        self._owner_thread = None
        self._depth = 0
        self._cond.notify_all()
        return retired

    def remaining_budget(self):
        """Seconds left on the calling thread's hold, or None when not owner."""
        with self._cond:
            if self._owner_ident != threading.get_ident() or self._owner is None:
                return None
            deadline = self._owner.get("deadline_at")
            return None if deadline is None else max(0.0, deadline - time.time())

    def _fence_blocks(self):
        """True while an unverified termination fence is in place (cond held).

        A dead owner can never bypass it: the group is re-probed, and the
        fence clears only when the owned process group is provably gone.
        """
        fence = self._termination_fence
        if not fence:
            return False
        pid = fence.get("pid")
        if pid:
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                self._termination_fence = None
                self._metrics["termination_recovered"] += 1
                return False
            except OSError:
                pass
        return True

    def enforce_timeouts(self, now=None):
        """Retire/mark an expired owner, if any (public hook + tests)."""
        with self._cond:
            return self._enforce_expired(time.time() if now is None else now)

    def _ensure_watchdog(self):
        """Start the independent expiry watchdog once per transport."""
        with self._cond:
            if self._watchdog is not None:
                return
            self._watchdog = threading.Thread(
                target=self._watchdog_loop, name="browser-transport-watchdog", daemon=True)
            self._watchdog.start()

    def _watchdog_loop(self):
        """Independent enforcement: never rely on a new caller to expire work."""
        while True:
            time.sleep(self._watchdog_interval)
            with self._cond:
                retired = self._enforce_expired(time.time())
                if retired is not None and retired.get("attempt_id") != self._expired_attempt:
                    self._expired_attempt = retired.get("attempt_id")
                    self._metrics["expired"] += 1

    def note_termination_unverified(self, detail, pid=None):
        """Surface a process group that could not be proven gone and fence it."""
        with self._cond:
            self._metrics["termination_unverified"] += 1
            self._termination_unverified = str(detail)[:500]
            self._termination_fence = {"pid": pid, "detail": str(detail)[:500],
                                       "since": time.time()}

    def release(self):
        """Release one ownership level; only the owning thread may release."""
        ident = threading.get_ident()
        with self._cond:
            if self._owner_ident != ident:
                if ident in self._retired_idents:
                    # This thread's ownership was retired by the watchdog
                    # after the terminating grace; its late release must
                    # not mask the original outcome or steal the new hold.
                    self._retired_idents.discard(ident)
                    return False
                raise RuntimeError("Browser transport released by a non-owner thread")
            self._depth -= 1
            if self._depth == 0:
                owner = self._owner
                attempt_id = owner.get("attempt_id") if owner else None
                deadline = owner.get("deadline_at") if owner else None
                recorded = (self._last_outcome or {}).get("attempt_id")
                if (deadline is not None and time.time() > deadline
                        and recorded != attempt_id):
                    self._record_outcome_locked(
                        "timeout", "owner_hold_timeout", owner)
                self._owner_ident = None
                self._owner = None
                self._owner_thread = None
                self._cond.notify_all()
            return True

    def is_owner(self):
        """True when the calling thread holds the transport."""
        with self._cond:
            return self._owner_ident == threading.get_ident()

    def note_stage(self, stage):
        """Advance the current owner's observable stage; no-op otherwise."""
        with self._cond:
            if self._owner_ident != threading.get_ident() or self._owner is None:
                return False
            self._owner["stage"] = stage
            return True

    def note_outcome(self, outcome, detail=None, identity=None):
        """Record the terminal outcome of a transport attempt.

        ``identity`` defaults to the current owner; pass an explicit dict
        (same shape as an owner entry) when recording for an attempt that
        never acquired ownership (e.g. cancelled while queued).
        """
        with self._cond:
            if identity is None:
                if self._owner is None:
                    return False
                identity = self._owner
            self._record_outcome_locked(outcome, detail, identity)
            return True

    def _record_outcome_locked(self, outcome, detail, identity):
        identity = identity or {}
        self._last_outcome = {
            "project_id": identity.get("project_id"),
            "planner_url": identity.get("planner_url"),
            "worker_session": identity.get("worker_session"),
            "binding_id": identity.get("binding_id"),
            "generation": identity.get("generation"),
            "operation": identity.get("operation"),
            "operation_id": identity.get("operation_id"),
            "attempt_id": identity.get("attempt_id"),
            "request_id": identity.get("request_id"),
            "outcome": outcome,
            "detail": detail,
            "at": time.time(),
        }

    @staticmethod
    def _public_owner(record):
        return {
            "project_id": record.get("project_id"),
            "planner_url": record.get("planner_url"),
            "worker_session": record.get("worker_session"),
            "binding_id": record.get("binding_id"),
            "generation": record.get("generation"),
            "operation": record.get("operation"),
            "operation_id": record.get("operation_id"),
            "attempt_id": record.get("attempt_id"),
            "request_id": record.get("request_id"),
            "coalesce_key": record.get("coalesce_key"),
            "stage": record.get("stage") or "executing",
            "enqueued_at": record.get("enqueued_at"),
            "started_at": record.get("started_at"),
            "deadline_at": record.get("deadline_at"),
        }

    def status(self):
        """Point-in-time t2b transport snapshot (additive, read-only)."""
        with self._cond:
            now = time.time()
            self._enforce_expired(now)
            self._snapshot_seq += 1
            owner = (self._public_owner(self._owner)
                     if self._owner is not None else None)
            pending = []
            for index, entry in enumerate(self._waiters):
                record = entry["owner"]
                pending.append({
                    "position": index + 1,
                    "project_id": record.get("project_id"),
                    "planner_url": record.get("planner_url"),
                    "worker_session": record.get("worker_session"),
                    "binding_id": record.get("binding_id"),
                    "generation": record.get("generation"),
                    "operation": record.get("operation"),
                    "operation_id": record.get("operation_id"),
                    "attempt_id": None,
                    "request_id": record.get("request_id"),
                    "coalesce_key": record.get("coalesce_key"),
                    "enqueued_at": entry["enqueued_at"],
                    "wait_deadline_at": entry.get("wait_deadline_at"),
                    "wait_cap_at": entry.get("wait_cap_at"),
                    "wait_seconds": round(max(0.0, now - entry["enqueued_at"]), 3),
                })
            return {
                "available": True,
                "snapshot_seq": self._snapshot_seq,
                "snapshot_at": now,
                "boot_id": self._boot_id,
                "owner": owner,
                "pending": pending,
                "last_outcome": (dict(self._last_outcome)
                                 if self._last_outcome is not None else None),
                "metrics": {
                    "queue_depth": len(pending),
                    "owner_age_seconds": (round(now - owner["started_at"], 3)
                                          if owner and owner.get("started_at") else None),
                    "oldest_wait_seconds": (round(now - pending[0]["enqueued_at"], 3)
                                            if pending else None),
                    "executed": dict(self._metrics["executed"]),
                    "coalesced": self._metrics["coalesced"],
                    "waiting": self._metrics["waited"],
                    "cancelled": self._metrics["cancelled"],
                    "wait_seconds_total": round(self._metrics["wait_seconds_total"], 3),
                    "expired": self._metrics["expired"],
                    "excessive_wait": self._metrics["excessive_wait"],
                    "termination_unverified": self._metrics["termination_unverified"],
                    "termination_recovered": self._metrics["termination_recovered"],
                    "fairness_rejected": self._metrics.get("fairness_rejected", 0),
                    "reordered": self._metrics.get("reordered", 0),
                    "max_waiters_per_project": getattr(self, "_max_waiters_per_project", BROWSER_MAX_WAITERS_PER_PROJECT),
                    "excessive_wait_seconds": getattr(self, "_excessive_wait_seconds", BROWSER_EXCESSIVE_WAIT),
                    "hold_timeout_seconds": getattr(self, "_hold_timeout", TRANSPORT_HOLD_TIMEOUT),
                    "terminating_grace_seconds": getattr(self, "_terminating_grace", BROWSER_TERMINATING_GRACE),
                    "coalesce_duplicates": getattr(self, "_coalesce_enabled", True),
                    "termination_fence": (dict(self._termination_fence)
                                          if self._termination_fence else None),
                    "termination_unverified_detail": self._termination_unverified,
                },
                "error": None,
            }



@contextlib.contextmanager
def browser_operation(adapters, operation, identity=None, valid=None, hold_timeout=None):
    """Hold the shared browser transport for exactly one operation.

    Used by both the relay engines and the dashboard's operator actions so
    every Planner browser call, wherever it originates, goes through the same
    FIFO queue. The hold covers only the operation; callers release between
    polling intervals and receipt waits.
    """
    acquire = getattr(adapters, "acquire_transport", None)
    if not callable(acquire):
        yield None
        return
    owner = {"operation": operation, **(identity or {})}
    record = acquire(owner, valid, hold_timeout)
    if record is False:
        raise BrowserOperationCancelled(
            f"Browser {operation} operation was cancelled before execution")
    try:
        yield record
    finally:
        adapters.release_transport()


# Dedicated Chrome LaunchAgent identity. The canonical label is the target;
# the legacy label stays supported until an explicit offline migration.
LAUNCH_AGENT_LEGACY_LABEL = "com.terminalbot.chrome"
LAUNCH_AGENT_CANONICAL_LABEL = "com.relayx.chrome"
LAUNCH_AGENT_LOG_NAME = "chrome-9223.log"
CDP_PORT = 9223


def launch_agent_plist_path(label, home=None):
    home = Path(home) if home is not None else Path.home()
    return home / "Library" / "LaunchAgents" / f"{label}.plist"


def configured_chrome_profile(env=None):
    """Expected Chrome profile, matching the JS resolver's default."""
    env = env if env is not None else os.environ
    value = env.get("RELAYX_CHROME_PROFILE") or env.get("BOT_CHROME_PROFILE")
    return Path(value).expanduser() if value else Path.home() / ".terminalbot" / "chrome-profile"


def planner_profile_from_plist(path):
    """--user-data-dir from a LaunchAgent plist, or None when unreadable."""
    try:
        with open(path, "rb") as stream:
            data = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    for argument in data.get("ProgramArguments") or []:
        if str(argument).startswith("--user-data-dir="):
            return str(argument).split("=", 1)[1]
    return None


def resolve_launch_agent(loaded, plists_present):
    """Pick exactly one Chrome LaunchAgent, or refuse. Never both.

    Existing legacy-only installations keep using the legacy agent until an
    explicit migration; canonical-only installations use the canonical one.
    """
    loaded = set(loaded)
    plists_present = set(plists_present)
    legacy, canonical = LAUNCH_AGENT_LEGACY_LABEL, LAUNCH_AGENT_CANONICAL_LABEL
    if legacy in loaded and canonical in loaded:
        raise RuntimeError(
            "both RelayX Chrome LaunchAgents are loaded; refusing to choose or to stop either")
    if canonical in loaded:
        return canonical, "loaded"
    if legacy in loaded:
        return legacy, "loaded"
    if canonical in plists_present and legacy in plists_present:
        raise RuntimeError(
            "both RelayX Chrome LaunchAgent plists exist but neither is loaded; "
            "resolve the conflict explicitly")
    if canonical in plists_present:
        return canonical, "installed"
    if legacy in plists_present:
        return legacy, "installed"
    raise RuntimeError("no RelayX Chrome LaunchAgent is installed")


class LiveAdapters:
    """Real destinations. No call is made until the operator starts the relay."""
    WORKER_EXPORT_CACHE_SECONDS = 3.0

    def __init__(self, adapter_dir, opencode_bin="opencode", runner=None,
                 worker_delivery="http_prompt", background_submit=False,
                 background_method="dom-click"):
        self.adapter_dir = Path(adapter_dir)
        self.opencode_bin = opencode_bin
        # Default runner owns each CLI's process group so a hung adapter can
        # be terminated and reaped without touching Chrome or other processes.
        self.runner = runner if runner is not None else _bounded_subprocess_run
        if worker_delivery not in ("http_prompt", "cli"):
            raise ValueError("worker_delivery must be 'http_prompt' or 'cli'")
        # HTTP prompt submission is the default; the legacy blocking CLI is
        # available only by explicit selection.
        self.worker_delivery = worker_delivery
        # Opt-in background Planner interactions (submit + attributable draft
        # clearing) that never activate the tab. Default False keeps the
        # existing foreground implementation active until the background path
        # is live-verified and accepted.
        self.background_submit = bool(background_submit)
        # Submission method used only in background mode. Independent methods,
        # never combined; 'enter' stays the default until DOM click is verified.
        self.background_method = str(background_method or "enter")
        self._worker_cache = {}
        # Per-session degraded-read notes (truncated paged read recovered via
        # file capture / export fallback); surfaced as worker_state
        # "read_error" so a recovered-but-degraded read is never silent.
        self._worker_read_notes = {}
        self._call_lock = threading.Lock()
        self._call_cache = {}
        self._call_inflight = {}
        # Shared-browser transport ownership (Concern 1): every mutating
        # Planner-browser call below runs under this coordinator so
        # independent projects cannot interleave focus/refresh/feed/submit.
        # Reads (verify_delivery, readiness, title) stay unlocked: they are
        # focus-free and receipt matching fences transient observations.
        self._transport = _BrowserTransport()
        # Shared reload coordination (FH-03): per-conversation load-limit
        # expiry and last full-reload time, shared by every engine using
        # this adapter instance. DOM-only probes (extract/readiness) never
        # consult this; only actual reload paths (refresh/reopen/submit)
        # check it, so projects cannot bypass each other's cooldowns while
        # healthy polling stays fast. Transport ownership is never held
        # across a cooldown: guards raise before acquiring it.
        self._reload_lock = threading.Lock()
        self._load_limit_until = {}
        self._last_reload_at = {}
        self._last_verified_at = {}
        # Passive HTTP evidence gathered during the last Planner navigation
        # (refresh/reopen): browser-observed statuses + Retry-After.
        self._last_planner_snapshot_http = []
        # Traffic control shared by every engine on this profile: in-flight
        # read-only observation sharing and a conversation-scoped circuit
        # breaker (several slots may share one Planner conversation).
        self._observation_lock = threading.Lock()
        self._observation_inflight = {}
        self._observation_cache = {}
        self._observation_epoch = 0
        self._observation_metrics = {"executed": {}, "coalesced": {}, "throttled": {}}
        self._conversation_cooldown_lock = threading.Lock()
        self._conversation_cooldown = {}

    def _observe_metric_locked(self, kind, key):
        operation = str((key or ("unknown",))[0])
        bucket = self._observation_metrics[kind]
        bucket[operation] = int(bucket.get(operation) or 0) + 1

    def observation_metrics(self):
        """Per-operation shared-observation counters (separate from queue wait)."""
        with self._observation_lock:
            return {"executed": dict(self._observation_metrics["executed"]),
                    "coalesced": dict(self._observation_metrics["coalesced"]),
                    "throttled": dict(self._observation_metrics["throttled"]),
                    "cached_entries": len(self._observation_cache),
                    "epoch": self._observation_epoch}

    def invalidate_observations(self, reason=None):
        """Drop reusable observations after an event that makes them stale.

        Called on submission, navigation/refresh/reopen/open, draft mutation,
        binding change and lifecycle generation change. In-flight work keeps
        its identity; only reuse is invalidated.
        """
        with self._observation_lock:
            self._observation_cache.clear()
            self._observation_epoch += 1

    def shared_observation(self, key, loader, min_interval=0.0):
        """Single-flight plus frequency-controlled read-only observation.

        Concurrent identical observations wait for the leader and receive its
        result (coalesced). Sequential equivalent observations within
        ``min_interval`` reuse the last result (throttled) instead of driving
        the browser again. The interval is operation-specific and derived from
        the intended polling cadence by the caller; 0 disables reuse (only
        in-flight sharing). Every invalidation event bumps the epoch, so a
        cached or in-flight result can never cross a submission, navigation,
        draft mutation, binding change or lifecycle generation: both the
        original caller and followers re-observe once and then fail rather
        than deliver a doubly-invalidated result.
        """
        for _attempt in range(2):
            epoch = self._observation_epoch
            full_key = (key, epoch)
            with self._observation_lock:
                cached = self._observation_cache.get(full_key)
                if cached is not None and min_interval > 0 and time.monotonic() - cached[1] <= min_interval:
                    self._observe_metric_locked("throttled", key)
                    return cached[0]
                entry = self._observation_inflight.get(full_key)
                if entry is not None:
                    self._observe_metric_locked("coalesced", key)
                    leader = False
                else:
                    entry = {"event": threading.Event(), "result": None, "error": None}
                    self._observation_inflight[full_key] = entry
                    leader = True
            if leader:
                try:
                    entry["result"] = loader()
                except Exception as exc:
                    entry["error"] = exc
                finally:
                    with self._observation_lock:
                        self._observation_inflight.pop(full_key, None)
                        # Cache only while this observation still belongs to
                        # the current generation.
                        if entry["error"] is None and self._observation_epoch == epoch:
                            self._observation_cache[full_key] = (entry["result"], time.monotonic())
                            cutoff = time.monotonic() - 300.0
                            for stale in [k for k, v in self._observation_cache.items() if v[1] < cutoff]:
                                self._observation_cache.pop(stale, None)
                        self._observe_metric_locked("executed", key)
                    entry["event"].set()
                if entry["error"] is not None:
                    raise entry["error"]
                if self._observation_epoch != epoch:
                    continue  # invalidated while executing: never deliver
                return entry["result"]
            entry["event"].wait()
            if self._observation_epoch != epoch:
                continue  # invalidated while waiting: never deliver
            if entry["error"] is not None:
                raise entry["error"]
            return entry["result"]
        raise BrowserOperationCancelled(
            "Planner observation was invalidated before it could be delivered")

    def note_conversation_cooldown(self, url, seconds, evidence="inferred"):
        """Record a cooldown for this conversation (shared across slots)."""
        key = self._conversation_key(url)
        with self._conversation_cooldown_lock:
            entry = self._conversation_cooldown.get(key) or {}
            self._conversation_cooldown[key] = {
                "until": time.time() + float(seconds), "seconds": float(seconds),
                "evidence": evidence, "attempt": int(entry.get("attempt") or 0) + 1}

    def conversation_cooldown(self, url):
        """Active shared cooldown for this conversation, if any."""
        key = self._conversation_key(url)
        with self._conversation_cooldown_lock:
            entry = self._conversation_cooldown.get(key)
        if not entry:
            return None
        remaining = entry["until"] - time.time()
        if remaining <= 0:
            return None
        return {**entry, "remaining_seconds": remaining}

    def clear_conversation_cooldown(self, url):
        key = self._conversation_key(url)
        with self._conversation_cooldown_lock:
            self._conversation_cooldown.pop(key, None)

    @staticmethod
    def _conversation_key(url):
        parts = urlparse(url or "").path.rstrip("/").split("/")
        return parts[-1] if len(parts) >= 2 and parts[-2] == "c" else (url or "")

    def _note_passive_http(self, url, rows):
        """Record passively observed HTTP rows for this conversation.

        Conversation-scoped: a 429 extends only this conversation's
        load-limit guard, by Retry-After when the provider exposed it.
        """
        rows = [row for row in (rows or []) if isinstance(row, dict)]
        self._last_planner_snapshot_http = rows
        observed_429 = [row for row in rows if row.get("status") == 429]
        if observed_429:
            retry_after = _retry_after_seconds(next(
                (row.get("retry_after") for row in observed_429 if row.get("retry_after")), None))
            with self._reload_lock:
                self._load_limit_until[self._conversation_key(url)] = (
                    time.time() + (retry_after if retry_after else 60.0))
        return rows

    def _remaining_budget(self):
        """Seconds left in the current browser hold, or None when unbounded."""
        budget = getattr(self._transport, "remaining_budget", None)
        if not callable(budget):
            return None
        try:
            return budget()
        except Exception:
            return None

    def _load_limit_remaining(self, url):
        key = self._conversation_key(url)
        with self._reload_lock:
            until = self._load_limit_until.get(key, 0)
        return max(0.0, until - time.time()) if until else 0.0

    def _check_reload_allowed(self, url):
        remaining = self._load_limit_remaining(url)
        if remaining:
            raise RuntimeError(f"Planner conversation load-limited; reload deferred {int(remaining)}s")

    def _note_reload(self, url):
        with self._reload_lock:
            self._last_reload_at[self._conversation_key(url)] = time.time()

    def _note_verified(self, url):
        with self._reload_lock:
            self._last_verified_at[self._conversation_key(url)] = time.time()



    def acquire_transport(self, owner, valid=None, hold_timeout=None):
        """Hold exclusive browser transport ownership (see _BrowserTransport).

        The caller must invoke this outside any engine-lock hold and must
        pair every acquisition with release_transport(), preferably in a
        finally block so failures always release ownership. Returns the
        live attempt record on success, False when invalidated/coalesced.
        """
        return self._transport.acquire(owner, valid, hold_timeout)

    def release_transport(self):
        """Release one ownership level; raises unless the caller owns it."""
        return self._transport.release()

    def is_transport_owner(self):
        """True when the calling thread holds the transport."""
        return self._transport.is_owner()

    def cancel_transport_waiter(self, request_id):
        """Operator override: cancel one queued transport attempt."""
        return self._transport.cancel_waiter(request_id)

    def reorder_transport_waiter(self, request_id, direction):
        """Operator override: adjacently reorder one queued transport wait."""
        moved, reason = self._transport.reorder_waiter(request_id, direction)
        return {"ok": moved, "moved": moved, "reason": reason}

    def retire_transport_owner(self, attempt_id=None, request_id=None):
        """Operator override: retire the wedged current transport owner."""
        return self._transport.retire_owner(attempt_id=attempt_id, request_id=request_id)

    def clear_termination_fence(self):
        """Operator override: kill and clear the termination fence."""
        return self._transport.clear_termination_fence()

    def note_transport_stage(self, stage):
        """Advance the current owner's observable stage; no-op if unowned."""
        return self._transport.note_stage(stage)

    def note_transport_outcome(self, outcome, detail=None, identity=None):
        """Record a transport outcome for status (see _BrowserTransport)."""
        return self._transport.note_outcome(outcome, detail, identity)

    def transport_status(self):
        """t2b transport snapshot for dashboard status (see _BrowserTransport)."""
        return self._transport.status()

    def _singleflight(self, key, ttl, fn):
        """Run fn at most once per `ttl` seconds per key. Concurrent callers
        sharing a key always wait for the leader and get its result.
        `ttl<=0` disables the freshness window (in-flight dedup only,
        no stale answers); errors are never cached."""
        with self._call_lock:
            if ttl > 0:
                cached = self._call_cache.get(key)
                if cached and time.monotonic() - cached[1] <= ttl:
                    return cached[0]
            entry = self._call_inflight.get(key)
            if entry is None:
                entry = {"event": threading.Event()}
                self._call_inflight[key] = entry
                is_leader = True
            else:
                is_leader = False
        if is_leader:
            try:
                entry["result"] = fn()
                entry["error"] = None
            except Exception as exc:
                entry["result"], entry["error"] = None, exc
            with self._call_lock:
                self._call_inflight.pop(key, None)
                if entry["error"] is None and ttl > 0:
                    self._call_cache[key] = (entry["result"], time.monotonic())
            entry["event"].set()
            if entry["error"] is not None:
                raise entry["error"]
            return entry["result"]
        entry["event"].wait()
        if entry["error"] is not None:
            raise entry["error"]
        return entry["result"]

    @staticmethod
    def _json(result):
        raw = (result.stdout or "").strip()
        if raw:
            try:
                return json.loads(raw)
            except ValueError:
                pass
        for line in reversed(raw.splitlines()):
            try: return json.loads(line)
            except ValueError: continue
        return {}

    def _extract(self, url, open_if_missing=False):
        started = time.monotonic()
        command = ["node", str(self.adapter_dir / "extract_chatgpt.js"), url]
        if not open_if_missing:
            command.append("--no-open")
        result = self.runner(command,
                             capture_output=True, text=True, timeout=75,
                             env={**os.environ, "RELAYX_CHATGPT_URL": url, "BOT_CHATGPT_URL": url})
        extraction_seconds = round(time.monotonic() - started, 3)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Planner extraction failed")[-1500:])
        data = self._json(result)
        def conv_id(value):
            parts = urlparse(value or "").path.rstrip("/").split("/")
            return parts[-1] if len(parts) >= 2 and parts[-2] == "c" else None
        expected_id = conv_id(url)
        if not expected_id or conv_id(data.get("conversation_url")) != expected_id:
            raise RuntimeError("Planner extractor observed a different conversation")
        turn = next((m for m in reversed(data.get("all_turns", [])) if m.get("id")), None)
        tab_state = (data.get("diagnostics") or {}).get("tab_state") or {}
        banners = [str(b) for b in (tab_state.get("errorBanners") or [])]
        load_limited = any(marker in b.lower() for b in banners
                           for marker in ("temporary limit", "out of usage"))
        # Confirmed 429 requires a browser-observed HTTP status for this
        # conversation (passive response/console observation). Banner text is
        # only inferred rate-limit evidence; a bare "429" string anywhere in
        # the text is never treated as confirmation.
        passive_http = [row for row in ((data.get("diagnostics") or {}).get("passive_http") or [])
                        if isinstance(row, dict)]
        rate_limited_confirmed = any(row.get("status") == 429 for row in passive_http)
        rate_limited_inferred = bool(load_limited or re.search(
            r"too many requests|rate[ -]limit", " ".join(banners), re.I))
        rate_limited = bool(rate_limited_confirmed or rate_limited_inferred)
        auth_blocked = bool(tab_state.get("authBlocked"))
        conv_key = self._conversation_key(url)
        with self._reload_lock:
            if load_limited or rate_limited:
                # Set the expiry only on transition into the limited state.
                # Rolling it forward on every poll would keep the guard
                # permanently closed (refresh could never be attempted again
                # even after ChatGPT's window lifts). The window equals the
                # first cooldown step; it is our conservative guard, not
                # provider Retry-After evidence, so it never extends the
                # approved 60/120/300/600 schedule.
                self._load_limit_until.setdefault(conv_key, time.time() + 60.0)
                self._last_reload_at.pop(conv_key, None)
            else:
                self._load_limit_until.pop(conv_key, None)
                if data.get("extracted_text") or data.get("all_turns"):
                    self._last_verified_at[conv_key] = time.time()
        return {
            "id": data.get("message_identifier"), "text": data.get("extracted_text", ""),
            "writing_blocks": data.get("writing_blocks") if isinstance(data.get("writing_blocks"), list) else [],
            "role": "assistant" if data.get("latest_message_is_assistant") else "other",
            "completed": data.get("completion_status") == "completed",
            "conversation_id": data.get("conversation_id") or expected_id,
            "diagnostics": data.get("diagnostics") or {}, "all_turns": data.get("all_turns") or [],
            # ChatGPT's temporary conversation-load limit renders a banner
            # instead of the conversation. That is neither a promptless
            # reply nor a generation in progress: classify it separately so
            # callers back off instead of refresh-looping (see _planner_turn).
            "load_limited": load_limited,
            "rate_limited": rate_limited,
            "rate_limited_confirmed": rate_limited_confirmed,
            "rate_limited_inferred": rate_limited_inferred,
            "auth_blocked": auth_blocked,
            "extraction_seconds": extraction_seconds,
            # ChatGPT's per-conversation maximum length: the conversation can
            # no longer accept or produce messages, so no relay work is
            # possible on this Planner URL until the binding is rotated.
            "max_length": bool(data.get("max_length")),
            "turn": turn,
        }

    def verify(self, url, session):
        planner = self._extract(url, open_if_missing=True)
        diagnostics = planner.get("diagnostics", {})
        tab_state = diagnostics.get("tab_state") or {}
        composer = tab_state.get("composer") or {}
        if not (diagnostics.get("rendered") or composer.get("found")) or tab_state.get("authBlocked") is not False:
            raise RuntimeError("Planner conversation is not authenticated and rendered")
        planner_id = planner["conversation_id"]
        result = self.runner([self.opencode_bin, "api", "session.get", "--param", "sessionID=" + session],
                             capture_output=True, text=True, timeout=15, env=os.environ.copy())
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Worker session lookup failed")[-1000:])
        payload = self._json(result).get("data", {})
        if payload.get("id") != session:
            raise RuntimeError("OpenCode returned a different Worker session")
        return {"ok": True, "planner_conversation_id": planner_id,
                "worker_session": payload["id"]}

    def verify_endpoint(self, endpoint):
        """Verify ONE endpoint through its Agent adapter (no dispatch)."""
        endpoint = endpoint or {}
        kind = str(endpoint.get("kind") or "").strip().lower()
        if kind == "opencode":
            session = str(endpoint.get("session") or "").strip()
            if not session:
                raise RuntimeError("OpenCode session ID is required")
            info = self._worker_session_info(session)
            return {"ok": True, "kind": "opencode", "session": info.get("id"),
                    "title": str(info.get("title") or "").strip() or None,
                    "project_id": info.get("projectID"),
                    "directory": (info.get("location") or {}).get("directory")}
        if kind == "chatgpt":
            url = str(endpoint.get("url") or "").strip()
            if not url:
                raise RuntimeError("ChatGPT conversation URL is required")
            planner = self._extract(url, open_if_missing=True)
            diagnostics = planner.get("diagnostics", {})
            tab_state = diagnostics.get("tab_state") or {}
            composer = tab_state.get("composer") or {}
            if (not (diagnostics.get("rendered") or composer.get("found"))
                    or tab_state.get("authBlocked") is not False):
                raise RuntimeError("ChatGPT conversation is not authenticated and rendered")
            return {"ok": True, "kind": "chatgpt",
                    "conversation_id": planner["conversation_id"], "title": None}
        raise RuntimeError("Endpoint Agent must be ChatGPT or OpenCode")

    def verify_endpoints(self, planner, worker):
        """Independent verification for both endpoints; never dispatches."""
        results = {"planner": self.verify_endpoint(planner),
                   "worker": self.verify_endpoint(worker)}
        identities = {(row["kind"], row.get("session") or row.get("conversation_id"))
                      for row in results.values()}
        if len(identities) != 2:
            raise RuntimeError("Planner and Worker endpoints must be different")
        return {"ok": True, **results,
                "planner_session": results["planner"].get("session"),
                "worker_session": results["worker"].get("session"),
                "planner_conversation_id": results["planner"].get("conversation_id"),
                "worker_conversation_id": results["worker"].get("conversation_id"),
                "planner_title": results["planner"].get("title"),
                "worker_title": results["worker"].get("title")}

    def verify_sessions(self, planner_session, worker_session):
        """Exact identity for two independent OpenCode sessions."""
        if not planner_session or not worker_session:
            raise RuntimeError("Both OpenCode session IDs are required")
        if planner_session == worker_session:
            raise RuntimeError("Planner and Worker must be different OpenCode sessions")
        result = self.verify_endpoints(
            {"kind": "opencode", "session": planner_session},
            {"kind": "opencode", "session": worker_session})
        planner, worker = result["planner"], result["worker"]
        return {"ok": True,
                "planner_session": planner.get("session"),
                "worker_session": worker.get("session"),
                "planner_title": planner.get("title"),
                "worker_title": worker.get("title"),
                "planner_project_id": planner.get("project_id"),
                "worker_project_id": worker.get("project_id"),
                "planner_directory": planner.get("directory"),
                "worker_directory": worker.get("directory")}

    def planner_latest(self, url):
        return self._extract(url)

    def _worker_session_info(self, session):
        result = self.runner([self.opencode_bin, "api", "session.get", "--param", "sessionID=" + session],
                             capture_output=True, text=True, timeout=15, env=os.environ.copy())
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Worker session lookup failed")[-1000:])
        payload = self._json(result).get("data", {})
        if payload.get("id") != session:
            raise RuntimeError("OpenCode returned a different Worker session")
        return payload

    def list_worker_sessions(self, directory=None, limit=50):
        """Read-only: recent OpenCode sessions, optionally scoped to one
        working directory (server-side filter). Lets the operator choose
        a worker instead of pasting a session id blind."""
        cmd = [self.opencode_bin, "api", "session.list"]
        if directory:
            cmd += ["--param", "directory=" + directory]
        result = self.runner(cmd, capture_output=True, text=True, timeout=30, env=os.environ.copy())
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Worker session list failed")[-1000:])
        data = self._json(result).get("data", [])
        rows = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            timing = item.get("time") if isinstance(item.get("time"), dict) else {}
            busy = bool(timing.get("busy", 0) > timing.get("idle", 0))
            rows.append({"session_id": item["id"], "title": item.get("title") or "",
                         "opencode_project_id": item.get("projectID"),
                         "directory": item.get("directory") or "",
                         "busy": busy, "updated": timing.get("updated")})
            if len(rows) >= limit:
                break
        return rows

    def planner_conversation_title(self, url):
        """Read-only: the bound conversation's tab title, or None.

        Never submits, reloads, or edits anything; opens the owned tab when
        it is not already open, exactly like the read-only verify path.
        """
        result = self.runner(["node", str(self.adapter_dir / "send_chatgpt.js"), "title", url],
                             capture_output=True, text=True, timeout=60, env=os.environ.copy())
        if result.returncode:
            return None
        return (self._json(result).get("title") or "").strip() or None

    def create_planner_session(self, gpt_url, initial_text=None):
        """Create a conversation in a GPT; return the adapter payload.

        gpt_url must be a GPT base derived from a bound conversation in
        that project (project-aware generation). With initial_text the new
        conversation materializes with an id; fails closed otherwise.
        """
        result = self.runner(["node", str(self.adapter_dir / "send_chatgpt.js"), "create",
                              gpt_url, initial_text or ""],
                             capture_output=True, text=True, timeout=180,
                             env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or not payload.get("ok"):
            raise RuntimeError(
                "Planner session creation failed: "
                + str(payload.get("reason") or payload.get("error") or "adapter error"))
        return payload

    def rename_planner_session(self, url, title):
        """Rename one conversation and verify the exact resulting title."""
        result = self.runner(["node", str(self.adapter_dir / "send_chatgpt.js"), "rename",
                              url, title],
                             capture_output=True, text=True, timeout=120,
                             env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or not payload.get("renamed"):
            raise RuntimeError(
                "Planner session rename failed: "
                + str(payload.get("reason") or payload.get("title") or "adapter error"))
        return payload

    def list_planner_titles(self, gpt_url):
        """Read-only sidebar conversation titles inside one GPT.

        Best-effort by design: returns whatever the sidebar has rendered,
        deduped by conversation id. Callers augment stored titles with
        these and fall back to stored titles alone on any failure.
        """
        result = self.runner(["node", str(self.adapter_dir / "send_chatgpt.js"), "titles",
                              gpt_url],
                             capture_output=True, text=True, timeout=90,
                             env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or not payload.get("ok"):
            raise RuntimeError(
                "Planner title enumeration failed: "
                + str(payload.get("reason") or payload.get("error") or "adapter error"))
        return [row for row in (payload.get("titles") or []) if isinstance(row, dict)]

    def worker_session_identity(self, session):
        """Project-grade identity for one Worker session: the OpenCode
        project it belongs to and the working directory it runs in.
        Read-only; raises when the session cannot be resolved."""
        info = self._worker_session_info(session)
        location = info.get("location") if isinstance(info.get("location"), dict) else {}
        return {"session_id": info.get("id") or session,
                "opencode_project_id": info.get("projectID"),
                "directory": location.get("directory"),
                "title": str(info.get("title") or "").strip() or None}

    def _worker_messages(self, session, updated=None):
        cached = self._worker_cache.get(session)
        if (updated is not None and cached and cached[0] == updated
                and time.monotonic() - cached[2] < self.WORKER_EXPORT_CACHE_SECONDS):
            return cached[1]
        fd, path = tempfile.mkstemp(prefix="relayx-export-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf8") as output:
                result = self.runner([self.opencode_bin, "session", "export", session],
                                     stdout=output, stderr=subprocess.PIPE, text=True,
                                     timeout=30, env=os.environ.copy())
            if result.returncode:
                raise RuntimeError((result.stderr or result.stdout or "Worker export failed")[-1000:])
            data = json.loads(Path(path).read_text(encoding="utf8"))
            messages = data.get("messages", [])
            if updated is not None:
                self._worker_cache[session] = (updated, messages, time.monotonic())
            return messages
        finally:
            try: os.unlink(path)
            except OSError: pass

    def worker_destination_messages(self, session):
        info = self._worker_session_info(session)
        messages = self._worker_messages(session, (info.get("time") or {}).get("updated"))
        return [{"id": (message.get("info") or {}).get("id", message.get("id")),
                 "text": self._worker_text(message),
                 "role": (message.get("info") or {}).get("role", message.get("type"))}
                for message in messages]

    @staticmethod
    def _worker_text(msg):
        info = msg.get("info", {}) if isinstance(msg, dict) else {}
        parts = msg.get("content", msg.get("parts", info.get("parts", [])))
        text = msg.get("text")
        if not text:
            text = "\n".join(p.get("text", "") for p in parts
                              if isinstance(p, dict) and p.get("type") == "text")
        return text or ""

    @staticmethod
    def _paged_data_list(raw):
        """Strict `data` list from a paged messages payload, or None.

        Never degrade to an empty list: the opencode CLI truncates piped
        stdout (~384KiB, measured live 2026-12-28), so a content-heavy
        session's newest-message window can arrive as invalid JSON with
        rc=0. Callers must treat None as a failed read (file retry, then
        the full-export fallback), not as "no messages"."""
        try:
            payload = json.loads(raw or "")
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        return data if isinstance(data, list) else None

    def _worker_assistant_messages_file(self, session, command):
        """Paged read with stdout to a temp file (no pipe truncation)."""
        fd, path = tempfile.mkstemp(prefix="relayx-paged-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf8") as output:
                result = self.runner(command, stdout=output, stderr=subprocess.PIPE,
                                     text=True, timeout=15, env=os.environ.copy())
            if result.returncode:
                raise RuntimeError((getattr(result, "stderr", None)
                                    or getattr(result, "stdout", None)
                                    or "Worker message lookup failed")[-1000:])
            messages = self._paged_data_list(Path(path).read_text(encoding="utf8"))
        finally:
            try: os.unlink(path)
            except OSError: pass
        if messages is None:
            raise RuntimeError(
                f"Worker message lookup for session {session} returned "
                "unparseable output from both piped and file capture")
        return messages

    def _worker_assistant_messages(self, session, limit=8):
        """Paged read of the newest assistant messages. Orders oldest-first
        like `_worker_messages`, so downstream helpers work unchanged."""
        command = [self.opencode_bin, "api", "GET",
                   f"/api/session/{session}/message?limit={limit}&order=desc&type=assistant"]
        result = self.runner(command, capture_output=True, text=True, timeout=15,
                             env=os.environ.copy())
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Worker message lookup failed")[-1000:])
        messages = self._paged_data_list(getattr(result, "stdout", None))
        if messages is not None:
            self._worker_read_notes.pop(session, None)
            return list(reversed(messages))
        messages = self._worker_assistant_messages_file(session, command)
        self._worker_read_notes[session] = (
            "paged Worker read was truncated/unparseable via pipe; "
            "recovered via file capture")
        return list(reversed(messages))

    def worker_state(self, session, cache_seconds=0.0):
        return self._singleflight(("worker_state", session), cache_seconds,
                                  lambda: self._worker_state_uncached(session))

    def _worker_state_uncached(self, session):
        payload = self._worker_session_info(session)
        timing = payload.get("time") or {}
        updated = timing.get("updated")
        read_error = None
        try:
            messages = self._worker_assistant_messages(session, 8)
            read_error = self._worker_read_notes.pop(session, None)
        except Exception as exc:
            # Fast path failed; fall back to the full export so receipts never degrade.
            messages = self._worker_messages(session, updated)
            read_error = f"paged Worker read failed ({str(exc)[:240]}); full export fallback used"
        busy = bool(timing.get("busy") and timing.get("busy", 0) > timing.get("idle", 0))
        busy_since = timing.get("busy") or 0
        # Session timing alone can lie after an aborted turn: OpenCode may
        # leave busy>idle stamped forever (observed live: an aborted step on
        # 2026-12-14 left busy=true for the next fresh run, which then
        # skipped its Planner kickoff and waited on an idle Worker). The
        # newest assistant message is ground truth for turn liveness: a
        # terminal step (error/stop/length) means the turn is over, while a
        # streaming step (no completion, no finish) means it is running.
        newest = messages[-1] if messages else None
        if isinstance(newest, dict):
            info = newest.get("info") or {}
            timing_of = newest.get("time") or info.get("time") or {}
            finish = newest.get("finish", info.get("finish"))
            error = newest.get("error", info.get("error"))
            role = info.get("role", newest.get("type"))
            if role == "assistant":
                if finish == "error" or error or finish in ("stop", "length"):
                    # Only clear the busy stamp when the terminal message is
                    # at least as new as it. A newer busy stamp means another
                    # turn started after that message (the paged assistant
                    # window can lag a just-created turn); clearing it there
                    # sends a fresh-start kickoff into a busy Worker.
                    terminal_at = timing_of.get("completed") or timing_of.get("created") or 0
                    if not busy_since or terminal_at >= busy_since:
                        busy = False
                elif timing_of.get("completed") is None and finish is None:
                    busy = True
        latest = self._completed_worker_message(messages)
        pending_question = self._pending_worker_question(messages, session)
        if pending_question:
            # A Worker blocked on a question-tool call cannot finish its turn,
            # whatever the stale session timing stamps say.
            busy = True
        return {"busy": busy, "latest": None if busy else latest, "latest_completed": latest,
                "progress_marker": timing.get("updated"),
                "pending_question": pending_question, "read_error": read_error}

    def _pending_worker_question(self, messages, session=None):
        """Extract a live `question` tool call from the newest assistant
        messages, or None. Mid-run only: completed questions in history are
        ignored, so a stale answered question never resurfaces."""
        if not messages:
            return None
        for msg in reversed(messages):
            if not isinstance(msg, dict):
                continue
            info = msg.get("info") or {}
            role = info.get("role", msg.get("type"))
            if role != "assistant":
                continue
            parts = msg.get("parts") or msg.get("content") or info.get("parts") or []
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if (part.get("name") or part.get("tool")) != "question":
                    continue
                state = part.get("state") or {}
                if not isinstance(state, dict) or state.get("status") not in ("running", "pending"):
                    continue
                raw_input = state.get("input") or part.get("input") or {}
                raw_questions = raw_input.get("questions") if isinstance(raw_input, dict) else None
                questions = []
                for raw in raw_questions or []:
                    if not isinstance(raw, dict):
                        continue
                    options = [{"label": str(opt.get("label") or ""),
                                "description": str(opt.get("description") or "")}
                               for opt in (raw.get("options") or []) if isinstance(opt, dict)]
                    questions.append({"header": str(raw.get("header") or ""),
                                      "question": str(raw.get("question") or ""),
                                      "options": options,
                                      "multiple": bool(raw.get("multiple")),
                                      "custom": raw.get("custom")})
                if not questions:
                    continue
                first = questions[0]
                result = {"state": "pending",
                          "message_id": info.get("id", msg.get("id")),
                          "part_id": part.get("id"),
                          "header": first["header"],
                          "question": first["question"],
                          "options": first["options"],
                          "multiple": first["multiple"],
                          "questions": questions,
                          "context": self._worker_text(msg).strip()[:1000]}
                if session:
                    result["form_id"] = self._worker_question_form_id(
                        session, result["part_id"], result["message_id"])
                return result
        return None

    def _worker_question_form_id(self, session, part_id, message_id):
        """Form id of the pending question form matching this tool call."""
        try:
            forms = self._session_api_json(
                "GET", f"/api/session/{quote(str(session), safe='')}/form")
        except Exception:
            return None
        if not isinstance(forms, list):
            return None
        for form in forms:
            if not isinstance(form, dict):
                continue
            tool = ((form.get("metadata") or {}).get("tool") or {})
            if tool.get("id") == part_id or tool.get("messageID") == message_id:
                return form.get("id")
        return None

    def _completed_worker_message(self, messages):
        if not messages: return None
        for msg in reversed(messages):
            info = msg.get("info", {}) if isinstance(msg, dict) else {}
            role = info.get("role", msg.get("type"))
            if role != "assistant": continue
            text = self._worker_text(msg)
            done = bool((msg.get("time") or info.get("time") or {}).get("completed")) or messages[-1].get("type") == "idle"
            if text.strip() and done:
                return {"id": info.get("id", msg.get("id")), "text": text, "role": "assistant", "completed": True}
        return None

    def deliver_worker(self, session, text, message_id=None, model=None):
        if self.worker_delivery == "http_prompt":
            return self._deliver_worker_prompt(session, text, message_id, model=model)
        command = [self.opencode_bin, "run", "--session", session, "--format", "json"]
        if model:
            command += ["-m", str(model)]
        command.append(text)
        kwargs = dict(capture_output=True, text=True, env=os.environ.copy())
        # Run the Worker delivery in its own session so Ctrl+C aimed at the
        # dashboard process group cannot kill an in-flight Worker turn.
        timeout = getattr(self, "worker_delivery_timeout", 3600)
        try:
            if self.runner is subprocess.run:
                result = subprocess.run(command, start_new_session=True, timeout=timeout, **kwargs)
            else:
                result = self.runner(command, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"Worker delivery timed out after {timeout}s. "
                f"Incident: worker_delivery_timeout. "
                f"Phase: worker delivery. "
                f"Session: {session}."
            ) from exc
        if result.returncode:
            stderr = (result.stderr or "").strip()
            stdout = (result.stdout or "").strip()
            detail = stderr if stderr else stdout
            incident = self._classify_worker_failure(result)
            # Save full output to a debug file for inspection. MP-02E/DIAG-01:
            # concurrent projects share this path (last writer wins), so the
            # file carries a session/timestamp header identifying its
            # incident, and the raised error names its own session — error
            # attribution never depends on the shared file's content.
            try:
                debug_path = Path(tempfile.gettempdir()) / "relayx-opencode-debug.log"
                debug_path.write_text(
                    f"=== {time.strftime('%Y-%m-%dT%H:%M:%S%z')} session={session} exit={result.returncode} ===\n"
                    f"=== STDERR ===\n{result.stderr or ''}\n\n=== STDOUT ===\n{result.stdout or ''}\n",
                    encoding="utf8")
            except Exception:
                pass
            # Truncate to last 800 chars to capture the actual error, not the
            # echoed message content that fills most of the output.
            detail = detail[-800:] if len(detail) > 800 else detail
            raise RuntimeError(
                f"{incident['summary']} "
                f"Incident: {incident['classification']}. "
                f"Phase: worker delivery. "
                f"Session: {session}. "
                f"Exit code: {result.returncode}. "
                f"Evidence: {debug_path if 'debug_path' in locals() else 'unavailable'}. "
                f"Raw detail: {detail}"
            )
        # A successful OpenCode run is the delivery boundary. Do not impose an
        # extra exact-text/unique-message acceptance rule on its session export;
        # extract the completed assistant response there and relay it unchanged.
        return {"confirmed": True, "provenance": "opencode.run.completed"}

    def list_worker_models(self):
        """Installed provider/model ids from `opencode models` (best effort)."""
        command = [self.opencode_bin, "models"]
        try:
            if self.runner is subprocess.run:
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            else:
                result = self.runner(command, capture_output=True, text=True, timeout=30)
        except Exception:
            return []
        if getattr(result, "returncode", 1):
            return []
        return self.parse_opencode_models(getattr(result, "stdout", "") or "")

    @staticmethod
    def parse_opencode_models(stdout):
        """OpenCode provider/model paths, including nested model ids."""
        models = []
        seen = set()
        for line in (stdout or "").splitlines():
            entry = line.strip()
            parts = entry.split("/")
            if (len(parts) >= 2 and all(parts)
                    and not any(ch.isspace() for ch in entry) and entry not in seen):
                seen.add(entry)
                models.append(entry)
        return models

    def _deliver_worker_prompt(self, session, text, message_id, model=None):
        """Submit one prompt over the OpenCode HTTP API and return acceptance.

        The endpoint returns once the message is queued, not when the agent
        finishes. queue mode preserves the relay's wait-for-idle discipline.
        No model, agent or auto-approval override is sent: the bound session's
        existing model and permissions apply, exactly as with `opencode run`.
        """
        if not message_id:
            raise RuntimeError("HTTP Worker prompt requires a deterministic message id")
        # NOTE: this server's prompt schema has no model field (verified
        # against its OpenAPI spec); the session model is set out-of-band
        # via POST /api/session/{id}/model (see set_session_model), so a
        # per-message model value is deliberately not sent here.
        payload = {"id": message_id, "text": text, "resume": True, "delivery": "queue"}
        command = [self.opencode_bin, "api", "session.prompt",
                   "--param", f"sessionID={session}",
                   "--data", json.dumps(payload, ensure_ascii=False)]
        try:
            result = self.runner(command, capture_output=True, text=True,
                                 timeout=60, env=os.environ.copy())
        except subprocess.TimeoutExpired as exc:
            # The message may or may not have been queued. Never retry or fall
            # back to the CLI automatically: the deterministic message id makes
            # a deliberate retry idempotent, but an uncertain submit is fenced.
            raise RuntimeError(
                f"Worker prompt HTTP submission timed out after 60s; delivery is uncertain. "
                f"Incident: worker_prompt_http_timeout. Phase: worker prompt acceptance. "
                f"Session: {session}.") from exc
        if result.returncode:
            raise RuntimeError(self._prompt_http_error(result, session))
        data = self._json(result).get("data")
        if not isinstance(data, dict):
            raise RuntimeError(
                f"Worker prompt HTTP response carried no message identity; delivery is uncertain. "
                f"Incident: worker_prompt_http. Phase: worker prompt acceptance. Session: {session}.")
        checks = (
            (data.get("sessionID") == session, "session identity"),
            (data.get("type") == "user", "user message type"),
            (data.get("id") == message_id, "message identity"),
            (data.get("delivery") == "queue", "queue delivery mode"),
            (((data.get("payload") or {}).get("text")) == text, "payload text"),
        )
        for ok, label in checks:
            if not ok:
                raise RuntimeError(
                    f"Worker prompt HTTP response failed {label} verification; delivery is uncertain. "
                    f"Incident: worker_prompt_http. Phase: worker prompt acceptance. Session: {session}. "
                    f"Expected id={message_id} session={session} delivery=queue.")
        return {"accepted": True, "destination_message_id": data["id"],
                "provenance": "opencode.session.prompt"}

    def _session_api_json(self, method, path, payload=None, timeout=60):
        command = [self.opencode_bin, "api", method, path]
        if payload is not None:
            command += ["--data", json.dumps(payload, ensure_ascii=False)]
        try:
            result = self.runner(command, capture_output=True, text=True,
                                 timeout=timeout, env=os.environ.copy())
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"OpenCode session API timed out ({method} {path})") from exc
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip()[-800:]
            raise RuntimeError(f"OpenCode session API failed ({method} {path}): {detail}")
        return self._json(result).get("data")

    def session_model(self, session):
        """Current Model.Ref of a session as provider/model[#variant], or None."""
        data = self._session_api_json("GET", f"/api/session/{quote(str(session), safe='')}")
        model = data.get("model") if isinstance(data, dict) else None
        if isinstance(model, dict) and model.get("id") and model.get("providerID"):
            ref = f"{model['providerID']}/{model['id']}"
            if model.get("variant"):
                ref += f"#{model['variant']}"
            return ref
        return None

    def set_session_model(self, session, model):
        """Set a session's model via POST /api/session/{id}/model (Model.Ref)."""
        provider, _, rest = str(model).partition("/")
        model_id, _, variant = rest.partition("#")
        ref = {"id": model_id or provider, "providerID": provider}
        if variant:
            ref["variant"] = variant
        self._session_api_json("POST", f"/api/session/{quote(str(session), safe='')}/model",
                               {"model": ref})
        return True

    def reply_worker_question(self, session, form_id, answer):
        """Answer a pending question form via session.form.reply.

        ``answer`` maps field keys (q0, q1, ...) to the chosen option
        label (or list of labels for multi-select). Returns only after
        the server accepts the reply; the blocked Worker turn then
        resumes on its own."""
        command = [self.opencode_bin, "api", "session.form.reply",
                   "--param", f"sessionID={session}",
                   "--param", f"formID={form_id}",
                   "--data", json.dumps({"answer": answer}, ensure_ascii=False)]
        try:
            result = self.runner(command, capture_output=True, text=True,
                                 timeout=60, env=os.environ.copy())
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Worker question reply timed out. Session: {session}.") from exc
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip()[-800:]
            raise RuntimeError(f"Worker question reply failed: {detail}")
        return {"ok": True, "form_id": form_id}

    @staticmethod
    def _prompt_http_error(result, session):
        raw = (result.stderr or result.stdout or "").strip()
        tag = ""
        for line in reversed(raw.splitlines()):
            try:
                value = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                error = value.get("error")
                tag = str(value.get("_tag") or (error.get("type") if isinstance(error, dict) else error) or "")
                break
        summary = {
            "UnauthorizedError": "OpenCode rejected the Worker prompt authentication",
            "SessionNotFoundError": "OpenCode could not find the bound Worker session",
            "LocationNotFoundError": "OpenCode could not find the Worker session location",
            "ConflictError": "OpenCode rejected the Worker prompt identity as a conflict",
            "InvalidRequestError": "OpenCode rejected the Worker prompt request",
            "SkillLoadError": "OpenCode could not load a required skill for the Worker prompt",
        }.get(tag, "OpenCode rejected the Worker prompt")
        return (f"{summary} Incident: worker_prompt_http. Phase: worker prompt acceptance. "
                f"Session: {session}. Detail: {raw[-800:]}")

    @staticmethod
    def _classify_worker_failure(result):
        """Classify a failed Worker delivery from evidence, never exit code alone."""
        raw = "\n".join(value for value in (result.stdout or "", result.stderr or "") if value)
        events = []
        for line in raw.splitlines():
            try:
                value = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                events.append(value)
        error_text = []
        error_codes = []
        for event in events:
            error = event.get("error")
            if isinstance(error, dict):
                error_text.extend(str(error.get(key, "")) for key in ("type", "message", "code"))
                error_codes.extend(str(error.get(key, "")) for key in ("status", "code"))
            elif error:
                error_text.append(str(error))
            part = event.get("part") or {}
            if part.get("error"):
                error_text.append(str(part["error"]))
        # Do not classify from normal Worker stdout: a report may discuss
        # quotas, tokens, or assertions without having failed for that reason.
        evidence = ("\n".join(error_text) + "\n" + (result.stderr or "")).lower()
        codes = "\n".join(error_codes).lower()
        if "usage_limit_reached" in evidence or "quota" in evidence or "usage limit" in evidence:
            return {"classification": "provider_quota",
                    "summary": "The Worker stopped because the provider reported a usage or quota limit."}
        if "rate limit" in evidence or "rate-limit" in evidence or "429" in codes:
            return {"classification": "provider_rate_limit",
                    "summary": "The Worker stopped because the provider rejected the request for rate limiting."}
        if "context_length" in evidence or "context length" in evidence or "token limit" in evidence:
            return {"classification": "context_limit",
                    "summary": "The Worker stopped because the provider reported a context or token limit."}
        if "assertionerror" in evidence or "err_assertion" in evidence:
            return {"classification": "tool_assertion",
                    "summary": "The Worker stopped while a tool or test assertion was being checked."}
        if result.returncode < 0:
            try:
                name = signal.Signals(-result.returncode).name
            except (ValueError, TypeError):
                name = "unknown signal"
            return {"classification": "subprocess_signal",
                    "summary": f"The Worker delivery subprocess was terminated by {name}."}
        # The delivery CLI streams over a local socket to the OpenCode server.
        # That socket dying (for example while OpenCode restarts) is transport
        # loss, not proof that the Worker session stopped.
        if re.search(r"socket connection was closed|connection closed|econnreset|econnrefused|fetch failed|network error", evidence):
            return {"classification": "worker_transport_lost",
                    "summary": "The Worker delivery lost its connection to the OpenCode server; the Worker session itself may still be running."}
        return {"classification": "unknown_worker_failure",
                "summary": "The Worker delivery stopped before a final report was confirmed; the cause is unknown."}

    def cdp_port_reachable(self, port=CDP_PORT, timeout=1.0):
        """Cheap TCP probe of RelayX's dedicated automation browser."""
        import socket
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout):
                return True
        except OSError:
            return False

    def _agent_loaded(self, label):
        result = self.runner(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                             capture_output=True, text=True, timeout=30)
        returncode = getattr(result, "returncode", 1)
        stdout = getattr(result, "stdout", "") or ""
        stderr = getattr(result, "stderr", "") or ""
        if returncode == 0:
            return True, stdout
        message = (stderr or stdout).lower()
        if returncode == 113 or "could not find service" in message or "no such process" in message:
            return False, stdout
        # An inspection failure is not proof that the agent is absent.
        raise RuntimeError(
            f"launchctl inspection failed for {label}: {(stderr or stdout).strip()[-300:]}")

    def _launch_agent_snapshot(self):
        labels = (LAUNCH_AGENT_LEGACY_LABEL, LAUNCH_AGENT_CANONICAL_LABEL)
        loaded, running = [], {}
        for label in labels:
            present, output = self._agent_loaded(label)
            if present:
                loaded.append(label)
                running[label] = "state = running" in output
        return {"loaded": loaded, "running": running,
                "plists": [label for label in labels if launch_agent_plist_path(label).exists()]}

    def _verify_cdp_endpoint(self):
        """Refuse an existing CDP endpoint whose agent/profile cannot be proven."""
        snapshot = self._launch_agent_snapshot()
        try:
            label, _availability = resolve_launch_agent(snapshot["loaded"], snapshot["plists"])
        except RuntimeError as exc:
            raise RuntimeError(
                f"CDP endpoint on 127.0.0.1:{CDP_PORT} is reachable but its LaunchAgent "
                f"ownership cannot be verified ({exc}); refusing to use or terminate it") from None
        plist_profile = planner_profile_from_plist(launch_agent_plist_path(label))
        expected = configured_chrome_profile()
        if plist_profile and Path(plist_profile).expanduser() != expected:
            raise RuntimeError(
                f"CDP endpoint on 127.0.0.1:{CDP_PORT} belongs to Chrome profile "
                f"{plist_profile!r}, not the configured {str(expected)!r}; refusing to use or terminate it")
        return label

    def launch_dedicated_browser(self, wait_timeout=10.0):
        """Ensure RelayX's dedicated Chrome is running without killing a healthy one.

        Never issues an unconditional ``kickstart -k``: an already healthy
        browser is reused, the first start attempt is non-destructive, and a
        forced restart happens at most once after a bounded failure.
        """
        if self.cdp_port_reachable():
            self._verify_cdp_endpoint()
            return {"ok": True, "reused": True}
        snapshot = self._launch_agent_snapshot()
        label, availability = resolve_launch_agent(snapshot["loaded"], snapshot["plists"])
        expected_profile = configured_chrome_profile()
        plist_profile = planner_profile_from_plist(launch_agent_plist_path(label))
        if plist_profile and Path(plist_profile).expanduser() != expected_profile:
            raise RuntimeError(
                f"LaunchAgent {label} is configured for Chrome profile {plist_profile!r}, "
                f"not {str(expected_profile)!r}; refusing to start or restart it")
        uid = os.getuid()
        service = f"gui/{uid}/{label}"
        if availability == "installed":
            plist = str(launch_agent_plist_path(label))
            boot = self.runner(["launchctl", "bootstrap", f"gui/{uid}", plist],
                               capture_output=True, text=True, timeout=30)
            if boot.returncode != 0:
                detail = (boot.stderr or boot.stdout or "").strip()
                raise RuntimeError(
                    "Dedicated browser LaunchAgent could not be bootstrapped"
                    + (f": {detail[-800:]}" if detail else ""))
        first = self.runner(["launchctl", "kickstart", service],
                            capture_output=True, text=True, timeout=30)
        deadline = time.time() + wait_timeout
        while time.time() < deadline:
            if self.cdp_port_reachable():
                return {"ok": True, "label": label, "forced": False}
            time.sleep(0.25)
        # Bounded, single forced restart only after the non-destructive start
        # did not produce a reachable endpoint. It requires a verifiably
        # running owned service and an unreachable endpoint, so it can never
        # target a healthy, manually launched or unverified Chrome.
        snapshot = self._launch_agent_snapshot()
        if not snapshot["running"].get(label) or self.cdp_port_reachable():
            raise RuntimeError(
                "Dedicated browser did not become reachable and its service is not verifiably "
                "running; refusing a forced restart")
        second = self.runner(["launchctl", "kickstart", "-k", service],
                             capture_output=True, text=True, timeout=30)
        detail = (second.stderr or second.stdout or first.stderr or first.stdout or "").strip()
        deadline = time.time() + wait_timeout
        while time.time() < deadline:
            if self.cdp_port_reachable():
                return {"ok": True, "label": label, "forced": True}
            time.sleep(0.25)
        raise RuntimeError(
            "Dedicated browser launched via launchd but 127.0.0.1:9223 never came up"
            + (f": {detail[-800:]}" if detail else ""))

    def _chrome_restart_resolve(self):
        """Resolve exactly one LaunchAgent + configured profile, or refuse.

        Fail-closed: any ambiguity, unreadable/mismatched plist profile, or
        inspection failure raises _ChromeRestartRefused before commands.
        """
        try:
            snapshot = self._launch_agent_snapshot()
        except Exception as exc:
            raise _ChromeRestartRefused(
                "launchagent_inspection_failed", f"LaunchAgent inspection failed: {exc}") from None
        try:
            label, _availability = resolve_launch_agent(snapshot["loaded"], snapshot["plists"])
        except RuntimeError as exc:
            message = str(exc)
            if "both" in message:
                reason = "ambiguous_launchagent"
            elif "no RelayX" in message:
                reason = "no_launchagent"
            else:
                reason = "launchagent_unresolved"
            raise _ChromeRestartRefused(reason, message) from None
        plist_profile = planner_profile_from_plist(launch_agent_plist_path(label))
        expected = configured_chrome_profile()
        if plist_profile is None:
            raise _ChromeRestartRefused(
                "profile_unverified",
                f"LaunchAgent {label} plist profile could not be read")
        if Path(plist_profile).expanduser() != expected:
            raise _ChromeRestartRefused(
                "profile_mismatch",
                f"LaunchAgent {label} is configured for Chrome profile "
                f"{plist_profile!r}, not {str(expected)!r}")
        return label, str(expected), snapshot, str(Path(plist_profile).expanduser())

    def _chrome_restart_cdp_owned(self, label):
        """True only when the CDP endpoint is reachable and owned by label."""
        try:
            if not self.cdp_port_reachable():
                return False
            return self._verify_cdp_endpoint() == label
        except Exception:
            return False

    def chrome_restart_preflight(self):
        """Read-only force-restart confirmation data; issues no commands.

        Reports the resolved label/profile and the first failing fail-closed
        check (as ``refused_<reason>``) so the operator confirmation can name
        them. Execution re-runs every check inside transport ownership.
        """
        expected = str(configured_chrome_profile())
        result = {
            "label": None, "profile": expected, "plist_profile": None,
            "cdp_port": CDP_PORT, "endpoint_reachable": False,
            "service_running": False, "ownership_verified": False,
            "refusal_reason": None,
        }
        result["endpoint_reachable"] = bool(self.cdp_port_reachable())
        try:
            label, _expected, snapshot, plist_profile = self._chrome_restart_resolve()
        except _ChromeRestartRefused as exc:
            result["refusal_reason"] = f"refused_{exc.reason}"
            return result
        result["label"] = label
        result["plist_profile"] = plist_profile
        result["service_running"] = bool(snapshot.get("running", {}).get(label))
        if not result["service_running"]:
            result["refusal_reason"] = "refused_service_not_running"
            return result
        result["ownership_verified"] = self._chrome_restart_cdp_owned(label)
        if not result["ownership_verified"]:
            result["refusal_reason"] = "refused_cdp_ownership_unverified"
        return result

    def force_restart_profiled_chrome(self, owner=None, wait_timeout=30.0,
                                      poll_interval=0.25):
        """Global FIFO force restart of the profiled Chrome (D1-D5 design).

        Enqueues as ``chrome_restart`` through the shared FIFO transport
        (bounded wait; coalesce/cancel/expiry report ``not_acquired`` with
        zero commands). Inside the hold, fail-closed checks run before the
        single ``launchctl kickstart -k`` command; active delivery is never
        preempted and no automatic retry is made. Success is only
        ``force_restart_endpoint_verified`` (command exit 0 + endpoint
        reachable in the bounded poll + profile ownership reverified),
        which does not prove a changed PID or new browser instance.
        """
        identity = {"operation": "chrome_restart", "coalesce_key": "chrome_restart"}
        if owner:
            identity.update(owner)
        base = {
            "ok": False, "operation": "chrome_restart", "outcome": None,
            "label": None, "profile": str(configured_chrome_profile()),
            "plist_profile": None, "cdp_port": CDP_PORT,
            "command_issued": False, "detail": None,
        }
        record = self.acquire_transport(
            identity, hold_timeout=BROWSER_HOLD_TIMEOUTS["chrome_restart"])
        if record is False:
            return {**base, "outcome": "not_acquired",
                    "detail": "transport wait expired, was cancelled, or "
                              "coalesced before grant; no command issued"}

        def finish(outcome, ok=False, detail=None):
            mapped = "uncertain" if outcome == "relaunch_unconfirmed" else "completed"
            try:
                self.note_transport_outcome(mapped, outcome, record)
            except Exception:
                pass
            return {**base, "ok": ok, "outcome": outcome, "detail": detail}

        try:
            try:
                label, expected, snapshot, plist_profile = self._chrome_restart_resolve()
            except _ChromeRestartRefused as exc:
                return finish(f"refused_{exc.reason}", detail=str(exc))
            base["label"] = label
            base["profile"] = expected
            base["plist_profile"] = plist_profile
            if not snapshot.get("running", {}).get(label):
                return finish(
                    "refused_service_not_running",
                    detail="resolved LaunchAgent service is not verifiably running")
            if not self._chrome_restart_cdp_owned(label):
                return finish(
                    "refused_cdp_ownership_unverified",
                    detail="CDP endpoint ownership could not be verified inside the hold")
            base["command_issued"] = True
            service = f"gui/{os.getuid()}/{label}"
            try:
                result = self.runner(
                    ["launchctl", "kickstart", "-k", service],
                    capture_output=True, text=True, timeout=30)
            except Exception as exc:
                return finish(
                    "relaunch_unconfirmed",
                    detail=f"force-restart command was issued but did not complete: {exc}")
            if getattr(result, "returncode", 1) != 0:
                detail = ((getattr(result, "stderr", "") or "")
                          + (getattr(result, "stdout", "") or "")).strip()[-300:]
                return finish(
                    "relaunch_unconfirmed",
                    detail=f"force-restart command failed: {detail}")
            deadline = time.monotonic() + wait_timeout
            reachable = False
            while time.monotonic() < deadline:
                if self.cdp_port_reachable():
                    reachable = True
                    break
                time.sleep(poll_interval)
            if not reachable:
                return finish(
                    "relaunch_unconfirmed",
                    detail="CDP endpoint did not become reachable within the bounded poll")
            if not self._chrome_restart_cdp_owned(label):
                return finish(
                    "relaunch_unconfirmed",
                    detail="endpoint reachable but profile ownership reverification failed")
            return finish(
                "force_restart_endpoint_verified", ok=True,
                detail="kickstart -k exited successfully; endpoint reachable and "
                       "profile ownership reverified (does not prove a changed PID)")
        finally:
            self.release_transport()

    def preflight(self, planner_url, worker_session, owner=None):
        """Heal what is safely openable before Start; check-only for what is
        identity-bound. Returns a list of human-readable actions taken."""
        actions = []
        if not self.cdp_port_reachable():
            self.launch_dedicated_browser()
            actions.append("Dedicated browser (127.0.0.1:9223) was not running; launched via launchd")
        try:
            self.open_planner(planner_url, owner=owner)  # claims/creates the tab and verifies conversation identity
        except TypeError:
            # Signature mismatch is raised at call binding, before any body
            # runs, so falling back to the positional form cannot double-run.
            self.open_planner(planner_url)
        actions.append("Planner tab open; conversation identity and authentication verified")
        try:
            self._worker_session_info(worker_session)
        except Exception:
            result = self.runner(["open", "-a", "OpenCode"],
                                 capture_output=True, text=True, timeout=30)
            deadline = time.time() + 12
            recovered = False
            while time.time() < deadline:
                try:
                    self._worker_session_info(worker_session)
                    recovered = True
                    break
                except Exception:
                    time.sleep(0.5)
            if not recovered:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(
                    "Bound OpenCode session did not respond even after launching OpenCode.app"
                    + (f": {detail[-300:]}" if detail else ""))
            actions.append("OpenCode was not reachable; OpenCode.app launched and the bound Worker session responded")
        return actions

    def verify_delivery(self, url, require_complete=True):
        """Read-only Planner snapshot. This method never touches the composer."""
        return self._planner_snapshot(url, "verify", require_complete)

    def refresh_planner(self, url, owner=None):
        """Refresh the Planner page, then take a read-only receipt snapshot.

        Page reloads are focus-affecting browser work, so they run under
        shared transport ownership like every other mutation.
        """
        self._check_reload_allowed(url)
        identity = {"planner_url": url, "operation": "refresh"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(
            identity, hold_timeout=BROWSER_HOLD_TIMEOUTS["refresh"])
        if record is False:
            raise RuntimeError("Planner refresh coalesced with an identical live transport")
        # Revalidate inside transport ownership: a concurrent extract may
        # have established a load-limit cooldown after the pre-check.
        remaining = self._load_limit_remaining(url)
        if remaining:
            self.note_transport_outcome("deferred", "load_limited", record)
            self.release_transport()
            raise RuntimeError(f"Planner conversation load-limited; reload deferred {int(remaining)}s")
        self._note_reload(url)
        try:
            result = self._planner_snapshot(url, "verify-refresh", False)
        except Exception:
            self.note_transport_outcome("uncertain", "refresh_failed", record)
            raise
        self.note_transport_outcome("completed", "refresh_verified", record)
        self.invalidate_observations("refresh")
        try:
            return result
        finally:
            self.release_transport()

    @property
    def last_refresh_http(self):
        """Passive HTTP rows observed during the last refresh/reopen."""
        return list(self._last_planner_snapshot_http)

    def open_planner(self, url, owner=None, foreground=False):
        """Open (claim or create) the owned Planner tab in the dedicated browser.

        Automated callers keep the tab in the background; only an explicit
        operator Open Planner requests foreground activation. Creating or
        activating tabs is focus-affecting, so even this path takes shared
        transport ownership.
        """
        # Open Planner is also an operator recovery path. Unlike Start, it
        # must heal a stopped dedicated browser before invoking the CDP-backed
        # adapter.
        if not self.cdp_port_reachable():
            self.launch_dedicated_browser()
        identity = {"planner_url": url, "operation": "open"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(
            identity, hold_timeout=BROWSER_HOLD_TIMEOUTS["open"])
        if record is False:
            raise RuntimeError("Planner open coalesced with an identical live transport")
        try:
            command = ["node", str(self.adapter_dir / "send_chatgpt.js"), "open", url]
            if foreground:
                command.append("--foreground")
            result = self.runner(command,
                                 capture_output=True, text=True, timeout=60, env=os.environ.copy())
            payload = self._json(result)
            if result.returncode or payload.get("ok") is not True:
                raise RuntimeError(payload.get("reason") or payload.get("error") or "Planner tab could not be opened")
            expected_id = urlparse(url).path.rstrip("/").split("/")[-1]
            if payload.get("conversation_id") != expected_id:
                raise RuntimeError("Opened Planner tab belongs to a different conversation")
            self._note_passive_http(url, payload.get("passive_http"))
            self.invalidate_observations("open")
            self.note_transport_outcome("completed", "tab_open_verified", record)
            return payload
        except Exception:
            self.note_transport_outcome("uncertain", "open_failed", record)
            raise
        finally:
            self.release_transport()

    def planner_tab_state(self, url):
        """Read-only Planner tab selection evidence for this pair."""
        result = self.runner(["node", str(self.adapter_dir / "planner_tabs.mjs"), "state", url],
                             capture_output=True, text=True, timeout=60, env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or payload.get("ok") is not True:
            raise RuntimeError(payload.get("reason") or "Planner tab state read failed")
        return payload

    def reset_planner_tabs(self, url):
        """Start-only cleanup: close this conversation's tabs, open one fresh."""
        result = self.runner(["node", str(self.adapter_dir / "planner_tabs.mjs"), "reset", url],
                             capture_output=True, text=True, timeout=180, env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or payload.get("ok") is not True:
            raise RuntimeError(payload.get("reason") or "Planner tab reset failed")
        self._note_passive_http(url, payload.get("passive_http"))
        self.invalidate_observations("start tab reset")
        return payload

    def reopen_planner(self, url, owner=None):
        """Close and reopen the owned Planner tab, then take a read-only snapshot.

        Tab close/create activates tabs, so this runs under shared transport
        ownership like the other focus-affecting operations.
        """
        self._check_reload_allowed(url)
        identity = {"planner_url": url, "operation": "reopen"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(
            identity, hold_timeout=BROWSER_HOLD_TIMEOUTS["reopen"])
        if record is False:
            raise RuntimeError("Planner reopen coalesced with an identical live transport")
        remaining = self._load_limit_remaining(url)
        if remaining:
            self.note_transport_outcome("deferred", "load_limited", record)
            self.release_transport()
            raise RuntimeError(f"Planner conversation load-limited; reload deferred {int(remaining)}s")
        self._note_reload(url)
        try:
            result = self._planner_snapshot(url, "verify-reopen", False)
        except Exception:
            self.note_transport_outcome("uncertain", "reopen_failed", record)
            raise
        self.note_transport_outcome("completed", "reopen_verified", record)
        self.invalidate_observations("reopen")
        try:
            return result
        finally:
            self.release_transport()

    def close_planner_tabs(self, url, owner=None):
        """Close every Planner tab for this conversation (no reopen).

        Enumerates tabs independently of single-tab selection under shared
        transport ownership; the adapter preflights identity/draft/
        streaming on every candidate before closing any, rechecks identity
        before each close, and reports closed/failed/remaining counts.
        Refusals and partial closes are returned as payloads (ok False),
        never retried automatically. No reload happens here, so no
        load-limit check applies.
        """
        identity = {"planner_url": url, "operation": "close-tabs"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(
            identity, hold_timeout=BROWSER_HOLD_TIMEOUTS["close-tabs"])
        if record is False:
            raise RuntimeError("Planner close-tabs coalesced with an identical live transport")
        try:
            result = self.runner(
                ["node", str(self.adapter_dir / "send_chatgpt.js"), "close-tabs", url],
                capture_output=True, text=True, timeout=60, env=os.environ.copy())
            payload = self._json(result)
            if not isinstance(payload, dict) or "closed" not in payload:
                raise RuntimeError(payload.get("reason") or payload.get("error")
                                   or "Planner tabs could not be closed")
            if payload.get("ok"):
                self.note_transport_outcome("completed", "close_tabs_verified", record)
                self.invalidate_observations("close-tabs")
            else:
                detail = "close_tabs_refused" if payload.get("refused") else "close_tabs_partial"
                self.note_transport_outcome(detail, detail, record)
            return payload
        except Exception:
            self.note_transport_outcome("uncertain", "close_tabs_failed", record)
            raise
        finally:
            self.release_transport()

    def planner_readiness(self, url, expected_text=None):
        """Read Planner generation/composer readiness without changing the page."""
        command = ["node", str(self.adapter_dir / "send_chatgpt.js"), "readiness", url]
        if expected_text is not None:
            command.append(expected_text)
        result = self.runner(command,
                             capture_output=True, text=True, timeout=60, env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or payload.get("ok") is not True:
            raise RuntimeError(payload.get("reason") or "Planner readiness check failed")
        expected_id = urlparse(url).path.rstrip("/").split("/")[-1]
        if payload.get("conversation_id") != expected_id:
            raise RuntimeError("Planner readiness check belongs to a different conversation")
        if payload.get("ready"):
            self._note_verified(url)
        return payload

    def read_planner_draft(self, url):
        """Read the current Planner composer draft text (read-only)."""
        result = self.runner(["node", str(self.adapter_dir / "send_chatgpt.js"), "draft", url],
                             capture_output=True, text=True, timeout=30, env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or payload.get("ok") is not True:
            raise RuntimeError(payload.get("reason") or "Planner draft read failed")
        expected_id = urlparse(url).path.rstrip("/").split("/")[-1]
        if payload.get("conversation_id") != expected_id:
            raise RuntimeError("Planner draft read belongs to a different conversation")
        text = payload.get("text")
        return text if isinstance(text, str) else None

    def clear_planner_draft(self, url, normalized_sha, background=None):
        """Clear the composer only if its normalized hash matches expected.

        ``background`` overrides the adapter's current setting for this call
        so an in-flight operation keeps its captured submission mode.
        """
        command = ["node", str(self.adapter_dir / "send_chatgpt.js"), "clear-draft", url, normalized_sha]
        if (self.background_submit if background is None else bool(background)):
            command.append("--background")
        result = self.runner(command,
                             capture_output=True, text=True, timeout=30, env=os.environ.copy())
        payload = self._json(result)
        expected_id = urlparse(url).path.rstrip("/").split("/")[-1]
        if payload.get("conversation_id") not in (None, expected_id):
            raise RuntimeError("Planner draft clear belongs to a different conversation")
        if "cleared" in payload:
            if payload.get("cleared") is True:
                self.invalidate_observations("draft mutation")
            return payload.get("cleared") is True
        raise RuntimeError(payload.get("reason") or "Planner draft clear failed")

    def _planner_snapshot(self, url, operation, require_complete):
        result = self.runner(["node", str(self.adapter_dir / "send_chatgpt.js"), operation, url],
                             capture_output=True, text=True, timeout=75, env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or payload.get("ok") is not True:
            raise RuntimeError(payload.get("reason") or "Planner receipt verification failed")
        expected_id = urlparse(url).path.rstrip("/").split("/")[-1]
        if payload.get("conversation_id") != expected_id:
            raise RuntimeError("Planner receipt snapshot belongs to a different conversation")
        messages = payload.get("messages")
        if not isinstance(messages, list) or (require_complete and any(not row.get("id") for row in messages)):
            raise RuntimeError("Planner baseline has incomplete message identities")
        self._note_passive_http(url, payload.get("passive_http"))
        if messages:
            with self._reload_lock:
                conv_key = self._conversation_key(url)
                self._load_limit_until.pop(conv_key, None)
                self._last_verified_at[conv_key] = time.time()
        return messages

    @staticmethod
    def match_planner_receipt(messages, expected_text, conversation_id, baseline_ids):
        """Confirm a Planner user-message receipt by Relay watermark identity.

        Delivery correlation requires: an explicit bound conversation, a
        post-baseline message with a stable id AND verified user-role evidence,
        exactly one candidate, and the exact Relay watermark at the START of
        that message with a valid boundary after its closing bracket. Complete
        rendered-content equality is deliberately not required (rendering
        changes); payload integrity is verified against the composer BEFORE
        submission. Baseline ids plus the per-operation unique watermark
        establish the safe boundary even with transcript virtualization: an
        unmounted message can only share the watermark if it belongs to the
        same operation, for which confirming delivery is correct, while a
        different operation cannot collide at 96-bit entropy.
        """
        if not conversation_id:
            raise RuntimeError("A bound Planner conversation identity is required")
        if not isinstance(baseline_ids, list):
            raise RuntimeError("A Planner receipt baseline is required")
        baseline = set(baseline_ids)
        expected = str(expected_text or "").strip()
        watermark = expected.splitlines()[0].strip() if expected else ""
        has_watermark = watermark.startswith("[Relay ")
        # Correlate on the bracketed Relay prefix alone (96-bit delivery id):
        # the remainder of the first line is payload title text, and ChatGPT's
        # markdown rendering strips characters such as backticks from it, so
        # requiring the whole rendered first line to match can never confirm
        # a genuinely delivered report. Payload integrity is already verified
        # against the composer before submission.
        prefix_match = re.match(
            r"^\[Relay [0-9a-f]{24} \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\]", watermark)
        correlation = prefix_match.group(0) if prefix_match else watermark

        def boundary_ok(value):
            text = str(value or "").lstrip()
            if not text.startswith(correlation):
                return False
            following = text[len(correlation):len(correlation) + 1]
            return following in ("", " ", "\n", "\t", "\r")

        candidates = [row for row in messages
                      if row.get("id") and row["id"] not in baseline
                      and row.get("role") == "user"
                      and row.get("conversation_id") in (None, conversation_id)]
        if not has_watermark:
            # Legacy/standalone operations without a watermark keep the
            # historical exact-text rule.
            matches = [(row, "exact_normalized_text") for row in candidates
                       if str(row.get("text") or "").strip() == expected]
        else:
            matches = [(row, "relay_watermark_identity") for row in candidates
                       if boundary_ok(row.get("text"))]
        if len(matches) > 1:
            raise RuntimeError("Planner contains multiple post-baseline matching messages; delivery is ambiguous")
        if not matches:
            return None
        row, match_method = matches[0]
        return {"confirmed": True, "conversation_id": conversation_id,
                "destination_message_id": row["id"],
                "provenance": "chatgpt_dom.user_message_bubble",
                "match_method": match_method,
                "content_diagnostic": {
                    "starts_with_watermark": boundary_ok(row.get("text")),
                    "observed_length": len(str(row.get("text") or "")),
                    "expected_length": len(expected)},
                "expected_payload_bytes": len(expected_text.encode("utf-8")),
                "observed_text_bytes": len(str(row.get("text") or "").encode("utf-8"))}

    def submit_message(self, url, text, owner=None, background=None, method=None):
        """Attempt one Planner submission after a final busy/composer guard.

        Takes shared transport ownership for this call (nested-safe: the
        engine holds ownership across submit plus bounded receipt
        verification and re-enters here without deadlock). Send-time
        evidence reported by the adapter is preserved in the raised error
        so a failed or ambiguous click stays diagnosable.

        ``background`` and ``method`` override the adapter's current
        settings for THIS call, so an operation in flight keeps the mode and
        method it captured even if the operator toggles them meanwhile.
        """
        remaining = self._load_limit_remaining(url)
        if remaining:
            raise PlannerNotReady(f"Planner conversation load-limited; submission deferred {int(remaining)}s")
        identity = {"planner_url": url, "operation": "submit"}
        if owner:
            identity.update(owner)
        if self.acquire_transport(
                identity, hold_timeout=BROWSER_HOLD_TIMEOUTS["submit"]) is False:
            # An identical live submission already owns/queues this transport:
            # never launch a second copy from this call.
            raise PlannerNotReady("Planner submission coalesced with an identical live transport")
        remaining = self._load_limit_remaining(url)
        if remaining:
            self.release_transport()
            raise PlannerNotReady(f"Planner conversation load-limited; submission deferred {int(remaining)}s")
        try:
            command = ["node", str(self.adapter_dir / "send_chatgpt.js"), "submit", url, text]
            if (self.background_submit if background is None else bool(background)):
                command.append("--background")
                command.extend(["--background-method",
                                str(method or self.background_method or "enter")])
            self.invalidate_observations("submission")
            budget = self._remaining_budget()
            if budget is not None and budget < 10.0:
                raise RuntimeError(
                    "Browser transaction deadline is too close to start a Planner submission")
            submit_timeout = min(180.0, budget) if budget is not None else 180.0
            result = self.runner(command,
                                 capture_output=True, text=True, timeout=submit_timeout,
                                 env=os.environ.copy())
        except subprocess.TimeoutExpired as exc:
            raise PlannerSubmissionError("Planner submit process timed out; send outcome is uncertain", True) from exc
        finally:
            # Only releases this call's nesting level; an engine-held outer
            # span stays owned until the engine releases it.
            self.release_transport()
        payload = self._json(result)
        if payload.get("not_ready"):
            raise PlannerNotReady(payload.get("reason") or "Planner became busy before send; no send was attempted")
        if result.returncode or payload.get("submitted") is not True:
            attempted = payload.get("submission_attempted")
            if attempted is None:
                # No definitive no-send proof (crash, empty or garbled output):
                # the durable pre-call journal entry already records a possible
                # attempt. Absence of a payload must never downgrade it.
                attempted = True
            raise PlannerSubmissionError(self._submission_reason(payload), bool(attempted))
        return payload

    @staticmethod
    def _submission_reason(payload):
        reason = payload.get("reason") or "Planner submission outcome is uncertain"
        evidence = payload.get("evidence")
        if isinstance(evidence, dict) and evidence:
            try:
                detail = json.dumps(evidence, sort_keys=True)[:800]
            except (TypeError, ValueError):
                detail = None
            if detail:
                reason = "%s | Send evidence: %s" % (reason, detail)
        return reason


ENGINE_BEHAVIOR_DEFAULTS = {
    "start_heal_preflight": True,
    "start_kickoff_enabled": True,
    "kickoff_prompt_text": "",
    "resume_reverify": True,
    "stop_clear_paused_position": True,
    "recovery_delegate_master": True,
    "planner_local_recovery": True,
    "retry_clear_cooldowns": True,
    "loop_detector_enabled": False,
    "loop_detector_notify_ends": False,
    "loop_detector_max_bare_chars": 200,
    "loop_detector_max_bare_words": 25,
    "loop_detector_near_duplicate_jaccard": 0.8,
    "loop_detector_warn_streak": 2,
    "loop_detector_pause_streak": 2,
    "loop_detector_use_near_duplicate": True,
    "loop_detector_use_no_progress": True,
    "loop_detector_require_both": True,
    "loop_detector_exempt_stop_hold": True,
    "loop_detector_exempt_phrases": "",
    "loop_detector_watch_planner_messages": True,
    "loop_detector_watch_worker_messages": True,
    "loop_detector_action": "pause_notify",
    "monitoring_enabled": False,
    "monitoring_action": "log_only",
    "monitoring_persistent_ticks": 3,
    "monitoring_phase_long_seconds": 1800,
    "monitoring_pending_long_seconds": 600,
    "monitoring_browser_op_long_seconds": 120,
    "monitoring_worker_idle_seconds": 300,
    "worker_wait_timeout_seconds": 3600.0,
    "planner_stall_timeout_seconds": 1800.0,
}


def _normalize_engine_behavior(value):
    """Complete engine-behavior dict from defaults plus validated overrides.

    Defaults preserve current behavior exactly; the dashboard validator
    mirrors these bounds with operator-facing errors.
    """
    result = dict(ENGINE_BEHAVIOR_DEFAULTS)
    if value is None:
        return result
    if not isinstance(value, dict):
        raise ValueError("Engine behavior must be an object")
    for key, raw in value.items():
        if key not in result:
            continue
        if key == "kickoff_prompt_text":
            if not isinstance(raw, str) or len(raw.strip()) > 4000:
                raise ValueError("kickoff_prompt_text must be text of at most 4000 characters")
            result[key] = raw.strip()
        elif key == "loop_detector_exempt_phrases":
            if not isinstance(raw, str) or len(raw.strip()) > 500:
                raise ValueError("loop_detector_exempt_phrases must be text of at most 500 characters")
            result[key] = raw.strip()
        elif key == "loop_detector_action":
            if raw not in ("warn_only", "notify_only", "pause_silent", "pause_notify"):
                raise ValueError("loop_detector_action must be one of warn_only, notify_only, pause_silent, pause_notify")
            result[key] = raw
        elif key in ("loop_detector_max_bare_chars", "loop_detector_max_bare_words",
                     "loop_detector_warn_streak", "loop_detector_pause_streak",
                     "loop_detector_near_duplicate_jaccard"):
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError(f"{key} must be a number")
            bounds = {"loop_detector_max_bare_chars": (50, 1000),
                      "loop_detector_max_bare_words": (5, 100),
                      "loop_detector_warn_streak": (1, 10),
                      "loop_detector_pause_streak": (1, 10),
                      "loop_detector_near_duplicate_jaccard": (0.5, 1.0)}[key]
            if not bounds[0] <= float(raw) <= bounds[1]:
                raise ValueError(f"{key} must be between {bounds[0]} and {bounds[1]}")
            result[key] = int(raw) if key != "loop_detector_near_duplicate_jaccard" else float(raw)
        elif key == "monitoring_action":
            if raw not in ("log_only", "notify", "pause_notify"):
                raise ValueError("monitoring_action must be one of log_only, notify, pause_notify")
            result[key] = raw
        elif key in ("monitoring_persistent_ticks", "monitoring_phase_long_seconds",
                     "monitoring_pending_long_seconds", "monitoring_browser_op_long_seconds",
                     "monitoring_worker_idle_seconds"):
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError(f"{key} must be a number")
            bounds = (1, 20) if key == "monitoring_persistent_ticks" else (0, 86400)
            if not bounds[0] <= int(raw) <= bounds[1]:
                raise ValueError(f"{key} must be between {bounds[0]} and {bounds[1]}")
            result[key] = int(raw)
        elif key.endswith("_seconds"):
            if isinstance(raw, bool):
                raise ValueError(f"{key} must be a number of seconds")
            try:
                number = float(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a number of seconds")
            if not 60.0 <= number <= 86400.0:
                raise ValueError(f"{key} must be between 60 and 86400 seconds")
            result[key] = number
        else:
            if not isinstance(raw, bool):
                raise ValueError(f"{key} must be true or false")
            result[key] = raw
    return result


class RelayRunner:
    def __init__(self, runtime, planner_url, worker_session, adapters, interval=5.0,
                 on_event=None, planner_wait_timeout=300.0, receipt_timeout=600.0,
                 receipt_poll_interval=120.0, planner_ready_timeout=600.0,
                 planner_ready_poll_interval=5.0, *, master_worker_session=None,
                 master_opencode_bin="opencode", master_runner=subprocess.run,
                 worker_wait_timeout=3600.0, watermark=True, approved_worker_models=None,
                 model_fallback_enabled=False,
                  planner_stall_timeout=1800.0, prompt_scan_window=30.0,
                  idle_ramp_after=120.0, idle_max_interval=120.0, lock_path=None,
                  project_id=None, master_token_hook=None, pair_id=None, slot=None,
                  early_diagnosis_seconds=30.0, planner_kind=None, planner_session=None,
                  worker_kind=None, worker_url=None, allow_opencode_dispatch=False,
                  model_test_callback=None, engine_behavior=None):
        self.runtime = Path(runtime)
        # Per-pair lock file when the dashboard runs parallel slot
        # engines; defaults to the legacy global lock so standalone use
        # (and all existing tests) behave exactly as before.
        self._lock_path = Path(lock_path) if lock_path is not None else self.runtime / "automation.lock"
        self.planner_url, self.worker_session = planner_url, worker_session
        # Any Agent, Any Role: each endpoint carries its own agent kind and
        # identity. Legacy pairs normalize to ChatGPT + OpenCode; an OpenCode
        # session in the Planner seat needs no browser at all.
        self.planner_kind = str(planner_kind or
                                ("opencode" if planner_session else "chatgpt")).strip().lower()
        self.planner_session = str(planner_session or "").strip() or None
        self.worker_kind = str(worker_kind or "opencode").strip().lower()
        self.worker_url = str(worker_url or "").strip() or None
        # Automatic dispatch for an OpenCode <-> OpenCode pair stays gated
        # until the behavioral rules milestone; lifecycle still runs.
        self.allow_opencode_dispatch = bool(allow_opencode_dispatch)
        # Dashboard-assigned project identity for transport attribution;
        # standalone runners leave it None (owner records stay partial).
        self.project_id = project_id
        # Dashboard-assigned pair (fixed slot) identity: one project owns
        # three slots and each configured slot runs its own engine, so
        # attribution and lock ownership are per pair, not only per project.
        # `slot` is the fixed slot key (development/misc/reviewer) and
        # shapes the fresh-start kickoff so each Planner knows its role.
        self.pair_id = pair_id
        self.slot = slot
        self.master_token_hook = master_token_hook
        self.adapters, self.interval, self.on_event = adapters, interval, on_event
        self.planner_wait_timeout = planner_wait_timeout
        self.receipt_timeout = receipt_timeout
        self.receipt_poll_interval = receipt_poll_interval
        self.planner_ready_timeout = planner_ready_timeout
        self.planner_ready_poll_interval = planner_ready_poll_interval
        self.master_worker_session = master_worker_session
        self.approved_worker_models = tuple(
            str(model).strip() for model in (approved_worker_models or ()) if str(model).strip())
        self.model_fallback_enabled = bool(model_fallback_enabled)
        self.model_test_callback = model_test_callback
        # SQLite store (settings/journals/ledgers); falls back to the
        # legacy per-file JSON paths when unavailable.
        try:
            self._store = RelayxStore(self.runtime)
        except Exception:
            self._store = None
        # Operator-set Worker model override (Worker flow-node menu),
        # persisted in the pair journal; None = session default.
        self.worker_model = None
        try:
            persisted_model = self._read_pair_journal().get("worker_model")
            if persisted_model:
                self.worker_model = str(persisted_model)
        except Exception:
            pass
        self.master_opencode_bin = master_opencode_bin
        self.master_runner = master_runner
        self.master_approved_stop = False
        # Start performs slow browser/OpenCode preflight while holding the lock;
        # status() must stay responsive and report the explicit starting state.
        self._starting = False
        # Host shutdown is distinct from operator Stop: it never rewrites
        # persisted operator intent or delivery evidence.
        self._shutting_down = False
        # One-shot Planner tab lifecycle for this run: Start resets tabs,
        # then the engine opens the saved URL at most once more.
        self._planner_tab_opened = False
        # Consecutive browser-operation failures drive a bounded retry
        # backoff (15/30/60s) instead of immediate re-enqueue.
        self._browser_failure_step = 0
        self._cycle_ledger_error = None
        self._last_status = None
        self.master_stop_authorized = False
        self.emergency_stopped = False
        self.pause_requested = False
        self.escalated_issues = set()
        self.master_issues = []
        self.master_chat = []
        self.recovery_requests = []
        self.manual_stop_requested = False
        self.engine_behavior = _normalize_engine_behavior(engine_behavior)
        given_behavior = engine_behavior if isinstance(engine_behavior, dict) else {}
        self.worker_wait_timeout = (self.engine_behavior["worker_wait_timeout_seconds"]
                                    if "worker_wait_timeout_seconds" in given_behavior
                                    else worker_wait_timeout)
        self.planner_stall_timeout = float(
            self.engine_behavior["planner_stall_timeout_seconds"]
            if "planner_stall_timeout_seconds" in given_behavior
            else planner_stall_timeout)
        # Earliest bounded send-observation diagnostic (one per operation).
        self.early_diagnosis_seconds = float(early_diagnosis_seconds)
        self.prompt_scan_window = float(prompt_scan_window)
        self.idle_ramp_after = float(idle_ramp_after)
        self.idle_max_interval = float(idle_max_interval)
        self._last_activity = time.time()
        self.watermark_enabled = bool(watermark)
        self._worker_connection_retried = False
        self.worker_connection_retry_at = None
        self.worker_connection_stage = 0
        self.history_retention = 50
        self.worker_wait_started_at = None
        self.worker_progress_marker = None
        self.worker_recovery_attempted = False
        self.dispatched_planner_payloads = set(self._read_pair_journal().get("dispatched_raw_hashes") or [])
        self.planner_recovery_attempts = 0
        self.planner_recovery_requests = set()
        self.emergency_stopped = False
        self.relay_id = uuid.uuid4().hex[:12]
        self._kickoff_pending = False
        self._current_browser_op = None
        self.loop_detector = LoopDetector()
        self.loop_detector_slot_config = None
        self.monitoring_watcher = WatcherState()
        self.monitoring_config = None
        self._monitor_last_tick = 0.0
        self._kickoff_prompt_override = None
        self._start_steps = {}
        self._flow_kind = None
        self._flow_steps = {}
        self._prompt_scan_id = None
        self._prompt_scan_deadline = None
        # MP-02D correction: invocation-identity attribution for Master
        # delegations. _master_epoch is the execution generation: every
        # operator lifecycle transition (Start, Stop, Pause, Resume, swap,
        # Emergency Stop) advances it, so a Pause followed by Resume can
        # never make an obsolete delegation current again. Each delegation
        # mints an attempt id; _master_active_attempts tracks the newest
        # live attempt per recovery request (a newer attempt for the same
        # request supersedes the earlier one), _master_attempt_frozen
        # holds only in-flight attempts' frozen context, and
        # _master_completed_attempts is the bounded record of applied
        # attempt ids (reconsumption of the same attempt is rejected;
        # independent invocations always mint fresh ids, so identical text
        # from two verified invocations is accepted). No response content
        # is retained for attribution.
        self._master_epoch = 0
        self._master_attempt_seq = 0
        self._master_active_attempts = {}
        self._master_attempt_frozen = {}
        self._master_completed_attempts = []
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self._wake_event = threading.Event()
        self.thread = None
        self.running = False
        self._lock_fd = None
        self.state = _empty_state(self.planner_url, self.worker_session)
        recovery = self._read_pair_journal().get("prompt_recovery") or {}
        self.state["prompt_recovery_attempted"] = bool(recovery.get("attempted"))
        self.state["prompt_recovery_exhausted"] = bool(recovery.get("exhausted"))
        self.state["prompt_recovery_source_id"] = recovery.get("source_id")
        self._restore_queued_operator_messages()
        self._restore_total_cycle_count()
        self._restore_persisted_activity()
        self._restore_loop_detector()
        self._restore_monitoring()
        self.recovery_requests = self._load_recovery_requests()
        # FH-CLOSE-03: stash a journal-preserved, never-submitted queued
        # Worker report for post-restart continuation. Only
        # worker_to_planner operations that were never submitted
        # (submission_attempted=False) and never confirmed can be safely
        # restored exactly once; anything already attempted stays fenced
        # for Start-fresh supersession, preserving duplicate prevention.
        self._restored_pending = None
        try:
            _journal = self._read_pair_journal()
        except Exception:
            _journal = {}
        _uncertain = _journal.get("uncertain") if isinstance(_journal, dict) else None
        if (isinstance(_uncertain, dict)
                and _uncertain.get("direction") == "worker_to_planner"
                and not _uncertain.get("submission_attempted")
                and _uncertain.get("operation_id")
                and _uncertain.get("text")):
            _confirmed_ids = {
                (c.get("operation") or {}).get("operation_id")
                for c in (_journal.get("confirmed_deliveries") or []) if isinstance(c, dict)}
            if _uncertain.get("operation_id") not in _confirmed_ids:
                self._restored_pending = dict(_uncertain)
        # Slice 1: validated durable-resume evidence is loaded but not yet
        # applied to lifecycle state (restoration is a later slice).
        self.resume_unavailable_reason = None
        self._restored_resume = self._load_resume_record()
        # Transcript-ordering guard: set when a restored boundary must be
        # proven to precede any candidate Planner message.
        self._boundary_guard = False
        self._apply_restored_resume()

    def _planner_is_opencode(self):
        return self.planner_kind == "opencode"

    def _planner_identity_value(self):
        return self.planner_session if self._planner_is_opencode() else self.planner_url

    def _requires_browser(self):
        """Any ChatGPT endpoint needs the shared browser queue, whatever its role."""
        return self.planner_kind == "chatgpt" or self.worker_kind == "chatgpt"

    def _opencode_dispatch_gated(self):
        # Only the established ChatGPT Planner + OpenCode Worker pairing
        # dispatches automatically; every newly introduced combination stays
        # gated until behavioral rules and a pilot are accepted.
        legacy = self.planner_kind == "chatgpt" and self.worker_kind == "opencode"
        return not legacy and not self.allow_opencode_dispatch

    def _worker_resume_identity(self):
        # Legacy and OpenCode Worker records keep their historical fingerprint;
        # a ChatGPT Worker conversation must invalidate resume on rotation.
        if self.worker_kind == "chatgpt":
            return f"chatgpt:{self.worker_url or ''}"
        return None

    def _endpoint_identity(self, seat):
        if seat == "planner":
            return self.planner_kind, self._planner_identity_value()
        return self.worker_kind, (self.worker_session if self.worker_kind == "opencode"
                                  else self.worker_url)

    def _binding_key(self):
        planner_kind, planner_value = self._endpoint_identity("planner")
        worker_kind, worker_value = self._endpoint_identity("worker")
        return pair_binding_key(planner_kind, planner_value, worker_kind, worker_value)

    def _planner_cycle_identity(self):
        # Session ids are case-sensitive: never route them through the URL
        # normalizer (which lowercases its fallback).
        if self._planner_is_opencode():
            return f"session:{self.planner_session or ''}"
        return _planner_cycle_key(self.planner_url)

    def _journal_planner_cycle_identity(self, data):
        if self._planner_is_opencode():
            return f"session:{(data or {}).get('planner_session') or ''}"
        return _planner_cycle_key((data or {}).get("planner_url"))

    def _pair_journal_path(self):
        identity = hashlib.sha256(self._binding_key().encode()).hexdigest()
        return self.runtime / f"pair-{identity}.json"

    def _journal_identity(self):
        return self._pair_journal_path().name[len("pair-"):-len(".json")]

    def _validate_journal_binding(self, data):
        if (data.get("planner_url"), data.get("worker_session")) != (self.planner_url, self.worker_session):
            raise RuntimeError("Pair journal binding mismatch; operator reconciliation required")
        recorded_session = data.get("planner_session")
        if recorded_session is not None and recorded_session != (self.planner_session or ""):
            raise RuntimeError("Pair journal binding mismatch; operator reconciliation required")

    def _read_pair_journal(self):
        store = getattr(self, "_store", None)
        if store is not None:
            data = store.read_journal(self._journal_identity())
            if data is not None:
                self._validate_journal_binding(data)
                return data
        path = self._pair_journal_path()
        if not path.exists():
            return {"planner_url": self.planner_url, "worker_session": self.worker_session,
                    "planner_session": self.planner_session or "",
                    "planner_kind": self.planner_kind,
                    "dispatched_raw_hashes": [], "uncertain": None}
        data = json.loads(path.read_text(encoding="utf8"))
        self._validate_journal_binding(data)
        return data

    def _read_pair_journal_cached(self):
        """Revision-keyed cached read for hot read-only paths (status poll).

        Journals can be tens of MB; re-parsing on every poll is pure waste
        when nothing changed. Returns a deepcopy so callers may freely
        mutate their copy; _write_pair_journal invalidates on write, and
        the (mtime_ns, size) key picks up external writers.
        """
        key = self._journal_revision()
        if key is None:
            return self._read_pair_journal()
        cache = getattr(self, "_journal_cache", None)
        if cache and cache[0] == key:
            return copy.deepcopy(cache[1])
        data = self._read_pair_journal()
        self._journal_cache = (key, data)
        return copy.deepcopy(data)

    def _write_pair_journal(self, data):
        store = getattr(self, "_store", None)
        if store is not None:
            store.write_journal(self._journal_identity(), data)
            self._journal_cache = None
            return
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=".pair-journal-", dir=self.runtime)
        try:
            with os.fdopen(fd, "w", encoding="utf8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self._pair_journal_path())
            self._journal_cache = None
        finally:
            if os.path.exists(temporary): os.unlink(temporary)

    # --- Cumulative cycle counter, persisted per Planner URL -------------
    # cycle_count is per running session and resets on every Start; the
    # total below is keyed by Planner conversation (not by worker pair) so
    # it survives restarts, Stop/Start, and worker-session changes. It is a
    # presentation/operator counter only: failures here must never block a
    # delivery confirmation.

    def _cycle_ledger_path(self):
        identity = hashlib.sha256(self._planner_cycle_identity().encode()).hexdigest()
        return self.runtime / f"planner-cycles-{identity}.json"

    def _seed_cycle_totals(self):
        """Reconstruct this URL's completed cycles from pair journals.

        Used when no ledger exists yet (first run after this counter was
        introduced, for conversations that already have history) and to
        reconcile the ledger against journal history on restore. Simulates
        the same Planner -> Worker -> Planner leg rule over each matching
        journal's confirmed deliveries, independently per journal.
        """
        key = self._planner_cycle_identity()
        total = 0
        counted = []
        seen = set()
        journal_dicts = []
        store = getattr(self, "_store", None)
        if store is not None:
            for identity in store.journal_identities():
                data = store.read_journal(identity)
                if isinstance(data, dict):
                    journal_dicts.append(data)
        for path in sorted(self.runtime.glob("pair-*.json")):
            if store is not None and store.has_journal(path.name[len("pair-"):-len(".json")]):
                continue
            try:
                journal_dicts.append(json.loads(path.read_text(encoding="utf8")))
            except (OSError, ValueError):
                continue
        for data in journal_dicts:
            if not isinstance(data, dict) or self._journal_planner_cycle_identity(data) != key:
                continue
            leg = False
            for confirmation in data.get("confirmed_deliveries") or []:
                operation = confirmation.get("operation") if isinstance(confirmation, dict) else None
                if not isinstance(operation, dict):
                    continue
                if operation.get("direction") == "planner_to_worker":
                    leg = True
                elif operation.get("direction") == "worker_to_planner" and leg:
                    leg = False
                    operation_id = operation.get("operation_id")
                    if operation_id:
                        if operation_id in seen:
                            continue
                        seen.add(operation_id)
                        counted.append(operation_id)
                    total += 1
        return {"key": key, "planner_url": self.planner_url, "total_cycle_count": total,
                "counted_operation_ids": counted[-1000:], "updated_at": time.time()}

    def _ledger_identity(self):
        return self._cycle_ledger_path().name[len("planner-cycles-"):-len(".json")]

    def _ledger_exists(self):
        store = getattr(self, "_store", None)
        if store is not None and store.has_ledger(self._ledger_identity()):
            return True
        return self._cycle_ledger_path().exists()

    def _read_cycle_ledger(self):
        store = getattr(self, "_store", None)
        data = store.read_ledger(self._ledger_identity()) if store is not None else None
        if data is None:
            path = self._cycle_ledger_path()
            if not path.exists():
                return self._seed_cycle_totals()
            data = json.loads(path.read_text(encoding="utf8"))
        key = self._planner_cycle_identity()
        if not isinstance(data, dict) or data.get("key") != key:
            raise RuntimeError("Planner cycle ledger binding mismatch; operator reconciliation required")
        total = data.get("total_cycle_count")
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            raise RuntimeError("Planner cycle ledger total is invalid; operator reconciliation required")
        counted = data.get("counted_operation_ids")
        return {"key": key, "planner_url": data.get("planner_url") or self.planner_url,
                "total_cycle_count": total,
                "counted_operation_ids": [row for row in counted if isinstance(row, str)] if isinstance(counted, list) else [],
                "updated_at": data.get("updated_at")}

    def _write_cycle_ledger(self, data):
        store = getattr(self, "_store", None)
        if store is not None:
            store.write_ledger(self._ledger_identity(), data)
            return
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=".planner-cycles-", dir=self.runtime)
        try:
            with os.fdopen(fd, "w", encoding="utf8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self._cycle_ledger_path())
        finally:
            if os.path.exists(temporary): os.unlink(temporary)

    def _restore_total_cycle_count(self):
        """Load this URL's cumulative total into presentation state."""
        try:
            ledger = self._read_cycle_ledger()
        except (OSError, ValueError, RuntimeError) as exc:
            # A counter must not block dashboard/runner construction. Keep
            # the unreadable file untouched for operator reconciliation.
            self._cycle_ledger_error = str(exc)
            if hasattr(self, "state"):
                self.state["total_cycle_count"] = 0
            return 0
        self._cycle_ledger_error = None
        # Reconcile against pair-journal history: completions recorded
        # while an older build (or a failed ledger write) could not update
        # this file are recovered here, at construction/Start only — never
        # on the polling path.
        seeded = self._seed_cycle_totals()
        reconciled = seeded["total_cycle_count"] > ledger["total_cycle_count"]
        if reconciled:
            counted = list(dict.fromkeys(
                seeded["counted_operation_ids"] + ledger["counted_operation_ids"]))[-1000:]
            ledger = {**ledger, "total_cycle_count": seeded["total_cycle_count"],
                      "counted_operation_ids": counted, "updated_at": time.time()}
        total = ledger["total_cycle_count"]
        # A resume record may carry an older or newer counter than the ledger.
        # Never overwrite the ledger from it: keep the higher value in memory
        # and surface the disagreement for the operator.
        record = getattr(self, "_restored_resume", None) or {}
        recorded = (record.get("cycle") or {}).get("total_cycle_count")
        if isinstance(recorded, int) and not isinstance(recorded, bool) and recorded != total:
            if recorded > total:
                self._event("wait", f"Resume cycle total {recorded} exceeds the ledger {total}; "
                                    "using the higher value without rewriting the ledger", "warning")
                total = recorded
            else:
                self._event("wait", f"Resume cycle total {recorded} is older than the ledger "
                                    f"{total}; keeping the ledger value", "warning")
        if hasattr(self, "state"):
            self.state["total_cycle_count"] = total
        if total and (reconciled or not self._ledger_exists()):
            # Persist a reconstructed history once; a fresh URL stays
            # file-free until its first completed cycle is incremented.
            try:
                self._write_cycle_ledger(ledger)
            except (OSError, ValueError):
                pass  # In-memory total still applies; next increment retries.
        return total

    def _increment_total_cycle_count(self, operation_id):
        """Persist one completed cycle for this Planner URL, once per operation."""
        current = int(getattr(self, "state", {}).get("total_cycle_count") or 0) if hasattr(self, "state") else 0
        try:
            ledger = self._read_cycle_ledger()
            counted = ledger["counted_operation_ids"]
            if operation_id and operation_id in counted:
                total = ledger["total_cycle_count"]
            else:
                total = ledger["total_cycle_count"] + 1
                if operation_id:
                    counted.append(operation_id)
                ledger = {**ledger, "planner_url": self.planner_url, "total_cycle_count": total,
                          "counted_operation_ids": counted[-1000:], "updated_at": time.time()}
                self._write_cycle_ledger(ledger)
        except Exception as exc:
            # Delivery safety outranks this counter: keep the in-memory
            # total moving, surface the failure, never fail the delivery.
            self._cycle_ledger_error = str(exc)
            total = current + 1
            if hasattr(self, "state"):
                self.state["total_cycle_count"] = total
            try:
                self._event("error", f"Per-URL cycle total could not be persisted ({exc}); delivery confirmation unaffected", "error")
            except Exception:
                pass
            return total
        self._cycle_ledger_error = None
        if hasattr(self, "state"):
            self.state["total_cycle_count"] = total
        return total

    def _resume_record_locked(self, journal, state_overrides=None):
        """Build the additive durable-resume record (caller holds the lock).

        It references operation identities already held by the journal; it
        never duplicates receipts or payload text.
        """
        state = dict(self.state)
        if state_overrides:
            state.update(state_overrides)
        pending = state.get("pending") or {}
        uncertain = (journal or {}).get("uncertain") or {}
        awaiting = (journal or {}).get("awaiting_worker") or {}
        last = ((journal or {}).get("last_confirmed") or {}).get("operation") or {}
        phase = state.get("phase")
        existing = (journal or {}).get("engine_resume") or {}
        existing_cycle = existing.get("cycle") or {}
        return {
            "schema": RESUME_SCHEMA,
            "binding": _resume_binding(self.planner_url, self.worker_session,
                                       getattr(self, "pair_id", None),
                                       getattr(self, "project_id", None),
                                       self._planner_cycle_identity(),
                                       self._worker_resume_identity()),
            "intent": ((journal or {}).get("operator_intent") or {}).get("value"),
            "resumable_phase": (state.get("resumable_phase")
                                or (phase if phase not in (None, "paused") else None)
                                or existing.get("resumable_phase")),
            "expected_speaker": state.get("expected_speaker"),
            "last_planner_id": state.get("last_planner_id"),
            "last_worker_id": state.get("last_worker_id"),
            "last_confirmed": ({key: last.get(key)
                                for key in ("operation_id", "direction", "source_id")}
                               if last else None),
            "pending_ref": ({key: pending.get(key)
                             for key in ("operation_id", "direction", "stage", "submission_attempted")}
                            if pending else None),
            "awaiting_worker_ref": ({key: awaiting.get(key)
                                     for key in ("source_id", "worker_response_baseline_id")}
                                    if awaiting else None),
            "uncertain_ref": ({key: uncertain.get(key)
                               for key in ("operation_id", "direction", "submission_attempted")}
                              if uncertain else None),
            "cycle": {"cycle_count": state.get("cycle_count") or existing_cycle.get("cycle_count"),
                      "total_cycle_count": state.get("total_cycle_count") or existing_cycle.get("total_cycle_count"),
                      "turn_count": state.get("turn_count") or existing_cycle.get("turn_count"),
                      "cycle_leg": state.get("cycle_leg") or existing_cycle.get("cycle_leg")},
            "awaiting_planner_response": bool(state.get("awaiting_planner_response")),
            "receipt_ambiguous": state.get("receipt_ambiguous"),
            "paused_at": state.get("paused_at"),
            "paused_seconds": state.get("paused_seconds"),
            "pause_requested_at": state.get("pause_requested_at"),
            "pause_completed_at": state.get("pause_completed_at"),
            "generation": getattr(self, "_master_epoch", None),
            "recorded_at": time.time(),
        }

    def _attach_resume_locked(self, journal, state_overrides=None):
        journal["engine_resume"] = self._resume_record_locked(journal, state_overrides)
        return journal["engine_resume"]

    def _resume_record_rejection(self, record):
        """Actionable reason the record cannot be trusted, or None."""
        if not isinstance(record, dict):
            return "resume evidence is malformed"
        if record.get("schema") != RESUME_SCHEMA:
            return f"resume evidence schema {record.get('schema')!r} is unsupported"
        binding = record.get("binding")
        if not isinstance(binding, dict):
            return "resume evidence binding is missing"
        expected = _resume_binding(self.planner_url, self.worker_session,
                                   getattr(self, "pair_id", None),
                                   getattr(self, "project_id", None),
                                   self._planner_cycle_identity(),
                                   self._worker_resume_identity())
        for field in ("project_id", "pair_id", "planner_key", "worker_session", "fingerprint"):
            if binding.get(field) != expected.get(field):
                return f"resume evidence binding mismatch ({field})"
        return None

    def _load_resume_record(self):
        """Validated resume record from this pair's journal, or None."""
        try:
            journal = self._read_pair_journal()
        except Exception as exc:  # binding mismatch / unreadable journal
            self.resume_unavailable_reason = f"resume evidence unreadable: {exc}"
            return None
        record = journal.get("engine_resume")
        if record is None:
            return None
        reason = self._resume_record_rejection(record)
        if reason:
            self.resume_unavailable_reason = reason
            return None
        return record

    @staticmethod
    def _journal_operation(operation):
        # Journal copies omit original_text: it duplicates `text`, is never
        # read back, and doubles payload storage in every journal entry.
        return {k: v for k, v in dict(operation).items() if k != "original_text"}

    def _record_attempt(self, operation):
        with self.lock:
            journal = self._read_pair_journal()
            existing = journal.get("uncertain")
            if existing and existing.get("operation_id") != operation["operation_id"]:
                raise RuntimeError("Another delivery remains uncertain; refusing to submit")
            journal["uncertain"] = self._journal_operation(operation)
            self._attach_resume_locked(journal, {"pending": operation})
            self._write_pair_journal(journal)

    def _record_confirmed(self, operation, receipt, state_overrides=None, expected_revision=None):
        """Durably record one confirmed receipt, then advance the cycle total.

        The single atomic journal replacement carries the confirmation
        evidence, the cleared uncertain entry, and (through engine_resume) the
        consumed watermarks, expected speaker and cycle advancement. Callers
        apply the same state_overrides to memory only after this returns.
        """
        with self.lock:
            if expected_revision is not None and self._journal_revision() != expected_revision:
                raise RuntimeError("Pair journal changed concurrently; confirmation not committed")
            journal = self._read_pair_journal()
            if operation["direction"] == "planner_to_worker":
                raw_digest = operation.get("raw_payload_sha256") or self._payload_fingerprint(operation["text"])[0]
                hashes = set(journal.get("dispatched_raw_hashes") or [])
                hashes.add(raw_digest)
                journal["dispatched_raw_hashes"] = sorted(hashes)
                journal["awaiting_worker"] = {"source_id": operation["source_id"],
                                              "worker_response_baseline_id": operation.get("worker_response_baseline_id"),
                                              "worker_receipt": receipt}
            elif operation["direction"] == "worker_to_planner":
                journal["awaiting_worker"] = None
            if (journal.get("uncertain") or {}).get("operation_id") == operation["operation_id"]:
                journal["uncertain"] = None
            # A Worker -> Planner confirmation completes a cycle only when a
            # Planner -> Worker delivery precedes it in this pair's journal.
            # The open/closed leg is tracked incrementally (not scanned and
            # not in-memory) so it stays correct across restarts, for
            # receipts recorded by Start's read-only reconciliation path,
            # and in constant time no matter how long the history grows.
            # Kickoff/prompt directions never touch the leg.
            completes_cycle = (operation["direction"] == "worker_to_planner"
                               and journal.get("last_cycle_direction") == "planner_to_worker")
            if operation["direction"] in ("planner_to_worker", "worker_to_planner"):
                journal["last_cycle_direction"] = operation["direction"]
            confirmation = {"operation": self._journal_operation(operation), "receipt": receipt, "confirmed_at": time.time()}
            journal.setdefault("confirmed_deliveries", []).append(confirmation)
            # Bound the audit trail (same convention as the superseded
            # lists): the ledger holds the cumulative total, last_confirmed
            # holds the latest receipt, and seeding runs before the first
            # trim, so no count is ever lost.
            journal["confirmed_deliveries"] = journal["confirmed_deliveries"][-50:]
            journal["last_confirmed"] = confirmation
            self._attach_resume_locked(journal, state_overrides)
            self._write_pair_journal(journal)
            if operation["direction"] == "planner_to_worker":
                self.dispatched_planner_payloads = set(journal.get("dispatched_raw_hashes") or [])
            if completes_cycle:
                self._increment_total_cycle_count(operation.get("operation_id"))
            return confirmation

    def _journal_revision(self):
        """Cheap identity of the journal to detect concurrent writers."""
        store = getattr(self, "_store", None)
        if store is not None:
            revision = store.journal_revision(self._journal_identity())
            if revision is not None:
                return revision
        try:
            info = os.stat(self._pair_journal_path())
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def _confirmation_updates(self, operation, receipt):
        """Complete post-confirmation memory state, computed before any write."""
        now = time.time()
        direction = operation["direction"]
        updates = {
            "last_confirmed_operation_id": operation["operation_id"],
            "last_confirmed_delivery": {
                "operation_id": operation["operation_id"], "direction": direction,
                "source_id": operation["source_id"],
                "payload_sha256": operation["payload_sha256"],
                "payload_bytes": operation["payload_bytes"], "receipt": receipt,
                "confirmed_at": now},
            "turn_started_at": now,
            "pending": None,
            "unresolved": None,
            # A confirmed Planner-bound submission still awaits a response:
            # timeout protection must survive the receipt clearing pending.
            "awaiting_planner_response": direction in ("worker_to_planner",
                                                       "terminalbot_to_planner"),
        }
        if direction in ("planner_to_worker", "worker_to_planner"):
            updates["turn_count"] = int(self.state.get("turn_count") or 0) + 1
        if direction == "planner_to_worker":
            updates["cycle_leg"] = "planner_to_worker"
        elif direction == "worker_to_planner" and self.state.get("cycle_leg") == "planner_to_worker":
            # A full Planner → Worker → Planner round trip is one cycle.
            updates["cycle_count"] = int(self.state.get("cycle_count") or 0) + 1
            updates["cycle_leg"] = None
        if direction == "planner_to_worker":
            updates["last_planner_id"] = operation["source_id"]
            updates["worker_response_baseline_id"] = operation.get("worker_response_baseline_id")
            updates["expected_speaker"] = "worker"
            updates["phase"] = "waiting_for_worker"
            updates["planner_wait_deadline"] = None
        elif direction == "terminalbot_to_planner":
            # Only a source that IS a Planner message may advance the Planner
            # watermark; synthetic kickoff/recovery sources never do.
            if operation.get("bind_source_to_planner_watermark"):
                updates["last_planner_id"] = operation["source_id"]
            updates["expected_speaker"] = "planner"
            updates["phase"] = "waiting_for_planner_completion"
            updates["planner_wait_deadline"] = now + self.planner_wait_timeout
        else:
            updates["worker_acceptance"] = None
            updates["last_worker_id"] = operation["source_id"]
            updates["last_confirmed_turn"] = {
                "planner_id": self.state.get("last_planner_id"),
                "worker_id": operation["source_id"],
                "planner_receipt": receipt,
                "operation_id": operation["operation_id"]}
            updates["expected_speaker"] = "planner"
            updates["phase"] = "waiting_for_planner"
            updates["planner_wait_deadline"] = now + self.planner_wait_timeout
        return updates

    def _apply_confirmed_state(self, operation, updates):
        """Apply committed confirmation to memory (only after durable write)."""
        self.state.update(updates)
        if operation["direction"] == "planner_to_worker":
            self.dispatched_planner_payloads.add(
                operation.get("raw_payload_sha256") or operation["payload_sha256"])

    def _record_prompt_recovery(self, attempted, exhausted, source_id=None,
                                content_sha256=None, content_length=None):
        """Persist the one-request recovery boundary across process restarts."""
        with self.lock:
            journal = self._read_pair_journal()
            recovery = {
                "attempted": bool(attempted),
                "exhausted": bool(exhausted),
                "source_id": source_id,
                "updated_at": time.time(),
            }
            if content_sha256 is not None:
                recovery["content_sha256"] = content_sha256
            if content_length is not None:
                recovery["content_length"] = int(content_length)
            journal["prompt_recovery"] = recovery
            self._write_pair_journal(journal)

    def _mark_prompt_recovery_sent(self, operation):
        """The recovery flag is spent only when the re-ask actually crosses the
        Planner submit boundary. A request that died in `preparing` (no click,
        no receipt) must not count as the one allowed re-ask, so the next
        promptless reply may re-ask instead of escalating."""
        if operation.get("direction") != "terminalbot_to_planner":
            return
        self.state["prompt_recovery_attempted"] = True
        source_id = operation.get("source_id")
        self.state["prompt_recovery_source_id"] = source_id
        self._record_prompt_recovery(
            True, False, source_id,
            operation.get("planner_source_sha256"),
            operation.get("planner_source_length"))

    def _clear_prompt_recovery_sent(self, operation):
        """Reverse the flag when the boundary proved no click occurred."""
        if operation.get("direction") != "terminalbot_to_planner":
            return
        self.state["prompt_recovery_attempted"] = False
        self.state["prompt_recovery_source_id"] = None
        self._record_prompt_recovery(False, False)

    def _record_operator_intent(self, intent):
        """Persist operator intent together with continuity evidence.

        One atomic journal replacement records the intent and the current
        resumable position, so a crash cannot separate them.
        """
        with self.lock:
            journal = self._read_pair_journal()
            journal["operator_intent"] = {"value": intent, "updated_at": time.time()}
            self._attach_resume_locked(journal)
            self._write_pair_journal(journal)

    def _persist_resume(self):
        """Persist continuity evidence at a meaningful lifecycle boundary only."""
        try:
            with self.lock:
                journal = self._read_pair_journal()
                self._attach_resume_locked(journal)
                self._write_pair_journal(journal)
        except Exception as exc:
            try:
                self._event("error", f"Resume evidence could not be persisted: {exc}", "error")
            except Exception:
                pass

    def _unsafe_operation(self):
        # Legacy records have no reliable pair binding. Fence rather than discard them.
        legacy = self._unresolved_state_path()
        if legacy.exists():
            return {"reason": "Legacy unresolved delivery requires operator reconciliation", "legacy": str(legacy)}
        legacy_hashes = self.runtime / "dispatched_hashes.json"
        if legacy_hashes.exists():
            return {"reason": "Legacy replay hashes lack pair binding and raw-prompt hashes; reconcile first",
                    "legacy": str(legacy_hashes)}
        journal = self._read_pair_journal_cached()
        if journal.get("uncertain"):
            return journal["uncertain"]
        if journal.get("awaiting_worker") and not (self.running and self.state.get("expected_speaker") == "worker"):
            return {"reason": "Confirmed Worker delivery still awaits report/reconciliation",
                    "inflight": True, **journal["awaiting_worker"]}
        return None

    @staticmethod
    def _provably_unsubmitted(operation):
        """True only when no submission attempt can have happened.

        The minting of ``prompt_message_id`` and ``submission_attempted``
        happens together, in memory just before the single journal write
        in ``_set_operation("submitting")``; both absent means the submit
        boundary was never crossed. The flag must be *explicitly* False:
        a missing/None flag (legacy or partial evidence) is treated as
        unknown and refuses every automatic-continuation path.
        """
        return bool(operation
                    and operation.get("submission_attempted") is False
                    and not operation.get("prompt_message_id")
                    and not operation.get("accepted_message_id"))

    def _is_original_prepared_planner_operation(self, operation):
        """Positive evidence of an original, never-redelivered prepared op.

        Manual redelivery resets a copy to stage ``preparing`` with the
        attempt fields cleared (and stamps ``operator_redelivery_at``
        when that attempt fails), so flag absence alone cannot tell a
        reset record from an original prepared operation. Automatic
        restoration/reuse requires the original ``prepared`` stage and
        no redelivery marker on top of the unsubmitted predicate.
        """
        return bool(operation
                    and operation.get("direction") == "planner_to_worker"
                    and operation.get("stage") == "prepared"
                    and "operator_redelivery_at" not in operation
                    and self._provably_unsubmitted(operation))

    def _queued_safe_pending(self, queued=None):
        """Pending op the loop may proceed with despite journal ``uncertain``.

        Only when the journal record and the in-memory pending operation
        are the *same* provably-unsubmitted operation in a queued-safe
        direction. Attempted or ambiguous deliveries never qualify.
        """
        if queued is None:
            queued = self.state.get("pending")
        if not queued or queued.get("direction") not in ("worker_to_planner", "planner_to_worker"):
            return False
        if queued.get("direction") == "planner_to_worker":
            if not self._is_original_prepared_planner_operation(queued):
                return False
        elif not self._provably_unsubmitted(queued):
            return False
        unsafe = self._unsafe_operation()
        return bool(unsafe and unsafe.get("operation_id") == queued.get("operation_id"))

    def _archive_legacy_evidence(self, legacy_path):
        archive_dir = self.runtime / "evidence-archive"
        archive_dir.mkdir(exist_ok=True, mode=0o700)
        destination = archive_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{legacy_path.name}"
        shutil.move(str(legacy_path), str(destination))
        self._event("recovery", f"Legacy evidence archived as {destination.name}; starting fresh; nothing was deleted or re-sent", "warning")

    def _supersede_stale_start_blockers(self):
        """Start is operator-authorized and always fresh.

        Prior unconfirmed deliveries are never re-sent and never discarded:
        a read-only receipt check is attempted, confirmed receipts are recorded,
        and everything else is archived in the pair journal. Nothing here blocks.
        """
        with self.lock:
            for legacy in (self._unresolved_state_path(), self.runtime / "dispatched_hashes.json"):
                try:
                    if legacy.exists():
                        self._archive_legacy_evidence(legacy)
                except OSError as exc:
                    self._event("error", f"Legacy evidence archive failed ({legacy.name}): {exc}", "error")
            try:
                journal = self._read_pair_journal()
            except Exception as exc:
                self._event("error", f"Pair journal unreadable ({exc}); starting fresh without prior state", "error")
                return
            uncertain = journal.get("uncertain") or self.state.get("unresolved")
            if uncertain:
                operation = dict(uncertain) if isinstance(uncertain, dict) else {"reason": str(uncertain)}
                operation.pop("superseded_at", None)
                receipt = None
                if (operation.get("operation_id") and isinstance(operation.get("destination_baseline_ids"), list)
                        and not operation.get("legacy") and not operation.get("inflight")):
                    try:
                        if operation.get("direction") == "planner_to_worker":
                            if self.worker_kind == "chatgpt":
                                receipt = self._planner_receipt(operation, self.worker_url)
                            else:
                                receipt = self._worker_receipt(operation)
                        elif operation.get("direction") in ("worker_to_planner", "terminalbot_to_planner"):
                            if self._planner_is_opencode():
                                receipt = self._worker_receipt(operation, session=self.planner_session)
                            else:
                                receipt = self._planner_receipt(operation, self.planner_url)
                    except Exception as exc:
                        self._event("error", f"Read-only receipt check on the prior unconfirmed delivery failed: {exc}", "error")
                if receipt:
                    self._record_confirmed(operation, receipt)
                    self._event("recovery", "Prior unconfirmed delivery receipt verified and recorded; starting fresh")
                else:
                    journal = self._read_pair_journal()
                    archived = list(journal.get("superseded_uncertain") or [])
                    archived.append({**operation, "superseded_at": time.time(),
                                     "reason": "operator start; evidence retained; prior attempt was never re-sent"})
                    journal["superseded_uncertain"] = archived[-50:]
                    journal["uncertain"] = None
                    self._write_pair_journal(journal)
                    self._event("recovery", "Prior unconfirmed delivery retained as evidence; starting fresh; it was never re-sent", "warning")
            # Re-read: a confirmed receipt above calls _record_confirmed, which
            # rewrites the journal and can re-create awaiting_worker. Archive
            # from the current file, not the pre-check snapshot, or the new run
            # would fence on the entry this pass itself just recorded.
            awaiting = self._read_pair_journal().get("awaiting_worker")
            if awaiting:
                journal = self._read_pair_journal()
                archived = list(journal.get("superseded_awaiting_worker") or [])
                archived.append({**awaiting, "superseded_at": time.time(),
                                 "reason": "operator start; prior Worker delivery is not awaited by the new run"})
                journal["superseded_awaiting_worker"] = archived[-50:]
                journal["awaiting_worker"] = None
                self._write_pair_journal(journal)
                self._event("recovery", "Prior in-flight Worker delivery archived as evidence; starting fresh; its report will not be re-delivered", "warning")

    def _save(self):
        """Update presentation state; delivery safety is kept in the pair journal."""
        self.state["updated_at"] = time.time()

    def _persist_queued_operator_message(self, key, value):
        """Durably record (or clear) a queued operator message in the journal.

        Presentation state alone is in-memory only: without this, a queued
        manual prompt vanishes on dashboard restart or Stop+Start.
        """
        journal = self._read_pair_journal()
        journal[key] = value
        self._write_pair_journal(journal)

    def _restore_loop_detector(self):
        try:
            journal = self._read_pair_journal()
        except Exception:
            return
        restored = LoopDetector.from_dict(journal.get("loop_detector"))
        if restored is not None:
            self.loop_detector = restored
            slot_config = journal.get("loop_detector_config")
            if isinstance(slot_config, dict) and slot_config:
                self.loop_detector_slot_config = dict(slot_config)
                try:
                    restored.configure(self._loopguard_config())
                except Exception:
                    pass
            if restored.pending_worker_notification:
                self._start_loopguard_worker_notify_thread()

    def reset_loop_detector(self):
        """Operator reset of detector state only; relay state untouched."""
        detector = getattr(self, "loop_detector", None)
        if detector is None:
            return {"ok": False, "error": "Loop detector is not available on this engine"}
        persist_error = None
        with self.lock:
            detector.reset()
            try:
                journal = self._read_pair_journal()
                journal["loop_detector"] = detector.to_dict()
                self._write_pair_journal(journal)
            except Exception as exc:
                persist_error = str(exc)
            self._event("loopguard", "Loop detector reset by operator; detector state cleared")
        if persist_error is not None:
            return {"ok": False, "error": f"Loop detector reset could not be persisted: {persist_error}"}
        return {"ok": True, "loop_detector": detector.to_dict()}

    def _reset_detection_on_fresh_start(self):
        """Fresh admission = new disposable session: loop-detector and
        watcher episode state from a previous session must not carry
        over (stale streaks would false-trigger in the new session).
        Monitoring episode history is kept as evidence."""
        detector = getattr(self, "loop_detector", None)
        if detector is not None:
            detector.reset()
        watcher = getattr(self, "monitoring_watcher", None)
        if watcher is not None:
            watcher.clear_active()
        self._monitor_last_tick = 0.0
        try:
            journal = self._read_pair_journal()
            if detector is not None:
                journal["loop_detector"] = detector.to_dict()
            if watcher is not None:
                journal["monitoring"] = watcher.to_dict()
            self._write_pair_journal(journal)
        except Exception:
            pass

    def _restore_monitoring(self):
        try:
            journal = self._read_pair_journal()
        except Exception:
            return
        config = journal.get("monitoring_config")
        if isinstance(config, dict) and config:
            self.monitoring_config = dict(config)
        self.monitoring_watcher = WatcherState.from_dict(journal.get("monitoring"))

    def _monitoring_effective_config(self):
        """Global Engine-behavior monitoring_* defaults, overridden
        per-field by this slot's journal config."""
        global_cfg = normalize_monitoring_config({
            "enabled": self._behavior("monitoring_enabled", True),
            "action": str(self._behavior_value("monitoring_action", "log_only") or "log_only"),
            "persistent_ticks": self._behavior_value("monitoring_persistent_ticks", 3),
            "phase_long_seconds": self._behavior_value("monitoring_phase_long_seconds", 1800),
            "pending_long_seconds": self._behavior_value("monitoring_pending_long_seconds", 600),
            "browser_op_long_seconds": self._behavior_value("monitoring_browser_op_long_seconds", 120),
            "worker_idle_seconds": self._behavior_value("monitoring_worker_idle_seconds", 300),
        })
        slot_config = getattr(self, "monitoring_config", None)
        if isinstance(slot_config, dict) and slot_config:
            merged = {**global_cfg, **{k: v for k, v in slot_config.items() if v is not None}}
            return normalize_monitoring_config(merged)
        return global_cfg

    def set_monitoring_config(self, config):
        """Persist this slot's Relay Monitoring watcher config in its journal."""
        if getattr(self, "monitoring_watcher", None) is None:
            return {"ok": False, "error": "Monitoring watcher is not available on this engine"}
        if not isinstance(config, dict):
            raise ValueError("Monitoring config must be an object")
        preset_name = config.get("preset")
        if preset_name is not None:
            if preset_name not in MONITORING_PRESETS:
                raise ValueError("preset must be one of strict, balanced, quiet")
            config = {**MONITORING_PRESETS[preset_name],
                      **{k: v for k, v in config.items() if k != "preset"}}
        allowed = {"enabled", "action", "persistent_ticks", "phase_long_seconds",
                   "pending_long_seconds", "browser_op_long_seconds", "worker_idle_seconds"}
        unknown = sorted(str(k) for k in config if k not in allowed)
        if unknown:
            raise ValueError("Unknown monitoring config field(s): " + ", ".join(unknown))
        if "enabled" in config and not isinstance(config["enabled"], bool):
            raise ValueError("enabled must be true or false")
        if "action" in config and config["action"] not in ("log_only", "notify", "pause_notify"):
            raise ValueError("action must be one of log_only, notify, pause_notify")
        if "persistent_ticks" in config:
            raw = config["persistent_ticks"]
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError("persistent_ticks must be a number")
            if not 1 <= int(raw) <= 20:
                raise ValueError("persistent_ticks must be between 1 and 20")
            config = {**config, "persistent_ticks": int(raw)}
        for key in ("phase_long_seconds", "pending_long_seconds",
                    "browser_op_long_seconds", "worker_idle_seconds"):
            if key in config:
                raw = config[key]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                    raise ValueError(f"{key} must be a number")
                if not 0 <= int(raw) <= 86400:
                    raise ValueError(f"{key} must be between 0 and 86400")
                config = {**config, key: int(raw)}
        with self.lock:
            was_enabled = self._monitoring_effective_config().get("enabled", True)
            # Store only the provided fields: absent fields keep falling
            # back to the global monitoring_* defaults.
            self.monitoring_config = dict(config)
            effective = self._monitoring_effective_config()
            if not was_enabled and effective.get("enabled", True):
                self.monitoring_watcher.clear_active()
            persist_error = None
            try:
                journal = self._read_pair_journal()
                journal["monitoring_config"] = dict(config)
                self._write_pair_journal(journal)
            except Exception as exc:
                persist_error = str(exc)
            self._event("monitoring", "Relay Monitoring settings updated for this slot")
        if persist_error is not None:
            return {"ok": False, "error": f"Monitoring config could not be persisted: {persist_error}"}
        return {"ok": True, "monitoring": self.monitoring_watcher.snapshot(effective),
                "monitoring_config": dict(config)}

    def _monitor_snapshot(self, now):
        phase = self.state.get("phase")
        stamp = getattr(self, "_phase_stamp", None)
        elapsed = 0.0
        if stamp is not None and stamp[0] == phase:
            elapsed = max(0.0, now - stamp[1])
        return {
            "status": "running" if getattr(self, "running", False) else "stopped",
            "phase": phase,
            "phase_elapsed_seconds": elapsed,
            "pending": self.state.get("pending"),
            "unresolved": self.state.get("unresolved"),
            "error": self.state.get("error") or getattr(self, "last_error", None),
            "recovery_open": 1 if (getattr(self, "recovery_requests", None)
                                   and any(r.get("status") == "open"
                                           for r in self.recovery_requests
                                           if isinstance(r, dict))) else 0,
            "planner_cooldown": self._planner_cooldown_snapshot()
            if callable(getattr(self, "_planner_cooldown_snapshot", None)) else {},
            "current_browser_op": (dict(self._current_browser_op)
                                   if isinstance(getattr(self, "_current_browser_op", None), dict)
                                   else None),
            "loop_detector": (self.loop_detector.to_dict()
                              if getattr(self, "loop_detector", None) is not None else None),
        }

    def _monitor_tick(self, now=None, force=False):
        """Throttled (30s) watcher tick: events on first sight, configured
        action once per persistent ATTENTION episode. Never raises."""
        now = float(now or time.time())
        if not force and now - getattr(self, "_monitor_last_tick", 0.0) < 30:
            return []
        self._monitor_last_tick = now
        watcher = getattr(self, "monitoring_watcher", None)
        if watcher is None:
            return []
        config = self._monitoring_effective_config()
        if not config.get("enabled", True):
            if watcher.active:
                # Disabled means no frozen episodes resume later.
                watcher.clear_active()
                try:
                    journal = self._read_pair_journal()
                    journal["monitoring"] = watcher.to_dict()
                    self._write_pair_journal(journal)
                except Exception:
                    pass
            return []
        signals = evaluate_signals(self._monitor_snapshot(now), now=now, thresholds=config)
        events, actions, cleared = watcher.observe(signals, config, now)
        acted = []
        for event in events:
            self._event("monitoring",
                        f"Signal observed: {event['label']} ({event['level']})",
                        "warning" if event["level"] == "ATTENTION" else "info")
        for done in cleared:
            self._event("monitoring",
                        f"Signal cleared: {done['label']} (episode {done.get('ticks', 0)} ticks"
                        f"{', action fired' if done.get('acted') else ''})")
        for action in actions:
            if config["action"] == "pause_notify":
                self.pause_requested = True
                try:
                    self._record_operator_intent("paused")
                except Exception:
                    pass
            if config["action"] in ("notify", "pause_notify"):
                try:
                    self.notify_loopguard_ends(
                        reason=f"relay monitoring signal: {action['label']}",
                        streak=0, title="relay monitoring")
                except Exception:
                    pass
            self._event("monitoring",
                        f"Action fired for persistent signal: {action['label']} "
                        f"(action={config['action']})", "warning")
            acted.append(action)
        if events or acted or cleared or watcher.active:
            try:
                journal = self._read_pair_journal()
                journal["monitoring"] = watcher.to_dict()
                self._write_pair_journal(journal)
            except Exception:
                pass
        return acted

    def notify_loopguard_ends(self, *, reason="", streak=0, manual=False, title="loop detector"):
        """Notify both relay ends that a loop was detected (or operator asked).

        Planner: queued through the durable operator-message queue, sent
        by the running loop at the next Planner boundary. Worker: queued
        on the detector and delivered asynchronously by a daemon thread
        once the Worker is idle, so a detection never blocks the loop.
        Returns per-end status; failures are recorded, never raised into
        the delivery path.
        """
        detector = getattr(self, "loop_detector", None)
        if detector is None:
            return {"ok": False, "error": "Loop detector is not available on this engine"}
        reason_text = str(reason or detector.last_reason or "consecutive bare-short relayed messages")
        planner_text = (
            f"[RelayX {title}] Alert on this slot: {reason_text} "
            f"(bare-short streak={streak or detector.streak}). Please stop issuing new Worker prompts "
            "and hold position; reply with status only (prefix LOOPGUARD-HOLD:). "
            "The operator has been notified and will decide Resume / reset / Start fresh.")
        worker_text = (
            f"[RelayX {title}] Alert on this slot: {reason_text} "
            f"(bare-short streak={streak or detector.streak}). Please stop starting new work, hold your "
            "current position, and reply with a short status report only (prefix LOOPGUARD-HOLD:). "
            "Do not begin new tasks until the operator decides.")
        planner_status = "queued"
        try:
            self.send_operator_planner_message(planner_text)
        except Exception as exc:
            planner_status = f"failed: {exc}"
        worker_status = "queued"
        queued = detector.queue_worker_notification(worker_text)
        if not queued:
            worker_status = "already pending"
        try:
            journal = self._read_pair_journal()
            journal["loop_detector"] = detector.to_dict()
            self._write_pair_journal(journal)
        except Exception:
            pass
        self._start_loopguard_worker_notify_thread()
        with self.lock:
            previous = dict(detector.last_notification or {})
            note = {
                "at": time.time(), "streak": streak or detector.streak,
                "reason": reason_text, "manual": bool(manual),
                "planner": planner_status, "worker": worker_status}
            # The worker thread may already have delivered this notification;
            # do not regress its outcome back to "queued".
            if str(previous.get("worker") or "").startswith(("delivered", "failed")):
                note["worker"] = previous["worker"]
                if previous.get("worker_at"):
                    note["worker_at"] = previous["worker_at"]
            detector.last_notification = note
            try:
                journal = self._read_pair_journal()
                journal["loop_detector"] = detector.to_dict()
                self._write_pair_journal(journal)
            except Exception:
                pass
        self._event("loopguard",
                    f"Loop detector {'manual' if manual else 'automatic'} notification sent to both ends "
                    f"(planner: {planner_status}; worker: {worker_status})")
        return {"ok": True, "planner": planner_status, "worker": worker_status,
                "loop_detector": detector.to_dict()}

    def _start_loopguard_worker_notify_thread(self):
        if getattr(self, "_loopguard_notify_thread", None) is not None \
                and self._loopguard_notify_thread.is_alive():
            return
        thread = threading.Thread(target=self._loopguard_worker_notify_loop,
                                  name="loopguard-worker-notify", daemon=True)
        self._loopguard_notify_thread = thread
        thread.start()

    def _loopguard_worker_notify_loop(self):
        while not getattr(self, "_shutting_down", False):
            try:
                if self._deliver_pending_loopguard_worker_notification():
                    continue
            except Exception:
                pass
            time.sleep(5)

    def _deliver_pending_loopguard_worker_notification(self):
        """Deliver the queued worker notification once the Worker is idle.

        Returns True when a delivery was attempted (sent or failed and
        cleared), False when nothing is pending or the Worker is busy.
        """
        detector = getattr(self, "loop_detector", None)
        if detector is None or not detector.pending_worker_notification:
            return False
        if getattr(self, "_loopguard_delivering", False):
            return False
        self._loopguard_delivering = True
        try:
            return self._deliver_pending_loopguard_worker_notification_inner(detector)
        finally:
            self._loopguard_delivering = False

    def _deliver_pending_loopguard_worker_notification_inner(self, detector):
        if not getattr(self, "worker_session", None):
            return False
        try:
            snapshot = self._worker_snapshot()
        except Exception:
            return False
        if isinstance(snapshot, dict) and snapshot.get("busy"):
            return False
        text = detector.pending_worker_notification
        try:
            self.adapters.deliver_worker(self.worker_session, text,
                                         message_id=f"loopguard-{int(time.time() * 1000)}")
            outcome = "delivered"
        except Exception as exc:
            outcome = f"failed: {exc}"
        with self.lock:
            detector.clear_pending_worker_notification()
            note = dict(detector.last_notification or {})
            note["worker"] = outcome
            note["worker_at"] = time.time()
            detector.last_notification = note
            try:
                journal = self._read_pair_journal()
                journal["loop_detector"] = detector.to_dict()
                self._write_pair_journal(journal)
            except Exception:
                pass
            self._event("loopguard", f"Loop detector worker notification {outcome}")
        return True

    def _observe_loopguard(self, operation):
        """Feed one confirmed relayed message to the loop detector.

        Additive hook only: the detector may warn (event) or request a
        boundary pause; it never alters delivery, receipts, or turn
        advancement decided by the caller.
        """
        detector = getattr(self, "loop_detector", None)
        if detector is None:
            return
        effective = self._loopguard_config()
        try:
            detector.configure(effective)
        except Exception:
            pass
        if not effective.get("enabled", True):
            return
        direction = str(operation.get("direction") or "")
        if direction not in ("planner_to_worker", "worker_to_planner"):
            return
        if str(operation.get("operation_id") or "").startswith(("operator-", "loopguard-")):
            return
        # User ignore rules: a direction can be excluded from watching.
        if direction == "planner_to_worker" and not effective.get("watch_planner_messages", True):
            return
        if direction == "worker_to_planner" and not effective.get("watch_worker_messages", True):
            return
        try:
            detector.configure(effective)
        except Exception:
            pass
        try:
            decision = detector.observe(
                direction=direction,
                message_id=str(operation.get("operation_id") or ""),
                text=str(operation.get("text") or ""),
                cycle_count=self.state.get("cycle_count"),
                timestamp=time.time(),
            )
        except Exception:
            return
        try:
            journal = self._read_pair_journal()
            journal["loop_detector"] = detector.to_dict()
            self._write_pair_journal(journal)
        except Exception:
            pass
        # User-chosen after-detection action:
        # warn_only | notify_only | pause_silent | pause_notify (default).
        configured_action = str(effective.get("action") or "pause_notify")
        if configured_action not in ("warn_only", "notify_only", "pause_silent", "pause_notify"):
            configured_action = "pause_notify"
        if decision.action == "warn" or (decision.action == "pause" and configured_action == "warn_only"):
            self._event("loopguard",
                        f"Possible relay loop: {decision.reason} (streak={decision.streak})",
                        "warning")
        elif decision.action == "pause":
            if configured_action == "notify_only":
                self._event("loopguard",
                            f"Relay loop detected: {decision.reason} (streak={decision.streak}); "
                            "notifying both ends (pause disabled by settings)",
                            "warning")
            else:
                self._event("loopguard",
                            f"Relay loop detected: {decision.reason} (streak={decision.streak}); "
                            "pausing at the next safe boundary",
                            "warning")
                self.pause_requested = True
                try:
                    self._record_operator_intent("paused")
                except Exception:
                    pass
            if configured_action in ("notify_only", "pause_notify") \
                    and effective.get("notify_ends", True):
                try:
                    self.notify_loopguard_ends(reason=decision.reason, streak=decision.streak)
                except Exception:
                    pass

    def _restore_persisted_activity(self):
        """Seed presentation activity from the journal tail (post-restart)."""
        try:
            journal = self._read_pair_journal()
        except Exception:
            return
        rows = [dict(row) for row in (journal.get("activity") or [])
                if isinstance(row, dict)]
        if rows:
            self.state["activity"] = rows[-50:]

    def _restore_queued_operator_messages(self, journal=None):
        """Reload queued operator messages from the journal into state.

        An entry stamped with an operation_id that already became the
        pending/uncertain operation (or a confirmed delivery) was already
        consumed by the loop before a crash; dropping it here prevents a
        duplicate send after restore.
        """
        try:
            journal = journal if journal is not None else self._read_pair_journal()
        except Exception:
            return
        if not isinstance(journal, dict):
            return
        uncertain = journal.get("uncertain") or {}
        confirmed_ids = {
            (c.get("operation") or {}).get("operation_id")
            for c in (journal.get("confirmed_deliveries") or []) if isinstance(c, dict)}
        for key in ("queued_operator_planner_message", "queued_operator_worker_message"):
            value = journal.get(key)
            if not (isinstance(value, dict) and value.get("text")):
                self.state[key] = None
                continue
            op_id = value.get("operation_id")
            if op_id and (op_id == uncertain.get("operation_id") or op_id in confirmed_ids):
                self.state[key] = None
                try:
                    self._persist_queued_operator_message(key, None)
                except Exception:
                    pass
                continue
            self.state[key] = dict(value)

    def _begin_queued_operator_operation(self, queued, key, operation):
        """Consume a queued operator message exactly once.

        The operation_id is stamped into the journal queue entry BEFORE
        the operation is begun, and the entry is cleared only after the
        operation is journaled as pending — so a crash at any point
        either restores the queue entry for a first send or restores it
        with a matching operation_id that restore drops as consumed.
        """
        with self.lock:
            queued["operation_id"] = operation.get("operation_id")
            self.state[key] = None
            self._persist_queued_operator_message(key, queued)
            self._begin_operation(operation)
            self._persist_queued_operator_message(key, None)

    def _unresolved_state_path(self):
        return self.runtime / "unresolved_state.json"

    def _note_activity(self):
        self._last_activity = time.time()

    def _event(self, kind, message, level="info", note_activity=True):
        if note_activity:
            self._note_activity()
        row = {"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
               "kind": kind, "message": message, "level": level}
        with self.lock:
            self.state.setdefault("activity", []).append(row)
            self.state["activity"] = self.state["activity"][-self.history_retention:]
            self._save()
            try:
                # Presentation activity is otherwise in-memory only and
                # vanishes on dashboard restart; persist a bounded tail in
                # the pair journal so history/strip seed after relaunch.
                journal = self._read_pair_journal()
                journal["activity"] = [dict(r) for r in self.state["activity"][-50:]
                                       if isinstance(r, dict)]
                self._write_pair_journal(journal)
            except Exception:
                pass
        if self.on_event: self.on_event(row)

    def _idle_interval(self):
        """Seconds until the next loop wake.

        Polling cadence is kept separate from recovery/backoff deadlines:
        load-limit backoff and parked tab states use bounded, light checks
        instead of forcing a full extraction every few seconds, while active
        generation and in-flight operations keep the fast cadence.
        """
        if (self.state.get("pending") is not None or self.state.get("unresolved") is not None):
            return self.interval
        cooldown = self._planner_cooldown_remaining()
        if cooldown > 0:
            return min(60.0, max(30.0, cooldown))
        if (self.state.get("browser_failure_backoff")
                and (self.state.get("planner_wait_deadline") or 0) > time.time()):
            remaining = (self.state.get("planner_wait_deadline") or 0) - time.time()
            return min(60.0, max(5.0, remaining))
        if self.state.get("planner_tab_unresolved"):
            remaining = max(0.0, (self.state.get("planner_tab_next_check") or 0) - time.time())
            return min(30.0, max(5.0, remaining)) if remaining > 0 else self.interval
        if (self.state.get("phase") in ("waiting_for_planner_completion", "master_worker_resolving",
                                        "worker_recovery_wait")):
            return self.interval
        if self.state.get("phase") == "planner_recovery_wait":
            # Recovery backoff: wake bounded, not at the active cadence.
            return max(self.interval, 15.0)
        # A pending Planner response deadline is an outstanding expectation:
        # poll at the fast cadence so a completed reply is noticed within
        # seconds instead of after the 120s idle ramp.
        if (self.state.get("expected_speaker") == "planner"
                and self.state.get("planner_wait_deadline") is not None):
            return self.interval
        # Don't ramp while awaiting Worker completion and Worker is demonstrably
        # active (busy or has recent progress marker).
        if (self.state.get("expected_speaker") == "worker"):
            try:
                ws = self.adapters.worker_state(self.worker_session)
                if ws.get("busy") or self.worker_progress_marker is not None:
                    return self.interval
            except Exception:
                pass
        quiet = time.time() - getattr(self, "_last_activity", time.time())
        if quiet < self.idle_ramp_after:
            return self.interval
        # Healthy idle ramps 30 -> 60 -> 120 instead of hammering the Planner.
        if quiet < 300.0:
            return min(30.0, self.idle_max_interval)
        if quiet < 600.0:
            return min(60.0, self.idle_max_interval)
        return self.idle_max_interval

    def verify(self):
        with self._browser_op("verify"):
            return self.adapters.verify(self.planner_url, self.worker_session)

    _FLOW_STEP_DEFS = {
        "start": (
            ("preflight", "Preflight destinations"),
            ("planner_tab", "Open + verify Planner tab"),
            ("verify", "Verify Planner + Worker"),
            ("baselines", "Capture baselines"),
            ("kickoff", "Send kickoff prompt"),
            ("loop", "Relay loop running"),
        ),
        "resume": (
            ("verify", "Verify Planner + Worker"),
            ("baseline", "Capture safe boundary"),
            ("launch", "Resume loop"),
        ),
        "stop": (
            ("intent", "Record stop intent"),
            ("signal", "Signal loop"),
            ("join", "Join loop thread"),
            ("clear_paused", "Clear paused position"),
            ("persist", "Persist stopped state"),
        ),
        "recovery_worker": (
            ("delegate", "Ask Recovery Agent to inspect"),
            ("decision", "Apply Recovery Agent decision"),
        ),
        "recovery_planner": (
            ("recover", "Recover Planner connection"),
        ),
        "retry": (
            ("clear", "Clear waits and cooldowns"),
            ("wake", "Wake loop now"),
        ),
    }

    def _behavior(self, key, default=True):
        behavior = getattr(self, "engine_behavior", None) or {}
        value = behavior.get(key, default)
        return value if isinstance(value, bool) else default

    def _behavior_value(self, key, default=None):
        behavior = getattr(self, "engine_behavior", None) or {}
        return behavior.get(key, default)

    def _loopguard_config(self):
        """Effective detector config: per-slot journal config wins per-field
        over the global Engine behavior loop_detector_* settings."""
        def num(key, fallback):
            value = self._behavior_value(key, fallback)
            return value if isinstance(value, (int, float)) and not isinstance(value, bool) else fallback
        effective = {
            "max_bare_chars": num("loop_detector_max_bare_chars", 200),
            "max_bare_words": num("loop_detector_max_bare_words", 25),
            "near_duplicate_jaccard": num("loop_detector_near_duplicate_jaccard", 0.8),
            "warn_streak": num("loop_detector_warn_streak", 2),
            "pause_streak": num("loop_detector_pause_streak", 2),
            "use_near_duplicate": self._behavior("loop_detector_use_near_duplicate", True),
            "use_no_progress": self._behavior("loop_detector_use_no_progress", True),
            "require_both": self._behavior("loop_detector_require_both", True),
            "exempt_stop_hold": self._behavior("loop_detector_exempt_stop_hold", True),
            "exempt_phrases": str(self._behavior_value("loop_detector_exempt_phrases", "") or ""),
            "enabled": self._behavior("loop_detector_enabled", True),
            "notify_ends": self._behavior("loop_detector_notify_ends", True),
            "watch_planner_messages": self._behavior("loop_detector_watch_planner_messages", True),
            "watch_worker_messages": self._behavior("loop_detector_watch_worker_messages", True),
            "action": str(self._behavior_value("loop_detector_action", "pause_notify") or "pause_notify"),
        }
        slot_config = getattr(self, "loop_detector_slot_config", None)
        if isinstance(slot_config, dict):
            for key, value in slot_config.items():
                if key in effective and value is not None:
                    effective[key] = value
        return effective

    def set_loop_detector_config(self, config):
        """Persist this slot's detector config in its pair journal."""
        detector = getattr(self, "loop_detector", None)
        if detector is None:
            return {"ok": False, "error": "Loop detector is not available on this engine"}
        if not isinstance(config, dict):
            raise ValueError("Loop detector config must be an object")
        allowed = {"max_bare_chars", "max_bare_words", "near_duplicate_jaccard",
                   "warn_streak", "pause_streak", "use_near_duplicate", "use_no_progress",
                   "require_both", "exempt_stop_hold", "exempt_phrases", "enabled",
                   "notify_ends", "watch_planner_messages", "watch_worker_messages", "action"}
        unknown = sorted(str(k) for k in config if k not in allowed)
        if unknown:
            raise ValueError("Unknown loop detector config field(s): " + ", ".join(unknown))
        ranges = {"max_bare_chars": (50, 1000), "max_bare_words": (5, 100),
                  "warn_streak": (1, 10), "pause_streak": (1, 10)}
        for key, (low, high) in ranges.items():
            if key in config:
                raw = config[key]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                    raise ValueError(f"{key} must be a number")
                if not low <= int(raw) <= high:
                    raise ValueError(f"{key} must be between {low} and {high}")
                config = {**config, key: int(raw)}
        if "near_duplicate_jaccard" in config:
            raw = config["near_duplicate_jaccard"]
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError("near_duplicate_jaccard must be a number")
            if not 0.5 <= float(raw) <= 1.0:
                raise ValueError("near_duplicate_jaccard must be between 0.5 and 1.0")
            config = {**config, "near_duplicate_jaccard": float(raw)}
        for key in ("use_near_duplicate", "use_no_progress", "require_both", "exempt_stop_hold",
                    "enabled", "notify_ends", "watch_planner_messages", "watch_worker_messages"):
            if key in config and not isinstance(config[key], bool):
                raise ValueError(f"{key} must be true or false")
        if "exempt_phrases" in config:
            phrases = config["exempt_phrases"]
            if not isinstance(phrases, str) or len(phrases.strip()) > 500:
                raise ValueError("exempt_phrases must be text of at most 500 characters")
            config = {**config, "exempt_phrases": phrases.strip()}
        if "action" in config and config["action"] not in ("warn_only", "notify_only", "pause_silent", "pause_notify"):
            raise ValueError("action must be one of warn_only, notify_only, pause_silent, pause_notify")
        with self.lock:
            was_enabled = self._loopguard_config().get("enabled", True)
            self.loop_detector_slot_config = dict(config)
            effective = self._loopguard_config()
            detector.configure(effective)
            if not was_enabled and effective.get("enabled", True):
                # Re-enable starts clean: messages seen while disabled
                # were never observed, so a stale streak must not resume.
                detector.reset_streak()
            persist_error = None
            try:
                journal = self._read_pair_journal()
                journal["loop_detector_config"] = dict(config)
                journal["loop_detector"] = detector.to_dict()
                self._write_pair_journal(journal)
            except Exception as exc:
                persist_error = str(exc)
            self._event("loopguard", "Loop detector settings updated for this slot")
        if persist_error is not None:
            return {"ok": False, "error": f"Loop detector config could not be persisted: {persist_error}"}
        return {"ok": True, "loop_detector_config": dict(config), "loop_detector": detector.to_dict()}

    def _reset_flow_steps(self, kind):
        defs = self._FLOW_STEP_DEFS.get(kind) or self._FLOW_STEP_DEFS["start"]
        self._flow_kind = kind
        self._flow_steps = {
            step_id: {"id": step_id, "label": label, "state": "pending", "detail": ""}
            for step_id, label in defs
        }
        if kind == "start":
            self._start_steps = self._flow_steps

    def _mark_flow_step(self, step_id, state, detail=""):
        steps = getattr(self, "_flow_steps", None)
        if steps and step_id in steps:
            step = steps[step_id]
            detail = str(detail or "")[:160]
            changed = step.get("state") != state or step.get("detail") != detail
            step.update(state=state, detail=detail)
            if changed and state in ("active", "done", "failed", "skipped"):
                # Minute-step streaming: every real transition becomes an
                # activity event, so live surfaces (cockpit strip/SSE)
                # show steps arriving in real time, fast or stuck.
                self._event("flow", f"{step.get('label') or step_id} → {state}"
                            + (f" — {detail}" if detail else ""),
                            "warning" if state == "failed" else "info",
                            note_activity=False)

    def _reset_start_steps(self):
        self._reset_flow_steps("start")

    def _mark_start_step(self, step_id, state, detail=""):
        self._mark_flow_step(step_id, state, detail)

    def start(self, kickoff=False, heal=False, shared_planner=False, restore=False,
              kickoff_prompt=None, consume_existing_prompt=False):
        with self.lock:
            if self._shutting_down:
                raise RuntimeError("Host shutdown in progress; no new relay operations")
            if self.running: raise RuntimeError("Automation is already running")
            # Start is operator-authoritative and always begins fresh; prior
            # uncertain state is retained as evidence, never re-sent, never blocking.
            # A restoration must inspect that evidence instead of superseding it.
            if not restore:
                self._supersede_stale_start_blockers()
            self.state = _empty_state(self.planner_url, self.worker_session)
            self._restore_queued_operator_messages()
            self.master_approved_stop = False
            self.master_stop_authorized = False
            self.manual_stop_requested = False
            self.pause_requested = False
            self._master_epoch += 1  # MP-02D: new execution generation.
            self.worker_wait_started_at = None
            self.worker_progress_marker = None
            self.worker_recovery_attempted = False
            self.worker_connection_retry_at = None
            self.worker_connection_stage = 0
            # Preserve dispatched payload hashes across restarts so a stale
            # Planner prompt cannot be replayed even after stop+start.
            journal = self._read_pair_journal()
            self.dispatched_planner_payloads = set(journal.get("dispatched_raw_hashes") or [])
            recovery = journal.get("prompt_recovery") or {}
            self.state["prompt_recovery_attempted"] = bool(recovery.get("attempted"))
            self.state["prompt_recovery_exhausted"] = bool(recovery.get("exhausted"))
            self.state["prompt_recovery_source_id"] = recovery.get("source_id")
            self._restore_total_cycle_count()
            self.planner_recovery_attempts = 0
            self.planner_recovery_requests = set()
            lock_path = self._lock_path
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(self._lock_fd); self._lock_fd = None
                raise RuntimeError("Another RelayX automation loop already owns this runtime")
            try:
                self._admit_fresh_run(kickoff=kickoff, heal=heal, shared_planner=shared_planner,
                                          restore=restore, kickoff_prompt=kickoff_prompt,
                                          consume_existing_prompt=consume_existing_prompt)
            except Exception as exc:
                self._starting = False
                self._event("error", f"Automation did not start: {exc}", "error")
                self._release_runtime_lock()
                raise

    def _admit_fresh_run(self, kickoff=False, heal=False, shared_planner=False,
                         restore=False, kickoff_prompt=None, consume_existing_prompt=False):
        """Verify both destinations, establish baselines, and launch the loop.

        Caller must hold the relay lock and the runtime lock. Always begins
        a fresh, disposable communication session: prior uncertain state is
        archived as evidence, never re-sent. Shared by Start and live
        connection swaps so both admit destinations identically.
        """
        with self.lock:
            self._starting = True
            if not restore:
                self._reset_detection_on_fresh_start()
            self._reset_start_steps()
            self._kickoff_prompt_override = (
                str(kickoff_prompt).strip()[:4000] or None) if kickoff_prompt else None
            try:
                self._mark_start_step("preflight", "active")
                if heal and not self._planner_is_opencode():
                    # Pre-flight: heal what is safely openable (dedicated
                    # browser, Planner tab, OpenCode app) so admission works from a
                    # cold machine. Check-only for anything identity-bound.
                    preflight = getattr(self.adapters, "preflight", None)
                    if callable(preflight):
                        try:
                            params = inspect.signature(preflight).parameters
                            accepts_owner = "owner" in params or any(
                                param.kind is inspect.Parameter.VAR_KEYWORD
                                for param in params.values())
                        except (TypeError, ValueError):
                            accepts_owner = False
                        if accepts_owner:
                            preflight_rows = preflight(self.planner_url, self.worker_session,
                                                       owner=self._transport_identity("open")) or []
                        else:
                            preflight_rows = preflight(self.planner_url, self.worker_session) or []
                        for action in preflight_rows:
                            self._event("preflight", action)
                self._mark_start_step("preflight", "done", "" if heal else "Skipped")
                # Admission is always a new, disposable communication session. Observe
                # both destinations before admission and never consume preexisting messages.
                # A new run invalidates any reusable Planner observation.
                invalidate = getattr(self.adapters, "invalidate_observations", None)
                if callable(invalidate):
                    invalidate("start")
                # Fast streaming probe first: the extracts below stability-poll, so a
                # Planner turn still generating at Start can finish during them and
                # then look like a merely preexisting reply (baselined + kickoff)
                # instead of the in-flight turn this run must wait for and consume.
                planner_was_streaming = False
                try:
                    observed = self._planner_readiness() or {}
                    planner_was_streaming = bool(observed.get("streaming")
                                                 and observed.get("latest_message_is_assistant"))
                except Exception:
                    planner_was_streaming = False
                # Start-only tab cleanup: close this pair's stale duplicates
                # and open one fresh tab from the saved URL before baselining.
                # An unverified fresh tab aborts admission BEFORE verify and
                # baselines: capturing baselines against an unverified tab
                # could watermark the wrong conversation, and parking there
                # left the operator with a silent no-kickoff stall. The
                # operator fixes/opens the tab and retries Start.
                self._mark_start_step("planner_tab", "active")
                tab_ready = self._reset_planner_tabs(shared=shared_planner)
                if tab_ready is False:
                    observed_429 = any(
                        isinstance(row, dict) and row.get("status") == 429
                        for row in (getattr(self.adapters, "last_refresh_http", None) or []))
                    detail = ("Fresh Planner tab not verified — Start aborted before baselines"
                              + ("; Planner is load-limited (HTTP 429), wait for it to clear, then Start again"
                                 if observed_429 else
                                 "; open the Planner conversation tab, then Start again"))
                    self._mark_start_step("planner_tab", "failed", detail)
                    self._mark_start_step("kickoff", "skipped",
                                          "Skipped — Start aborted at Planner tab step")
                    raise RuntimeError(detail)
                self._mark_start_step("planner_tab", "done")
                self._mark_start_step("verify", "active")
                with self._browser_op("start-verify"):
                    if self._planner_is_opencode():
                        self.adapters.verify_sessions(self.planner_session, self.worker_session)
                    else:
                        self.adapters.verify(self.planner_url, self.worker_session)
                self._mark_start_step("verify", "done")
                self._mark_start_step("baselines", "active")
                with self._browser_op("start-baseline"):
                    planner = self._read_planner_message()
                worker_state = self.adapters.worker_state(self.worker_session)
                worker_busy = bool(worker_state.get("busy"))
                planner_active = bool(planner and planner.get("role") == "assistant"
                                      and not planner.get("completed")) or planner_was_streaming
                if worker_busy and planner_active:
                    raise RuntimeError("Planner and Worker are both active; refusing to guess turn order")
                preflight_rows = list(self.state.get("activity", [])) if heal else []
                self.state = _empty_state(self.planner_url, self.worker_session)
                self._restore_queued_operator_messages()
                self.master_approved_stop = False
                self.master_stop_authorized = False
                self.manual_stop_requested = False
                self.pause_requested = False
                self.worker_wait_started_at = None
                self.worker_progress_marker = None
                self.worker_recovery_attempted = False
                self.worker_connection_retry_at = None
                self.worker_connection_stage = 0
                # Preserve dispatched payload hashes across restarts so a stale
                # Planner prompt cannot be replayed even after stop+start.
                journal = self._read_pair_journal()
                self.dispatched_planner_payloads = set(journal.get("dispatched_raw_hashes") or [])
                recovery = journal.get("prompt_recovery") or {}
                self.state["prompt_recovery_attempted"] = bool(recovery.get("attempted"))
                self.state["prompt_recovery_exhausted"] = bool(recovery.get("exhausted"))
                self.state["prompt_recovery_source_id"] = recovery.get("source_id")
                self._restore_total_cycle_count()
                self.planner_recovery_attempts = 0
                self.planner_recovery_requests = set()
                self._kickoff_pending = False
                if preflight_rows:
                    self.state.setdefault("activity", []).extend(preflight_rows)
                latest_worker = worker_state.get("latest_completed")
                kickoff_skip_reason = None
                restored_continuity = bool(restore and self._restore_continuity(planner, worker_state))
                if restored_continuity:
                    kickoff_skip_reason = "Skipped — continuity restored"
                elif worker_busy:
                    # Continue an already-running Worker turn after its completion.
                    self.state["expected_speaker"] = "worker"
                    self.state["phase"] = "waiting_for_worker"
                    self.state["last_planner_id"] = planner.get("id") if planner else None
                    self.state["last_worker_id"] = latest_worker.get("id") if latest_worker else None
                    self.state["worker_response_baseline_id"] = latest_worker.get("id") if latest_worker else None
                    kickoff_skip_reason = "Skipped — continuing busy Worker turn"
                elif planner_active:
                    # The latest Planner assistant turn is still generating. Use
                    # the preceding turn as watermark so this one is consumed once complete.
                    latest_id = planner.get("id")
                    turns = planner.get("all_turns") or []
                    previous = next((turn.get("id") for turn in reversed(turns)
                                     if turn.get("id") and turn.get("id") != latest_id), None)
                    self.state["last_planner_id"] = previous
                    self.state["last_worker_id"] = latest_worker.get("id") if latest_worker else None
                    self.state["expected_speaker"] = "planner"
                    self.state["phase"] = "waiting_for_planner_completion"
                    self.state["planner_wait_deadline"] = time.time() + self.planner_wait_timeout
                    kickoff_skip_reason = "Skipped — Planner reply still in flight"
                else:
                    # Idle/ambiguous non-active snapshots: park without a timer
                    # (no expectation exists yet) and kick off a fresh automation
                    # session with one explicit prompt to the Planner. A completed
                    # assistant reply WITHOUT a prompt is treated as pending work —
                    # the same missing-prompt path as a fresh reply — not as a
                    # consumed watermark, or the engine would sit idle forever.
                    planner_turns = planner.get("all_turns") or [] if planner else []
                    latest_id = planner.get("id") if planner else None
                    has_prompt = bool(self._planner_prompt_blocks(planner)) if planner else False
                    # consume_existing_prompt: the caller already sent the
                    # kickstart into this (new) conversation, so its first
                    # completed reply is pending work to dispatch, not a
                    # preexisting watermark to baseline away.
                    if planner and planner.get("role") == "assistant" and planner.get("completed") and (not has_prompt or consume_existing_prompt):
                        previous = next((turn.get("id") for turn in reversed(planner_turns)
                                         if turn.get("id") and turn.get("id") != latest_id), None)
                        self.state["last_planner_id"] = previous
                    else:
                        self.state["last_planner_id"] = latest_id
                    self.state["last_worker_id"] = latest_worker.get("id") if latest_worker else None
                    self.state["phase"] = "waiting_for_planner"
                    self.state["planner_wait_deadline"] = None
                    self._kickoff_pending = bool(kickoff)
                    if not kickoff:
                        kickoff_skip_reason = "Skipped — disabled for this start"
                self._mark_start_step("baselines", "done")
                if not restored_continuity:
                    # Fresh admission establishes a new boundary: a stale
                    # resume-ordering park from a previous run must not
                    # survive it (its bounded 300s re-evaluation kept a
                    # completed Planner reply waiting indefinitely).
                    self._boundary_guard = False
                    self.resume_unavailable_reason = None
                    self.state["parked_ordering_next_check"] = None
                if kickoff_skip_reason:
                    # Never leave the kickoff step bare-pending when this
                    # start will not send one; the loop only marks the
                    # step when it actually sends or defers at send time.
                    self._mark_start_step("kickoff", "skipped", kickoff_skip_reason)
                journal["emergency_stopped"] = False
                journal["operator_intent"] = {"value": "running", "updated_at": time.time()}
                self._write_pair_journal(journal)
                self.stop_event.clear()
                self.state["run_started_at"] = time.time()
                self.state["turn_started_at"] = self.state["run_started_at"]
                self.state["resumable_phase"] = None
                self.running = True
                self._starting = False
                # Successful admission boundary: persist the verified start
                # position. A failed admission never reaches this write, so
                # prior resume evidence is preserved.
                self._persist_resume()
                self._event("start", "New session started; Planner and Worker baselines established")
                self.thread = threading.Thread(target=self._loop, name="relayx-relay", daemon=True)
                self.thread.start()
                self._mark_start_step("loop", "done",
                                      "Running — parked without kickoff"
                                      if self.state.get("planner_tab_unresolved") else "Running")
            except Exception as exc:
                for step in (getattr(self, "_start_steps", {}) or {}).values():
                    if step.get("state") == "active":
                        step.update(state="failed", detail=str(exc)[:160])
                self._starting = False
                raise

    def swap_connection(self, planner_url, worker_session, kickoff=True, heal=True,
                        consume_existing_prompt=False):
        """Replace this relay's destinations, live if it is running.

        Stopped: rebinds to the new destinations with fresh state (the
        caller rebuilds or restarts as usual). Running: the loop thread is
        stopped, in-flight state is archived as evidence and never re-sent,
        and the new destinations are admitted exactly like a Start — the
        relay stays `running` throughout, with a new run and a fresh
        per-URL cycle total. A swap to the identical destinations is a no-op.
        """
        with self.lock:
            if ((planner_url, worker_session) == (self.planner_url, self.worker_session)):
                return {"ok": True, "status": "unchanged",
                        "planner_url": self.planner_url, "worker_session": self.worker_session}
            if not self.running:
                self.planner_url, self.worker_session = planner_url, worker_session
                self.state = _empty_state(self.planner_url, self.worker_session)
                self._restore_queued_operator_messages()
                recovery = self._read_pair_journal().get("prompt_recovery") or {}
                self.state["prompt_recovery_attempted"] = bool(recovery.get("attempted"))
                self.state["prompt_recovery_exhausted"] = bool(recovery.get("exhausted"))
                self.state["prompt_recovery_source_id"] = recovery.get("source_id")
                self._restore_total_cycle_count()
                self._master_epoch += 1  # MP-02D: rebinding starts a new generation.
                return {"ok": True, "status": "swapped-idle",
                        "planner_url": self.planner_url, "worker_session": self.worker_session}
            # The loop only exits on stop_event plus manual_stop_requested (a
            # bare set merely wakes it); _admit_fresh_run resets the flag.
            self.manual_stop_requested = True
            self.stop_event.set()
            thread = self.thread
        thread.join(10)
        with self.lock:
            if thread.is_alive():
                self.manual_stop_requested = False
                self.stop_event.clear()
                self._event("error", "Connection swap refused: the relay loop did not stop; still on the old destinations", "error")
                return {"ok": False, "status": "stopping",
                        "warning": "Relay loop did not stop; still on the old destinations"}
            # Operator-authoritative like Start: archive anything in flight,
            # then admit the new destinations from a clean boundary.
            self._supersede_stale_start_blockers()
            self.planner_url, self.worker_session = planner_url, worker_session
            try:
                self._admit_fresh_run(kickoff=kickoff, heal=heal,
                                      consume_existing_prompt=consume_existing_prompt)
            except Exception as exc:
                self.running = False
                self.state["run_ended_at"] = time.time()
                self._event("error", f"Connection swap failed after rebinding ({exc}); relay is stopped, Start to recover", "error")
                self._release_runtime_lock()
                raise
            self._event("swap", "Destinations replaced live; re-baselined on the new Planner conversation and Worker session")
            self._master_epoch += 1  # MP-02D: rebinding starts a new generation.
            return {"ok": True, "status": "running",
                    "planner_url": self.planner_url, "worker_session": self.worker_session}

    def _release_runtime_lock(self):
        if self._lock_fd is not None:
            try: fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    def request_shutdown(self):
        """Phase 1: close admission and cancel queued work (never joins)."""
        with self.lock:
            first = not self._shutting_down
            self._shutting_down = True
            self.manual_stop_requested = True
            self.stop_event.set()
        return first

    def await_shutdown(self, timeout=10):
        """Phase 2: bounded join. Ownership stays with a live loop thread."""
        thread = self.thread
        if thread is not None:
            thread.join(timeout)
        with self.lock:
            alive = thread is not None and thread.is_alive()
            if alive:
                self._event(
                    "shutdown",
                    "Host shutdown timed out joining the relay loop; browser ownership "
                    "retained until the adapter operation ends", "warning")
            else:
                self._event(
                    "shutdown",
                    "Host shutdown complete; operator intent and delivery evidence preserved",
                    "info")
            return {"ok": not alive, "status": "stopping" if alive else "shutdown",
                    "pair_id": self.pair_id}

    def shutdown(self, timeout=10):
        """Non-destructive host shutdown for this engine (request + await).

        Never rewrites persisted operator intent, resume boundaries,
        watermarks, pending or uncertain deliveries, or Worker references.
        """
        self.request_shutdown()
        return self.await_shutdown(timeout)

    def stop(self, timeout=10):
        """Stop relay transport without terminating the shared OpenCode service."""
        self._reset_flow_steps("stop")
        with self.lock:
            self._mark_flow_step("intent", "active")
            intent_error = None
            try:
                self._record_operator_intent("stopped")
                self._mark_flow_step("intent", "done")
            except Exception as exc:
                intent_error = str(exc)
                self._mark_flow_step("intent", "failed", intent_error)
            if not self.running:
                self._mark_flow_step("signal", "skipped", "Not running")
                self._mark_flow_step("join", "skipped", "Not running")
                if self.state.get("phase") == "paused":
                    if self._behavior("stop_clear_paused_position", True):
                        # Stopping a paused pair must actually leave the paused
                        # position behind (phase/paused_at cleared, resume no
                        # longer offered); journal fences and evidence are
                        # untouched. Previously this branch only recorded the
                        # stopped intent, so the pair kept reporting paused
                        # (and kept its tab) until the next dashboard restart.
                        self.state["phase"] = "stopped"
                        self.state["paused_at"] = None
                        self.state["resumable_phase"] = None
                        self.pause_requested = False
                        self._event("stop", "Operator stopped paused relay; paused resume position discarded, evidence retained")
                        self._save()
                        self._persist_resume()
                        self._mark_flow_step("clear_paused", "done")
                    else:
                        self._mark_flow_step("clear_paused", "skipped", "Kept by Engine behavior")
                else:
                    self._mark_flow_step("clear_paused", "skipped", "Not paused")
                self._mark_flow_step("persist", "done",
                                     "Intent already persisted" if intent_error is None else intent_error)
                return {"ok": intent_error is None, "status": "stopped", **(
                    {"warning": f"Stop intent could not be persisted: {intent_error}"} if intent_error else {})}
            self.manual_stop_requested = True
            self.stop_event.set()
            self._mark_flow_step("signal", "done")
            thread = self.thread
        self._mark_flow_step("join", "active")
        thread.join(timeout)
        with self.lock:
            if thread.is_alive():
                self._mark_flow_step("join", "failed", "Join timed out")
                self._mark_flow_step("persist", "pending", "Join timed out")
                self._event("stop", "Stop timed out joining relay loop; an adapter operation may still be running and will fence as uncertain if interrupted", "warning")
                return {"ok": False, "status": "stopping", "warning": "Current adapter call has not returned; state is retained"}
            self._mark_flow_step("join", "done")
            self._mark_flow_step("clear_paused", "skipped", "Running stop")
            self.running = False
            self.state["run_ended_at"] = time.time()
            self._master_epoch += 1  # MP-02D: stopping ends this generation.
            self._event("stop", "Operator stopped relay transport; Worker execution was not forcibly terminated")
            self._mark_flow_step("persist", "done")
            return {"ok": intent_error is None, "status": "stopped", **(
                {"warning": f"Relay stopped, but Stop intent could not be persisted: {intent_error}"} if intent_error else {})}

    def graceful_pause(self):
        """Drain the current Worker turn and its return delivery before pausing."""
        with self.lock:
            if not self.running: return {"ok": True, "status": "stopped"}
            self.pause_requested = True
            # Keep the actual execution position separate from paused intent.
            if self.state.get("phase") not in (None, "paused"):
                self.state["resumable_phase"] = self.state.get("phase")
            self.state["pause_requested_at"] = time.time()
            self._master_epoch += 1  # MP-02D: pausing ends this generation.
            try:
                self._record_operator_intent("paused")
            except Exception as exc:
                self.stop_event.set()
                self.manual_stop_requested = True
                self._event("pause", f"Pause requested but intent could not be persisted; stopping relay conservatively: {exc}", "error")
                return {"ok": False, "status": "stopping", "warning": "Pause intent could not be persisted; relay is stopping"}
            self._event("pause", "Graceful Pause requested; finishing current turn before next dispatch")
        return {"ok": True, "status": "pausing"}

    def restore_pending_run(self):
        """Restart the loop solely to deliver a restored queued report.

        Only for a journal operation that was never submitted and never
        confirmed (see __init__ stash). This is not Start (no kickoff, no
        baseline reset of counters beyond journal restore) and not Resume
        (phase was not paused in memory). The loop's queued-report path
        submits it exactly once; receipt verification fences duplicates.
        """
        op = getattr(self, "_restored_pending", None)
        if not op or self.running:
            return False
        lock_path = self._lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.lock:
            if self.running:
                return False
            try:
                journal = self._read_pair_journal()
            except Exception:
                self._restored_pending = None
                return False
            current = journal.get("uncertain") or {}
            confirmed_ids = {
                (c.get("operation") or {}).get("operation_id")
                for c in (journal.get("confirmed_deliveries") or []) if isinstance(c, dict)}
            if (current.get("operation_id") != op.get("operation_id")
                    or current.get("direction") != "worker_to_planner"
                    or current.get("submission_attempted")
                    or current.get("operation_id") in confirmed_ids):
                self._restored_pending = None
                return False
            intent = (journal.get("operator_intent") or {}).get("value")
            if journal.get("emergency_stopped") or intent in ("paused", "stopped"):
                # Operator Pause/Stop (and Emergency Stop) is authoritative:
                # a queued report must never silently restart automation
                # after a restart. The operation stays in the journal as
                # uncertain evidence for explicit Start/Resume to handle.
                self._restored_pending = None
                return False
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(lock_fd)
                self._event("recovery", "Pending-report restore skipped; another RelayX process owns this runtime", "warning")
                return False
            self._lock_fd = lock_fd
            self.state = _empty_state(self.planner_url, self.worker_session)
            self._restore_queued_operator_messages(journal)
            recovery = journal.get("prompt_recovery") or {}
            self.state["prompt_recovery_attempted"] = bool(recovery.get("attempted"))
            self.state["prompt_recovery_exhausted"] = bool(recovery.get("exhausted"))
            self.state["prompt_recovery_source_id"] = recovery.get("source_id")
            self._restore_total_cycle_count()
            self.dispatched_planner_payloads = set(journal.get("dispatched_raw_hashes") or [])
            if journal.get("last_cycle_direction") == "planner_to_worker":
                self.state["cycle_leg"] = "planner_to_worker"
            pending = dict(op)
            pending["submission_attempted"] = False
            pending["stage"] = "waiting_for_planner_ready"
            self.state["pending"] = pending
            self.state["expected_speaker"] = "planner"
            self.state["phase"] = "waiting_for_planner_ready"
            self.state["planner_wait_deadline"] = None
            self._master_epoch += 1
            journal["emergency_stopped"] = False
            journal["operator_intent"] = {"value": "running", "updated_at": time.time()}
            self._write_pair_journal(journal)
            self.stop_event.clear()
            self.state["run_started_at"] = time.time()
            self.state["turn_started_at"] = self.state["run_started_at"]
            self.running = True
            self._restored_pending = None
            self.thread = threading.Thread(target=self._loop, name="relayx-relay", daemon=True)
            self.thread.start()
            self._event("recovery", "Restored unsubmitted queued Worker report after restart; submitting it once without resending any prior delivery")
            return True

    def resume(self, reverify=True):
        """Resume after binding both destinations and capturing a fresh safe boundary."""
        with self.lock:
            if self._shutting_down:
                return {"ok": False, "status": "shutting_down"}
            if self.running:
                return {"ok": False, "status": "already_running"}
            if self.state.get("phase") != "paused":
                return {"ok": False, "status": "not_paused"}
            pending = self.state.get("pending")
            queued_safe_pending = bool(pending and pending.get("direction") == "planner_to_worker"
                                       and self._queued_safe_pending(pending)
                                       and not self.state.get("unresolved"))
            if ((pending and not queued_safe_pending) or self.state.get("unresolved")
                    or (self._unsafe_operation() and not queued_safe_pending)):
                return {"ok": False, "status": "reconciliation_required"}
            lock_path = self._lock_path
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(self._lock_fd)
                self._lock_fd = None
                return {"ok": False, "status": "another_runner_owns_runtime"}
            original_state = dict(self.state)
            self._reset_flow_steps("resume")
            try:
                invalidate = getattr(self.adapters, "invalidate_observations", None)
                if callable(invalidate):
                    invalidate("resume")
                self._mark_flow_step("verify", "active")
                identity = {}
                if reverify:
                    with self._browser_op("resume-verify"):
                        if self._planner_is_opencode():
                            identity = self.adapters.verify_sessions(
                                self.planner_session, self.worker_session)
                        else:
                            identity = self.adapters.verify(self.planner_url, self.worker_session)
                    if self._planner_is_opencode():
                        if (identity.get("planner_session") != self.planner_session
                                or identity.get("worker_session") != self.worker_session):
                            raise RuntimeError("Resume destination identity did not match the configured pair")
                    elif (identity.get("worker_session") != self.worker_session
                            or not identity.get("planner_conversation_id")):
                        raise RuntimeError("Resume destination identity did not match the configured pair")
                    self._mark_flow_step("verify", "done")
                else:
                    self._mark_flow_step("verify", "skipped", "Skipped by Engine behavior")
                self._mark_flow_step("baseline", "active")
                with self._browser_op("resume-baseline"):
                    planner = self._read_planner_message()
                if (identity and planner and planner.get("conversation_id")
                        and planner["conversation_id"] != identity.get("planner_conversation_id")):
                    raise RuntimeError("Resume capture observed a different Planner conversation")
                worker = self.adapters.worker_state(self.worker_session)
                planner_busy = bool(planner and planner.get("role") == "assistant" and not planner.get("completed"))
                worker_busy = bool(worker.get("busy"))
                if planner_busy and worker_busy:
                    self._mark_flow_step("baseline", "failed", "Both sessions active")
                    self._event("resume", "Both sessions are active; starting-side selection and bounded capture are unsupported, so the pair remains paused", "warning")
                    self._release_runtime_lock()
                    return {"ok": False, "status": "awaiting_starting_side_selection",
                            "error": "Both sessions are active. This engine cannot safely buffer both sides; pair remains paused."}
                if queued_safe_pending:
                    # Resume continues the preserved prepared operation:
                    # refuse if the Planner's latest message is no longer
                    # the operation's source (manual catch-up territory).
                    if not planner or planner.get("id") != pending.get("source_id"):
                        self._mark_flow_step("baseline", "failed", "Prepared operation source changed")
                        self._release_runtime_lock()
                        return {"ok": False, "status": "reconciliation_required",
                                "error": "The prepared operation's Planner source is no longer the latest Planner message; reconcile manually before resuming."}
                    self.state["phase"] = "delivering_to_worker"
                    self.state["planner_wait_deadline"] = None
                elif planner_busy:
                    turns = planner.get("all_turns") or []
                    latest_id = planner.get("id")
                    previous = next((turn.get("id") for turn in reversed(turns)
                                     if turn.get("id") and turn.get("id") != latest_id), None)
                    self.state["last_planner_id"] = previous
                    self.state["expected_speaker"] = "planner"
                    self.state["phase"] = "waiting_for_planner_completion"
                    self.state["planner_wait_deadline"] = time.time() + self.planner_wait_timeout
                elif worker_busy:
                    self.state["expected_speaker"] = "worker"
                    self.state["phase"] = "waiting_for_worker"
                    self.state["planner_wait_deadline"] = None
                else:
                    self.state["phase"] = ("waiting_for_worker" if self.state.get("expected_speaker") == "worker"
                                           else "waiting_for_planner")
                    if self.state["expected_speaker"] == "planner":
                        self.state["planner_wait_deadline"] = time.time() + self.planner_wait_timeout
                self._mark_flow_step("baseline", "done")
                self._mark_flow_step("launch", "active")
                self.stop_event.clear()
                self.manual_stop_requested = False
                self.pause_requested = False
                paused_at = self.state.get("paused_at")
                if paused_at:
                    paused_for = max(0.0, time.time() - paused_at)
                    self.state["paused_seconds"] = float(self.state.get("paused_seconds") or 0.0) + paused_for
                    # Keep the current-turn timer consistent with the run timer:
                    # shift its anchor past the pause instead of counting it.
                    if self.state.get("turn_started_at"):
                        self.state["turn_started_at"] = float(self.state["turn_started_at"]) + paused_for
                self.state["paused_at"] = None
                self.state["run_ended_at"] = None
                self.state["resumable_phase"] = None
                self._record_operator_intent("running")
                # Operator Resume is an explicit new episode: clear the
                # busy-stall latch so one fresh escalation is possible.
                self._clear_worker_busy_stall_latch()
                if getattr(self, "_restored_resume", None):
                    # Manual Resume after a restart applies the same transcript
                    # ordering safeguard as automatic restoration.
                    self._boundary_guard = True
                self.running = True
                self._master_epoch += 1  # MP-02D: resuming starts a new generation.
                self._event("resume", "Operator resumed after session identity and activity checks")
                self.thread = threading.Thread(target=self._loop, name="relayx-relay", daemon=True)
                self.thread.start()
                self._mark_flow_step("launch", "done", "Running")
                return {"ok": True, "status": "running"}
            except Exception as exc:
                for step in (getattr(self, "_flow_steps", {}) or {}).values():
                    if step.get("state") == "active":
                        step.update(state="failed", detail=str(exc)[:160])
                if not self.running:
                    self.state = original_state
                self._release_runtime_lock()
                raise

    def allow_duplicate_prompt(self):
        """Operator override for one suppressed duplicate Planner prompt.

        Some repeats are harmless (the same job re-issued deliberately).
        Removing only this digest from the dispatched set/journal lets the
        next Planner turn dispatch that exact latest prompt once; every
        other duplicate protection stays in force.
        """
        with self.lock:
            digest = self.state.get("duplicate_prompt_sha256")
            source_id = self.state.get("duplicate_prompt_id")
            if (not digest or source_id != self.state.get("last_planner_id")
                    or digest not in self.dispatched_planner_payloads):
                return {"ok": False,
                        "error": "No suppressed duplicate prompt is waiting for override"}
            self.dispatched_planner_payloads.discard(digest)
            journal = self._read_pair_journal()
            hashes = set(journal.get("dispatched_raw_hashes") or [])
            hashes.discard(digest)
            journal["dispatched_raw_hashes"] = sorted(hashes)
            self._write_pair_journal(journal)
            self.state["duplicate_prompt_sha256"] = None
            self.state["duplicate_prompt_id"] = None
            self._event("duplicate",
                        "Operator overrode duplicate suppression; the suppressed prompt will be dispatched on the next Planner turn",
                        "warning")
            self._save()
        return {"ok": True, "planner_message_id": source_id,
                "message": "Duplicate override recorded; the suppressed prompt will be dispatched on the next Planner turn"}

    def send_operator_planner_message(self, text, template_id=None):
        """Durably queue one operator message for the Planner-seat endpoint.

        The message is journaled first, then held in state; the running
        loop (single writer) submits it at the next Planner boundary
        through the normal receipt-verified Planner pipeline (the loop
        itself only consumes it when nothing is pending/unresolved).
        This method never submits from the dashboard thread and never
        refuses merely because the slot is stopped/paused or a delivery
        is pending — the queue is the safe place for the text, and it
        survives restart and Stop+Start. A second message while one is
        already queued is refused so the queued text is never silently
        overwritten.
        """
        text = str(text or "").strip()
        if not text:
            raise ValueError("Planner message text is required")
        if len(text) > 4000:
            raise ValueError("Planner message is too long (4000 characters maximum)")
        with self.lock:
            if self._shutting_down:
                raise RuntimeError("Engine is shutting down")
            if self.state.get("queued_operator_planner_message"):
                raise RuntimeError(
                    "An operator Planner message is already queued; it will be sent at the next Planner boundary")
            entry = {
                "text": text,
                "template_id": str(template_id or "")[:64] or None,
                "queued_at": time.time()}
            self._persist_queued_operator_message("queued_operator_planner_message", entry)
            self.state["queued_operator_planner_message"] = entry
            self._event("extract", "Operator custom message queued for Planner")
            self._save()
        thread = getattr(self, "thread", None)
        running = bool(self.running and thread is not None and thread.is_alive())
        return {"ok": True, "queued": True, "template_id": template_id,
                "message": ("Custom message queued for Planner; the relay will send it at the next Planner boundary"
                            if running else
                            "Custom message queued for Planner; it will be sent at the next Planner boundary after this slot is started")}

    def answer_pending_worker_question(self, answers=None, option_label=None, form_id=None):
        """Answer the Worker's pending question-tool form mid-run.

        Re-reads fresh Worker state, verifies the pending form matches,
        validates the choice against the offered options (custom text is
        allowed only where the question permits it), then replies via
        the session form API so the blocked turn resumes. The relay loop
        is not interrupted: it simply observes the question clear.
        """
        if getattr(self, "worker_kind", "opencode") != "opencode":
            raise RuntimeError("Worker question answers require an OpenCode Worker endpoint")
        reply_fn = getattr(self.adapters, "reply_worker_question", None)
        if not callable(reply_fn):
            raise RuntimeError("Worker endpoint cannot answer questions")
        state = self.adapters.worker_state(self.worker_session)
        pending = state.get("pending_question") if isinstance(state, dict) else None
        if not isinstance(pending, dict):
            raise ValueError("No pending Worker question")
        expected_form = pending.get("form_id")
        if form_id and expected_form and str(form_id) != str(expected_form):
            raise ValueError("Worker question changed; refresh and retry")
        if not expected_form:
            raise RuntimeError("Pending Worker question has no form id; cannot answer safely")
        questions = pending.get("questions") or []
        if isinstance(answers, dict) and answers:
            chosen = {str(k): v for k, v in answers.items()}
        elif option_label:
            if len(questions) != 1:
                raise ValueError("Multiple Worker questions require per-question answers")
            chosen = {"q0": str(option_label)}
        else:
            raise ValueError("Choose an answer option")
        for index, question in enumerate(questions):
            key = f"q{index}"
            value = chosen.get(key)
            if value in (None, ""):
                raise ValueError(f"Missing answer for question {index + 1}")
            values = [value] if isinstance(value, str) else list(value)
            labels = {str(o.get("label")) for o in (question.get("options") or [])}
            allow_custom = question.get("custom") is not False
            for item in values:
                if labels and str(item) not in labels and not allow_custom:
                    raise ValueError(f"Answer for question {index + 1} is not one of the offered options")
            chosen[key] = values[0] if len(values) == 1 else values
        reply_fn(self.worker_session, expected_form, chosen)
        header = pending.get("header") or "Worker question"
        chosen_text = ", ".join(str(v) for v in chosen.values())
        with self.lock:
            self._event("worker", f"Operator answered Worker question ({header}): {chosen_text}")
            self._save()
        return {"ok": True, "answered": True, "form_id": expected_form,
                "answers": chosen,
                "message": f"Worker question answered: {chosen_text}"}

    def send_operator_worker_message(self, text, template_id=None):
        """Operator-to-Worker direct message (Worker flow-node Prompts menu).

        The text is always either durably queued or handed to one
        receipt-verified attempt — never refused into the air:

        - Relay running: journaled queue; the loop submits it at the
          next Worker boundary through the normal receipt-verified
          Worker pipeline.
        - Stopped/paused with nothing pending/fenced and no manual
          delivery in flight: one receipt-verified attempt on a thread
          (same discipline as manual pending-payload delivery), leaving
          the pair paused.
        - Stopped/paused while a delivery is pending/fenced (or a
          manual delivery is in flight): journaled queue; the loop
          submits it at the next Worker boundary after Start/Resume
          once the fence has cleared. Survives restart and Stop+Start.

        A second message while one is already queued is refused so the
        queued text is never silently overwritten.
        """
        text = str(text or "").strip()
        if not text:
            raise ValueError("Worker message text is required")
        if len(text) > 4000:
            raise ValueError("Worker message is too long (4000 characters maximum)")
        template_id = str(template_id or "")[:64] or None
        with self.lock:
            if self._shutting_down:
                raise RuntimeError("Engine is shutting down")
            if self.state.get("queued_operator_worker_message"):
                raise RuntimeError("An operator Worker message is already queued")
            entry = {"text": text, "template_id": template_id, "queued_at": time.time()}
            thread = getattr(self, "thread", None)
            if self.running and thread is not None and thread.is_alive():
                self._persist_queued_operator_message("queued_operator_worker_message", entry)
                self.state["queued_operator_worker_message"] = entry
                self._event("worker", "Operator custom message queued for Worker")
                self._save()
                return {"ok": True, "queued": True, "template_id": template_id,
                        "message": "Custom message queued for Worker; the relay will send it at the next Worker boundary"}
            blocked = (self.state.get("pending") or self.state.get("unresolved")
                       or self._unsafe_operation())
            delivery_thread = getattr(self, "_manual_delivery_thread", None)
            if blocked or (delivery_thread is not None and delivery_thread.is_alive()):
                self._persist_queued_operator_message("queued_operator_worker_message", entry)
                self.state["queued_operator_worker_message"] = entry
                self._event("worker", "Operator custom message queued for Worker (delivery pending; sends after Start)")
                self._save()
                return {"ok": True, "queued": True, "template_id": template_id,
                        "message": "Custom message queued for Worker; it will be sent at the next Worker boundary after this slot is started"}
        thread = threading.Thread(
            target=self._send_operator_worker_attempt, args=(text, template_id),
            daemon=True, name="relayx-operator-worker-message")
        self._manual_delivery_thread = thread
        thread.start()
        self._event("worker", "Operator custom message submitted directly to Worker")
        return {"ok": True, "queued": False, "submitted": True, "template_id": template_id,
                "message": "Custom message submitted to Worker; watch Current Activity for confirmation"}

    def _send_operator_worker_attempt(self, text, template_id):
        was_stopped = self.stop_event.is_set()
        was_manual_stop = self.manual_stop_requested
        self.stop_event.clear()
        self.manual_stop_requested = False
        operation = None
        try:
            operation = self._new_operation(
                "planner_to_worker", f"operator-{int(time.time() * 1000)}", text)
            operation["stage"] = "operator_message"
            if template_id:
                operation["operator_template_id"] = template_id
            # Pre-submit destination baseline, exactly as _worker_turn
            # captures it, so receipt matching can prove this submission.
            operation["destination_baseline_ids"] = self._stable_ids(
                self.adapters.worker_destination_messages(self.worker_session))
            self._begin_operation(operation)
            self._submit_prepared_operation(operation)
            with self.lock:
                if not self.state.get("pending") and not self.state.get("unresolved"):
                    self.state["phase"] = "paused"
                    self.state["paused_at"] = time.time()
                    self._save()
            self._persist_resume()
            self._event("delivery", "Operator Worker message delivered and confirmed")
        except Exception as exc:  # noqa: BLE001 - fence attempted submits like the loop does
            with self.lock:
                if operation and operation.get("submission_attempted"):
                    self.state["unresolved"] = {**operation, "reason": str(exc)}
                    self.state["phase"] = "unresolved"
                else:
                    self.state["phase"] = "paused"
                    self.state["paused_at"] = time.time()
                self.state["pending"] = None
                self._save()
            self._event("error", f"Operator Worker message failed: {exc}", "error")
        finally:
            if was_stopped:
                self.stop_event.set()
            self.manual_stop_requested = was_manual_stop

    def emergency_stop(self):
        with self.lock:
            self.manual_stop_requested = True
            self.emergency_stopped = True
            self.stop_event.set()
            self._master_epoch += 1  # MP-02D: emergency stop ends this generation.
            journal = self._read_pair_journal()
            journal["emergency_stopped"] = True
            self._write_pair_journal(journal)
            thread = self.thread
            self._event("emergency_stop", "Emergency Stop requested by operator; interrupting automation", "error")
            self._save()
        if thread is not None:
            try:
                thread.join(0)
            except RuntimeError:
                pass
        return {"ok": True, "status": "emergency_stopped" if not thread or not thread.is_alive() else "stopping"}

    def resume_after_emergency_stop(self):
        with self.lock:
            journal = self._read_pair_journal()
            if not journal.get("emergency_stopped"):
                return {"ok": False, "status": "not_emergency_stopped"}
            if self.running or self._unsafe_operation():
                return {"ok": False, "status": "reconciliation_required"}
            with self._browser_op("resume-verify"):
                self.adapters.verify(self.planner_url, self.worker_session)
            with self._browser_op("resume-baseline"):
                self.adapters.planner_latest(self.planner_url)
            self.adapters.worker_state(self.worker_session)
            journal["emergency_stopped"] = False
            self._write_pair_journal(journal)
            self.emergency_stopped = False
            self._event("resume", "Emergency Stop released after destination identity checks; Start remains explicit", "warning")
            self._save()
        return {"ok": True, "status": "stopped"}

    def _loop(self):
        try:
            while True:
                if self.stop_event.is_set() and (self.manual_stop_requested or not self.master_worker_session or self.master_approved_stop):
                    break
                try:
                    self._monitor_tick()
                except Exception:
                    pass
                if self.pause_requested and ((not self.state.get("pending") and (
                        self.state.get("expected_speaker") == "planner"
                        or self.state.get("unresolved")))
                        or self._queued_safe_pending()):
                    # At a fence the loop is only parked in the unresolved
                    # wait (no adapter operation in flight, pending None):
                    # pausing there is a safe boundary — the fence stays
                    # journaled for explicit Deliver/Resume, and intent was
                    # already recorded as paused by graceful_pause.
                    break
                try:
                    unsafe = self._unsafe_operation()
                    queued = self.state.get("pending")
                    queued_safe = bool(unsafe and queued
                                     and unsafe.get("operation_id") == queued.get("operation_id")
                                     and self._queued_safe_pending(queued))
                    if self.state.get("unresolved") or (unsafe and not queued_safe):
                        if self.state.get("phase") != "unresolved":
                            self.state["phase"] = "unresolved"
                            self._event("error", "Delivery fenced pending destination reconciliation", "error")
                        self.stop_event.wait(self.interval)
                        continue
                    if self._queued_report_recovery_due(queued):
                        self._trigger_planner_recovery(reason="queued_report_deadline")
                        self.stop_event.wait(self.interval)
                        continue
                    if self._kickoff_pending:
                        self._kickoff_pending = False
                        if not self._defer_kickoff_for_busy_worker():
                            self._send_startup_kickoff()
                    queued_worker = self.state.get("queued_operator_worker_message")
                    if (queued_worker and not self.state.get("pending")
                            and not self.state.get("unresolved")
                            and self.state.get("expected_speaker") == "worker"):
                        operation = self._new_operation(
                            "planner_to_worker",
                            f"operator-{int(time.time() * 1000)}",
                            queued_worker.get("text") or "")
                        operation["stage"] = "operator_message"
                        if queued_worker.get("template_id"):
                            operation["operator_template_id"] = queued_worker["template_id"]
                        self._event("worker", "Sending operator custom message to Worker")
                        self._begin_queued_operator_operation(
                            queued_worker, "queued_operator_worker_message", operation)
                        self._submit_and_confirm_worker(operation)
                    queued_custom = self.state.get("queued_operator_planner_message")
                    if (queued_custom and not self.state.get("pending")
                            and not self.state.get("unresolved")
                            and self.state.get("expected_speaker") == "planner"):
                        operation = self._new_operation(
                            "terminalbot_to_planner",
                            f"operator-{int(time.time() * 1000)}",
                            queued_custom.get("text") or "")
                        operation["stage"] = "operator_message"
                        if queued_custom.get("template_id"):
                            operation["operator_template_id"] = queued_custom["template_id"]
                        self._event("extract", "Sending operator custom message to Planner")
                        self._begin_queued_operator_operation(
                            queued_custom, "queued_operator_planner_message", operation)
                        self._submit_and_confirm_planner(operation)
                    elif self.state["expected_speaker"] == "planner": self._planner_turn()
                    else: self._worker_turn()
                except Exception as exc:
                    resolved = False
                    operation = self.state.get("pending")
                    busy_stall_handled = False
                    if (isinstance(exc, WorkerBusyNoProgress) and operation
                            and self._is_original_prepared_planner_operation(operation)):
                        busy_stall_handled = self._handle_worker_busy_stall(operation, exc)
                        resolved = busy_stall_handled
                    queued_planner_delivery = (operation
                                               and operation.get("direction") == "worker_to_planner"
                                               and not operation.get("submission_attempted"))
                    manual_stop_during_operation = self.stop_event.is_set() and self.manual_stop_requested
                    if not busy_stall_handled and self.master_worker_session and not queued_planner_delivery and not manual_stop_during_operation:
                        with self.lock:
                            self._event("master", f"Escalating issue to Recovery Agent: {exc}")
                            self.state["phase"] = "master_worker_resolving"
                            self._save()
                        result = self._delegate_to_master(str(exc), source="issue-escalation")
                        if self._master_decision(result) == "RESOLVED" and not operation:
                            try:
                                with self._browser_op("verify"):
                                    self.adapters.verify(self.planner_url, self.worker_session)
                            except Exception as verify_error:
                                self._event("master", f"Master response did not restore verified connections: {verify_error}", "error")
                            else:
                                resolved = True
                        if resolved:
                            with self.lock:
                                self.state["unresolved"] = None
                                self.state["pending"] = None
                                self.master_issues.append({"time": time.time(), "issue": str(exc), "resolution": "resolved"})
                                self._event("master", "Recovery Agent reported issue resolved; resuming")
                                self._save()
                    if not resolved:
                        with self.lock:
                            operation = self.state.get("pending")
                            if operation and operation.get("submission_attempted"):
                                self.state["unresolved"] = {**operation, "reason": str(exc)}
                                self.state["pending"] = None
                                self.state["phase"] = "unresolved"
                                self._event("error", str(exc), "error")
                            elif operation and operation.get("direction") == "worker_to_planner":
                                operation["stage"] = "planner_ready_timeout" if isinstance(exc, PlannerReadinessTimeout) else "planner_readiness_error"
                                self.state["phase"] = operation["stage"]
                                self._event("timeout" if isinstance(exc, PlannerReadinessTimeout) else "error",
                                            f"Worker → Planner report remains queued; delivery was not attempted: {exc}",
                                            "warning" if isinstance(exc, PlannerReadinessTimeout) else "error")
                            else:
                                if operation:
                                    self.state["unresolved"] = {**operation, "reason": str(exc)}
                                    self.state["pending"] = None
                                    self.state["phase"] = "unresolved"
                                self._event("error", str(exc), "error")
                    if queued_planner_delivery and not self.state.get("unresolved"):
                        with self.lock:
                            operation["stage"] = "waiting_for_planner_ready"
                            self.state["phase"] = "planner_recovery_wait"
                            self.state["planner_wait_deadline"] = time.time() + self.planner_wait_timeout
                            self._event("recovery", "Queued Worker report preserved; retrying Planner recovery locally", "warning")
                            self._save()
                    elif manual_stop_during_operation and not busy_stall_handled:
                        with self.lock:
                            operation = self.state.get("pending")
                            if operation:
                                self.state["unresolved"] = {**operation, "reason": str(exc)}
                                self.state["pending"] = None
                                self.state["phase"] = "unresolved"
                            self._event("stop", "Manual stop held automation; unresolved delivery was preserved", "warning")
                            self._save()
                if self.state.get("phase") == "planner_timeout":
                    if self._behavior("planner_local_recovery", True) and (
                            self.master_worker_session or getattr(self.adapters, "refresh_planner", None)):
                        self._trigger_planner_recovery(reason="planner_response_timeout")
                wake = getattr(self, "_wake_event", None)
                if wake is None:
                    self.stop_event.wait(self._idle_interval())
                else:
                    wake_deadline = time.monotonic() + self._idle_interval()
                    while not self.stop_event.is_set() and not wake.is_set():
                        remaining = wake_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        wake.wait(min(remaining, 0.5))
                    wake.clear()
        finally:
            with self.lock:
                if (self.pause_requested and not self.state.get("pending")
                        and self.state.get("unresolved")):
                    # Paused at a fence: land in a genuine paused phase so
                    # status/UI offer Resume (revive), but do NOT persist a
                    # resume record over the unresolved operation — the
                    # deliver step persists resume only after confirmation.
                    if self.state.get("phase") not in (None, "paused"):
                        self.state.setdefault("resumable_phase", self.state.get("phase"))
                    self.state["phase"] = "paused"
                    self.state["paused_at"] = time.time()
                    self.state["pause_completed_at"] = self.state["paused_at"]
                    self._save()
                if self.pause_requested and self._queued_safe_pending():
                    # Paused with a provably-unsubmitted queued operation:
                    # land paused with the pending op preserved (its resume
                    # record already references it via _record_attempt).
                    if self.state.get("phase") not in (None, "paused"):
                        self.state.setdefault("resumable_phase", self.state.get("phase"))
                    self.state["phase"] = "paused"
                    self.state["paused_at"] = time.time()
                    self.state["pause_completed_at"] = self.state["paused_at"]
                    self._save()
                    self._persist_resume()
                if ((self.stop_event.is_set() or self.pause_requested) and not self.state.get("pending")
                        and not self.state.get("unresolved") and self.state.get("phase") not in
                        ("planner_timeout", "worker_prompt_unavailable")):
                    if self.pause_requested:
                        if self.state.get("phase") not in (None, "paused"):
                            self.state.setdefault("resumable_phase", self.state.get("phase"))
                        self.state["phase"] = "paused"
                        self.state["paused_at"] = time.time()
                        self.state["pause_completed_at"] = self.state["paused_at"]
                    else:
                        self.state["phase"] = "stopped"
                        self.state["run_ended_at"] = time.time()
                    self._save()
                    # Meaningful boundary: persist intent + position together.
                    self._persist_resume()
                self.running = False
                self._release_runtime_lock()

    # Confirmed 429 cooldown schedule (Owner): 60 -> 120 -> 300 -> 600 max.
    # A longer provider window (Retry-After or the adapter's observed
    # load-limit guard) always wins over the next schedule step.
    PLANNER_COOLDOWN_STEPS = (60.0, 120.0, 300.0, 600.0)
    #: Browser-failure retry backoff (does not hold queue ownership).
    BROWSER_FAILURE_BACKOFF = (15.0, 30.0, 60.0)

    def _next_planner_backoff(self, advance=True, retry_after=None, seat="planner"):
        current = float(self._backoff_get("planner_backoff_seconds", seat) or 0.0)
        if not advance and current > 0:
            return current
        step = next((value for value in self.PLANNER_COOLDOWN_STEPS if value > current),
                    self.PLANNER_COOLDOWN_STEPS[-1])
        if retry_after is not None:
            try:
                step = max(step, float(retry_after))
            except (TypeError, ValueError):
                pass
        return step

    @staticmethod
    def _timeout_is_rate_limited(detail):
        """True only for explicit 429/rate-limit evidence in timeout output.

        A bare number 429 anywhere in the text is not evidence; require an
        HTTP-status context or an explicit rate-limit phrase.
        """
        text = str(detail or "")
        return bool(re.search(
            r"HTTP\s*429|status(?:\s+of)?\s*429|\b429\s+too\s+many\s+requests|"
            r"too\s+many\s+requests|rate[ -]limit(?:ed|ing)?|temporary\s+limit",
            text, re.I))

    def _backoff_view(self, seat="planner"):
        """Per-endpoint backoff record.

        The Planner keeps the historical flat keys for compatibility; every
        other endpoint gets an independent nested record, so one
        conversation's cooldown can never mark another unavailable.
        """
        if seat == "planner":
            return self.state
        return self.state.setdefault("endpoint_backoff", {}).setdefault(seat, {})

    def _backoff_get(self, key, seat="planner", default=None):
        return self._backoff_view(seat).get(key, default)

    def _backoff_set(self, key, value, seat="planner"):
        self._backoff_view(seat)[key] = value

    def _planner_cooldown_remaining(self, seat="planner", url=None):
        """Seconds left in this endpoint's cooldown (0 when inactive).

        Conversation-scoped: the endpoint's own backoff record is combined
        with the shared circuit breaker keyed by its canonical conversation.
        """
        remaining = 0.0
        if self._backoff_get("planner_backoff", seat):
            remaining = max(0.0, (self._backoff_get("planner_wait_deadline", seat) or 0) - time.time())
        breaker = getattr(self.adapters, "conversation_cooldown", None)
        if callable(breaker):
            try:
                shared = breaker(url or self.planner_url) or {}
            except Exception:
                shared = {}
            remaining = max(remaining, float(shared.get("remaining_seconds") or 0.0))
        return remaining

    def _planner_cooldown_active(self, seat="planner", url=None):
        return (bool(self._backoff_get("planner_backoff", seat))
                or self._planner_cooldown_remaining(seat, url) > 0)

    def _planner_cooldown_snapshot(self, seat="planner", url=None):
        """Operator-facing cooldown reason, remaining time, and attempt count."""
        active = bool(self._backoff_get("planner_backoff", seat))
        return {
            "active": active,
            "reason": self._backoff_get("planner_backoff_evidence", seat) if active else None,
            "remaining_seconds": int(self._planner_cooldown_remaining(seat, url)) if active else None,
            "step_seconds": self._backoff_get("planner_backoff_seconds", seat) if active else None,
            "attempt": int(self._backoff_get("planner_backoff_attempt", seat) or 0) if active else 0,
            "recovery_attempted": bool(self._backoff_get("planner_backoff_recovery_done", seat)) if active else False,
        }

    def _note_planner_backoff(self, detail=None, advance=True, retry_after=None,
                              evidence="inferred", seat="planner", url=None):
        """Cooldown THIS conversation only; never refresh, reopen, retry, or prompt.

        Endpoint-scoped by construction: each seat has its own backoff record
        and the shared breaker is keyed by that endpoint's conversation.
        Other slots keep their cadence and the shared browser queue is left
        unchanged; a cooled-down conversation holds no queue ownership while
        it waits. At expiry exactly one controlled reload plus health
        verification runs (see _planner_turn), then the next step applies.

        ``evidence`` labels what was actually observed: ``confirmed-429``
        (browser-reported HTTP status), ``load-limit`` (ChatGPT's own limit
        banner), or ``inferred`` (stderr/rate-limit text only).
        """
        with self.lock:
            backoff = self._next_planner_backoff(advance=advance, retry_after=retry_after, seat=seat)
            self._backoff_set("planner_backoff", True, seat)
            self._backoff_set("planner_backoff_seconds", backoff, seat)
            self._backoff_set("planner_backoff_evidence", evidence, seat)
            self._backoff_set("planner_backoff_attempt",
                              int(self._backoff_get("planner_backoff_attempt", seat) or 0) + 1, seat)
            self._backoff_set("planner_backoff_recovery_done", False, seat)
            if seat == "planner":
                self.state["phase"] = "waiting_for_planner"
            self._backoff_set("planner_wait_deadline", time.time() + backoff, seat)
            self._save()
        label = {"confirmed-429": "Planner HTTP 429 confirmed",
                 "load-limit": "Planner load limit reported",
                 "inferred": "Planner rate limit inferred"}.get(evidence, "Planner conversation")
        breaker = getattr(self.adapters, "note_conversation_cooldown", None)
        if callable(breaker):
            try:
                breaker(url or self.planner_url, backoff, evidence)
            except Exception:
                pass
        message = (f"{label}; cooling down {int(backoff)}s "
                   "(no refresh, reopen, retry, or Planner prompt)")
        if detail:
            message += f" | {str(detail).strip()[-300:]}"
        self._event("wait", message, "warning")
        return backoff

    def _hold_planner_backoff(self, seat="planner", url=None):
        """Recovery entered while backed off: re-park instead of acting."""
        remaining = self._planner_cooldown_remaining(seat, url)
        deadline = self._backoff_get("planner_wait_deadline", seat) or 0
        if remaining <= 0:
            self._note_planner_backoff(advance=True, seat=seat, url=url)
            return
        with self.lock:
            if seat == "planner":
                self.state["phase"] = "waiting_for_planner"
            if not self._backoff_get("planner_backoff", seat) or time.time() >= deadline:
                # Shared-only or expired local state: mirror the remaining
                # window so the park is bounded.
                self._backoff_set("planner_backoff", True, seat)
                self._backoff_set("planner_wait_deadline", time.time() + remaining, seat)
            self._save()

    def _controlled_planner_reload(self, seat="planner", url=None):
        """Exactly one queued reload at cooldown expiry, then health check.

        Extraction alone against an unchanged broken page proves nothing, so
        the expiry attempt reloads the saved conversation once through the
        shared browser queue. A 429 observed *during that reload* (passive
        response/console observation) re-arms the cooldown with confirmed
        evidence and any Retry-After; the caller then skips extraction.
        Failure is reported, never retried here; otherwise the following
        extraction is the health verification.

        Returns True when the reload re-armed the cooldown.
        """
        if self._backoff_get("planner_backoff_recovery_done", seat):
            return False
        self._backoff_set("planner_backoff_recovery_done", True, seat)
        refresh = getattr(self.adapters, "refresh_planner", None)
        if not callable(refresh):
            return False
        try:
            with self._browser_op("refresh"):
                refresh(url or self.planner_url)
        except BrowserOperationCancelled:
            raise
        except Exception as exc:
            self._event("wait", f"Controlled Planner reload at cooldown expiry failed ({exc}); verifying health without retry", "warning")
            return False
        observed = getattr(self.adapters, "last_refresh_http", None) or []
        observed_429 = [row for row in observed if isinstance(row, dict) and row.get("status") == 429]
        if observed_429:
            retry_after = _retry_after_seconds(next(
                (row.get("retry_after") for row in observed_429 if row.get("retry_after")), None))
            self._event("reload", "Controlled Planner reload observed HTTP 429", "warning")
            self._note_planner_backoff(detail="controlled reload observed HTTP 429",
                                       evidence="confirmed-429", retry_after=retry_after,
                                       seat=seat, url=url)
            return True
        self._event("reload", "Controlled Planner reload at cooldown expiry")
        return False

    def _cooldown_step(self, seat="planner", url=None):
        """One stop-responsive cooldown step for a thread that is waiting.

        Returns "waiting" (still cooling), "limited" (the controlled reload
        observed another 429 and re-armed the cooldown), "recovered" (the one
        controlled reload ran, or no cooldown is active), or "stopped".
        """
        if not self._planner_cooldown_active(seat, url):
            return "recovered"
        remaining = self._planner_cooldown_remaining(seat, url)
        if remaining > 0:
            if self.stop_event.wait(min(remaining, 5.0)):
                return "stopped"
            return "waiting"
        try:
            return "limited" if self._controlled_planner_reload(seat, url) else "recovered"
        except BrowserOperationCancelled:
            return "stopped"

    def _browser_failure_delay(self):
        step = min(self._browser_failure_step, len(self.BROWSER_FAILURE_BACKOFF) - 1)
        return self.BROWSER_FAILURE_BACKOFF[step]

    def _note_browser_failure(self, detail=None):
        """Bounded retry backoff after a browser failure (no queue ownership)."""
        delay = self._browser_failure_delay()
        self._browser_failure_step = min(self._browser_failure_step + 1,
                                         len(self.BROWSER_FAILURE_BACKOFF))
        with self.lock:
            self.state["browser_failure_backoff"] = delay
            self.state["planner_wait_deadline"] = time.time() + delay
            self.state["phase"] = "waiting_for_planner"
            self._save()
        message = (f"Planner browser operation failed; retry backoff {int(delay)}s "
                   "(no refresh, resubmit, or queue ownership during the wait)")
        if detail:
            message += f" | {str(detail).strip()[-200:]}"
        self._event("wait", message, "warning")

    def _reset_browser_failure(self):
        self._browser_failure_step = 0
        self.state["browser_failure_backoff"] = None

    def _queued_report_recovery_due(self, operation):
        """True when local Planner recovery may retry a queued Worker report.

        A parked tab (unresolved extraction) or a load-limit backoff is
        already waiting on a bounded, lightweight check: retrying recovery
        every loop would hammer the Planner and re-arm the tab park forever.
        """
        if not operation or operation.get("direction") != "worker_to_planner":
            return False
        if operation.get("submission_attempted"):
            return False
        if self.state.get("planner_tab_unresolved") or self._planner_cooldown_active():
            return False
        deadline = self.state.get("planner_wait_deadline")
        return deadline is None or time.time() >= deadline

    def _apply_restored_resume(self):
        """Restore validated resume evidence into state before any decision.

        Paused intent becomes a genuinely resumable paused slot (Resume is
        offered). Stopped intent stays stopped. Running intent is applied
        only during admission, under auto-resume policy.

        A worker_busy_stall_episode latch that records a non-RESOLVED decision
        takes absolute precedence on restart: the operation must NOT auto-resume
        or submit — it remains parked for explicit operator intervention. This
        survives crashes because the latch is journaled before delegation and
        persists across restart, and the decision may be "pending", "UNRESOLVED",
        "STOP_AUTOMATION", or any final non-RESOLVED outcome.
        """
        record = getattr(self, "_restored_resume", None)
        if not record:
            return
        # --- NEW: non-RESOLVED stall-latch override ---
        # If a worker_busy_stall_episode was escalated with a decision that
        # is not RESOLVED (i.e. "pending", "UNRESOLVED", "STOP_AUTOMATION", or
        # any other final non-RESOLVED outcome), the operation was parked for
        # operator intervention. On restart we must NOT auto-resume or submit;
        # the operator must explicitly decide. The latch decision is read from
        # the journal and checked before the resume record's intent. The latch
        # is preserved across restart; explicit operator Resume is the action
        # that clears it. Operator intent is also set to "paused" in the journal
        # so the auto-resume path cannot override the park decision.
        try:
            journal = self._read_pair_journal()
        except Exception:
            journal = {}
        latch = journal.get("worker_busy_stall_episode") or {}
        latch_decision = latch.get("decision")
        if latch_decision is not None and latch_decision != "RESOLVED":
            # Stronger stop/emergency intent wins: fall through to the
            # existing intent handling below with the latch retained and
            # no intent write (never overwrite stopped/emergency state).
            stronger_stop = bool(journal.get("emergency_stopped")) or record.get("intent") == "stopped"
            if not stronger_stop:
                # Persist operator intent as "paused" so the dashboard
                # auto-resume path (which reads operator_intent from the
                # journal) also blocks continuation until the operator
                # explicitly Resumes. The latch itself is preserved across
                # restart and cleared only by successful Resume.
                journal["operator_intent"] = {"value": "paused", "updated_at": time.time()}
                self._write_pair_journal(journal)
                # Admission reads the in-memory resume record loaded at
                # init; align it so _restore_continuity cannot auto-resume
                # this episode from the stale "running" intent.
                if self._restored_resume is not None:
                    self._restored_resume["intent"] = "paused"
                self.state["phase"] = "paused"
                self.state["resumable_phase"] = record.get("resumable_phase")
                self.state["expected_speaker"] = record.get("expected_speaker") or "planner"
                self.state["last_planner_id"] = record.get("last_planner_id")
                self.state["last_worker_id"] = record.get("last_worker_id")
                live_uncertain = journal.get("uncertain") or {}
                if (live_uncertain.get("operation_id") == latch.get("operation_id")
                        and self._is_original_prepared_planner_operation(live_uncertain)):
                    self.state["pending"] = dict(live_uncertain)
                else:
                    self.state["pending"] = None
                self._event("master", f"Restart: non-RESOLVED worker busy-stall "
                                    f"latch (decision={latch_decision}) takes precedence; "
                                    f"phase set to paused, latch preserved for operator intervention")
                return
        # --- end new block ---
        intent = record.get("intent")
        cycle = record.get("cycle") or {}
        # Preserve last-known turn identity for display and any later
        # Resume even when admission stays parked/stopped: seeding
        # counters here never starts the loop by itself.
        if not self.state.get("cycle_count") and cycle.get("cycle_count"):
            self.state["cycle_count"] = cycle.get("cycle_count")
        if not self.state.get("turn_count") and cycle.get("turn_count"):
            self.state["turn_count"] = cycle.get("turn_count")
        if not self.state.get("total_cycle_count") and cycle.get("total_cycle_count"):
            self.state["total_cycle_count"] = cycle.get("total_cycle_count")
        if not self.state.get("resumable_phase") and record.get("resumable_phase"):
            self.state["resumable_phase"] = record.get("resumable_phase")
        if not self.state.get("cycle_leg") and cycle.get("cycle_leg"):
            self.state["cycle_leg"] = cycle.get("cycle_leg")
        if intent == "paused":
            try:
                journal = self._read_pair_journal()
            except Exception:
                journal = {}
            uncertain_ref = record.get("uncertain_ref") or {}
            live_uncertain = journal.get("uncertain") or {}
            if (uncertain_ref.get("operation_id")
                    and live_uncertain.get("operation_id") != uncertain_ref.get("operation_id")):
                self.resume_unavailable_reason = (
                    "paused resume evidence conflicts with the delivery journal")
                self.state["phase"] = "stopped"
                return
            awaiting_ref = record.get("awaiting_worker_ref") or {}
            live_awaiting = journal.get("awaiting_worker") or {}
            if (awaiting_ref.get("source_id")
                    and live_awaiting.get("source_id") != awaiting_ref.get("source_id")):
                self.resume_unavailable_reason = (
                    "paused resume evidence conflicts with the Worker journal")
                self.state["phase"] = "stopped"
                return
            self.state.update({
                "phase": "paused",
                "resumable_phase": record.get("resumable_phase"),
                "paused_at": record.get("paused_at") or time.time(),
                "paused_seconds": record.get("paused_seconds") or 0.0,
                "expected_speaker": record.get("expected_speaker") or "planner",
                "last_planner_id": record.get("last_planner_id"),
                "last_worker_id": record.get("last_worker_id"),
                "cycle_count": cycle.get("cycle_count") or 0,
                "total_cycle_count": cycle.get("total_cycle_count") or 0,
                "turn_count": cycle.get("turn_count") or 0,
                "cycle_leg": cycle.get("cycle_leg"),
                "awaiting_planner_response": bool(record.get("awaiting_planner_response")),
                "receipt_ambiguous": record.get("receipt_ambiguous"),
            })
            pending_ref = record.get("pending_ref") or {}
            if (self._is_original_prepared_planner_operation(live_uncertain)
                    and live_uncertain.get("operation_id")
                    and live_uncertain.get("operation_id") == uncertain_ref.get("operation_id")
                    and live_uncertain.get("operation_id") == pending_ref.get("operation_id")):
                # Reconstruct the preserved prepared operation so the
                # queued-safe Resume path can continue it exactly once.
                # Stopped intent (below) deliberately does not reconstruct.
                self.state["pending"] = dict(live_uncertain)
        elif intent == "stopped":
            self.state["phase"] = "stopped"

    def _park_resume(self, reason):
        """Park automatic continuation with an actionable reason.

        Never dispatches, kickoffs or resubmits; the operator must inspect and
        decide (Start fresh remains explicitly authorized).
        """
        with self.lock:
            self.resume_unavailable_reason = reason
            self._boundary_guard = True
            self.state["phase"] = "waiting_for_planner"
            self.state["planner_wait_deadline"] = None
            self._save()
        self._event("wait", f"Automatic continuation unavailable: {reason}", "warning")
        try:
            self._record_recovery_request(
                "Automatic continuation after restart is unavailable: " + reason +
                ". Inspect the Planner and choose Start fresh or reconciliation; "
                "nothing was resent.",
                source="resume-unavailable",
                dedup_key=f"resume-unavailable:{self.planner_url}:{reason[:80]}")
        except Exception:
            pass

    def _planner_ordering(self, msg):
        """Chronological relation of a candidate to the saved boundary.

        Returns newer / same / older / unknown. A different message ID alone
        never establishes newer: the authoritative rendered transcript must
        contain both identities in order.
        """
        boundary = self.state.get("last_planner_id")
        current = (msg or {}).get("id")
        if not boundary or not current:
            return "unknown"
        ids = [turn.get("id") for turn in (msg.get("all_turns") or [])
               if isinstance(turn, dict) and turn.get("id")]
        if current not in ids:
            ids.append(current)
        if boundary not in ids:
            return "unknown"
        delta = ids.index(current) - ids.index(boundary)
        return "newer" if delta > 0 else "same" if delta == 0 else "older"

    def _restore_continuity(self, planner, worker_state):
        """Restore a durable boundary for non-kickoff admission.

        Returns True when the decision is made here (continue, adopt or park);
        False only when existing pending-restore rules must handle the work.
        Explicit Start (kickoff=True) never reaches this.
        """
        record = getattr(self, "_restored_resume", None)
        journal = self._read_pair_journal()
        latest_worker = worker_state.get("latest_completed") or {}
        if record:
            if record.get("intent") != "running":
                return False
            uncertain_ref = record.get("uncertain_ref") or {}
            if uncertain_ref.get("operation_id"):
                live = journal.get("uncertain") or {}
                if live.get("operation_id") != uncertain_ref.get("operation_id"):
                    self._park_resume("resume evidence conflicts with the delivery journal")
                    return True
                if (self._is_original_prepared_planner_operation(live)
                        and planner and planner.get("role") == "assistant"
                        and planner.get("completed")
                        and planner.get("id") == live.get("source_id")):
                    # Prepared-but-unsubmitted Planner prompt: reconstruct
                    # the pending operation so the loop reuses its identity
                    # and delivers it exactly once (Job A). Attempted or
                    # ambiguous operations never reach this branch.
                    cycle = record.get("cycle") or {}
                    self.state["pending"] = dict(live)
                    self.state["expected_speaker"] = "planner"
                    self.state["phase"] = "delivering_to_worker"
                    self.state["last_planner_id"] = record.get("last_planner_id")
                    self.state["last_worker_id"] = record.get("last_worker_id")
                    self.state["cycle_count"] = cycle.get("cycle_count") or 0
                    self.state["turn_count"] = cycle.get("turn_count") or 0
                    self.state["cycle_leg"] = cycle.get("cycle_leg")
                    self.state["awaiting_planner_response"] = bool(record.get("awaiting_planner_response"))
                    self.state["receipt_ambiguous"] = record.get("receipt_ambiguous")
                    self.state["planner_wait_deadline"] = None
                    self._boundary_guard = True
                    return True
                self._park_resume("an attempted delivery is unconfirmed; reconcile it before continuing")
                return True
            pending_ref = record.get("pending_ref") or {}
            if pending_ref.get("operation_id"):
                if pending_ref.get("submission_attempted"):
                    self._park_resume("a pending delivery was attempted; reconcile it before continuing")
                    return True
                return False  # prepared-but-unattempted follows existing restore rules
            cycle = record.get("cycle") or {}
            self.state["last_planner_id"] = record.get("last_planner_id")
            self.state["last_worker_id"] = record.get("last_worker_id")
            self.state["cycle_count"] = cycle.get("cycle_count") or 0
            self.state["turn_count"] = cycle.get("turn_count") or 0
            self.state["cycle_leg"] = cycle.get("cycle_leg")
            self.state["awaiting_planner_response"] = bool(record.get("awaiting_planner_response"))
            self.state["receipt_ambiguous"] = record.get("receipt_ambiguous")
            awaiting = record.get("awaiting_worker_ref") or {}
            live_awaiting = journal.get("awaiting_worker") or {}
            if (awaiting.get("source_id")
                    and live_awaiting.get("source_id") != awaiting.get("source_id")):
                self._park_resume("awaiting Worker evidence conflicts with the journal")
                return True
            expected = record.get("expected_speaker") or "planner"
            if worker_state.get("busy") and (expected == "worker" or awaiting.get("source_id")):
                # Adopt the executing Worker turn; never redispatch it.
                self.state["expected_speaker"] = "worker"
                self.state["phase"] = "waiting_for_worker"
                self.state["worker_response_baseline_id"] = awaiting.get("worker_response_baseline_id")
                return True
            if awaiting.get("source_id") and latest_worker.get("id") \
                    and latest_worker.get("id") != awaiting.get("worker_response_baseline_id"):
                # Worker completed while offline: set the saved baseline so the
                # normal Worker turn forwards that exact report exactly once.
                self.state["expected_speaker"] = "worker"
                self.state["phase"] = "waiting_for_worker"
                self.state["last_worker_id"] = awaiting.get("worker_response_baseline_id")
                self.state["worker_response_baseline_id"] = awaiting.get("worker_response_baseline_id")
                return True
            latest = planner or {}
            if latest.get("role") == "assistant" and not latest.get("completed"):
                # Planner still generating: consume once complete.
                self.state["expected_speaker"] = "planner"
                self.state["phase"] = "waiting_for_planner_completion"
                self.state["planner_wait_deadline"] = time.time() + self.planner_wait_timeout
                self._boundary_guard = True
                return True
            self.state["expected_speaker"] = record.get("expected_speaker") or "planner"
            self.state["phase"] = "waiting_for_planner"
            self.state["planner_wait_deadline"] = None
            self._boundary_guard = True
            return True
        # Backward compatibility: derive only from authoritative journal data.
        uncertain = journal.get("uncertain") or {}
        awaiting = journal.get("awaiting_worker") or {}
        last = ((journal.get("last_confirmed") or {}).get("operation") or {})
        if uncertain.get("operation_id"):
            self._park_resume("no resume evidence and an unconfirmed delivery exists")
            return True
        if awaiting.get("source_id"):
            self.state["last_worker_id"] = awaiting.get("worker_response_baseline_id")
            self.state["worker_response_baseline_id"] = awaiting.get("worker_response_baseline_id")
            self.state["expected_speaker"] = "worker"
            self.state["phase"] = "waiting_for_worker"
            return True
        if last.get("direction") == "planner_to_worker" and last.get("source_id"):
            self.state["last_planner_id"] = last.get("source_id")
            self.state["expected_speaker"] = "planner"
            self.state["phase"] = "waiting_for_planner"
            self.state["planner_wait_deadline"] = None
            self._boundary_guard = True
            return True
        self._park_resume("no durable resume evidence for this pair")
        return True

    def _read_planner_message(self):
        """Read the Planner seat through its bound agent (browser or session)."""
        if self._planner_is_opencode():
            state = self.adapters.worker_state(self.planner_session) or {}
            latest = state.get("latest_completed")
            if latest:
                return dict(latest)
            if state.get("busy"):
                return {"role": "assistant", "completed": False}
            return None
        return self._shared_read(
            "extract", lambda: self.adapters.planner_latest(self.planner_url),
            min_interval=self.interval)

    def _planner_turn(self):
        # Load-limit cooldown: do not run a full extraction every wake. The
        # deadline stays authoritative; at expiry exactly one controlled
        # reload (through the shared queue) plus one health verification run.
        if self._planner_cooldown_active():
            remaining = self._planner_cooldown_remaining()
            if remaining > 0:
                self._wait_for_planner("waiting_for_planner")
                return
            try:
                if self._controlled_planner_reload():
                    # The reload itself observed HTTP 429: cooldown re-armed,
                    # skip extraction.
                    return
            except BrowserOperationCancelled:
                return
        if (self.state.get("browser_failure_backoff")
                and (self.state.get("planner_wait_deadline") or 0) > time.time()):
            # Bounded retry backoff after a failed browser operation.
            self._wait_for_planner("waiting_for_planner")
            return
        if self.resume_unavailable_reason and self._boundary_guard:
            # Parked restoration: never dispatch from ambiguous continuity.
            # An ordering-only park is re-evaluated on a bounded cadence (see
            # below); conflict parks stay final.
            if (self.resume_unavailable_reason != PARKED_ORDERING_REASON
                    or time.time() < (self.state.get("parked_ordering_next_check") or 0)):
                self._wait_for_planner("waiting_for_planner")
                return
        # Parked tab: one lightweight, bounded probe per window instead of a
        # full extraction every tick. A usable tab falls through to normal
        # extraction in the same tick.
        if self.state.get("planner_tab_unresolved"):
            if time.time() < (self.state.get("planner_tab_next_check") or 0):
                return
            try:
                if not self._probe_parked_planner_tab():
                    return
            except BrowserOperationCancelled:
                return
        try:
            msg = self._read_planner_message()
        except subprocess.TimeoutExpired as exc:
            detail = exc.stderr or exc.output or ""
            if isinstance(detail, bytes):
                detail = detail.decode("utf8", "replace")
            # Only explicit 429/rate-limit evidence enters the cooldown, and a
            # stderr match is labeled inferred, never confirmed. A generic
            # timeout, auth failure or inaccessible conversation keeps the
            # existing recovery path so the classes stay distinguishable.
            if self._timeout_is_rate_limited(detail):
                self._note_planner_backoff(
                    detail=f"extraction timed out after {exc.timeout}s | {detail}",
                    evidence="inferred")
                return
            self._note_browser_failure(detail)
            return
        except BrowserOperationCancelled:
            return
        self._raise_on_max_length(msg)
        if (self._boundary_guard and self.resume_unavailable_reason == PARKED_ORDERING_REASON
                and not self._planner_is_opencode()):
            # Bounded re-evaluation of an ordering-only park: parking forever
            # was wrong when the transcript later makes the ordering decidable.
            if self._planner_ordering(msg) == "newer":
                self.resume_unavailable_reason = None
                self.state["parked_ordering_next_check"] = None
                self._boundary_guard = False
                self._event("recovery",
                            "Planner boundary re-established after park: latest message "
                            "follows the saved boundary")
            else:
                self.state["parked_ordering_next_check"] = time.time() + self.planner_wait_timeout
                self._save()
                self._wait_for_planner("waiting_for_planner")
                return
        if (self._boundary_guard and not self.resume_unavailable_reason
                and not self._planner_is_opencode()):
            ordering = self._planner_ordering(msg)
            if ordering == "older":
                self._wait_for_planner("waiting_for_planner")
                return
            if ordering == "unknown":
                self._park_resume(PARKED_ORDERING_REASON)
                return
            if ordering == "newer":
                self._boundary_guard = False
        if msg and (msg.get("load_limited") or msg.get("rate_limited")):
            # 429/load-limit: prompt presence cannot be judged. Park until
            # the cooldown deadline; never classify as a promptless reply and
            # never refresh/reopen/retry this conversation. Pending
            # operations/reports stay untouched.
            remaining = self._planner_cooldown_remaining()
            if remaining > 0:
                self._wait_for_planner("waiting_for_planner")
                return
            # Deadline expired: the controlled reload and this extraction were
            # the recovery attempt, and the conversation is still limited ->
            # next cooldown step.
            evidence = ("load-limit" if msg.get("load_limited")
                        else ("confirmed-429" if msg.get("rate_limited_confirmed") else "inferred"))
            self._note_planner_backoff(
                detail=("ChatGPT temporary load limit" if msg.get("load_limited")
                        else "ChatGPT rate limit"),
                evidence=evidence)
            return
        if self.state.get("planner_backoff") or self._planner_cooldown_active():
            # Verified recovery: reset the conversation cooldown.
            with self.lock:
                self.state["planner_backoff"] = False
                self.state["planner_backoff_seconds"] = 0.0
                self.state["planner_backoff_attempt"] = 0
                self.state["planner_backoff_recovery_done"] = False
                self._save()
            breaker = getattr(self.adapters, "clear_conversation_cooldown", None)
            if callable(breaker):
                try:
                    breaker(self.planner_url)
                except Exception:
                    pass
            self._event("recovery", "Planner conversation recovered; cooldown reset")
        self._reset_browser_failure()
        if msg and msg.get("role") == "assistant" and not msg.get("completed"):
            self._wait_for_planner("waiting_for_planner_completion")
            return
        if not msg or msg.get("role") != "assistant" or not msg.get("id") or not msg.get("text"):
            if self._planner_tab_issue(msg):
                self._park_planner_tab_unresolved()
                return
            self._wait_for_planner("waiting_for_planner")
            return
        self._clear_planner_tab_unresolved()
        if msg.get("id") and msg["id"] != self.state.get("last_planner_id"):
            self.state["awaiting_planner_response"] = False
        observation_sha256, observation_length = self._planner_observation_identity(msg["text"])
        # A restart can restore the one-request recovery flags before it has
        # established an in-memory Planner watermark. The journal source ID is
        # the durable boundary for that exact completed turn; do not process it
        # again as a fresh missing-prompt event.
        if (self.state.get("prompt_recovery_attempted")
                and msg["id"] == self.state.get("prompt_recovery_source_id")):
            observed = self._read_pair_journal().get("prompt_recovery") or {}
            recorded_sha256 = observed.get("content_sha256")
            recorded_length = observed.get("content_length")
            # Journals written before content identity was added remain
            # compatible: their source boundary is still authoritative, but
            # there is no historical digest against which to detect mutation.
            if (recorded_sha256 is not None and recorded_length is not None
                    and (recorded_sha256 != observation_sha256
                         or int(recorded_length) != observation_length)):
                self.state["phase"] = "planner_identity_conflict"
                self.state["planner_wait_deadline"] = None
                self._event(
                    "identity",
                    "Planner source ID was reused with changed content; holding for reconciliation",
                    "error")
                self._save()
                return
            self.state["last_planner_id"] = msg["id"]
            self._wait_for_planner("waiting_for_planner")
            return
        if msg["id"] == self.state.get("last_planner_id"):
            self._wait_for_planner("waiting_for_planner")
            return
        if self._opencode_dispatch_gated():
            self._park_opencode_dispatch(msg)
            return
        prompts = self._planner_prompt_blocks(msg)
        if not prompts:
            # The completion signal and rendered writing-block widget can race.
            # Window-bounded re-scan of the SAME completed turn, one read per
            # outer tick — never a newer or still-generating turn, never a block.
            now = time.time()
            if self._prompt_scan_id == msg["id"]:
                if now < (self._prompt_scan_deadline or 0):
                    self._note_activity()
                    # Park in waiting_for_planner until the scan deadline
                    # instead of leaving planner_timeout set: the loop tail
                    # triggers Planner recovery on that phase every tick,
                    # which would refresh-spin for the whole scan window.
                    with self.lock:
                        self.state["phase"] = "waiting_for_planner"
                        self.state["planner_wait_deadline"] = self._prompt_scan_deadline
                        self._save()
                    return
                self._prompt_scan_id = None
                self._prompt_scan_deadline = None
            elif self.prompt_scan_window > 0 and not self._planner_is_opencode():
                self._prompt_scan_id = msg["id"]
                self._prompt_scan_deadline = now + self.prompt_scan_window
                self._note_activity()
                with self.lock:
                    self.state["phase"] = "waiting_for_planner"
                    self.state["planner_wait_deadline"] = self._prompt_scan_deadline
                    self._save()
                self._event("extract", "No prompt in completed Planner reply yet; re-scanning the same turn briefly", "info")
                return
        # A complete structured writing block is the dispatch payload. Its
        # presence is sufficient to deliver it. If the DOM extractor missed
        # the widget, a separately labelled "Next Worker prompt" section is
        # also an explicit payload boundary; arbitrary prose is never promoted.
        if len(prompts) != 1:
            if self.state.get("prompt_recovery_exhausted"):
                self.state["last_planner_id"] = msg["id"]
                self._wait_for_planner("waiting_for_planner")
                return
            if self.state.get("prompt_recovery_attempted"):
                issue = ("Planner reply did not contain a Worker prompt after one prompt request. "
                         "Planner reply verbatim follows:\n---\n" + msg.get("text", "") +
                         "\n---\nDecide how to proceed. Do not invent or redispatch a job.")
                with self.lock:
                    self.state["phase"] = "master_worker_resolving"
                    self._event("master", "Planner still has no Worker prompt; escalating the exact reply", "warning")
                result = self._delegate_to_master(issue, source="planner-prompt",
                                                  dedup_key=f"planner-prompt:{msg['id']}")
                with self.lock:
                    decision = self._master_decision(result)
                    self.state["last_planner_id"] = msg["id"]
                    self.state["prompt_recovery_source_id"] = msg["id"]
                    self.state["prompt_recovery_exhausted"] = True
                    self._record_prompt_recovery(
                        True, True, msg["id"],
                        observation_sha256, observation_length)
                    self.state["phase"] = "waiting_for_planner"
                    self.state["planner_wait_deadline"] = None
                    self.master_issues.append({"time": time.time(), "issue": issue,
                                               "resolution": decision.lower() if decision else "unverified"})
                    self._event("master", f"Recovery Agent decision: {decision or 'unverified'}; no automatic prompt retries; awaiting a new Planner response",
                                "info" if decision in ("RESOLVED", "UNRESOLVED") else "warning")
                    self._save()
                return
            request = "Worker prompt not found. Please generate the next Worker prompt."
            operation = self._new_operation("terminalbot_to_planner", msg["id"], request)
            operation["planner_source_sha256"] = observation_sha256
            operation["planner_source_length"] = observation_length
            self._begin_operation(operation)
            operation["stage"] = "requesting_worker_prompt"
            self._event("extract", "No writing block found; requesting a Worker prompt from Planner")
            operation["bind_source_to_planner_watermark"] = True
            self._submit_and_confirm_planner(operation)
            return
        self._prompt_scan_id = None
        self._prompt_scan_deadline = None
        self.state["duplicate_prompt_sha256"] = None
        self.state["duplicate_prompt_id"] = None
        prompt_digest = self._payload_fingerprint(prompts[0])[0]
        if prompt_digest in self.dispatched_planner_payloads:
            queued = self.state.get("pending")
            if (queued and queued.get("direction") == "planner_to_worker"
                    and queued.get("source_id") == msg["id"]
                    and self._provably_unsubmitted(queued)):
                # The suppressed duplicate must not orphan the prepared
                # operation in state: archive it as evidence, never send.
                with self.lock:
                    journal = self._read_pair_journal()
                    if (journal.get("uncertain") or {}).get("operation_id") == queued.get("operation_id"):
                        archived = list(journal.get("superseded_uncertain") or [])
                        archived.append({**self._journal_operation(queued), "superseded_at": time.time(),
                                         "reason": "duplicate prompt suppressed; never-submitted prepared operation archived"})
                        journal["superseded_uncertain"] = archived[-50:]
                        journal["uncertain"] = None
                        self._write_pair_journal(journal)
                    self.state["pending"] = None
            self.state["last_planner_id"] = msg["id"]
            self.state["duplicate_prompt_sha256"] = prompt_digest
            self.state["duplicate_prompt_id"] = msg["id"]
            self._event("duplicate", "Duplicate Planner prompt suppressed; awaiting a new authorized job", "warning")
            self._wait_for_planner("waiting_for_planner")
            return
        self.state["prompt_recovery_attempted"] = False
        self.state["prompt_recovery_exhausted"] = False
        self.state["prompt_recovery_source_id"] = None
        try:
            # Keep durable state in step with memory: a previous turn's
            # exhausted record must not suppress the one-time re-ask for a
            # future promptless turn after a restart (FH-05). Same-turn
            # restart before acceptance keeps the journal record untouched.
            self._record_prompt_recovery(False, False)
        except Exception:
            pass
        worker_before = self.adapters.worker_state(self.worker_session).get("latest_completed")
        queued = self.state.get("pending")
        queued_raw = queued.get("raw_payload_sha256") if queued else None
        if queued and not queued_raw:
            queued_raw = self._payload_fingerprint(queued.get("original_text") or "")[0]
        if (queued and queued.get("direction") == "planner_to_worker"
                and queued.get("source_id") == msg["id"]
                and queued_raw == prompt_digest
                and self._is_original_prepared_planner_operation(queued)):
            # Reuse the queued identity (mirrors _worker_turn): the
            # watermark embeds a timestamp, so re-minting would derive a
            # new operation_id and _record_attempt would refuse it while
            # the journal still holds the prepared record. Destination
            # baselines refresh below to the current Worker session.
            operation = queued
        else:
            operation = self._new_operation("planner_to_worker", msg["id"], prompts[0])
            operation["raw_payload_sha256"] = prompt_digest
            self._begin_operation(operation)
        operation["worker_response_baseline_id"] = worker_before.get("id") if worker_before else self.state.get("last_worker_id")
        operation["destination_baseline_ids"] = self._worker_destination_ids()
        operation["stage"] = "prepared"
        self._set_operation(operation, "delivering_to_worker")
        seconds = msg.get("extraction_seconds")
        self._event("extract", "New completed Planner assistant message extracted"
                    + (f" ({seconds}s)" if isinstance(seconds, (int, float)) else ""))
        self._submit_and_confirm_worker(operation)

    def _reset_planner_tabs(self, shared=False):
        """Start-only Planner tab lifecycle: one fresh tab for this pair.

        Returns True when the resulting tab is verified ready, False when it
        is not (admission then aborts before verify/baselines so the operator
        can fix the tab and retry), or None when the adapters do not support
        tab lifecycle operations.

        A Planner conversation shared with another configured slot is never
        closed: tabs cannot be attributed to a slot, so cleanup would close
        the other slot's tab. In that case only ensure one usable tab exists.
        """
        self._planner_tab_opened = False
        if self._planner_is_opencode():
            return None
        if shared:
            self._ensure_planner_tab()
            return True
        reset = getattr(self.adapters, "reset_planner_tabs", None)
        if not callable(reset):
            return None
        try:
            with self._browser_op("start-tabs"):
                result = reset(self.planner_url) or {}
        except BrowserOperationCancelled as exc:
            self._event("recovery", f"Planner tab cleanup cancelled ({exc}); extraction will report it", "warning")
            return False
        except Exception as exc:
            self._event("recovery", f"Planner tab cleanup failed ({exc}); extraction will report it", "warning")
            return False
        closed = len(result.get("closed") or []) if isinstance(result, dict) else 0
        self._event("recovery",
                    f"Planner tab cleanup at Start: closed {closed} matching tab(s); using one fresh tab")
        observed = getattr(self.adapters, "last_refresh_http", None) or []
        observed_429 = [row for row in observed if isinstance(row, dict) and row.get("status") == 429]
        if observed_429:
            retry_after = _retry_after_seconds(next(
                (row.get("retry_after") for row in observed_429 if row.get("retry_after")), None))
            self._event("wait", "Start tab open observed HTTP 429"
                        + (f"; Retry-After {int(retry_after)}s" if retry_after else ""), "warning")
            return False
        ready = bool(isinstance(result, dict) and result.get("ready"))
        if not ready:
            self._event("recovery", "Fresh Planner tab is not verified ready; relay will park without sending a Planner request", "warning")
        return ready

    def _planner_tab_state(self):
        """One queued, read-only tab selection probe (or None unsupported)."""
        state_fn = getattr(self.adapters, "planner_tab_state", None)
        if not callable(state_fn):
            return None
        return self._shared_read("tab-state", lambda: state_fn(self.planner_url), min_interval=10.0)

    def _ensure_planner_tab(self):
        """Open the saved Planner URL at most once when no usable tab exists."""
        if self._planner_tab_opened:
            return
        try:
            state = self._planner_tab_state()
        except BrowserOperationCancelled:
            raise
        except Exception as exc:
            self._planner_tab_opened = True
            self._event("recovery", f"Planner tab state unavailable ({exc}); not retrying this run", "warning")
            return
        self._maybe_open_planner_tab(state)

    def _maybe_open_planner_tab(self, state=None):
        """Open the saved URL once per run; never when a usable tab exists."""
        if self._planner_tab_opened:
            return
        if isinstance(state, dict) and state.get("usable"):
            return
        self._planner_tab_opened = True
        opener = getattr(self.adapters, "open_planner", None)
        if not callable(opener):
            return
        try:
            with self._browser_op("tab-open"):
                opener(self.planner_url)
            self._event("recovery", "No usable Planner tab; opened the saved Planner URL once")
        except BrowserOperationCancelled:
            raise
        except Exception as exc:
            self._event("recovery", f"Could not open the saved Planner URL ({exc}); not retrying this run", "warning")

    def _probe_parked_planner_tab(self):
        """One bounded lightweight probe while parked; True when usable again."""
        try:
            state = self._planner_tab_state()
        except BrowserOperationCancelled:
            raise
        except Exception as exc:
            state = None
            self._event("recovery", f"Planner tab probe failed ({exc})", "warning")
        with self.lock:
            self.state["planner_tab_next_check"] = time.time() + 30.0
            self._save()
        if isinstance(state, dict) and state.get("usable"):
            self._clear_planner_tab_unresolved()
            return True
        self._maybe_open_planner_tab(state)
        return False

    @staticmethod
    def _planner_tab_issue(msg):
        """True when extraction failed on Planner tab identity/health."""
        if not isinstance(msg, dict):
            return False
        if msg.get("auth_blocked"):
            return True
        diagnostics = msg.get("diagnostics")
        if isinstance(diagnostics, dict) and "tab_selection" in diagnostics:
            return True
        return "Planner tab" in str(msg.get("error_reason") or "")

    def _park_planner_tab_unresolved(self):
        """Wait without sending another Planner request for a tab problem.

        Tab selection/extraction being unresolved is not a promptless reply:
        the one-time re-ask and timeout-driven prompt recovery must not run.
        The next probe is lightweight and bounded; the Planner's next usable
        message resumes the relay. One recovery request records the blocker.
        """
        with self.lock:
            self.state["phase"] = "waiting_for_planner"
            self.state["planner_wait_deadline"] = None
            self.state["planner_tab_next_check"] = time.time() + 30.0
            first = not self.state.get("planner_tab_unresolved")
            self.state["planner_tab_unresolved"] = True
            if first:
                self._event("wait", "Planner tab/extraction unresolved; waiting without sending another Planner request", "warning")
                self._record_recovery_request(
                    "Planner tab selection/extraction is unresolved for this pair. Inspect duplicate or broken Planner tabs; the relay is not sending further Planner requests.",
                    source="planner-tab", dedup_key=f"planner-tab:{self.planner_url}")
            self._save()

    def _clear_planner_tab_unresolved(self):
        if not self.state.get("planner_tab_unresolved"):
            return
        self.state["planner_tab_unresolved"] = False
        self.state["planner_tab_next_check"] = None
        self._close_recovery_source(
            "planner-tab", decision="SELF_HEALED",
            note="Planner produced a usable message; tab extraction recovered")
        self._event("recovery", "Planner tab/extraction recovered; resuming normal relay")

    def _planner_prompt_blocks(self, msg):
        if self._planner_is_opencode():
            # No ChatGPT writing-block widget: the completed session message is
            # the payload, delivered whole like a Worker report.
            text = str(msg.get("text") or "").strip()
            return [text] if text else []
        blocks = msg.get("writing_blocks")
        prompts = [block.strip() for block in blocks
                   if isinstance(block, str) and block.strip()] if isinstance(blocks, list) else []
        if prompts:
            return prompts
        # Conservative text fallback: accept only a standalone, explicit
        # Worker-prompt heading and capture its section, not surrounding prose.
        text = msg.get("text") or ""
        heading = re.compile(
            r"(?im)^\s{0,3}(?:(#{1,6})\s*)?(?:\*\*)?"
            r"(?:the\s+)?next\s+worker\s+prompt(?:\*\*)?\s*:?[ \t]*$")
        match = heading.search(text)
        if not match:
            # Project-specific Planner formats vary. Owner decision: when no
            # explicit boundary exists, dispatch the completed reply in full.
            # The caller still requires exactly one prompt, and the
            # dispatched-payload hash guard prevents replay.
            full = text.strip()
            return [full] if full else []
        level = len(match.group(1) or "")
        body_start = match.end()
        body_end = len(text)
        if level:
            next_heading = re.compile(r"(?m)^\s{0,3}(#{1," + str(level) + r"})\s+\S")
            end_match = next_heading.search(text, body_start)
            if end_match:
                body_end = end_match.start()
        body = text[body_start:body_end].strip()
        return [body] if body else []

    def _park_opencode_dispatch(self, msg=None):
        """Observe without dispatching while the new pairing is gated."""
        message_id = (msg or {}).get("id")
        if message_id and self.state.get("opencode_gated_message_id") == message_id:
            self._wait_for_planner("waiting_for_planner")
            return
        with self.lock:
            if message_id:
                self.state["opencode_gated_message_id"] = message_id
            self.state["phase"] = "waiting_for_planner"
            self.state["planner_wait_deadline"] = None
            self._save()
        self._event("wait",
                    "Automatic dispatch is gated for OpenCode <-> OpenCode pairs; "
                    "nothing was sent", "info")

    def _wait_for_planner(self, phase):
        if self.state.get("prompt_recovery_exhausted"):
            changed = self.state.get("phase") != phase or self.state.get("planner_wait_deadline") is not None
            self.state["phase"] = phase
            self.state["planner_wait_deadline"] = None
            if changed:
                self._save()
            return
        now = time.time()
        deadline = self.state.get("planner_wait_deadline")
        changed = self.state.get("phase") != phase
        if phase == "waiting_for_planner_completion":
            # Planner is demonstrably generating; busy is not a failure and
            # reasoning can take a long time. Wait as long as it generates.
            deadline = None
        if deadline is None:
            # No outstanding expectation (fresh Start, or busy-generation):
            # waiting indefinitely. Planner cannot know anyone is waiting, so
            # a response timer would only nag it.
            self.state["phase"] = phase
            if changed:
                self._save()
            return
        if now >= deadline:
            # Emit the timeout event only on the transition into
            # planner_timeout; re-emitting every tick while parked there
            # spams the recovery path (refresh on every loop iteration).
            if self.state.get("phase") != "planner_timeout":
                self.state["phase"] = "planner_timeout"
                self._event("timeout", f"No new completed Planner message within the configured {int(self.planner_wait_timeout)}-second response window", "warning")
            return
        self.state["phase"] = phase
        if changed:
            self._save()

    def _verify_bound_endpoints(self):
        """Verify both bound endpoints through their own Agents (no dispatch)."""
        verify_endpoints = getattr(self.adapters, "verify_endpoints", None)
        if callable(verify_endpoints) and (not self._planner_is_opencode()
                                          or self.worker_kind != "opencode"):
            planner = ({"kind": "opencode", "session": self.planner_session}
                       if self._planner_is_opencode()
                       else {"kind": "chatgpt", "url": self.planner_url})
            worker = ({"kind": "opencode", "session": self.worker_session}
                      if self.worker_kind == "opencode"
                      else {"kind": "chatgpt", "url": self.worker_url})
            return verify_endpoints(planner, worker)
        if self._planner_is_opencode():
            return self.adapters.verify_sessions(self.planner_session, self.worker_session)
        return self.adapters.verify(self.planner_url, self.worker_session)

    def _worker_snapshot(self):
        """Worker state through its bound Agent (OpenCode HTTP or ChatGPT DOM)."""
        if self.worker_kind == "chatgpt":
            return self._chatgpt_worker_snapshot()
        return self.adapters.worker_state(self.worker_session)

    def _chatgpt_worker_snapshot(self):
        """Same shape as the OpenCode snapshot, read from the Worker conversation."""
        url = self.worker_url
        if self._planner_cooldown_active("worker", url):
            return {"busy": True, "latest": None, "latest_completed": None,
                    "progress_marker": None}
        readiness = self._planner_readiness(url=url)
        latest = self._shared_read(
            "extract", lambda: self.adapters.planner_latest(url),
            min_interval=self.interval)
        generating = bool(latest and latest.get("role") == "assistant"
                          and not latest.get("completed"))
        busy = bool(readiness.get("busy") or generating)
        completed = (dict(latest, completed=True)
                     if latest and latest.get("role") == "assistant"
                     and latest.get("completed") else None)
        return {"busy": busy, "latest": latest, "latest_completed": completed,
                "progress_marker": (latest or {}).get("id"), "read_error": None}

    @staticmethod
    def _worker_question_feed_text(pending):
        questions = pending.get("questions") or []
        lines = ["[RelayX automatic Worker question feed — the Worker is "
                 "blocked mid-run on this question and cannot continue "
                 "until it receives an answer. Answer only this "
                 "question; do not issue a new task.]", ""]
        context = str(pending.get("context") or "").strip()
        if context:
            lines.append(f"Worker context: {context}")
            lines.append("")
        for index, question in enumerate(questions):
            lines.append(f"Question q{index} ({question.get('header') or 'question'}): "
                         f"{question.get('question') or ''}")
            for number, option in enumerate(question.get("options") or [], 1):
                suffix = f" — {option['description']}" if option.get("description") else ""
                lines.append(f" {number}. {option.get('label') or ''}{suffix}")
            lines.append("")
        if len(questions) == 1:
            lines.append("Reply with first line exactly: ANSWER: <option label verbatim>")
        else:
            lines.append("Reply with one line per question: "
                         "ANSWER q0: <option label verbatim>, ANSWER q1: <option label verbatim>, ...")
        lines.append("Then at most two short reason lines.")
        return "\n".join(lines)

    @staticmethod
    def _parse_worker_question_answer(reply_text, questions):
        """Map a Planner reply to per-question option labels, or None."""
        text = str(reply_text or "")

        def norm(value):
            return re.sub(r"\s+", " ", str(value or "")).strip().lower().strip(" .`\"*")

        explicit = {}
        for match in re.finditer(r"(?im)^\s*ANSWER(?:\s+(q\d+))?\s*:\s*(.+?)\s*$", text):
            explicit[(match.group(1) or "q0").lower()] = match.group(2)
        chosen = {}
        for index, question in enumerate(questions):
            key = f"q{index}"
            labels = [str(o.get("label") or "") for o in (question.get("options") or [])]
            answer = None
            raw = explicit.get(key)
            if raw:
                wanted = norm(raw)
                for label in labels:
                    candidate = norm(label)
                    if wanted == candidate or wanted.startswith(candidate) or candidate.startswith(wanted):
                        answer = label
                        break
                if answer is None and question.get("custom") is not False:
                    answer = str(raw).strip()
            if answer is None:
                mentioned = [label for label in labels if norm(label) and norm(label) in norm(text)]
                if len(set(mentioned)) == 1:
                    answer = mentioned[0]
            if answer is None:
                return None
            chosen[key] = answer
        return chosen

    def _worker_question_autofeed(self, pending):
        """Primary Worker-question path: feed the pending question to the
        Planner automatically, parse its answer, and reply to the Worker
        form so the blocked turn resumes. The flow-node Answer menu
        remains the manual fallback. One attempt per form: failures are
        recorded (failed_manual / failed_unresolved) and never retried
        automatically, so the Planner is never spammed. Returns True
        when an attempt was made or already recorded."""
        if not isinstance(pending, dict):
            return False
        form_id = pending.get("form_id")
        feed_key = form_id or pending.get("part_id")
        if not feed_key:
            return False
        existing = self.state.get("worker_question_autofeed") or {}
        if existing.get("feed_key") == feed_key and existing.get("stage") != "deferred":
            return False
        if self.state.get("pending") or self.state.get("unresolved"):
            return False
        reply_fn = getattr(self.adapters, "reply_worker_question", None)
        if not callable(reply_fn):
            return False
        questions = pending.get("questions") or []
        if not questions:
            return False
        # Never let the extra loop wedge or fence the normal relay: only
        # start when the Planner is demonstrably ready right now. Not
        # ready is a cheap deferral (no record, next tick rechecks),
        # not a failure and not a submission attempt.
        try:
            readiness = self._planner_readiness()
        except Exception:
            return False
        if not readiness.get("ready") or readiness.get("busy") or self._planner_cooldown_active():
            return False
        def record(stage, reason=None, answers=None):
            entry = {"feed_key": feed_key, "form_id": form_id, "stage": stage,
                     "started_at": started}
            if reason:
                entry["reason"] = str(reason)[:300]
            if answers:
                entry["answers"] = answers
            with self.lock:
                self.state["worker_question_autofeed"] = entry
                self._save()
            return entry
        started = time.time()
        try:
            before = self._read_planner_message()
        except Exception:
            before = None
        baseline = set()
        if isinstance(before, dict):
            for turn in before.get("all_turns") or []:
                if isinstance(turn, dict) and turn.get("id"):
                    baseline.add(turn["id"])
            if before.get("id"):
                baseline.add(before["id"])
        record("submitting")
        header = pending.get("header") or "Worker question"
        self._event("worker", f"Worker question detected ({header}); feeding it to Planner automatically")
        operation = self._new_operation(
            "terminalbot_to_planner", f"worker-question-{feed_key}",
            self._worker_question_feed_text(pending))
        operation["stage"] = "operator_message"
        self._begin_operation(operation)
        try:
            self._submit_and_confirm_planner(operation)
        except Exception as exc:
            fenced = bool(self.state.get("unresolved")
                          or (self._read_pair_journal().get("uncertain") or {}).get("operation_id")
                          == operation.get("operation_id"))
            record("failed_unresolved" if fenced else "failed_manual", reason=exc)
            self._event("worker",
                        f"Automatic Worker question feed to Planner failed: {exc}; "
                        "manual Answer Worker question remains available", "warning")
            return True
        if (self.state.get("last_confirmed_operation_id") != operation.get("operation_id")
                or self.state.get("pending")):
            # Submit returned without confirming (stop/cooldown/invalidated
            # transport): the question may not have reached the Planner.
            # Never poll for a reply or record a terminal failure — leave
            # a retryable deferred record unless the operation fenced.
            fenced = bool(self.state.get("unresolved")
                          or (self._read_pair_journal().get("uncertain") or {}).get("operation_id")
                          == operation.get("operation_id"))
            record("failed_unresolved" if fenced else "deferred",
                   reason="Planner submission did not confirm; not polling for a reply")
            if fenced:
                self._event("worker",
                            "Automatic Worker question feed fenced during Planner submission; "
                            "reconcile the delivery or use manual Answer Worker question", "warning")
            return True
        chosen = None
        reply_id = None
        deadline = time.monotonic() + float(getattr(self, "planner_wait_timeout", 300) or 300)
        while (not self.stop_event.is_set() and not getattr(self, "pause_requested", False)
               and time.monotonic() < deadline):
            try:
                msg = self._read_planner_message()
            except Exception:
                msg = None
            if (isinstance(msg, dict) and msg.get("role") == "assistant"
                    and msg.get("completed") and msg.get("id")
                    and msg["id"] not in baseline):
                blocks = msg.get("writing_blocks") if isinstance(msg.get("writing_blocks"), list) else []
                full = str(msg.get("text") or "") + "\n" + "\n".join(str(b) for b in blocks)
                chosen = self._parse_worker_question_answer(full, questions)
                reply_id = msg.get("id")
                break
            if self.stop_event.wait(getattr(self, "interval", 5) or 5):
                break
        if not chosen:
            if self.stop_event.is_set() or getattr(self, "pause_requested", False):
                record("deferred", reason="Feed interrupted by stop/pause; retryable after resume")
                return True
            record("failed_manual",
                   reason="Planner reply not received or answer not parseable before the deadline")
            self._event("worker",
                        "Automatic Worker question feed did not yield a parseable Planner answer; "
                        "manual Answer Worker question remains available", "warning")
            return True
        if not form_id:
            record("failed_manual", reason="Pending Worker question has no form id; cannot reply safely",
                   answers=chosen)
            return True
        try:
            reply_fn(self.worker_session, form_id, chosen)
        except Exception as exc:
            record("failed_manual", reason=exc, answers=chosen)
            self._event("worker", f"Feeding Planner answer to Worker failed: {exc}", "warning")
            return True
        with self.lock:
            self.state["worker_question_autofeed"] = {
                "feed_key": feed_key, "form_id": form_id, "stage": "answered",
                "started_at": started, "answers": chosen}
            self.state["expected_speaker"] = "worker"
            self.state["phase"] = "waiting_for_worker"
            self.state["awaiting_planner_response"] = False
            self.state["planner_wait_deadline"] = None
            if reply_id:
                self.state["last_planner_id"] = reply_id
            self._save()
        chosen_text = ", ".join(str(v) for v in chosen.values())
        self._event("worker", f"Planner answered Worker question ({header}): {chosen_text}; answer fed to Worker")
        return True

    def _worker_turn(self):
        if self.worker_connection_retry_at and time.time() < self.worker_connection_retry_at:
            return
        try:
            worker_state = self._worker_snapshot()
        except Exception as exc:
            if self.worker_connection_stage == 0:
                self._event("recovery", f"Worker connection failed; retrying once: {exc}", "warning")
                try:
                    worker_state = self._worker_snapshot()
                except Exception as exc2:
                    self.worker_connection_stage = 1
                    self.worker_connection_retry_at = time.time() + 600
                    self.state["phase"] = "worker_recovery_wait"
                    self._event("recovery", f"Worker still unavailable; retrying connection in ten minutes: {exc2}", "warning")
                    return
            else:
                self.worker_connection_retry_at = time.time() + 600
                self.state["phase"] = "worker_unavailable"
                if self.worker_connection_stage == 1:
                    self.worker_connection_stage = 2
                    issue = (f"Bound Worker session {self.worker_session} still unavailable after immediate and ten-minute retries: {exc}. "
                             "Respond before attempting repair. Do not switch models or terminate shared OpenCode processes without operator approval.")
                    result = self._delegate_to_master(issue, source="worker-unavailable",
                                                      dedup_key=f"worker-unavailable:{self.worker_session}")
                    decision = self._master_decision(result)
                    self._event("master", "Recovery Agent responded to disconnection" if decision
                                else "Recovery Agent unavailable; operator intervention required", "warning" if decision else "error")
                else:
                    self._event("recovery", f"Worker session still unavailable; affected pair remains fenced: {exc}", "warning")
                return
        if self.worker_connection_stage:
            with self._browser_op("resume-verify"):
                self._verify_bound_endpoints()
            with self._browser_op("resume-baseline"):
                self._read_planner_message()
            self._event("recovery", "Original Worker and Planner identities verified after connection recovery")
            self._close_recovery_source("worker-unavailable")
        self.worker_connection_stage = 0
        self.worker_connection_retry_at = None
        read_error = worker_state.get("read_error") if isinstance(worker_state, dict) else None
        if read_error:
            signature = str(read_error)[:160]
            if getattr(self, "_worker_read_error_sig", None) != signature:
                self._worker_read_error_sig = signature
                self._event("worker", f"Worker message read degraded: {signature}; continuing via fallback read", "warning")
        else:
            self._worker_read_error_sig = None
        pending_question = worker_state.get("pending_question") if isinstance(worker_state, dict) else None
        if isinstance(pending_question, dict) and not getattr(self, "pause_requested", False):
            # Primary path: feed the question to the Planner automatically
            # and reply with its answer. The flow-node Answer menu in the
            # dashboard remains the manual fallback when this fails.
            try:
                self._worker_question_autofeed(pending_question)
            except Exception as exc:
                try:
                    with self.lock:
                        key = pending_question.get("form_id") or pending_question.get("part_id")
                        if key:
                            self.state["worker_question_autofeed"] = {
                                "feed_key": key, "form_id": pending_question.get("form_id"),
                                "stage": "failed_manual", "reason": str(exc)[:300]}
                            self._save()
                except Exception:
                    pass
                self._event("worker",
                            f"Automatic Worker question feed failed: {exc}; manual answer available",
                            "warning")
        msg = worker_state.get("latest")
        accepted = self.state.get("worker_acceptance") or None
        # Accepted but the Worker has not produced a new assistant message
        # yet: use the bounded wait/recovery path instead of parking.
        accepted_idle = bool(accepted and (not msg or msg.get("id") == accepted.get("baseline_id")))
        # No new completed Worker message yet — busy, idle with no message,
        # accepted-but-idle, or only the already-consumed baseline report.
        # All four use the same bounded wait: the stall timer is keyed on
        # the Worker's progress marker and only a marker change (observed
        # progress) resets it. It must never reset merely because the
        # Worker reads idle with no message; that reset let a silently
        # unreadable Worker session (truncated paged read, live OdareHub
        # 2026-12-28) wait forever with no escalation.
        baseline_ids = {value for value in (self.state.get("last_worker_id"),
                                            self.state.get("worker_response_baseline_id")) if value}
        stale_baseline = bool(msg and msg.get("id") in baseline_ids)
        if worker_state.get("busy") or not msg or accepted_idle or stale_baseline:
            marker = worker_state.get("progress_marker")
            if marker is not None and marker != self.worker_progress_marker:
                self.worker_progress_marker = marker
                self.worker_wait_started_at = time.time()
                self.worker_recovery_attempted = False
                self._close_recovery_source("worker-stall")
            elif self.worker_wait_started_at is None:
                self.worker_wait_started_at = time.time()
            elif (time.time() - self.worker_wait_started_at >= self.worker_wait_timeout
                  and not self.worker_recovery_attempted):
                self.worker_recovery_attempted = True
                if self.master_worker_session and self._behavior("recovery_delegate_master", True):
                    self._recover_stalled_worker(time.time() - self.worker_wait_started_at)
                else:
                    self._record_recovery_request(
                        "Worker progress has been unverifiable for one hour; inspect the Worker session for progress or a stall. Do not discard work.",
                        source="worker-stall", dedup_key=f"worker-stall:{self.worker_session}")
                    self._event("master", "Worker progress unverifiable for one hour; Recovery Agent not configured; operator intervention required", "error")
            with self.lock:
                if self.state.get("phase") != "waiting_for_worker":
                    self.state["phase"] = "waiting_for_worker"
                    self._save()
            return
        if not msg.get("completed") or msg.get("role") != "assistant" or not msg.get("id") or not msg.get("text"):
            return
        if msg["id"] in (self.state.get("last_worker_id"), self.state.get("worker_response_baseline_id")): return
        self.state["worker_acceptance"] = None
        queued = self.state.get("pending")
        if (queued and queued.get("direction") == "worker_to_planner"
                and queued.get("source_id") == msg["id"]
                and not queued.get("submission_attempted")):
            # Reuse the queued identity. The watermark embeds a timestamp, so
            # re-minting the same message would derive a new operation_id and
            # _record_attempt would refuse it forever. Skipping _begin_operation
            # also preserves planner_wait_deadline so local recovery can run.
            operation = queued
        else:
            operation = self._new_operation("worker_to_planner", msg["id"], msg["text"])
            self._begin_operation(operation)
            operation["stage"] = "waiting_for_planner_ready"
            self._set_operation(operation, "waiting_for_planner_ready")
            self._event("extract", "Completed Worker response extracted; queued until Planner is ready")
        self._submit_and_confirm_planner(operation)

    @staticmethod
    def _normalize_planner_text(value):
        text = unicodedata.normalize("NFC", str(value or ""))
        text = text.replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _planner_text_matches(left, right):
        expected = RelayRunner._normalize_planner_text(left)
        observed = RelayRunner._normalize_planner_text(right)
        if expected == observed:
            return True
        if min(len(expected), len(observed)) < 512:
            return False
        return re.sub(r"\s+", "", expected) == re.sub(r"\s+", "", observed)

    def _note_deferred(self, operation, reason):
        """Log a submission deferral once per (operation, reason) per minute."""
        reason = str(reason or "Planner not ready").strip() or "Planner not ready"
        signature = (operation.get("operation_id"), reason)
        now = time.monotonic()
        logged = getattr(self, "_deferred_log", None)
        if logged and logged[0] == signature and now - logged[1] < 60.0:
            return
        self._deferred_log = (signature, now)
        self._event("wait", f"Submission deferred ({reason}); retrying after Planner readiness", "info")

    def _attributed_stale_draft(self, operation):
        """Return (draft_sha256, clearable_sha256|None) for the current draft.

        Attribution requires an exact normalized-payload match against a
        recorded RelayX operation in this pair's journal (same pair
        binding by construction; retained-evidence integrity also required
        (operation_id, a Planner-bound direction, and a payload_sha256
        matching the retained text; planner/worker fields checked when an
        entry carries them). Prefix-only matches never count. When the
        matched entry is the live uncertain record, delivery evidence is
        verified first: a matching user bubble preserves the draft.
        """
        read = getattr(self.adapters, "read_planner_draft", None)
        if not callable(read):
            return None, None
        draft = self._shared_read("draft", lambda: read(self.planner_url), min_interval=2.0)
        if not isinstance(draft, str) or not self._normalize_planner_text(draft):
            return None, None
        draft_sha = hashlib.sha256(self._normalize_planner_text(draft).encode("utf8")).hexdigest()
        if self._planner_text_matches(draft, operation.get("text") or ""):
            return draft_sha, None
        journal = self._read_pair_journal()
        entries = []
        uncertain = journal.get("uncertain")
        if isinstance(uncertain, dict):
            entries.append((uncertain, True))
        for key in ("superseded_uncertain", "superseded_awaiting_worker"):
            for entry in journal.get(key) or []:
                if isinstance(entry, dict):
                    entries.append((entry, False))
        matched_uncertain = None
        for entry, is_uncertain in entries:
            if not entry.get("operation_id"):
                continue
            if entry.get("direction") not in ("worker_to_planner", "terminalbot_to_planner"):
                continue
            entry_text = entry.get("text")
            if not entry_text:
                continue
            # Retained-evidence integrity: the recorded payload hash must
            # prove this text is the operation's exact watermarked payload.
            if entry.get("payload_sha256") != hashlib.sha256(entry_text.encode("utf8")).hexdigest():
                continue
            if entry.get("planner_url") and entry.get("planner_url") != self.planner_url:
                continue
            if entry.get("worker_session") and entry.get("worker_session") != self.worker_session:
                continue
            if self._planner_text_matches(entry_text, draft):
                matched_uncertain = is_uncertain
                break
        if matched_uncertain is None:
            return draft_sha, None
        if matched_uncertain:
            try:
                with self._browser_op("receipt"):
                    messages = self.adapters.verify_delivery(self.planner_url, require_complete=False)
            except Exception:
                return draft_sha, None
            if any(self._planner_text_matches(str(m.get("text") or ""), draft)
                   for m in messages if isinstance(m, dict)):
                return draft_sha, None
        return draft_sha, draft_sha

    def _try_clear_attributed_stale_draft(self, operation, attempted):
        clear = getattr(self.adapters, "clear_planner_draft", None)
        if not callable(clear):
            return False
        try:
            draft_sha, clearable_sha = self._attributed_stale_draft(operation)
        except Exception:
            return False
        if not draft_sha or draft_sha in attempted:
            return False
        attempted.add(draft_sha)
        if not clearable_sha:
            return False
        # Respect the operation's captured mode: a settings toggle midway
        # must not change how an in-flight submission clears its draft.
        background = (operation.get("submission_mode") == "background"
                      if operation.get("submission_mode") else None)
        try:
            with self._browser_op("clear-draft"):
                if background is None:
                    cleared = clear(self.planner_url, clearable_sha)
                else:
                    cleared = clear(self.planner_url, clearable_sha, background=background)
        except TypeError:
            cleared = clear(self.planner_url, clearable_sha)
        except Exception:
            return False
        if not cleared:
            return False
        mode = ("background" if background else "foreground") if background is not None else (
            "background" if getattr(self.adapters, "background_submit", False) else "foreground")
        self._event("wait", f"Cleared attributable stale RelayX draft (exact payload + binding match; no delivery evidence; {mode} mode); resuming submission", "info")
        return True

    MAX_LENGTH_ERROR = ("Planner conversation reached its maximum length; rotate the "
                        "Planner binding for this slot and start fresh")

    def _raise_on_max_length(self, msg):
        if isinstance(msg, dict) and msg.get("max_length"):
            raise RuntimeError(self.MAX_LENGTH_ERROR)

    def _record_planner_observation(self, readiness):
        if not isinstance(readiness, dict):
            return
        busy = bool(readiness.get("busy")) if "busy" in readiness else None
        ready = bool(readiness.get("ready")) if "ready" in readiness else None
        state = "busy" if busy else ("ready" if ready else "unknown")
        self.last_planner_observation = {
            "state": state,
            "busy": busy,
            "ready": ready,
            "observed_at": time.time(),
        }

    def _shared_read(self, operation, loader, extra=None, min_interval=0.0):
        """Run one read-only browser observation under traffic control.

        ``min_interval`` is operation-specific and derived from the intended
        polling cadence: sequential equivalent observations inside it reuse the
        last result instead of driving the browser again. Zero means only
        in-flight work is shared, which is what delivery-adjacent reads
        (receipts, admission) must use so stale evidence is never reused.
        """
        if not self._requires_browser():
            return loader()
        share = getattr(self.adapters, "shared_observation", None)
        if not callable(share):
            with self._browser_op(operation):
                return loader()
        key = (operation, self.planner_url, extra)
        return share(key, lambda: self._observe_once(operation, loader), min_interval)

    def _observe_once(self, operation, loader):
        with self._browser_op(operation):
            return loader()

    @staticmethod
    def _readiness_idle_unanswered(readiness):
        """Planner idle with an unanswered user query (not generating).

        busy is True solely because the latest message is a user query,
        while streaming is False and the composer is visible/editable:
        no generation is running to finish, so waiting for an assistant
        message would stall forever (observed live on OdareHub Dev,
        2026-12-29, manual redelivery queued behind an old unanswered
        manual message). Submitting is safe: baseline capture and
        receipt verification still guard the delivery.
        """
        if not isinstance(readiness, dict):
            return False
        return bool(readiness.get("busy")
                    and readiness.get("streaming") is False
                    and readiness.get("composer_visible")
                    and readiness.get("composer_editable")
                    and readiness.get("composer_count") == 1
                    and (not readiness.get("composer_has_draft")
                         or readiness.get("composer_matches_expected"))
                    and not readiness.get("max_length"))

    def _planner_readiness(self, expected_text=None, url=None):
        target = url or self.planner_url
        if self._planner_is_opencode() and url in (None, self.planner_url):
            state = self.adapters.worker_state(self.planner_session) or {}
            busy = bool(state.get("busy"))
            readiness = {"ready": not busy, "busy": busy,
                         "reason": "Planner session is busy" if busy else None}
            self._record_planner_observation(readiness)
            return readiness
        check = getattr(self.adapters, "planner_readiness", None)
        if check:
            readiness = self._shared_read(
                "readiness", lambda: check(target, expected_text),
                extra=expected_text)
            self._raise_on_max_length(readiness)
            self._record_planner_observation(readiness)
            return readiness
        # Compatibility path for injected/test adapters. Production adapters
        # inspect generation and the exact conversation composer in the DOM.
        msg = self._shared_read("extract", lambda: self.adapters.planner_latest(target))
        self._raise_on_max_length(msg)
        if not msg:
            readiness = {"ready": True, "busy": False}
        elif msg.get("role") == "assistant":
            busy = not bool(msg.get("completed"))
            readiness = {"ready": not busy, "busy": busy}
        else:
            readiness = {"ready": False, "busy": True}
        self._record_planner_observation(readiness)
        return readiness

    @staticmethod
    def _payload_fingerprint(text):
        payload = text.encode("utf8")
        return hashlib.sha256(payload).hexdigest(), len(payload)

    @staticmethod
    def _planner_observation_identity(text):
        payload = text.encode("utf8")
        return hashlib.sha256(payload).hexdigest(), len(payload)

    def _watermark(self):
        if not self.watermark_enabled:
            return ""
        # Unique per logical delivery operation: 96 bits of entropy, so two
        # operations in the same second (or with identical payloads) never
        # share a watermark. Existing operations keep their persisted
        # watermark and are never regenerated. self.relay_id stays the
        # engine identity for diagnostics.
        delivery_id = uuid.uuid4().hex[:24]
        return (f"[Relay {delivery_id} "
                f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}]")

    def _new_operation(self, direction, source_id, text):
        prefix = self._watermark()
        # /goal is a real command trigger and must be the message's first
        # token: any prefix (including the relay watermark) disables it.
        # Worker-bound deliveries are receipt-verified by destination
        # message id + exact text, not by the watermark, so the watermark
        # is omitted only for worker-bound goal commands. Planner-bound
        # operations keep it (first-line watermark matching relies on it).
        if prefix and direction == "planner_to_worker" and re.match(r"^/goal(?:\s|$)", text or ""):
            prefix = ""
        watermarked = f"{prefix} {text}".strip() if prefix else text
        digest, length = self._payload_fingerprint(watermarked)
        identity = hashlib.sha256(f"{direction}\0{source_id}\0{digest}\0{length}".encode()).hexdigest()
        role = ("worker" if direction == "worker_to_planner"
                else "planner" if direction == "planner_to_worker"
                else "terminalbot")
        attribution = {
            "project_id": getattr(self, "project_id", None) or None,
            "pair_id": getattr(self, "pair_id", None) or None,
            "role": role,
            "worker_id": self.worker_session or None,
        }
        return {"operation_id": identity, "direction": direction, "source_id": source_id,
                "payload_sha256": digest, "payload_bytes": length, "text": watermarked,
                "original_text": text, "attribution": attribution,
                "stage": "preparing", "destination_baseline_ids": None,
                "submission_attempted": False}

    def _assert_operation_attribution(self, operation):
        """BE-03: Fence delivery if an operation's recorded project, pair,
        or worker_id no longer matches this runner's active binding."""
        attr = (operation or {}).get("attribution")
        if not isinstance(attr, dict):
            return
        cur_project = getattr(self, "project_id", None) or None
        cur_pair = getattr(self, "pair_id", None) or None
        cur_worker = self.worker_session or None
        for key, expected in (
            ("project_id", cur_project),
            ("pair_id", cur_pair),
            ("worker_id", cur_worker),
        ):
            recorded = attr.get(key) or None
            if recorded and expected and recorded != expected:
                raise RuntimeError(
                    f"Operation attribution mismatch on {key}: "
                    f"recorded={recorded}, active={expected}; refusing delivery"
                )

    @staticmethod
    def _stable_ids(messages):
        return sorted({row["id"] for row in messages if isinstance(row, dict) and row.get("id")})

    def _worker_destination_ids(self):
        messages = self.adapters.worker_destination_messages(self.worker_session)
        return self._stable_ids(messages)

    def _begin_operation(self, operation):
        with self.lock:
            self._record_attempt(operation)
            self.state["pending"] = operation
            self.state["unresolved"] = None
            self.state["phase"] = "extracting"
            self.state["planner_wait_deadline"] = None
            self._save()

    def _set_operation(self, operation, phase):
        with self.lock:
            self._record_attempt(operation)
            self.state["pending"] = operation
            self.state["phase"] = phase
            self._save()

    @staticmethod
    def _same_payload(expected, observed):
        normalize = lambda value: value.replace("\r\n", "\n").replace("\r", "\n").replace("`", "").strip()
        expected = normalize(expected)
        observed = normalize(observed)
        if observed == expected:
            return True
        # `opencode run ... <prompt>` serializes its submitted prompt as a JSON
        # string in the session export. Decode that transport representation so
        # embedded quotes (for example a quoted command path) do not cause a
        # false-negative receipt match.
        if len(observed) >= 2 and observed[0] == observed[-1] == '"':
            decoded = None
            try:
                decoded = json.loads(observed)
            except (TypeError, ValueError):
                # Older OpenCode exports used raw control characters inside a
                # JSON-style quoted envelope while still escaping embedded
                # quotes and backslashes. Escape only those raw controls, then
                # decode the transport string normally.
                relaxed = "".join(
                    "\\u%04x" % ord(char) if ord(char) < 0x20 else char
                    for char in observed
                )
                try:
                    decoded = json.loads(relaxed)
                except (TypeError, ValueError):
                    pass
            if isinstance(decoded, str) and normalize(decoded) == expected:
                return True

            # Some OpenCode exports use a legacy quoted envelope that escapes
            # only embedded quotes and literal backslashes. Treating that
            # envelope as JSON can incorrectly turn a source-code sequence
            # such as `\\n` into a real newline. Decode only the two proven
            # envelope escapes and preserve every other backslash sequence.
            inner = observed[1:-1]
            legacy = []
            index = 0
            while index < len(inner):
                char = inner[index]
                if char == "\\" and index + 1 < len(inner) and inner[index + 1] in ('"', "\\"):
                    legacy.append(inner[index + 1])
                    index += 2
                    continue
                legacy.append(char)
                index += 1
            return normalize("".join(legacy)) == expected
        return False

    def _planner_receipt(self, operation, url=None):
        return self._receipt_from_messages(
            operation, self._planner_thread_messages(operation, url), url)

    SEND_DIAGNOSTIC_STATES = ("confirmed", "message_not_observed", "observed_but_rejected",
                              "tab_unavailable", "incomplete_transcript", "ambiguous", "observer_error")

    def _set_send_diagnosis(self, diagnosis):
        """Record structured observation diagnostics (never raw contents)."""
        sanitized = {key: diagnosis.get(key) for key in (
            "state", "source", "submission_method", "elapsed_ms", "candidates",
            "candidate_ids", "reason", "message_id", "match_method") if diagnosis.get(key) is not None}
        sanitized["time"] = time.time()
        with self.lock:
            self.state["send_diagnosis"] = sanitized
            self._save()
        self._event("delivery", f"Receipt observation ({sanitized.get('source')}): "
                    f"{sanitized.get('state')}", "warning" if sanitized.get("state") not in ("confirmed", None) else "info")

    def _process_immediate_observation(self, operation, immediate, url=None):
        """Authoritative confirmation of same-invocation evidence.

        JavaScript observation alone never advances state: the Python matcher
        decides, and confirm_delivery commits durably.
        """
        rows = [row for row in (immediate.get("rows") or []) if isinstance(row, dict)]
        baseline = operation.get("destination_baseline_ids")
        diagnosis = {"source": "immediate",
                     "submission_method": operation.get("submission_method"),
                     "elapsed_ms": immediate.get("elapsed_ms"),
                     "candidates": len(rows),
                     "candidate_ids": [row.get("id") for row in rows][:10]}
        if not immediate.get("available"):
            reason = str(immediate.get("reason") or "observation unavailable")[:200]
            if immediate.get("tab_unavailable"):
                state = "tab_unavailable"
            elif "node deadline" in reason:
                # Bounded window expired (possibly throttled): no evidence,
                # not proof of non-delivery; delayed verification continues.
                state = "message_not_observed"
            else:
                state = "observer_error"
            diagnosis.update({"state": state, "reason": reason})
            self._set_send_diagnosis(diagnosis)
            return None
        if any(not row.get("id") for row in rows):
            diagnosis.update({"state": "incomplete_transcript"})
            self._set_send_diagnosis(diagnosis)
            return None
        try:
            receipt = self.adapters.match_planner_receipt(
                rows, operation["text"], self._planner_conversation_id(url),
                baseline if isinstance(baseline, list) else [])
        except RuntimeError as exc:
            message = str(exc)
            ambiguous = "ambiguous" in message
            diagnosis.update({"state": "ambiguous" if ambiguous
                              else "observed_but_rejected", "reason": message[:200]})
            if ambiguous:
                with self.lock:
                    self.state["receipt_ambiguous"] = {
                        "operation_id": operation["operation_id"],
                        "candidate_ids": diagnosis.get("candidate_ids") or [],
                        "time": time.time()}
                    self._save()
            self._set_send_diagnosis(diagnosis)
            return None
        if receipt is None:
            diagnosis.update({"state": "message_not_observed"})
            self._set_send_diagnosis(diagnosis)
            return None
        diagnosis.update({"state": "confirmed",
                          "message_id": receipt.get("destination_message_id"),
                          "match_method": receipt.get("match_method")})
        self._set_send_diagnosis(diagnosis)
        return receipt

    def reconcile_uncertain(self, operation_id):
        """Reconcile ONE fenced operation by verified receipt.

        Validates the exact operation id against the journal fence, inspects the
        bound conversation read-only through the shared browser queue, requires
        the unique watermark receipt, and commits through the durable
        confirmation transaction. Never starts a run, resets tabs, refreshes,
        resends or dispatches the Worker. Leaves the pair paused.
        """
        operation_id = str(operation_id or "")
        journal = self._read_pair_journal()
        confirmed_ids = {((row.get("operation") or {}).get("operation_id"))
                         for row in journal.get("confirmed_deliveries") or []}
        if operation_id and operation_id in confirmed_ids:
            return {"ok": True, "already": True}
        operation = journal.get("uncertain") or {}
        if not operation_id or operation.get("operation_id") != operation_id:
            return {"ok": False, "reason": "operation id does not match the current fence"}
        if self.running or self._shutting_down or self.state.get("pending"):
            return {"ok": False, "reason": "pair is actively executing; fence unchanged"}
        binding = (self.planner_url, self.worker_session)
        revision = self._journal_revision()
        try:
            messages = self._planner_thread_messages(operation)
        except Exception as exc:  # noqa: BLE001 - fence unchanged
            return {"ok": False, "reason": f"Planner read failed: {str(exc)[:160]}"}
        current = self._read_pair_journal()
        if ((current.get("uncertain") or {}).get("operation_id") != operation_id
                or (self.planner_url, self.worker_session) != binding
                or self._journal_revision() != revision):
            return {"ok": False, "reason": "binding or operation changed during inspection; fence unchanged"}
        try:
            receipt = self.adapters.match_planner_receipt(
                messages, operation.get("text") or "", self._planner_conversation_id(),
                operation.get("destination_baseline_ids") or [])
        except RuntimeError as exc:
            return {"ok": False, "reason": str(exc)}
        if not receipt:
            return {"ok": False, "reason": "no unique watermark receipt observed; fence unchanged"}
        # Persist paused intent FIRST: a crash before confirmation can never
        # authorize automatic continuation or Worker dispatch.
        self._record_operator_intent("paused")
        self.state["receipt_ambiguous"] = None
        self.state["pending"] = operation
        self.confirm_delivery(operation, receipt)
        with self.lock:
            self.state["phase"] = "paused"
            self.state["paused_at"] = time.time()
            self._save()
        self._persist_resume()
        return {"ok": True, "message_id": receipt.get("destination_message_id"),
                "match_method": receipt.get("match_method"), "phase": "paused",
                "draft_preserved": True}

    def _existing_unresolved_receipt(self, operation):
        """Read-only receipt probe for a fenced operation (no submit)."""
        if not (operation.get("operation_id") and isinstance(operation.get("destination_baseline_ids"), list)
                and not operation.get("legacy") and not operation.get("inflight")):
            return None
        if operation.get("direction") == "planner_to_worker":
            if self.worker_kind == "chatgpt":
                return self._planner_receipt(operation, self.worker_url)
            return self._worker_receipt(operation)
        if operation.get("direction") in ("worker_to_planner", "terminalbot_to_planner"):
            if self._planner_is_opencode():
                return self._worker_receipt(operation, session=self.planner_session)
            return self._planner_receipt(operation, self.planner_url)
        return None

    def deliver_unresolved(self, operation_id=None):
        """Operator-authorized manual redelivery of the preserved payload.

        The relay never resends an unconfirmed delivery on its own; this is
        the explicit operator override. A receipt-first read-only check
        confirms without resending when the original provably landed;
        otherwise exactly one new submit attempt runs through the normal
        submit/confirm paths (fresh baseline, receipt verification, durable
        confirmation). Failure re-fences the same operation. Runs on a
        thread because submits wait on destination readiness/receipts; the
        pair stays stopped afterwards (paused intent persisted).
        """
        operation_id = str(operation_id or "")
        journal = self._read_pair_journal()
        operation = journal.get("uncertain") or {}
        if not operation.get("operation_id"):
            return {"ok": False, "error": "No unresolved delivery to deliver"}
        if operation_id and operation_id != operation["operation_id"]:
            return {"ok": False, "error": "operation id does not match the current unresolved delivery"}
        if self.running or self._shutting_down or self.state.get("pending"):
            return {"ok": False, "error": "Pair is actively executing; unresolved delivery unchanged"}
        thread = getattr(self, "_manual_delivery_thread", None)
        if thread is not None and thread.is_alive():
            return {"ok": False, "error": "A manual delivery attempt is already in progress"}
        try:
            self._assert_operation_attribution(operation)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}
        thread = threading.Thread(
            target=self._deliver_unresolved_attempt, args=(dict(operation),),
            daemon=True, name="relayx-manual-delivery")
        self._manual_delivery_thread = thread
        thread.start()
        self._event("delivery", "Operator requested manual delivery of the pending payload; attempt started")
        return {"ok": True, "status": "delivering", "operation_id": operation["operation_id"]}

    def _deliver_unresolved_attempt(self, operation):
        operation_id = operation.get("operation_id")
        was_stopped = self.stop_event.is_set()
        was_manual_stop = self.manual_stop_requested
        # The submit paths loop on stop_event / manual-stop transport
        # validity; this operator-initiated attempt clears both for its
        # duration and restores them afterwards.
        self.stop_event.clear()
        self.manual_stop_requested = False
        try:
            receipt = None
            try:
                receipt = self._existing_unresolved_receipt(operation)
            except Exception as exc:  # noqa: BLE001 - a failed probe must not submit blind
                raise RuntimeError(f"receipt check failed ({exc}); not resending without proof") from exc
            if receipt:
                self._record_operator_intent("paused")
                self.state["receipt_ambiguous"] = None
                self.state["pending"] = operation
                self.confirm_delivery(operation, receipt)
                with self.lock:
                    self.state["phase"] = "paused"
                    self.state["paused_at"] = time.time()
                    self._save()
                self._persist_resume()
                self._event("delivery", "Pending payload had already reached its destination; receipt confirmed without resending")
                return
            operation = dict(operation)
            for stale in ("accepted_message_id", "acceptance_provenance", "accepted_at",
                          "prompt_message_id", "worker_response_baseline_id"):
                operation.pop(stale, None)
            operation["destination_baseline_ids"] = None
            operation["submission_attempted"] = False
            operation["stage"] = "preparing"
            operation.pop("reason", None)
            self._begin_operation(operation)
            self._submit_prepared_operation(operation)
            with self.lock:
                if not self.state.get("pending") and not self.state.get("unresolved"):
                    self.state["phase"] = "paused"
                    self.state["paused_at"] = time.time()
                    self._save()
            self._persist_resume()
            self._event("delivery", "Pending payload delivered by operator request; delivery confirmed")
        except Exception as exc:  # noqa: BLE001 - re-fence the same operation
            reason = f"Manual redelivery failed: {exc}"
            with self.lock:
                journal = self._read_pair_journal()
                current = journal.get("uncertain") or {}
                superseded = {row.get("operation_id") for row in journal.get("superseded_uncertain") or []}
                confirmed = {((row.get("operation") or {}).get("operation_id"))
                             for row in journal.get("confirmed_deliveries") or []}
                if operation_id not in superseded and operation_id not in confirmed:
                    journal["uncertain"] = {**self._journal_operation(operation), "reason": reason,
                                            "operator_redelivery_at": time.time()}
                    self._write_pair_journal(journal)
                self.state["pending"] = None
                if current.get("operation_id") == operation_id or operation_id not in superseded:
                    self.state["unresolved"] = {**operation, "reason": reason}
                self.state["phase"] = "unresolved"
                self._save()
            self._event("error", f"{reason}; delivery remains fenced", "error")
        finally:
            if was_stopped:
                self.stop_event.set()
            self.manual_stop_requested = was_manual_stop

    def verify_receipt(self, operation_id=None):
        """Operator break-in: read-only receipt verification for the fence.

        Confirms the preserved operation if its receipt is now observable
        (same guarantees as reconcile_uncertain: never resends, dispatches,
        or starts a run; leaves the pair paused). When no receipt is
        proven the fence is unchanged and the result says so.
        """
        operation_id = str(operation_id or "")
        operation = self._read_pair_journal().get("uncertain") or {}
        if not operation.get("operation_id"):
            return {"ok": False, "error": "No unresolved delivery to verify"}
        if operation_id and operation_id != operation["operation_id"]:
            return {"ok": False, "error": "operation id does not match the current unresolved delivery"}
        try:
            self._assert_operation_attribution(operation)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}
        result = self.reconcile_uncertain(operation["operation_id"])
        if result.get("ok"):
            self._event("delivery", "Operator verified the pending receipt; delivery confirmed without resending")
        return result

    def retry_now(self):
        """Operator break-in: retry the current step immediately.

        RelayX's automatic waits/backoffs (Planner wait deadline, browser
        failure backoff, endpoint cooldowns, parked-tab recheck, Worker
        connection retry and Worker stall wait) are cleared so the
        running loop retries extraction/delivery on its next iteration
        instead of after the deadline. When the pair is
        paused — or stopped with a persisted resume position — this
        resumes the remembered turn (extraction continues where it left
        off). A fenced delivery is not retried here: use
        deliver_unresolved / verify_receipt for that.
        """
        if self._shutting_down:
            return {"ok": False, "error": "Engine is shutting down"}
        with self.lock:
            if self.running:
                if self.state.get("unresolved") or self._unsafe_operation():
                    return {"ok": False,
                            "error": "Delivery is fenced — use Deliver pending payload or Verify receipt"}
                self._reset_flow_steps("retry")
                self._mark_flow_step("clear", "active")
                cleared = []
                views = [self.state] + [v for v in (self.state.get("endpoint_backoff") or {}).values()
                                        if isinstance(v, dict)]
                for view in views:
                    if view.get("planner_wait_deadline") is not None:
                        view["planner_wait_deadline"] = None
                        cleared.append("wait deadline")
                    if view.get("browser_failure_backoff"):
                        view["browser_failure_backoff"] = None
                        cleared.append("browser failure backoff")
                    if view.get("planner_backoff"):
                        view["planner_backoff"] = False
                        cleared.append("endpoint cooldown")
                if self.state.get("planner_tab_unresolved"):
                    self.state["planner_tab_next_check"] = 0
                    cleared.append("parked Planner tab recheck")
                if getattr(self, "worker_connection_retry_at", None):
                    self.worker_connection_retry_at = None
                    cleared.append("worker connection retry")
                if self.state.get("expected_speaker") == "worker" and (
                        getattr(self, "worker_wait_started_at", None) is not None
                        or getattr(self, "worker_recovery_attempted", False)):
                    self.worker_wait_started_at = None
                    self.worker_recovery_attempted = False
                    cleared.append("worker stall wait")
                clear_cooldowns = self._behavior("retry_clear_cooldowns", True)
                breaker = getattr(self.adapters, "clear_conversation_cooldown", None)
                if clear_cooldowns and callable(breaker) and self.planner_url:
                    try:
                        breaker(self.planner_url)
                        cleared.append("conversation cooldown")
                    except Exception:
                        pass
                if clear_cooldowns and time.time() - getattr(self, "_last_activity", time.time()) >= self.idle_ramp_after:
                    cleared.append("idle ramp")
                if clear_cooldowns:
                    self._last_activity = time.time()
                self._mark_flow_step("clear", "done",
                                     ", ".join(sorted(set(cleared))) or "nothing to clear")
                self._save()
                self._mark_flow_step("wake", "active")
                wake = getattr(self, "_wake_event", None)
                if wake is not None:
                    wake.set()
                self._mark_flow_step("wake", "done")
                detail = f" (cleared: {', '.join(sorted(set(cleared)))})" if cleared else ""
                self._event("recovery", f"Operator break-in: retrying the current step now{detail}")
                return {"ok": True, "status": "running", "cleared": sorted(set(cleared))}
        if self.state.get("phase") == "paused":
            return self.resume()
        if self._load_resume_record() is not None:
            with self.lock:
                self.state["phase"] = "paused"
            return self.resume()
        return {"ok": False,
                "error": "Nothing to retry: pair is stopped without a paused turn to continue. "
                         "Use Start fresh, or Deliver pending payload / Verify receipt for an unresolved delivery."}

    def clear_awaiting_worker(self):
        """Operator break-in for an awaiting-Worker fence.

        The confirmed Worker delivery's report never arrived (or is being
        abandoned by operator decision). Archives the awaiting record as
        journal evidence — nothing deleted, nothing resent — clears the
        fence, and pauses at the Planner boundary so Resume asks the
        Planner for the next prompt. Refuses while running or while a
        journaled uncertain delivery exists (that fence is
        deliver_unresolved / verify_receipt territory).
        """
        if self.running or self._shutting_down:
            return {"ok": False, "error": "Pair is actively executing; awaiting fence unchanged"}
        with self.lock:
            journal = self._read_pair_journal()
            if journal.get("uncertain"):
                return {"ok": False,
                        "error": "An unresolved delivery is fenced — use Deliver pending payload or Verify receipt"}
            awaiting = journal.get("awaiting_worker")
            if not awaiting:
                return {"ok": False, "error": "No awaiting Worker delivery to clear"}
            archived = list(journal.get("superseded_awaiting_worker") or [])
            archived.append({**awaiting, "superseded_at": time.time(),
                             "reason": "operator break-in; awaiting report discarded, evidence retained"})
            journal["superseded_awaiting_worker"] = archived[-50:]
            journal["awaiting_worker"] = None
            self._write_pair_journal(journal)
            self.state["pending"] = None
            self.state["unresolved"] = None
            self.state["expected_speaker"] = "planner"
            self.state["phase"] = "paused"
            self.state["paused_at"] = time.time()
            self._save()
        self._persist_resume()
        self._event("recovery",
                    "Operator discarded the awaiting Worker report; evidence retained; pair paused at the Planner boundary")
        return {"ok": True, "status": "paused"}

    def feed_awaiting_worker_report(self):
        """Operator break-in preserving a finished Worker report.

        The Worker already completed the confirmed assignment, but the
        relay stopped or paused before extracting its report. Archive
        the awaiting fence as evidence when one exists (nothing deleted,
        nothing resent), clear it expecting the Worker, pause, then
        Resume so the loop's normal Worker-turn extraction delivers the
        existing completed report to the Planner as a receipt-verified
        worker_to_planner operation and captures the Planner reply
        through the usual baseline — unlike Start fresh, which would
        kick off a new cycle blind to the report. With no awaiting
        fence, a stopped/paused pair whose Worker finished a turn beyond
        the last confirmed Planner-to-Worker handoff baseline feeds the
        same way. Refuses while running, while a journaled uncertain
        delivery exists, while the Worker is busy or question-blocked,
        or when no new completed report exists beyond the baseline.
        """
        if self.running or self._shutting_down:
            return {"ok": False,
                    "error": "Pair is already running; the loop will extract the Worker report itself"}
        with self.lock:
            journal = self._read_pair_journal()
            if journal.get("uncertain"):
                return {"ok": False,
                        "error": "An unresolved delivery is fenced — use Deliver pending payload or Verify receipt"}
            awaiting = journal.get("awaiting_worker")
            if not awaiting:
                last_confirmed = ((journal.get("last_confirmed") or {}).get("operation") or {})
                if last_confirmed.get("direction") != "planner_to_worker":
                    return {"ok": False,
                            "error": "No undelivered Worker report to feed: no confirmed Planner-to-Worker handoff baseline; use Start fresh"}
        try:
            snapshot = self._worker_snapshot()
        except Exception as exc:
            return {"ok": False, "error": f"Worker state unavailable: {exc}"}
        if isinstance(snapshot.get("pending_question"), dict):
            return {"ok": False,
                    "error": "Worker is blocked on a pending question; answer it before feeding a report"}
        if snapshot.get("busy"):
            return {"ok": False,
                    "error": "Worker is still executing; no completed report to feed yet"}
        msg = snapshot.get("latest_completed") or snapshot.get("latest")
        if (not isinstance(msg, dict) or not msg.get("completed")
                or msg.get("role") != "assistant" or not msg.get("id")
                or not str(msg.get("text") or "").strip()):
            return {"ok": False, "error": "No completed Worker report found to feed to Planner"}
        baselines = {(awaiting or {}).get("worker_response_baseline_id"),
                     self.state.get("last_worker_id"),
                     self.state.get("worker_response_baseline_id")}
        if msg.get("id") in baselines:
            return {"ok": False,
                    "error": "Latest Worker message is the pre-delivery baseline, not a new report"}
        with self.lock:
            journal = self._read_pair_journal()
            if journal.get("uncertain"):
                return {"ok": False,
                        "error": "An unresolved delivery is fenced — use Deliver pending payload or Verify receipt"}
            awaiting = journal.get("awaiting_worker")
            if awaiting:
                archived = list(journal.get("superseded_awaiting_worker") or [])
                archived.append({**awaiting, "superseded_at": time.time(),
                                 "reason": ("operator feed: finished Worker report preserved "
                                            "for Planner delivery via normal extraction"),
                                 "report_message_id": msg["id"]})
                journal["superseded_awaiting_worker"] = archived[-50:]
                journal["awaiting_worker"] = None
                self._write_pair_journal(journal)
            self.state["pending"] = None
            self.state["unresolved"] = None
            self.state["expected_speaker"] = "worker"
            self.state["phase"] = "paused"
            self.state["paused_at"] = time.time()
            self._save()
        self._persist_resume()
        self._event("worker",
                    "Operator preserved the finished Worker report for Planner delivery; resuming to extract it")
        try:
            resumed = self.resume()
        except Exception as exc:
            return {"ok": False, "status": "paused",
                    "report_message_id": msg["id"],
                    "error": (f"Report preserved and pair paused expecting Worker, but Resume failed: {exc}. "
                              "Resume manually to deliver the report")}
        if not resumed.get("ok"):
            return {"ok": False, "status": resumed.get("status"),
                    "report_message_id": msg["id"],
                    "error": ("Report preserved and pair paused expecting Worker, but Resume did not "
                              f"start ({resumed.get('status')}); Resume manually to deliver the report")}
        return {"ok": True, "status": "running", "report_message_id": msg["id"],
                "message": ("Finished Worker report will be delivered to Planner by the resumed "
                            "relay; the Planner reply will be captured normally")}

    def _planner_thread_messages(self, operation, url=None):
        return self._shared_read(
            "receipt",
            lambda: self.adapters.verify_delivery(url or self.planner_url, require_complete=False),
            extra=operation.get("operation_id"))

    def _receipt_from_messages(self, operation, messages, url=None):
        baseline_ids = operation.get("destination_baseline_ids")
        if not isinstance(baseline_ids, list):
            raise RuntimeError("Planner receipt baseline is missing for this session")
        return self.adapters.match_planner_receipt(messages, operation["text"],
            self._planner_conversation_id(url), baseline_ids)

    def _diagnose_send_observation(self, operation, messages, url=None):
        """One lightweight probe: report a send that appears not to have landed.

        Reuses the receipt observation already fetched this poll and reads the
        composer once. Never resends, refreshes, or advances state; the receipt
        deadline and the pending operation are untouched. Raw composer text is
        never logged or persisted.
        """
        read = getattr(self.adapters, "read_planner_draft", None)
        if not callable(read):
            return
        try:
            with self._browser_op("draft"):
                draft = read(url or self.planner_url)
        except BrowserOperationCancelled:
            raise
        except Exception:
            return
        if not isinstance(draft, str) or not self._planner_text_matches(draft, operation.get("text") or ""):
            return
        baseline = set(operation.get("destination_baseline_ids") or [])
        for row in messages or []:
            if not isinstance(row, dict):
                continue
            if row.get("id") and row.get("id") in baseline:
                continue
            if self._planner_text_matches(str(row.get("text") or ""), operation.get("text") or ""):
                return
        message = "Send not observed — composer intact, no matching receipt."
        with self.lock:
            self.state["send_diagnosis"] = {"message": message, "time": time.time(),
                                            "operation_id": operation.get("operation_id")}
            self._event("wait", message, "warning")
            self._record_recovery_request(
                "Planner send not observed: the exact payload is still in the composer and no matching post-baseline user message exists. Inspect the Planner tab; the relay keeps verifying the receipt and has not resent anything.",
                source="planner-send-unconfirmed",
                dedup_key=f"planner-send-unconfirmed:{operation.get('operation_id')}")
            self._save()

    def _clear_send_diagnosis(self, source="delayed"):
        current = self.state.get("send_diagnosis")
        if not current or current.get("state") == "confirmed":
            return
        # Keep the final observation source; no raw content is stored.
        self.state["send_diagnosis"] = {"state": "confirmed", "source": source,
                                        "time": time.time()}
        self._close_recovery_source(
            "planner-send-unconfirmed", decision="SELF_HEALED",
            note="Planner receipt confirmed; send observed")
        self._event("recovery", "Planner receipt confirmed; early send diagnosis cleared")

    def _planner_conversation_id(self, url=None):
        return urlparse(url or self.planner_url).path.rstrip("/").split("/")[-1]

    def _transport_identity(self, operation="submit", operation_id=None):
        """Full t2b identity for this engine's browser transports."""
        return {
            "project_id": self.project_id,
            "planner_url": self.planner_url,
            "worker_session": self.worker_session,
            "binding_id": _binding_id(self.planner_url, self.worker_session),
            "generation": self._master_epoch,
            "operation": operation,
            "operation_id": operation_id,
            "coalesce_key": operation_id,
        }

    def _note_transport_outcome(self, outcome, detail, record):
        note = getattr(self.adapters, "note_transport_outcome", None)
        if callable(note):
            try:
                note(outcome, detail, record)
            except Exception:
                pass

    def _note_transport_stage(self, stage):
        note = getattr(self.adapters, "note_transport_stage", None)
        if callable(note):
            try:
                note(stage)
            except Exception:
                pass

    def _browser_valid(self):
        """Lock-free validity check for a queued browser operation.

        Cancels stale work after Stop, a binding change, or a new
        execution generation (Resume/swap). Read-only: it must never take
        the engine lock while the transport condition is held.
        """
        binding = (self.planner_url, self.worker_session)
        run_started = self.state.get("run_started_at")
        epoch = self._master_epoch

        def valid():
            # Stop cancels queued work; Pause drains (it must still deliver a
            # pending report), so it is not a cancellation condition.
            if self.running and (self.manual_stop_requested or self.stop_event.is_set()):
                return False
            if (self.planner_url, self.worker_session) != binding:
                return False
            if self.state.get("run_started_at") != run_started:
                return False
            if self._master_epoch != epoch:
                return False
            return True
        return valid

    @contextlib.contextmanager
    def _browser_op(self, operation, operation_id=None, valid=None, stage=None, hold_timeout=None):
        if not self._requires_browser():
            # No ChatGPT endpoint in this pair: no queue, no transport, no tab.
            previous_op = getattr(self, "_current_browser_op", None)
            self._current_browser_op = {"name": operation, "started_at": time.time()}
            try:
                yield {"direct": True}
            finally:
                self._current_browser_op = previous_op
            return
        identity = self._transport_identity(operation, operation_id)
        timeout = (hold_timeout if hold_timeout is not None
                   else BROWSER_HOLD_TIMEOUTS.get(operation, TRANSPORT_HOLD_TIMEOUT))
        transport = getattr(self.adapters, "_transport", None)
        remaining = getattr(transport, "remaining_budget", None)
        if callable(remaining):
            budget = remaining()
            if budget is not None:
                if budget <= 0:
                    raise BrowserOperationCancelled(
                        "Browser operation deadline expired before nested call")
                # Nested operations inherit only the outer hold's remaining
                # budget; a 240s transaction cannot host another full 180s one.
                timeout = min(timeout, budget)
        with browser_operation(self.adapters, operation, identity,
                               valid if valid is not None else self._browser_valid(),
                               timeout) as record:
            if stage:
                self._note_transport_stage(stage)
            previous_op = getattr(self, "_current_browser_op", None)
            self._current_browser_op = {"name": operation, "started_at": time.time()}
            try:
                yield record
            except BrowserTerminationUnverified as exc:
                transport = getattr(self.adapters, "_transport", None)
                note = getattr(transport, "note_termination_unverified", None)
                if callable(note):
                    note(str(exc), pid=getattr(exc, "pid", None))
                raise
            finally:
                self._current_browser_op = previous_op

    def _worker_receipt(self, operation, session=None):
        session = session or self.worker_session
        messages = self.adapters.worker_destination_messages(session)
        baseline_ids = operation.get("destination_baseline_ids")
        if not isinstance(baseline_ids, list):
            raise RuntimeError("Worker receipt baseline is missing for this session")
        baseline = set(baseline_ids)
        matches = [row for row in messages if row.get("role") == "user" and row.get("id")
                   and row["id"] not in baseline and self._same_payload(operation["text"], row.get("text", ""))]
        if len(matches) > 1:
            raise RuntimeError("Multiple post-baseline Worker receipts match; delivery is unresolved")
        if not matches:
            return None
        return {"confirmed": True, "session_id": session,
                "destination_message_id": matches[0]["id"],
                "provenance": "opencode.session.export.user_message",
                "payload_sha256": operation["payload_sha256"],
                "payload_bytes": operation["payload_bytes"]}

    def _accepted_worker_receipt(self, operation, message_id, session=None):
        session = session or self.worker_session
        """Verify an adapter-reported accepted user message by identity.

        Acceptance is reported by the transport; this proves the exact bound
        session contains that exact message with the dispatched payload before
        the relay commits it. Worker execution is not awaited here.
        """
        baseline = set(operation.get("destination_baseline_ids") or [])
        deadline = time.monotonic() + self.receipt_timeout
        while True:
            messages = self.adapters.worker_destination_messages(session)
            matches = [row for row in messages if row.get("id") == message_id]
            if len(matches) > 1:
                raise RuntimeError("Multiple Worker messages share the accepted identity; delivery is unresolved")
            if matches:
                row = matches[0]
                if message_id in baseline:
                    raise RuntimeError("Accepted Worker message predates the delivery baseline; refusing to confirm")
                if row.get("role") != "user":
                    raise RuntimeError("Accepted Worker message is not a user message; delivery is unresolved")
                if not self._same_payload(operation["text"], row.get("text", "")):
                    raise RuntimeError("Accepted Worker message payload does not match the dispatched prompt; delivery is unresolved")
                return {"confirmed": True, "session_id": session,
                        "destination_message_id": message_id,
                        "provenance": "opencode.session.user_message",
                        "payload_sha256": operation["payload_sha256"],
                        "payload_bytes": operation["payload_bytes"]}
            if time.monotonic() >= deadline:
                raise RuntimeError("Worker accepted the prompt but the accepted message was not verifiable; delivery is unresolved")
            if self.stop_event.wait(min(self.receipt_poll_interval, max(0, deadline - time.monotonic()))):
                raise RuntimeError("Stopped while Worker acceptance was unconfirmed")

    def _submit_and_confirm_planner(self, operation, url=None, seat="planner"):
        target_url = url or self.planner_url
        if self._opencode_dispatch_gated():
            self._park_opencode_dispatch()
            return
        if seat == "planner" and self._planner_is_opencode():
            if not isinstance(operation.get("destination_baseline_ids"), list):
                # Pre-submission baseline of the Planner-seat session, exactly
                # like the browser path captures the conversation baseline.
                messages = self.adapters.worker_destination_messages(self.planner_session)
                operation["destination_baseline_ids"] = [
                    row.get("id") for row in messages if row.get("id")]
            return self._submit_and_confirm_worker(
                operation, session=self.planner_session, seat="planner")
        self._assert_operation_attribution(operation)
        if not operation.get("submission_mode"):
            # Captured once: a later settings toggle must not change how an
            # in-flight operation submits.
            operation["submission_mode"] = (
                "background" if getattr(self.adapters, "background_submit", False) else "foreground")
        if not operation.get("submission_method"):
            operation["submission_method"] = str(
                getattr(self.adapters, "background_method", "enter") or "enter")
        last_wait_phase = None
        probe_snapshot = None
        last_change = time.monotonic()
        busy_since = None
        busy_heartbeat_at = 0.0
        cleared_draft_sigs = set()
        confirmed = False
        readiness_failures = 0
        try:
            while not self.stop_event.is_set():
                if self._planner_cooldown_active(seat, target_url):
                    step = self._cooldown_step(seat, target_url)
                    if step in ("waiting", "limited"):
                        continue
                    if step == "stopped":
                        return
                    # recovered: continue with normal readiness
                try:
                    readiness = self._planner_readiness(operation["text"], url=target_url)
                except BrowserOperationCancelled:
                    return
                snapshot = (readiness.get("busy"), readiness.get("streaming"),
                            readiness.get("latest_message_is_assistant"),
                            readiness.get("composer_count"), readiness.get("composer_visible"),
                            readiness.get("composer_editable"), readiness.get("reason"))
                if snapshot != probe_snapshot:
                    probe_snapshot = snapshot
                    last_change = time.monotonic()
                if not readiness.get("ready") and self._readiness_idle_unanswered(readiness):
                    readiness = {**readiness, "ready": True, "busy": False}
                if readiness.get("ready") is True:
                    # Owned phases below: Phase A baseline/pre-receipt under a
                    # short receipt hold, Phase B submit+immediate under the
                    # submit hold. Readiness waits above stay unlocked so
                    # generation never blocks other projects.
                    frozen = {
                        "planner_url": self.planner_url,
                        "worker_session": self.worker_session,
                        "run_started_at": self.state.get("run_started_at"),
                        "epoch": self._master_epoch,
                    }
                    def _transport_valid():
                        # Lock-free snapshot read (see _BrowserTransport
                        # discipline): the join protocol guarantees bindings
                        # cannot change mid-transaction, and in-submit
                        # identity checks fail closed regardless.
                        if self.manual_stop_requested:
                            return False
                        if ((self.planner_url, self.worker_session)
                                != (frozen["planner_url"], frozen["worker_session"])):
                            return False
                        if self.state.get("run_started_at") != frozen["run_started_at"]:
                            return False
                        if self._master_epoch != frozen["epoch"]:
                            return False
                        return True
                    # Phase A (short receipt hold): baseline + pre-receipt
                    # check only, so other slots are not parked behind
                    # baseline reads. This pair's loop is the single writer
                    # to this conversation, so the captured baseline stays
                    # valid across the phase gap; _transport_valid is
                    # re-checked before the submit phase below.
                    transport_record = self.adapters.acquire_transport(
                        self._transport_identity("receipt", operation.get("operation_id")),
                        _transport_valid,
                        hold_timeout=BROWSER_HOLD_TIMEOUTS["receipt"])
                    if not transport_record:
                        # Invalidated while queued (stop / binding replacement /
                        # new run): never launch a stale submission. The loop
                        # re-evaluates below; a set stop event ends it.
                        if self.stop_event.wait(min(1.0, self.interval)):
                            return
                        continue
                    try:
                        # Capture the baseline only after Planner is ready, so manual
                        # Planner activity during the wait cannot look like our receipt.
                        baseline = self.adapters.verify_delivery(target_url, require_complete=True)
                        operation["destination_baseline_ids"] = self._stable_ids(baseline)
                        operation["stage"] = "prepared"
                        self._set_operation(operation, "verifying")
                        receipt = self._planner_receipt(operation, target_url)
                        if receipt is not None:
                            self.confirm_delivery(operation, receipt)
                            confirmed = True
                            self._clear_send_diagnosis()
                            self._note_transport_outcome("confirmed", "receipt_verified", transport_record)
                            return
                    finally:
                        self.adapters.release_transport()
                    if not _transport_valid():
                        if self.stop_event.wait(min(1.0, self.interval)):
                            return
                        continue
                    # Phase B (submit hold): submit + immediate observation.
                    transport_record = self.adapters.acquire_transport(
                        self._transport_identity("submit", operation.get("operation_id")),
                        _transport_valid,
                        hold_timeout=BROWSER_HOLD_TIMEOUTS["submit"])
                    if not transport_record:
                        if self.stop_event.wait(min(1.0, self.interval)):
                            return
                        continue
                    try:
                        operation["stage"] = "submitting"
                        # Once control enters the adapter submit boundary, an
                        # unclassified adapter failure must be held as an attempted
                        # delivery. The adapter may explicitly prove that no click
                        # occurred with PlannerNotReady below.
                        operation["submission_attempted"] = True
                        self._mark_prompt_recovery_sent(operation)
                        self._set_operation(operation, "submitting")
                        self._record_attempt(operation)
                        try:
                            submitted = self.adapters.submit_message(
                                target_url, operation["text"],
                                background=(operation.get("submission_mode") == "background"),
                                method=operation.get("submission_method"))
                        except PlannerNotReady as exc:
                            self._note_deferred(operation, str(exc))
                            self._note_transport_outcome("deferred", "planner_not_ready", transport_record)
                            # The final DOM guard caught a race after the read-only
                            # readiness poll. No click occurred, so wait and retry only
                            # the readiness check; never repeat an attempted send.
                            operation["submission_attempted"] = False
                            self._clear_prompt_recovery_sent(operation)
                            operation["stage"] = "waiting_for_planner_ready"
                            self._set_operation(operation, "waiting_for_planner_ready")
                            journal = self._read_pair_journal()
                            if (journal.get("uncertain") or {}).get("operation_id") == operation["operation_id"]:
                                journal["uncertain"] = None
                                self._write_pair_journal(journal)
                            last_wait_phase = None
                            if self.stop_event.wait(self.planner_ready_poll_interval):
                                return
                            continue
                        except PlannerSubmissionError as exc:
                            self._note_transport_outcome(
                                "uncertain" if exc.submission_attempted else "deferred",
                                "submission_uncertain" if exc.submission_attempted else "submission_not_attempted",
                                transport_record)
                            operation["submission_attempted"] = exc.submission_attempted
                            if not exc.submission_attempted:
                                self._clear_prompt_recovery_sent(operation)
                            raise
                        operation["stage"] = "verifying"
                        self._set_operation(operation, "verifying")
                        self._note_transport_stage("verifying")
                        if isinstance(submitted, dict) and submitted.get("filled_verified"):
                            self._event("delivery", "Payload filled; complete normalized composer content verified; verifying delivery receipt", "info")
                        immediate = (submitted.get("immediate_observation")
                                     if isinstance(submitted, dict) else None)
                        if isinstance(immediate, dict):
                            immediate_receipt = self._process_immediate_observation(
                                operation, immediate, target_url)
                            if immediate_receipt is not None:
                                self.confirm_delivery(operation, immediate_receipt)
                                confirmed = True
                                self._note_transport_outcome("confirmed", "immediate_receipt", transport_record)
                                return
                        method = submitted.get("method") if isinstance(submitted, dict) else None
                        self._event("delivery",
                                    f"Planner submission method: {method or 'send-click'} "
                                    f"({operation.get('submission_mode')} mode)", "info")
                    finally:
                        # Release on every exit path — success, uncertain,
                        # timeout, or stop. The receipt wait below runs
                        # outside ownership so a long wait never monopolizes
                        # the shared browser queue for other slots.
                        self.adapters.release_transport()
                    try:
                        receipt = self._wait_for_planner_receipt(operation, target_url, seat)
                    except Exception:
                        self._note_transport_outcome(
                            "uncertain",
                            "stopped_during_verification" if self.stop_event.is_set() else "receipt_unconfirmed",
                            transport_record)
                        raise
                    self.confirm_delivery(operation, receipt)
                    confirmed = True
                    self._note_transport_outcome("confirmed", "receipt_verified", transport_record)
                    return

                busy = bool(readiness.get("busy"))
                if busy:
                    if busy_since is None:
                        busy_since = time.monotonic()
                    busy_for = time.monotonic() - busy_since
                    # Generation can legitimately run a long time; back off the
                    # probe cadence and keep an audible heartbeat instead of an error.
                    base = self.planner_ready_poll_interval
                    probe_interval = base if busy_for < 120.0 else (max(base, 15.0) if busy_for < 300.0 else max(base, 30.0))
                    self.state["planner_wait_deadline"] = None
                else:
                    busy_since = None
                    probe_interval = self.planner_ready_poll_interval
                    if readiness.get("ready"):
                        readiness_failures = 0
                    else:
                        # Readiness backoff 5 -> 15 -> 30s: repeated failed
                        # probes must not re-enqueue at the fast cadence.
                        readiness_failures += 1
                        probe_interval = max(probe_interval, (5.0, 15.0, 30.0)[
                            min(readiness_failures, 3) - 1])
                    if "different unsent draft" in (readiness.get("reason") or ""):
                        if self._try_clear_attributed_stale_draft(operation, cleared_draft_sigs):
                            probe_snapshot = None
                            last_change = time.monotonic()
                            if self.stop_event.wait(probe_interval):
                                return
                            continue
                    # Wedged page: not busy, not ready, and nothing in the DOM
                    # changed for planner_stall_timeout. Fence as unanswerable;
                    # never infer delivery safety from an empty page.
                    if time.monotonic() - last_change > self.planner_stall_timeout:
                        raise PlannerReadinessTimeout(
                            "Planner page is not ready and is not generating; no DOM change observed for "
                            f"{int(self.planner_stall_timeout)}s; delivery was not attempted")
                phase = "waiting_for_planner_completion" if busy else "waiting_for_planner_ready"
                operation["submission_attempted"] = False
                operation["stage"] = "waiting_for_planner_ready"
                with self.lock:
                    changed = self.state.get("phase") != phase
                    self.state["pending"] = operation
                    self.state["phase"] = phase
                    self._save()
                    heartbeat_due = busy and time.monotonic() - busy_heartbeat_at >= 60.0
                    if changed or phase != last_wait_phase or heartbeat_due:
                        if busy:
                            message = ("Planner is generating; delivery queued and not sent"
                                       if operation["direction"] != "terminalbot_to_planner"
                                       else "Planner is generating after the prompt request")
                            message += f" ({int(busy_for // 60)}m elapsed)" if heartbeat_due else ""
                        elif operation["direction"] == "terminalbot_to_planner":
                            message = "Waiting for Planner readiness; prompt request not sent"
                        else:
                            message = "Waiting for Planner composer readiness; Worker report not sent"
                        reason = readiness.get("reason")
                        if reason and not busy:
                            message += f" ({reason})"
                        self._event("wait", message, "info")
                        if heartbeat_due:
                            busy_heartbeat_at = time.monotonic()
                last_wait_phase = phase
                if not busy:
                    self._note_deferred(operation, readiness.get("reason") or phase)
                if self.stop_event.wait(probe_interval):
                    return
        finally:
            # A confirmed delivery sets the Planner-response deadline in
            # confirm_delivery; clearing it here on the success exit would
            # park the loop in waiting_for_planner forever (no timeout, no
            # recovery) whenever Planner stayed silent. Only routes that
            # never confirmed may clear it.
            if not confirmed:
                with self.lock:
                    self.state["planner_wait_deadline"] = None
                    self._save()

    @staticmethod
    def _is_transient_receipt_tab_error(exc):
        """True for tab-availability races that can clear within the deadline.

        A reload can land the next receipt poll while the page is still
        hydrating; that transient state must not fence the delivery. Ambiguous
        tabs and non-hydration blocking reasons (login, error banner, rate
        limit) stay terminal so they fence immediately with their real reason.
        """
        if isinstance(exc, subprocess.TimeoutExpired):
            return True
        message = str(exc or "")
        if "Ambiguous Planner tabs" in message:
            return False
        return any(marker in message for marker in (
            "No healthy Planner tab for this conversation (unhydrated",
            "No healthy Planner tab for this conversation (unknown",
            "Planner tab DOM structure not recognized",
            "No Planner tab for this conversation",
            "Target page, context or browser has been closed",
            "Target closed",
        ))

    def _wait_for_planner_receipt(self, operation, url=None, seat="planner"):
        deadline = time.monotonic() + self.receipt_timeout
        refreshed = False
        early_checked = False
        started = time.monotonic()
        while True:
            if self._planner_cooldown_active(seat, url):
                # Suspend receipt verification during cooldown: no browser
                # operation, no refresh, no duplicate submission, and the
                # receipt deadline is paused rather than failed early. At
                # expiry this thread itself runs the one controlled reload.
                started = time.monotonic()
                step = self._cooldown_step(seat, url)
                deadline += time.monotonic() - started
                if step == "stopped":
                    raise RuntimeError("Stopped while Planner receipt was still unconfirmed")
                if step in ("waiting", "limited"):
                    continue
                # recovered: resume receipt verification below
            messages = None
            receipt = None
            transient_tab_error = False
            try:
                messages = self._planner_thread_messages(operation, url)
            except BrowserOperationCancelled:
                raise RuntimeError("Stopped while Planner receipt was still unconfirmed")
            except Exception as exc:
                if not self._is_transient_receipt_tab_error(exc):
                    raise
                # The tab is momentarily unavailable (typically the poll right
                # after the one permitted reload, before hydration finishes).
                # Keep polling until the deadline/refresh path decides; never
                # fence on a transient probe alone.
                transient_tab_error = True
            if messages is not None:
                try:
                    receipt = self._receipt_from_messages(operation, messages, url)
                except BrowserOperationCancelled:
                    raise RuntimeError("Stopped while Planner receipt was still unconfirmed")
            if receipt:
                self._clear_send_diagnosis()
                return receipt
            if (not early_checked and messages is not None
                    and time.monotonic() - started >= self.early_diagnosis_seconds):
                # One bounded diagnostic only: no resend, refresh or state
                # advancement, and the receipt deadline is preserved.
                early_checked = True
                self._diagnose_send_observation(operation, messages, url)
            if time.monotonic() >= deadline:
                if refreshed:
                    raise RuntimeError("Planner submission outcome is uncertain; unique receipt not observed after two verification windows and a page refresh")
                refresh = getattr(self.adapters, "refresh_planner", None)
                if refresh:
                    self._event("reload", "Planner reload via receipt-verification refresh")
                    try:
                        with self._browser_op("refresh"):
                            refresh(url or self.planner_url)
                    except BrowserOperationCancelled:
                        raise RuntimeError("Stopped while Planner receipt was still unconfirmed")
                    except Exception:
                        pass  # cooldown deferral: keep polling receipts; never fence on refresh alone
                refreshed = True
                deadline = time.monotonic() + self.receipt_timeout
                continue
            wait = min(self.receipt_poll_interval, max(0, deadline - time.monotonic()))
            if not early_checked:
                # Wake at the diagnostic threshold even when the normal receipt
                # poll interval is longer. The poll that follows is the next
                # regular receipt poll brought forward, not an extra request
                # count over the window.
                early_remaining = self.early_diagnosis_seconds - (time.monotonic() - started)
                if early_remaining > 0:
                    wait = min(wait, max(0.05, early_remaining))
            if transient_tab_error:
                # Re-probe promptly: hydration after a reload takes seconds,
                # not a whole receipt-poll interval.
                wait = min(wait, 5.0)
            if self.stop_event.wait(wait):
                raise RuntimeError("Stopped while Planner receipt was still unconfirmed")

    def _wait_for_worker_idle_before_submit(self, operation, session=None):
        session = session or self.worker_session
        """BE-01: Do not submit a Worker prompt/retry while the Worker
        session is actively busy on another turn.

        Polls on a fixed 5s cadence (tests may shrink it via
        ``receipt_poll_interval``). The bound is the existing
        no-progress stall bound (``worker_wait_timeout``): the clock
        resets whenever the observable progress tuple (session progress
        marker / latest completed id) changes, mirroring ``_worker_turn``.
        Expiry means "no observable progress for the bound", not Worker
        failure — a single long tool call can hold the tuple still — so
        expiry raises :class:`WorkerBusyNoProgress` and the loop handler
        preserves the provably-unsubmitted operation instead of fencing
        it. Stop or a pause requested before submission exits ``False``:
        nothing is ever submitted across a pause boundary.
        """
        state_fn = getattr(self.adapters, "worker_state", None)
        if not callable(state_fn):
            return True
        try:
            bound = float(getattr(self, "worker_wait_timeout", 3600.0))
        except (TypeError, ValueError):
            bound = 3600.0
        try:
            poll = min(5.0, max(0.05, float(getattr(self, "receipt_poll_interval", 5.0))))
        except (TypeError, ValueError):
            poll = 5.0
        warned = False
        progress_key = None
        last_progress = time.monotonic()
        while True:
            if self.stop_event.is_set() or self.pause_requested:
                return False
            try:
                ws = state_fn(session, cache_seconds=0.0) or {}
            except TypeError:
                ws = state_fn(session) or {}
            latest_completed = ws.get("latest_completed")
            completed_id = latest_completed.get("id") if isinstance(latest_completed, dict) else None
            key = (ws.get("progress_marker"), completed_id)
            if key != progress_key:
                progress_key = key
                last_progress = time.monotonic()
            if not ws.get("busy"):
                return True
            if not warned:
                self._event("wait", "Worker session is busy; deferring delivery until current turn finishes", "info")
                warned = True
            if time.monotonic() - last_progress >= max(0.0, bound):
                raise WorkerBusyNoProgress(
                    "Worker session remained busy with no observable progress; "
                    "delivery deferred before submission",
                    progress_marker=key[0], latest_completed_id=key[1])
            if self.stop_event.wait(poll):
                return False

    def _park_pending_paused(self, operation, reason):
        """Park the loop paused with a provably-unsubmitted pending op intact."""
        with self.lock:
            self.state["pending"] = operation
            self.state["unresolved"] = None
            if self.state.get("phase") not in (None, "paused"):
                self.state.setdefault("resumable_phase", self.state.get("phase"))
            self.state["phase"] = "paused"
            self.state["paused_at"] = time.time()
            self.pause_requested = True
            # Persist operator intent as "paused" BEFORE _save() so that
            # a crash between the write and the state-save still leaves the
            # journal's operator_intent as "paused", blocking auto-resume.
            self._record_operator_intent("paused")
            self._save()
        self._persist_resume()
        self._event("master", reason)

    def _handle_worker_busy_stall(self, operation, exc):
        """Escalate a busy-before-submit stall exactly once per episode.

        The episode latch is journaled before delegating, so it survives
        restart: an unchanged (operation, progress marker, latest
        completed id) tuple never escalates twice. RESOLVED returns to
        the wait with the same operation; every other outcome parks the
        pending operation paused for the operator. Returns True when the
        stall was handled here (the generic fence path must be skipped).
        """
        operation_id = operation.get("operation_id")
        marker = getattr(exc, "progress_marker", None)
        completed_id = getattr(exc, "latest_completed_id", None)
        with self.lock:
            journal = self._read_pair_journal()
            latch = journal.get("worker_busy_stall_episode") or {}
            if (latch.get("operation_id") == operation_id
                    and latch.get("progress_marker") == marker
                    and latch.get("latest_completed_id") == completed_id):
                episode_no = int(latch.get("episode_no") or 1)
                decision = latch.get("decision")
                already = True
            else:
                already = False
                episode_no = (int(latch.get("episode_no") or 0) + 1
                              if latch.get("operation_id") == operation_id else 1)
                journal["worker_busy_stall_episode"] = {
                    "operation_id": operation_id,
                    "progress_marker": marker,
                    "latest_completed_id": completed_id,
                    "episode_no": episode_no,
                    "decision": "pending",
                    "escalated_at": time.time(),
                }
                self._write_pair_journal(journal)
                self._event("master", f"Worker busy-before-submit stall escalated (episode {episode_no}); prepared operation preserved")
                self.state["phase"] = "master_worker_resolving"
                self._save()
        if already:
            self._park_pending_paused(
                operation,
                "Worker busy stall already escalated for this unchanged episode; "
                "pair parked paused with the prepared operation preserved")
            return True
        issue = ("Worker session remained busy with no observable progress; "
                 "prepared Planner prompt delivery deferred before submission "
                 f"(episode {episode_no})")
        result = self._delegate_to_master(
            issue, source="worker-busy-stall",
            dedup_key=f"worker-busy-stall:{operation_id}:{episode_no}")
        decision = self._master_decision(result)
        with self.lock:
            journal = self._read_pair_journal()
            latch = journal.get("worker_busy_stall_episode") or {}
            latch["decision"] = decision or "unverified"
            journal["worker_busy_stall_episode"] = latch
            self.master_issues.append({
                "time": time.time(), "issue": issue,
                "resolution": "resolved" if decision == "RESOLVED" else (decision or "unverified").lower()})
            self._write_pair_journal(journal)
            if decision == "RESOLVED":
                self.state["phase"] = "delivering_to_worker"
            self._save()
        if decision == "RESOLVED":
            self._event("master", "Recovery Agent decided the busy Worker may continue; prepared operation remains queued")
            return True
        self._park_pending_paused(
            operation,
            "Worker busy stall not resolved by Recovery Agent; pair parked "
            "paused with the prepared operation preserved")
        return True

    def _clear_worker_busy_stall_latch(self):
        """Operator Resume is the only manual latch reset (besides progress)."""
        try:
            with self.lock:
                journal = self._read_pair_journal()
                if "worker_busy_stall_episode" in journal:
                    del journal["worker_busy_stall_episode"]
                    self._write_pair_journal(journal)
        except Exception:
            pass

    def _next_ranked_model(self, current_model=None):
        """Return the next lower-ranked model when fallback is enabled, else None."""
        if not getattr(self, "model_fallback_enabled", False):
            return None
        ranked = [str(m).strip() for m in (getattr(self, "approved_worker_models", ()) or ()) if str(m).strip()]
        if not ranked:
            return None
        cur = str(current_model or "").strip()
        if not cur:
            return ranked[0]
        cur_base = cur.partition("#")[0].strip()
        for idx, entry in enumerate(ranked):
            if entry == cur or entry.partition("#")[0].strip() == cur_base:
                return ranked[idx + 1] if idx + 1 < len(ranked) else None
        return ranked[0]

    def try_model_fallback(self, reason="provider_quota", session=None):
        """Switch the Worker session to the next ranked model if fallback is on."""
        if not getattr(self, "model_fallback_enabled", False):
            return None
        target_session = session or getattr(self, "worker_session", None)
        if not target_session:
            return None
        current = getattr(self, "worker_model", None)
        if not current:
            getter = getattr(self.adapters, "session_model", None)
            if callable(getter):
                try:
                    current = getter(target_session)
                except Exception:
                    current = None
        next_model = self._next_ranked_model(current)
        if not next_model or next_model == current:
            return None
        tester = getattr(self, "model_test_callback", None)
        if not callable(tester):
            self._event(
                "worker_model_fallback_failed",
                f"Auto-fallback to {next_model} was not applied ({reason}): "
                "no model-test verifier is configured.", "error")
            return None
        try:
            probe = tester(next_model)
            if not isinstance(probe, dict) or not probe.get("ok"):
                detail = str((probe or {}).get("detail") or "model-test probe failed") \
                    if isinstance(probe, dict) else "model-test probe returned no result"
                self._event(
                    "worker_model_fallback_failed",
                    f"Auto-fallback to {next_model} was not applied ({reason}): "
                    f"model-test verification failed: {detail[:220]}", "error")
                return None
        except Exception as exc:
            self._event(
                "worker_model_fallback_failed",
                f"Auto-fallback to {next_model} was not applied ({reason}): "
                f"model-test verification errored: {str(exc)[:220]}", "error")
            return None
        setter = getattr(self.adapters, "set_session_model", None)
        if not callable(setter):
            return None
        try:
            setter(target_session, next_model)
        except Exception as exc:
            self._event("worker_model_fallback_failed",
                        f"Auto-fallback to {next_model} failed ({reason}): {exc}", "error")
            return None
        self.worker_model = next_model
        self._event("worker_model_fallback",
                    f"Auto-fallback switched Worker model to {next_model} ({reason}; previous: {current or 'default'}).")
        return next_model

    def _worker_prompt_message_id(self, operation, session=None):
        session = session or self.worker_session
        """Deterministic client message identity for idempotent HTTP submission.

        Scoped by Worker session and operation identity, so a retry of the
        same operation reuses the id (the API returns the original item) and
        the same id can never be replayed into a different session.
        """
        seed = (f"{session}\0{operation.get('operation_id') or ''}"
                f"\0{operation.get('payload_sha256') or ''}")
        return "msg_" + hashlib.sha256(seed.encode("utf8")).hexdigest()[:24]

    def _refresh_worker_baselines_after_wait(self, operation, session):
        """Re-snapshot Worker baselines immediately before submission.

        Baselines captured when the Planner prompt was extracted go stale
        while the busy wait runs: the previous Worker turn may complete
        in between. Refreshing here keeps that report from being mistaken
        for this prompt's response, and records it in the journal as a
        preserved unforwarded report for later reconciliation instead of
        silently baselining it away. Routing it to the Planner (report-
        first turn precedence) is Catch/future scope, not Job A.
        """
        try:
            ws = self.adapters.worker_state(session, cache_seconds=0.0) or {}
        except TypeError:
            ws = self.adapters.worker_state(session) or {}
        latest = ws.get("latest_completed") if isinstance(ws, dict) else None
        new_id = latest.get("id") if isinstance(latest, dict) else None
        previous = (operation.get("worker_response_baseline_id")
                    or self.state.get("last_worker_id"))
        if new_id and new_id != previous:
            # Preserve even with no initial baseline: any completed report
            # visible now predates this prompt's submission, so it cannot
            # be its response. The only exception is a report already
            # confirmed as forwarded (last_worker_id / last confirmed
            # turn / a worker_to_planner confirmation entry).
            text = latest.get("text") or ""
            preserved_now = False
            with self.lock:
                journal = self._read_pair_journal()
                already_forwarded = (
                    new_id == self.state.get("last_worker_id")
                    or (self.state.get("last_confirmed_turn") or {}).get("worker_id") == new_id
                    or any(isinstance(row, dict)
                           and (row.get("operation") or {}).get("direction") == "worker_to_planner"
                           and (row.get("operation") or {}).get("source_id") == new_id
                           for row in (journal.get("confirmed_deliveries") or [])))
                if not already_forwarded:
                    preserved = list(journal.get("preserved_worker_reports") or [])
                    if not any(isinstance(row, dict) and row.get("message_id") == new_id
                               for row in preserved):
                        preserved.append({
                            "message_id": new_id,
                            "text_sha256": hashlib.sha256(text.encode()).hexdigest() if text else None,
                            "previous_baseline_id": previous,
                            "operation_id": operation.get("operation_id"),
                            "preserved_at": time.time(),
                            "reason": "worker report completed during busy wait; preserved for reconciliation, not delivered as response to the pending prompt",
                        })
                        journal["preserved_worker_reports"] = preserved[-50:]
                        self._write_pair_journal(journal)
                        preserved_now = True
            if preserved_now:
                self._event("wait", "Worker completed a previous-turn report during the busy wait; preserved in journal for reconciliation (not forwarded as the new prompt's response)", "warning")
        operation["worker_response_baseline_id"] = new_id or previous
        operation["destination_baseline_ids"] = self._worker_destination_ids()

    def _submit_and_confirm_worker(self, operation, session=None, seat="worker"):
        if seat == "worker" and self._opencode_dispatch_gated():
            self._park_opencode_dispatch()
            return
        if seat == "worker" and self.worker_kind == "chatgpt":
            # Same browser transaction as the Planner seat, scoped to this
            # Worker endpoint; direction-specific confirmation stays in
            # confirm_delivery.
            return self._submit_and_confirm_planner(
                operation, url=self.worker_url, seat="worker")
        session = session or self.worker_session
        label = "Worker" if seat == "worker" else "Planner"
        self._assert_operation_attribution(operation)
        if self.stop_event.is_set():
            return
        if not self._wait_for_worker_idle_before_submit(operation, session=session):
            return
        if seat == "worker":
            self._refresh_worker_baselines_after_wait(operation, session)
        # Persist the client message identity before any submission: a crash or
        # timeout must leave the exact idempotency key in the journal.
        operation["prompt_message_id"] = self._worker_prompt_message_id(operation, session=session)
        operation["submission_attempted"] = True
        operation["stage"] = "submitting"
        self._set_operation(operation, "submitting")
        self._record_attempt(operation)
        delivery_kwargs = {}
        if seat == "worker" and getattr(self, "worker_model", None):
            delivery_kwargs["model"] = self.worker_model
        try:
            acceptance = self.adapters.deliver_worker(session, operation["text"],
                                                      message_id=operation["prompt_message_id"],
                                                      **delivery_kwargs)
        except Exception as exc:
            if seat == "worker" and getattr(self, "model_fallback_enabled", False):
                msg_low = str(exc).lower()
                matched = next(
                    (tag for tag, markers in (
                        ("provider_quota", ("provider_quota", "usage_limit_reached", "quota", "usage limit")),
                        ("provider_rate_limit", ("provider_rate_limit", "rate limit", "rate-limit", "429")),
                        ("context_limit", ("context_limit", "context_length", "context length", "token limit")),
                    ) if any(m in msg_low for m in markers)),
                    None,
                )
                if matched:
                    self.try_model_fallback(reason=matched, session=session)
            raise
        if isinstance(acceptance, dict) and acceptance.get("accepted"):
            message_id = acceptance.get("destination_message_id")
            if not message_id:
                raise RuntimeError(f"{label} accepted the prompt without a message identity; delivery is unresolved")
            operation["acceptance_provenance"] = acceptance.get("provenance") or "worker.accepted"
            # Persist the accepted identity before verifying it: a crash here
            # must leave the exact message ID in evidence, never just an
            # attempted send with no destination.
            operation["accepted_message_id"] = message_id
            operation["accepted_at"] = time.time()
            operation["stage"] = "verifying"
            self._set_operation(operation, "verifying")
            receipt = self._accepted_worker_receipt(operation, message_id, session=session)
            # From here the Worker may execute independently. Track the
            # acceptance so an idle Worker (no new assistant message yet)
            # uses the bounded Worker wait/recovery path instead of parking.
            if seat == "worker":
                self.state["worker_acceptance"] = {
                    "message_id": message_id,
                    "baseline_id": operation.get("worker_response_baseline_id"),
                    "accepted_at": time.time(),
                }
            self.confirm_delivery(operation, receipt)
            return
        operation["stage"] = "verifying"
        self._set_operation(operation, "verifying")
        deadline = time.monotonic() + self.receipt_timeout
        while True:
            receipt = self._worker_receipt(operation, session=session)
            if receipt:
                self.confirm_delivery(operation, receipt)
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{label} completed without a unique destination receipt; delivery is unresolved")
            if self.stop_event.wait(min(self.receipt_poll_interval, max(0, deadline - time.monotonic()))):
                raise RuntimeError("Stopped while Worker delivery receipt was unconfirmed")

    def _submit_prepared_operation(self, operation):
        if operation["direction"] in ("worker_to_planner", "terminalbot_to_planner"):
            return self._submit_and_confirm_planner(operation)
        return self._submit_and_confirm_worker(operation)

    def confirm_delivery(self, operation, receipt):
        """Commit one uniquely verified receipt and advance this session's turn.

        Durable first: one atomic journal replacement carries the confirmation
        evidence, consumed watermarks, expected speaker, cycle advancement and
        engine_resume. In-memory state advances only after that write commits.
        """
        if not receipt or receipt.get("confirmed") is not True or not receipt.get("destination_message_id"):
            raise RuntimeError("A stable destination receipt is required to commit delivery")
        ambiguous = self.state.get("receipt_ambiguous")
        if isinstance(ambiguous, dict) and ambiguous.get("operation_id") == operation.get("operation_id"):
            # Established ambiguity is never erased by a later partial read.
            raise RuntimeError("Receipt evidence was ambiguous earlier; explicit reconciliation is required")
        with self.lock:
            if self.state.get("last_confirmed_operation_id") == operation["operation_id"]:
                return
            active = self.state.get("pending") or self.state.get("unresolved")
            if not active or active.get("operation_id") != operation["operation_id"]:
                raise RuntimeError("Operation identity changed before receipt commit")
            updates = self._confirmation_updates(operation, receipt)
            revision = self._journal_revision()
            self._record_confirmed(operation, receipt, state_overrides=updates,
                                   expected_revision=revision)
            self._apply_confirmed_state(operation, updates)
            message = ("Planner → Worker delivery confirmed" if operation["direction"] == "planner_to_worker"
                       else "RelayX → Planner prompt request confirmed" if operation["direction"] == "terminalbot_to_planner"
                       else "Worker → Planner delivery confirmed; turn advanced")
            self._event("delivery", message)
            self._observe_loopguard(operation)

    @staticmethod
    def _project_name_from_url(url):
        match = re.search(r"/g-p-[0-9a-fA-F]{10,}-([^/?#]+)", urlparse(url or "").path)
        return match.group(1).replace("-", " ") if match else "this project"

    # One role line per fixed slot: the relay rules below are shared,
    # but a Reviewer/Misc Planner must not read the kickoff as a generic
    # Development work stream.
    _SLOT_KICKOFF_LINES = {
        "development": "This slot is Development: the main implementation work stream for this project.",
        "misc": "This slot is Misc works: miscellaneous, non-core tasks for this project as defined in this conversation. Keep to misc scope unless the owner directs otherwise.",
        "reviewer": "This slot is Reviewer: the review work stream for this project. Direct the worker to review, verify, and test changes; do not start new implementation work unless the owner directs it here.",
    }

    def _startup_kickoff_text(self):
        override = getattr(self, "_kickoff_prompt_override", None)
        if override:
            return override
        behavior = getattr(self, "engine_behavior", None) or {}
        standing = behavior.get("kickoff_prompt_text")
        if standing:
            return standing
        return self._default_kickoff_text()

    def _default_kickoff_text(self):
        project = self._project_name_from_url(self.planner_url)
        slot_line = self._SLOT_KICKOFF_LINES.get(str(getattr(self, "slot", "") or "").lower())
        slot_text = f"\n{slot_line}" if slot_line else ""
        return f"""Let's start working for {project}, I will work as relay between you/planner and worker.{slot_text} Follow rules for being in relay automation with worker.
1. Don't fall into loops with worker.
2. Answer with prompt only for worker report.
3. Manage job queues and priorities.
4. Decide git handling and time to commit and push.
5. Working folder and permissions assign to worker as per your contract with owner.
6. Don't try to invent unnecessary features or subsystems that does not solve the real problems.
7. Keep aligned to goal and milestones.

Based on priorities and queue, prompt please."""

    def _send_startup_kickoff(self):
        if self._opencode_dispatch_gated():
            self._mark_start_step("kickoff", "pending", "Deferred — dispatch gated")
            self._park_opencode_dispatch()
            return
        text = self._startup_kickoff_text()
        operation = self._new_operation("terminalbot_to_planner", f"kickoff-{int(time.time())}", text)
        operation["stage"] = "requesting_kickoff"
        self._event("extract", "Fresh start; requesting the next Worker prompt from Planner")
        self._begin_operation(operation)
        self._mark_start_step("kickoff", "active")
        try:
            self._submit_and_confirm_planner(operation)
        except Exception as exc:
            self._mark_start_step("kickoff", "failed", str(exc)[:160])
            raise
        self._mark_start_step("kickoff", "done")
        self._kickoff_prompt_override = None

    def _defer_kickoff_for_busy_worker(self):
        """Re-check Worker activity immediately before a fresh-start kickoff.

        Admission checks once, but the Worker can become busy between that
        check and the kickoff send. If it is busy now, continue its running
        turn (same state as the admission busy branch) instead of asking the
        Planner for more work. Returns True when the kickoff was deferred.
        """
        state_fn = getattr(self.adapters, "worker_state", None)
        if not callable(state_fn):
            return False
        try:
            worker_state = state_fn(self.worker_session, cache_seconds=0.0) or {}
        except TypeError:
            worker_state = state_fn(self.worker_session) or {}
        if not worker_state.get("busy"):
            return False
        latest_worker = worker_state.get("latest_completed")
        self.state["expected_speaker"] = "worker"
        self.state["phase"] = "waiting_for_worker"
        self.state["planner_wait_deadline"] = None
        self.state["worker_response_baseline_id"] = latest_worker.get("id") if latest_worker else None
        self._event("wait", "Worker session is busy; fresh-start kickoff deferred until the current turn finishes", "info")
        self._mark_start_step("kickoff", "pending", "Deferred — Worker busy; continuing its turn")
        return True

    def _park_idle(self, reason):
        """Wait indefinitely for the Planner; no deadline-driven reloads."""
        with self.lock:
            self.state["phase"] = "waiting_for_planner"
            self.state["planner_wait_deadline"] = None
            self._save()
        self._event("wait", reason, "info")

    def _trigger_planner_recovery(self, reason="recovery"):
        """Recover Planner locally before escalating to the Recovery Agent."""
        self._reset_flow_steps("recovery_planner")
        self._mark_flow_step("recover", "active", reason)
        try:
            return self._trigger_planner_recovery_inner(reason)
        finally:
            self._mark_flow_step("recover", "done",
                                 f"phase={self.state.get('phase')}")

    def _trigger_planner_recovery_inner(self, reason="recovery"):
        if self.stop_event.is_set():
            return
        if self._planner_is_opencode():
            if self.state.get("opencode_recovery_reason") != reason:
                with self.lock:
                    self.state["opencode_recovery_reason"] = reason
                    self._save()
                self._event("recovery",
                            f"Planner recovery is browser-specific and skipped for the "
                            f"OpenCode Planner seat (trigger={reason})", "info")
            return
        if self._planner_cooldown_active():
            # Conversation-scoped backoff (429 / repeated extraction
            # timeouts): no refresh, reopen, retry, or Planner prompt here.
            # Other conversations are separate engines and keep running.
            self._hold_planner_backoff()
            return

        queued_operation = self.state.get("pending")
        if (queued_operation and (queued_operation.get("direction") != "worker_to_planner"
                                  or queued_operation.get("submission_attempted"))):
            return
        self.planner_recovery_attempts += 1
        # NOTE: no pre-refresh skip here. When recovery runs, its backoff
        # deadline has already expired, so this refresh is the single
        # permitted reload attempt for the window; the shared adapter
        # guard still blocks it if a concurrent extract just observed the
        # load limit, and the post-refresh check below parks doubled.
        try:
            refresh = getattr(self.adapters, "refresh_planner", None)
            if refresh:
                self._event("reload", f"Planner reload via recovery refresh (trigger={reason}, attempt={self.planner_recovery_attempts})")
                try:
                    with self._browser_op("refresh"):
                        refresh(self.planner_url)
                except BrowserOperationCancelled:
                    return
                except Exception:
                    if self.planner_recovery_attempts < 2:
                        raise
                    reopen = getattr(self.adapters, "reopen_planner", None)
                    if not reopen:
                        raise
                    self._event("reload", f"Planner reopen via recovery (trigger={reason}, attempt={self.planner_recovery_attempts})")
                    with self._browser_op("reopen"):
                        reopen(self.planner_url)
            try:
                with self._browser_op("extract"):
                    latest = self.adapters.planner_latest(self.planner_url)
            except subprocess.TimeoutExpired as exc:
                detail = exc.stderr or exc.output or ""
                if isinstance(detail, bytes):
                    detail = detail.decode("utf8", "replace")
                self._note_planner_backoff(detail=detail)
                return
            if latest and (latest.get("load_limited") or latest.get("rate_limited")):
                # Still limited after the one refresh: enter/advance the
                # conversation cooldown and stop acting on it.
                self._note_planner_backoff(detail="ChatGPT temporary load limit")
                return
            if self.state.get("planner_backoff") or self._planner_cooldown_active():
                # Verified recovery: reset the conversation cooldown.
                with self.lock:
                    self.state["planner_backoff"] = False
                    self.state["planner_backoff_seconds"] = 0.0
                    self.state["planner_backoff_attempt"] = 0
                    self.state["planner_backoff_recovery_done"] = False
                    self._save()
                breaker = getattr(self.adapters, "clear_conversation_cooldown", None)
                if callable(breaker):
                    try:
                        breaker(self.planner_url)
                    except Exception:
                        pass
                self._event("recovery", "Planner conversation recovered; cooldown reset")
            readiness = self._planner_readiness()
            latest_blocks = latest.get("writing_blocks") if latest else None
            latest_prompts = [block.strip() for block in latest_blocks
                              if isinstance(block, str) and block.strip()] if isinstance(latest_blocks, list) else []
            if (latest and latest.get("id") == self.state.get("last_planner_id")
                    and len(latest_prompts) == 1
                    and self._payload_fingerprint(latest_prompts[0])[0] in self.dispatched_planner_payloads):
                with self.lock:
                    self.state["phase"] = "waiting_for_planner"
                    self.state["duplicate_prompt_sha256"] = self._payload_fingerprint(latest_prompts[0])[0]
                    self.state["duplicate_prompt_id"] = latest.get("id")
                    # No response is outstanding for a suppressed duplicate:
                    # keep no deadline so idle polling can ramp down.
                    self.state["planner_wait_deadline"] = None
                    self._event("duplicate", "Duplicate Planner prompt suppressed; awaiting a new Planner response", "warning")
                    self._save()
                return
            if latest and latest.get("id") != self.state.get("last_planner_id"):
                self._event("recovery", "Planner refresh revealed a new response; processing it")
                if queued_operation:
                    self._submit_and_confirm_planner(queued_operation)
                else:
                    self._planner_turn()
                return
            if not readiness.get("ready") and self.planner_recovery_attempts >= 2:
                # Reopen only for a demonstrably unusable tab (no rendered
                # conversation at all). Slow hydration or a temporarily
                # missing composer after a successful refresh is not, by
                # itself, a reason for another full load.
                tab_unusable = latest is None or not latest.get("id")
                reopen = getattr(self.adapters, "reopen_planner", None) if tab_unusable else None
                if reopen:
                    self._event("reload", f"Planner reopen via recovery readiness failure (trigger={reason}, attempt={self.planner_recovery_attempts})")
                    with self._browser_op("reopen"):
                        reopen(self.planner_url)
                    with self._browser_op("extract"):
                        latest = self.adapters.planner_latest(self.planner_url)
                    readiness = self._planner_readiness()
                    if latest and latest.get("id") != self.state.get("last_planner_id"):
                        self._event("recovery", "Planner reopen revealed a new response; processing it")
                        if queued_operation:
                            self._submit_and_confirm_planner(queued_operation)
                        else:
                            self._planner_turn()
                        return
            if readiness.get("busy"):
                with self.lock:
                    self.state["phase"] = "waiting_for_planner_completion"
                    self._event("wait", "Planner recovery found Planner still generating", "info")
                return
            if readiness.get("ready"):
                if queued_operation:
                    self._submit_and_confirm_planner(queued_operation)
                    return
                pending = self.state.get("pending") or {}
                if (latest and latest.get("id") == self.state.get("last_planner_id")
                        and pending.get("direction") not in ("worker_to_planner", "terminalbot_to_planner")
                        and not self.state.get("awaiting_planner_response")):
                    # The conversation is healthy and idle: no recovery prompt.
                    self._park_idle("Planner is idle; no recovery prompt sent")
                    return
                request_key = (self.state.get("last_planner_id"), self.state.get("last_confirmed_operation_id"))
                if request_key in self.planner_recovery_requests:
                    self._park_idle("Planner recovery already requested for this turn; awaiting new evidence")
                    return
                prompt = "Prompt, please. You can resend the prompt if the report is not received by you."
                operation = self._new_operation("terminalbot_to_planner",
                                                f"planner-recovery-{int(time.time())}", prompt)
                self.planner_recovery_requests.add(request_key)
                self._begin_operation(operation)
                operation["stage"] = "requesting_planner_recovery"
                self._event("recovery", "Planner response window exceeded; requesting the next job")
                self._submit_and_confirm_planner(operation)
                return
            raise RuntimeError(readiness.get("reason") or "Planner remained unavailable after local recovery")
        except BrowserOperationCancelled:
            # Stop/Pause/binding change invalidated a queued browser
            # operation: end quietly, the loop's lifecycle owns the rest.
            return
        except Exception as exc:
            if self.planner_recovery_attempts < 3 or not self.master_worker_session:
                with self.lock:
                    self.state["phase"] = "planner_recovery_wait"
                    pending = self.state.get("pending") or {}
                    outstanding = (pending.get("direction") in ("worker_to_planner", "terminalbot_to_planner")
                                   or bool(self.state.get("awaiting_planner_response")))
                    self.state["planner_wait_deadline"] = (
                        time.time() + self.planner_wait_timeout if outstanding else None)
                    self._event("recovery", f"Local Planner recovery failed; retrying locally: {exc}", "warning")
                    if not self.master_worker_session and self.planner_recovery_attempts >= 3:
                        self._record_recovery_request(
                            "Local Planner recovery failed after refresh, reopen, and readiness checks and no Recovery Agent is configured: " + str(exc),
                            source="planner-recovery", dedup_key=f"planner-recovery:{self.state.get('last_planner_id')}")
                        self._event("master", "Recovery Agent unavailable; operator intervention required", "error")
                return
            issue = ("Local Planner recovery failed after refresh, reopen, and readiness checks. "
                     f"Diagnose connectivity/tab state without dispatching a Worker job: {exc}")
            self._event("master", f"Escalating Planner recovery after local attempts: {exc}", "warning")
            result = self._delegate_to_master(issue, source="planner-recovery",
                                              dedup_key=f"planner-recovery:{self.state.get('last_planner_id')}")
            with self.lock:
                ok = self._master_decision(result) == "RESOLVED"
                self.master_issues.append({"time": time.time(), "issue": issue,
                                           "resolution": "local-recovery-escalated" if ok else "recovery-failed"})
                self.state["phase"] = "planner_recovery_wait"
                self.state["planner_wait_deadline"] = time.time() + self.planner_wait_timeout
                self._save()

    def _recover_stalled_worker(self, elapsed):
        issue = (f"Worker progress has been unverifiable for {int(elapsed)} seconds. "
                 "Inspect the active Worker session, determine whether it is progressing "
                 "or stalled, and take safe recovery action. Do not discard work.")
        self._reset_flow_steps("recovery_worker")
        self._mark_flow_step("delegate", "active")
        with self.lock:
            self.state["phase"] = "master_worker_resolving"
            self._event("recovery", "Worker progress unverifiable for one hour; asking Recovery Agent to inspect", "warning")
            self._save()
        result = self._delegate_to_master(issue, source="worker-stall",
                                          dedup_key=f"worker-stall:{self.worker_session}")
        self._mark_flow_step("delegate", "done")
        self._mark_flow_step("decision", "active")
        with self.lock:
            ok = self._master_decision(result) == "RESOLVED"
            self._mark_flow_step("decision", "done", "RESOLVED" if ok else "not resolved")
            self.master_issues.append({"time": time.time(), "issue": issue,
                                       "resolution": "worker-inspection-complete" if ok else "worker-inspection-failed"})
            self._event("master", "Recovery Agent completed Worker stall inspection" if ok
                        else "Recovery Agent could not complete Worker stall inspection",
                        "info" if ok else "error")
            self.state["phase"] = "waiting_for_worker"
            self._save()

    RECOVERY_REQUESTS_LIMIT = 20

    def _load_recovery_requests(self):
        try:
            journal = self._read_pair_journal()
        except Exception:
            return []
        return list(journal.get("recovery_requests") or [])[-self.RECOVERY_REQUESTS_LIMIT:]

    def _store_recovery_requests(self, requests):
        with self.lock:
            journal = self._read_pair_journal()
            journal["recovery_requests"] = list(requests)[-self.RECOVERY_REQUESTS_LIMIT:]
            self._write_pair_journal(journal)
            self.recovery_requests = list(journal["recovery_requests"])

    def _record_recovery_request(self, issue_text, source="issue-escalation", dedup_key=None):
        """Persist a situation the Recovery Agent and the operator can both act on."""
        key = str(dedup_key if dedup_key is not None else issue_text)
        issue_id = hashlib.sha256(key.encode()).hexdigest()
        try:
            journal = self._read_pair_journal()
        except Exception:
            return None
        requests = list(journal.get("recovery_requests") or [])
        for request in requests:
            if request.get("id") == issue_id and request.get("status") == "open":
                self.recovery_requests = requests[-self.RECOVERY_REQUESTS_LIMIT:]
                return request
        operation = self.state.get("pending") or self.state.get("unresolved") or {}
        request = {
            "id": issue_id,
            "time": time.time(),
            "updated_at": time.time(),
            "issue": str(issue_text),
            "source": source,
            "phase": self.state.get("phase"),
            "operation_id": operation.get("operation_id") if isinstance(operation, dict) else None,
            "planner_url": self.planner_url,
            "worker_session": self.worker_session,
            "recovery_agent": self.master_worker_session or None,
            "agent_status": "pending" if self.master_worker_session else "not-configured",
            "status": "open",
            "assignee": "recovery_agent" if self.master_worker_session else "operator",
            "decision": None,
            "actor": None,
            "note": None,
        }
        requests = [r for r in requests if r.get("id") != issue_id] + [request]
        self._store_recovery_requests(requests)
        return request

    def _update_recovery_request(self, issue_id, **fields):
        with self.lock:
            requests = [dict(r) for r in self.recovery_requests]
            found = None
            for request in requests:
                if request.get("id") == issue_id:
                    request.update(fields)
                    request["updated_at"] = time.time()
                    found = request
                    break
            if found is None:
                return None
            self._store_recovery_requests(requests)
            return found

    def _close_recovery_source(self, source, decision="SELF_HEALED",
                               note="The engine observed the situation no longer applies"):
        """Close self-healed requests only; delivery state and fences are untouched."""
        with self.lock:
            open_ids = {r.get("id") for r in self.recovery_requests
                        if r.get("status") == "open" and r.get("source") == source}
            if not open_ids:
                return []
            now = time.time()
            requests = [(dict(request, status="closed", decision=decision, actor="engine",
                              note=note, closed_at=now)
                         if request.get("id") in open_ids else request)
                        for request in self.recovery_requests]
            self._store_recovery_requests(requests)
            return sorted(open_ids)

    def set_worker_model(self, model):
        """Operator break-in: change the Worker session model for later deliveries.

        The dashboard operator is the authority here, so any well-formed
        provider/model is accepted (the approved allowlist governs
        Recovery-Agent auto-switch guidance, not an explicit operator
        choice). The change is applied to the OpenCode session itself
        (POST /api/session/{id}/model) so HTTP-prompt deliveries inherit
        it, persisted in the pair journal, and never touches an in-flight
        submission or the Planner seat. Clearing (empty model) restores
        the session model captured before the first override, when known.
        """
        model = str(model or "").strip()
        if model and not re.fullmatch(r"[^\s/]+/(?:[^\s/]+/)*[^\s/]+", model):
            return {"ok": False, "error": "Model must use provider/model format"}
        with self.lock:
            previous = getattr(self, "worker_model", None)
            try:
                journal = self._read_pair_journal()
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"Could not read pair journal: {exc}"}
            default_ref = journal.get("worker_model_default")
            capture_warning = None
            if model and not previous and not default_ref:
                getter = getattr(self.adapters, "session_model", None)
                captured = None
                if callable(getter):
                    try:
                        captured = getter(self.worker_session)
                    except Exception as exc:  # noqa: BLE001 - surface missing default
                        capture_warning = f"Session default model could not be captured ({str(exc)[:80]}); clearing the override later cannot restore it"
                if captured:
                    default_ref = str(captured)
                elif not capture_warning:
                    capture_warning = "Session default model unavailable; clearing the override later cannot restore it"
            target = model or default_ref
            journal["worker_model"] = model or None
            if model:
                if default_ref:
                    journal["worker_model_default"] = default_ref
            else:
                journal.pop("worker_model_default", None)
            try:
                self._write_pair_journal(journal)
            except Exception as exc:  # noqa: BLE001 - surface; session untouched
                return {"ok": False, "error": f"Could not persist worker model: {exc}"}
            setter = getattr(self.adapters, "set_session_model", None)
            if callable(setter) and target and target != previous:
                try:
                    setter(self.worker_session, target)
                except Exception as exc:  # noqa: BLE001 - roll the journal back
                    try:
                        rollback = self._read_pair_journal()
                        rollback["worker_model"] = previous
                        if previous and default_ref:
                            rollback["worker_model_default"] = default_ref
                        else:
                            rollback.pop("worker_model_default", None)
                        self._write_pair_journal(rollback)
                    except Exception:
                        pass
                    return {"ok": False, "error": f"Session model update failed: {exc}"}
            self.worker_model = model or None
            self._save()
        self._event("worker_model",
                    f"Operator changed Worker model to {model or 'session default'} (applies to subsequent deliveries)")
        result = {"ok": True, "model": self.worker_model}
        if capture_warning:
            result["warning"] = capture_warning
        return result

    def dismiss_recovery(self, issue_id, note=None):
        """Operator acknowledgement only: no delivery state, fence, or verification changes."""
        with self.lock:
            request = self._update_recovery_request(
                str(issue_id), status="closed", decision="OPERATOR_HANDLED", actor="operator",
                note=(str(note).strip() if note else "Marked handled by operator"))
            if request is None:
                raise ValueError("Unknown recovery request")
            self._event("recovery_request", "Recovery request marked handled by operator")
            self._save()
            return {"ok": True, "id": issue_id, "request": request}

    def _master_stream_message_ids(self, result):
        """Provider-issued response identity observed in one Master stream.

        Collects part message ids from this invocation's own stdout events
        whose sessionID matches the delegation's master session. The
        OpenCode JSONL stream tags every part with its provider message id
        (SDK TextPart shape; documented ``{type, timestamp, sessionID,
        part}`` envelope with ``part.messageID``); a fresh invocation mints
        fresh ids, while a replayed stream carries already-applied ids.
        Returns the ordered-unique list; empty when the stream carries no
        ids (older shapes, id-less fakes), in which case attribution falls
        back to attempt identity only.
        """
        seen = []
        try:
            lines = (result.stdout or "").splitlines()
        except Exception:
            return []
        for line in lines:
            try:
                event = json.loads(line)
            except (ValueError, AttributeError):
                continue
            if not isinstance(event, dict) or event.get("sessionID") != self.master_worker_session:
                continue
            part = event.get("part")
            if not isinstance(part, dict):
                continue
            for key in ("messageID", "messageId", "id"):
                value = part.get(key)
                if isinstance(value, str) and value and value not in seen:
                    seen.append(value)
                    break
        return seen

    def _master_response_fresh(self, message_ids, applied_ids):
        """Reject a stream that replays already-applied provider content.

        ``applied_ids`` is the shared per-session applied set: provider
        message ids are unique per created message, so any already-applied
        id in this stream proves replay, regardless of which attempt or
        project presents it. Empty input means the stream carried no
        provider identity, so this check passes and the attempt gate
        decides. Read-only.
        """
        if not message_ids:
            return True, None
        for mid in message_ids:
            if mid in (applied_ids or []):
                return False, ("Master response replays an already-applied provider response "
                                "(message %s); stale output recorded as unverified." % mid)
        return True, None

    def _record_master_message_ids_locked(self, message_ids, applied_ids):
        """Retire one invocation's provider message ids.

        The caller must hold the session coordination lock or the engine
        lock. Bounded fixed-size identity evidence only — never response
        content. Idempotent: already-recorded ids are kept once.
        """
        for mid in message_ids or []:
            if mid not in applied_ids:
                applied_ids.append(mid)
        del applied_ids[:-256]

    def _master_attempt_current(self, attempt_id, request_id, frozen):
        """Check whether a Master delegation attempt is still current (MP-02D).

        Ownership is by invocation identity, never by response content:
        each delegation mints a fresh attempt id, so identical text from
        two independent invocations is accepted, while re-presenting an
        already-applied attempt is rejected. Checks, in order: the attempt
        must not already be applied; it must still be the newest attempt
        for its request (a newer delegation for the same request
        supersedes it); the recovery request must still be open; the pair
        binding must be unchanged; the execution generation and
        running/owner-interrupt flags must match the invocation moment
        (a Pause followed by Resume advances the generation, so an
        obsolete delegation can never become current again).

        Read-only. Authoritative only when the caller holds the engine
        lock; the pre-invocation recheck under the session lock is
        best-effort, with the atomic apply under the engine lock as the
        final authority.
        """
        if attempt_id in self._master_completed_attempts:
            return False, ("Master response already applied for this delegation attempt; "
                            "reconsumption rejected as unverified.")
        if self._master_active_attempts.get(request_id) != attempt_id:
            return False, ("A newer delegation superseded this attempt; "
                            "stale Master response recorded as unverified.")
        current = next((r for r in self.recovery_requests
                        if isinstance(r, dict) and r.get("id") == request_id), None)
        if current is None or current.get("status") != "open":
            return False, "Recovery request is no longer open; stale Master response recorded as unverified."
        if ((self.planner_url, self.worker_session)
                != (frozen["planner_url"], frozen["worker_session"])):
            return False, "Pair binding changed during delegation; stale Master response recorded as unverified."
        if (self._master_epoch, self.state.get("run_started_at"), bool(self.running),
                bool(self.manual_stop_requested), bool(self.pause_requested)) != (
                frozen["epoch"], frozen["run_started_at"], frozen["running"],
                frozen["manual_stop_requested"], frozen["pause_requested"]):
            return False, "Execution context changed during delegation; stale Master response recorded as unverified."
        return True, None

    def _complete_master_attempt_locked(self, attempt_id, request_id):
        """Retire one delegation attempt (caller holds the engine lock).

        Drops the frozen context, clears the active slot when it is still
        ours, and records the id in the bounded completed set so the same
        attempt can never authorize anything again. Only fixed-size
        identity evidence is retained — never response content.
        """
        self._master_attempt_frozen.pop(attempt_id, None)
        if self._master_active_attempts.get(request_id) == attempt_id:
            self._master_active_attempts.pop(request_id, None)
        if attempt_id not in self._master_completed_attempts:
            self._master_completed_attempts.append(attempt_id)
            del self._master_completed_attempts[:-64]

    def _delegate_to_master(self, issue_text, source="issue-escalation", dedup_key=None):
        if not self.master_worker_session:
            with self.lock:
                self._record_recovery_request(issue_text, source=source, dedup_key=dedup_key)
                self._event("master", "Recovery Agent not configured; operator intervention required", "error")
                self._save()
            return None
        journal = self._read_pair_journal()
        issue_id = hashlib.sha256((str(issue_text) + "\0" + str((self.state.get("pending") or self.state.get("unresolved") or {}).get("operation_id"))).encode()).hexdigest()
        issues = set(journal.get("master_issue_ids") or [])
        if issue_id in issues:
            return None  # An earlier invocation may have reached Master; do not blindly replay it.
        issues.add(issue_id)
        journal["master_issue_ids"] = sorted(issues)
        self._write_pair_journal(journal)
        request = self._record_recovery_request(issue_text, source=source,
                                                dedup_key=dedup_key if dedup_key is not None else str(issue_text))
        request_id = request["id"] if request is not None else issue_id
        if request is not None:
            self._update_recovery_request(request_id, agent_status="called", assignee="recovery_agent")
        approved_models = ", ".join(self.approved_worker_models) or "(none)"
        operation = self.state.get("pending") or self.state.get("unresolved") or {}
        # Source-specific resolution protocol: the generic authority list
        # below does not tell the Recovery Agent what "resolved" means for
        # each failure class, so masters burned minutes investigating (or
        # worse, executed a promptless reply's prose task as engineering
        # work). Teach the map explicitly; verdicts must follow it.
        source_guidance = {
            "planner-prompt": (
                "Resolution protocol for a promptless Planner reply:\n"
                "- RESOLVED requires evidence that the Planner reply contains exactly one dispatchable Worker prompt: a single structured writing block, a standalone 'Next Worker prompt' section, or one unambiguous full reply (the relay's last-resort whole-reply path). Name that evidence.\n"
                "- Do not execute the reply yourself. Several writing blocks or no usable text is ambiguous: never forward it as a Worker job and never treat it as resolved.\n"
                "- If the Planner tab shows a temporary load-limit banner, the conversation is not loading at all: do not refresh or reopen it repeatedly, do not treat the absence of a prompt as a promptless reply, and report UNRESOLVED (cooldown/operator guidance needed) while leaving pending evidence untouched.\n"
                "- If no single prompt exists, the correct verdict is UNRESOLVED: state that the operator must guide the Planner to emit exactly one Worker prompt as a writing block (or under a standalone 'Next Worker prompt' heading); the relay accepts a later structured reply. Do not invent a prompt.\n"
                "- Use STOP_AUTOMATION only if the Planner repeatedly cannot produce a structured prompt even after guidance.\n\n"),
            "worker-stall": (
                "Resolution protocol for a stalled Worker:\n"
                "- First verify from the Worker session itself whether it is progressing (new completed messages or advancing timestamps) or truly stalled; an interrupted delivery subprocess alone proves nothing.\n"
                "- RESOLVED requires verified restored progress or a completed Worker report. Otherwise UNRESOLVED with the exact evidence; never discard in-flight Worker work.\n\n"),
            "worker-busy-stall": (
                "Resolution protocol for a busy-before-submit stall:\n"
                "- The prepared Planner prompt was provably never submitted (no attempt recorded); the operation stays queued and must keep its identity. Never submit it yourself and never invent a delivery.\n"
                "- Inspect the Worker session: a long-running turn (tool calls in flight, advancing timestamps) is progress, not a stall. RESOLVED/CONTINUE_WORKER when the Worker is verifiably progressing; the relay will keep waiting and deliver exactly once when idle.\n"
                "- UNRESOLVED when progress cannot be verified; STOP_AUTOMATION only when continuing would clearly risk the session. Never discard in-flight Worker work.\n\n"),
            "worker-unavailable": (
                "Resolution protocol for an unavailable Worker session:\n"
                "- Verify session identity independently and retry the connection once. Never replace the Worker session and never switch models without explicitly confirmed quota exhaustion and an authorized target.\n"
                "- RESOLVED only after both destinations verify again; otherwise UNRESOLVED.\n\n"),
            "planner-recovery": (
                "Resolution protocol for Planner recovery failure:\n"
                "- Refresh or reopen the Planner tab and re-check readiness and conversation identity. If a new completed Planner response appears, say so with its identity as evidence.\n"
                "- RESOLVED requires a verified ready Planner conversation; otherwise UNRESOLVED. Never dispatch a Worker job from an unverified Planner state.\n\n"),
        }
        guidance = source_guidance.get(source, "")
        payload = (
            "RelayX Recovery Agent issue. Act as a control-plane recovery "
            "operator for the selected pair, not as a software engineer.\n\n"
            "Explain the issue in plain language first:\n"
            "- what was happening;\n"
            "- what stopped or became inconsistent;\n"
            "- when and where it stopped;\n"
            "- what was completed and what remains unverified;\n"
            "- the impact on the current Planner/Worker turn.\n\n"
            "Then give the safest next action and the evidence supporting it. "
            "Do not describe token exhaustion unless provider evidence explicitly "
            "confirms quota, rate limit, context, or token exhaustion.\n\n"
            "Selected pair control-plane authority:\n"
            "- inspect the existing Worker session, Planner, dashboard, logs, and journal;\n"
            "- continue the existing Worker session when the relay expects Worker and no final report exists;\n"
            "- switch the existing Worker to an available free model only when quota exhaustion is explicitly "
            "confirmed and the target is authorized by the operator/model policy;\n"
            "- stop, pause, start, resume, or restart automation for this selected pair when required;\n"
            "- if a completed Worker report was missed during restart, forward that exact report to Planner "
            "once after checking the delivery journal and verifying no receipt exists;\n"
            "- pin every dashboard API call to the escalating pair: include the metadata "
            "project_id below in every POST body and never rely on the dashboard's currently "
            "selected project, which the operator may change at any time (starting, stopping, "
            "or refreshing the selected project instead of the escalating pair is a "
            "cross-project interference fault); never use stop_all for a single-pair incident; include header "
            "X-RelayX-Master-Token: <metadata master_token> on every dashboard API call you make.\n\n"
            "Strict prohibitions:\n"
            "- do not modify repositories, projects, source files, tests, branches, worktrees, or databases;\n"
            "- do not commit, push, merge, reset, or perform engineering work;\n"
            "- do not replace the Worker session or terminate shared OpenCode processes;\n"
            "- do not invent, shorten, replay, or duplicate a Worker task/report/delivery;\n"
            "- preserve unresolved evidence before any lifecycle action;\n"
            "- do not repeatedly refresh or reopen a Planner tab showing a temporary load-limit banner; report UNRESOLVED and stop touching that tab.\n\n"
            f"Approved Worker model list: {approved_models}. "
            "No model change is permitted unless the exact target is authorized. "
            "Incident metadata: " + json.dumps({
                "project_id": self.project_id,
                "master_token": issue_id,
                "source": source,
                "time": time.time(),
                "phase": self.state.get("phase"),
                "expected_speaker": self.state.get("expected_speaker"),
                "worker_session": self.worker_session,
                "planner_url": self.planner_url,
                "operation_id": operation.get("operation_id"),
                "operation_direction": operation.get("direction"),
                "operation_stage": operation.get("stage"),
                "last_planner_id": self.state.get("last_planner_id"),
                "last_worker_id": self.state.get("last_worker_id"),
            }, sort_keys=True) + "\n\n"
            "Important process distinction: an interrupted RelayX or "
            "OpenCode delivery subprocess does not prove that the Worker "
            "session stopped. Check the Worker session independently before "
            "continuing, changing models, or declaring Worker failure.\n\n"
            + guidance +
            "Use one explicit outcome:\n"
            "ACTION: CONTINUE_WORKER\n"
            "ACTION: SWITCH_TO_FREE_MODEL\n"
            "ACTION: RECONCILE_WORKER_REPORT\n"
            "ACTION: STOP_AUTOMATION\n"
            "ACTION: UNRESOLVED\n"
            "After any action, verify the selected pair state. End with exactly one "
            "final line: RESULT: RESOLVED, RESULT: UNRESOLVED, or "
            "RESULT: STOP_AUTOMATION. "
            "Do not claim RESOLVED without verification.\n\n"
            + str(issue_text)
        )
        if self.master_token_hook:
            try:
                self.master_token_hook(issue_id, self.project_id)
            except Exception:
                pass
        # Begin the delegation attempt under the engine lock: create the
        # recovery request, mint a fresh attempt id, and freeze the
        # attribution context. A newer attempt for the same request
        # supersedes any earlier live attempt for it.
        attempt_id = uuid.uuid4().hex
        with self.lock:
            frozen = {
                "planner_url": self.planner_url,
                "worker_session": self.worker_session,
                "epoch": self._master_epoch,
                "run_started_at": self.state.get("run_started_at"),
                "running": bool(self.running),
                "manual_stop_requested": bool(self.manual_stop_requested),
                "pause_requested": bool(self.pause_requested),
            }
            previous = self._master_active_attempts.get(request_id)
            if previous is not None and previous != attempt_id:
                self._master_attempt_frozen.pop(previous, None)
            self._master_active_attempts[request_id] = attempt_id
            self._master_attempt_frozen[attempt_id] = frozen
        self._record_master_chat("outgoing", payload, "sent")
        coordination = _master_session_state(self.master_worker_session)
        stale_note = None
        result = None
        run_error = None
        decision = None
        invoked = False
        message_ids = []
        with coordination["lock"]:
            # Pre-invocation gate (best-effort; no engine lock is taken
            # here): a queued delegation invalidated while waiting for the
            # session lock — by an owner Stop/Pause, dismissal, rebinding,
            # a new execution generation, or a superseding attempt — must
            # not launch a Master invocation at all. The atomic apply under
            # the engine lock remains the final authority.
            current, pre_note = self._master_attempt_current(attempt_id, request_id, frozen)
            if not current:
                stale_note = pre_note
            else:
                try:
                    result = self.master_runner(
                        [self.master_opencode_bin, "run", "--session", self.master_worker_session,
                         "--format", "json", payload],
                        capture_output=True, text=True, timeout=600, env=os.environ.copy())
                    invoked = True
                except Exception as exc:
                    run_error = exc
                    decision = None
                else:
                    run_error = None
                    # Ownership is by invocation identity: this result object
                    # is this invocation's own synchronous return value,
                    # produced while holding the session lock. Its provider
                    # message ids (when the stream carries them) bind the
                    # response to this invocation: fresh ids in an identical
                    # transcript are independent decisions, while replayed
                    # ids are rejected even under a fresh attempt.
                    decision = self._master_decision(result)
                    message_ids = self._master_stream_message_ids(result)
                    if message_ids:
                        # Best-effort replay check under the serialized
                        # session lock; the atomic apply re-checks.
                        fresh, id_note = self._master_response_fresh(
                            message_ids, coordination["applied_ids"])
                        if not fresh and stale_note is None:
                            stale_note = id_note
        return self._apply_master_attempt(attempt_id, request_id, frozen, result,
                                          run_error, decision, stale_note, invoked,
                                          message_ids)

    def _apply_master_attempt(self, attempt_id, request_id, frozen, result,
                              run_error, decision, stale_note, invoked,
                              message_ids=None):
        """Atomically verify and apply one Master delegation attempt (MP-02D).

        Verification and every state mutation happen inside a single
        engine-lock hold, so no owner action, dismissal, rebinding, or
        generation change can land between the check and the mutation.
        Besides the attempt gate, the stream's provider message ids are
        re-checked here: a replayed stream is rejected even under a fresh
        attempt, while fresh ids in identical text are independent
        decisions. Attributed ids are retired into the bounded applied set.
        Returns the historical contract: the result object on an applied
        decision (including UNRESOLVED or an unparseable transcript, which
        callers treat as unverified), the exception on transport failure,
        and None on stale, superseded, replayed, or already-applied attempts.
        """
        with self.lock:
            if attempt_id in self._master_completed_attempts:
                # Reconsumption of the same attempt is rejected without
                # touching any state: an applied attempt can never
                # authorize anything again.
                return None
            if stale_note is None:
                current, note = self._master_attempt_current(attempt_id, request_id, frozen)
                if not current:
                    stale_note = note
            # Authoritative replay check: stale provider output presented
            # under a fresh attempt is distinguished from a retired attempt
            # above and rejected. The shared per-session applied set is
            # read here; same-engine applies are serialized by this lock,
            # cross-engine simultaneous identical replays cannot occur
            # without the provider reissuing message ids.
            applied_ids = _master_session_state(self.master_worker_session)["applied_ids"]
            if stale_note is None and (message_ids or []):
                fresh, id_note = self._master_response_fresh(message_ids, applied_ids)
                if not fresh:
                    stale_note = id_note
            self._complete_master_attempt_locked(attempt_id, request_id)
            try:
                if run_error is not None:
                    exc = run_error
                    self._record_master_chat("incoming", str(exc), "failed")
                    self._update_recovery_request(request_id, agent_status="failed", assignee="operator",
                                                  status="open", note=str(exc))
                    self._event("master", "Recovery Agent unavailable; operator intervention required", "error")
                    return exc
                if stale_note is not None:
                    # Stale, superseded, replayed, already-applied, or
                    # never-launched: record auditably without touching
                    # lifecycle state, the armed flag, or the request's
                    # open/closed standing. Callers receive None and treat
                    # the turn as unverified.
                    if not invoked:
                        detail = "Master invocation skipped: " + stale_note
                    else:
                        try:
                            detail = ((result.stdout if result is not None else "") or
                                      (result.stderr if result is not None else "") or "").strip() or "(no response)"
                        except Exception:
                            detail = "(no response)"
                    self._record_master_chat("incoming", detail, "unverified")
                    self._update_recovery_request(request_id, agent_status="unverified", note=stale_note)
                    self._event("master", stale_note, "warning")
                    return None
                # Attribute this invocation's provider message ids to the
                # attempt before mutating, so any replay of these bytes is
                # rejected even under a fresh attempt.
                self._record_master_message_ids_locked(message_ids or [], applied_ids)
                if decision == "STOP_AUTOMATION":
                    self.master_stop_authorized = True
                try:
                    incoming = ((result.stdout or result.stderr or "").strip() or "(no response)")
                except Exception:
                    incoming = "(no response)"
                self._record_master_chat("incoming", incoming, decision or "unverified")
                closed = decision in ("RESOLVED", "STOP_AUTOMATION")
                self._update_recovery_request(request_id,
                                              agent_status=(decision.lower() if decision else "unverified"),
                                              assignee=(None if closed else "operator"),
                                              status=("closed" if closed else "open"),
                                              decision=decision, actor="recovery_agent" if decision else None)
                if not decision:
                    self._event("master", "Recovery Agent response unverified; operator intervention required", "error")
                return result
            except Exception as exc:
                self._record_master_chat("incoming", str(exc), "failed")
                self._update_recovery_request(request_id, agent_status="failed", assignee="operator",
                                              status="open", note=str(exc))
                self._event("master", "Recovery Agent unavailable; operator intervention required", "error")
                return exc

    def _record_master_chat(self, direction, text, status):
        with self.lock:
            self.master_chat.append({"time": time.time(), "direction": direction,
                                     "text": str(text)[-20000:], "status": status})
            self.master_chat = self.master_chat[-40:]
            self._save()

    def _master_decision(self, result):
        """Parse a bound, explicit final result from a rich Master response."""
        if isinstance(result, Exception) or result is None or getattr(result, "returncode", 1) != 0:
            return None
        answers = []
        for line in (result.stdout or "").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                return None
            if event.get("sessionID") != self.master_worker_session:
                return None
            part = event.get("part") or {}
            if event.get("type") == "text" and part.get("type") == "text":
                answers.append(part.get("text", ""))
        answer = "".join(answers).strip().upper()
        if answer in ("RESOLVED", "UNRESOLVED", "STOP_AUTOMATION"):
            return answer
        matches = re.findall(r"(?im)^\s*RESULT\s*:\s*(RESOLVED|UNRESOLVED|STOP_AUTOMATION)\s*$", answer)
        if len(matches) == 1:
            return matches[0]
        # Backward-compatible handling for a response containing only the
        # explicit action that terminates automation.
        if re.search(r"(?im)^\s*ACTION\s*:\s*STOP_AUTOMATION\s*$", answer):
            return "STOP_AUTOMATION"
        if re.search(r"(?im)^\s*ACTION\s*:\s*UNRESOLVED\s*$", answer):
            return "UNRESOLVED"
        return None

    def approve_stop(self):
        with self.lock:
            if not self.master_stop_authorized:
                raise RuntimeError("No verified Recovery Agent STOP_AUTOMATION decision; operator may use Stop directly")
            self.master_approved_stop = True
            self.manual_stop_requested = True
            self.stop_event.set()
            self._event("master", "Recovery Agent approved stop")
            self._save()
        return {"ok": True, "status": "stopping"}

    def master_status(self):
        with self.lock:
            return {"session": self.master_worker_session,
                    "approved_stop": self.master_approved_stop,
                    "issues": list(self.master_issues),
                    "chat": list(self.master_chat),
                    "recovery_requests": list(reversed(self.recovery_requests))}

    def _run_elapsed_seconds(self):
        """Active automation seconds since the last Start, excluding pauses."""
        started = self.state.get("run_started_at")
        if not started:
            return None
        if self.state.get("paused_at"):
            end = self.state["paused_at"]
        elif self.state.get("run_ended_at"):
            end = self.state["run_ended_at"]
        else:
            end = time.time()
        return max(0.0, end - started - float(self.state.get("paused_seconds") or 0.0))

    def _turn_elapsed_seconds(self):
        """Seconds in the current turn; resets on each confirmed handoff."""
        started = self.state.get("turn_started_at")
        if not started:
            return None
        if self.state.get("paused_at"):
            end = self.state["paused_at"]
        elif self.state.get("run_ended_at"):
            end = self.state["run_ended_at"]
        else:
            end = time.time()
        return max(0.0, end - started)

    def status(self):
        """Responsive status: never stall behind a slow Start preflight.

        Start holds the relay lock while it launches/verifies the browser and
        OpenCode; dashboard polls must still answer, so report "starting"
        (with the last known snapshot) instead of blocking until it finishes.
        """
        if self.lock.acquire(timeout=0.25):
            try:
                value = self._status_locked()
            finally:
                self.lock.release()
            self._last_status = value
            return value
        snapshot = self._last_status or {
            "status": "running" if self.running else "stopped",
            "operator_intent": "unknown",
            "expected_speaker": None, "phase": None,
            "phase_since": None, "phase_elapsed_seconds": None,
            "planner_wait_deadline": None, "pending": None, "unresolved": None,
            "last_confirmed_delivery": None, "last_confirmed_turn": None,
            "last_planner_id": None, "last_worker_id": None,
            "counters": {"run_elapsed_seconds": None, "paused_seconds": 0.0,
                         "paused": False, "cycle_count": 0,
                         "total_cycle_count": int(self.state.get("total_cycle_count") or 0),
                         "turn_count": 0, "turn_elapsed_seconds": None},
            "planner_cooldown": self._planner_cooldown_snapshot(),
            "activity": []}
        # Admission holds the lock for its whole duration; a snapshot taken
        # mid-start must still merge the live steps/activity (read here
        # without the lock as shallow copies) instead of reporting an
        # empty, static starting state to the operator.
        merged = {**snapshot,
                  "start_steps": [dict(s) for s in (getattr(self, "_start_steps", {}) or {}).values()
                                  if isinstance(s, dict)],
                  "flow_kind": getattr(self, "_flow_kind", None),
                  "flow_steps": [dict(s) for s in (getattr(self, "_flow_steps", {}) or {}).values()
                                 if isinstance(s, dict)],
                  "activity": [dict(row) for row in list(self.state.get("activity") or [])[-20:]
                               if isinstance(row, dict)],
                  "current_browser_op": (dict(self._current_browser_op)
                                         if isinstance(getattr(self, "_current_browser_op", None), dict)
                                         else None),
                  "loop_detector": (self.loop_detector.to_dict()
                                    if getattr(self, "loop_detector", None) is not None else None),
                  "monitoring": (self.monitoring_watcher.snapshot(self._monitoring_effective_config())
                                 if getattr(self, "monitoring_watcher", None) is not None else None)}
        if self._starting:
            return {**merged, "status": "starting", "phase": "starting"}
        return merged

    def _status_locked(self):
        with self.lock:
            try:
                unresolved = self.state.get("unresolved") or (None if self.running and self.state.get("pending")
                                                              else self._unsafe_operation())
                journal = self._read_pair_journal_cached()
                emergency_stopped = self.emergency_stopped or bool(journal.get("emergency_stopped"))
                operator_intent = (journal.get("operator_intent") or {}).get(
                    "value", "running" if self.running else "stopped")
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                unresolved = {"reason": f"Pair journal unreadable; operator reconciliation required: {exc}"}
                emergency_stopped = self.emergency_stopped
                operator_intent = "unknown"
            try:
                # Polling reads the ledger file only; journal-history
                # reconciliation happens on restore (construction/Start).
                # A missing file means a fresh URL whose restored in-memory
                # total is authoritative until its first increment creates it.
                total_cycle_count = int(self.state.get("total_cycle_count") or 0)
                if self._ledger_exists():
                    total_cycle_count = max(total_cycle_count,
                                            self._read_cycle_ledger()["total_cycle_count"])
                self.state["total_cycle_count"] = total_cycle_count
            except (OSError, ValueError, TypeError, RuntimeError):
                total_cycle_count = int(self.state.get("total_cycle_count") or 0)
            phase = "unresolved" if unresolved else self.state.get("phase")
            saved_phase = self.state.get("resumable_phase") or (
                {"worker": "waiting_for_worker", "planner": "waiting_for_planner"}.get(
                    self.state.get("expected_speaker"))
                if self.state.get("phase") == "paused" else None)
            stamp = getattr(self, "_phase_stamp", None)
            if stamp is None or stamp[0] != phase:
                stamp = (phase, time.time())
                self._phase_stamp = stamp
            return {"status": "running" if self.running else "stopped",
                    "operator_intent": operator_intent,
                    "expected_speaker": self.state.get("expected_speaker"),
                    "phase": phase,
                    "phase_since": stamp[1],
                    "phase_elapsed_seconds": max(0.0, time.time() - stamp[1]),
                    "planner_wait_deadline": self.state.get("planner_wait_deadline"),
                    "pending": self.state.get("pending"), "unresolved": unresolved,
                    "duplicate_prompt_sha256": self.state.get("duplicate_prompt_sha256"),
                    "duplicate_prompt_id": self.state.get("duplicate_prompt_id"),
                    "queued_operator_planner_message": bool(self.state.get("queued_operator_planner_message")),
                    "queued_operator_worker_message": bool(self.state.get("queued_operator_worker_message")),
                    "last_confirmed_delivery": self.state.get("last_confirmed_delivery"),
                    "last_confirmed_turn": self.state.get("last_confirmed_turn"),
                    "last_planner_id": self.state.get("last_planner_id"),
                    "last_worker_id": self.state.get("last_worker_id"),
                    "counters": {
                        "run_elapsed_seconds": self._run_elapsed_seconds(),
                        "paused_seconds": float(self.state.get("paused_seconds") or 0.0),
                        "paused": bool(self.state.get("paused_at")),
                        "cycle_count": int(self.state.get("cycle_count") or 0),
                        "total_cycle_count": total_cycle_count,
                        "turn_count": int(self.state.get("turn_count") or 0),
                        "turn_elapsed_seconds": self._turn_elapsed_seconds(),
                    },
                    "activity": list(reversed(self.state.get("activity", []))),
                    "master_worker_session": self.master_worker_session,
                    "master_approved_stop": self.master_approved_stop,
                    "emergency_stopped": emergency_stopped,
                    "master_issues": list(self.master_issues),
                    "master_chat": list(self.master_chat),
                    "recovery_requests": list(reversed(self.recovery_requests)),
                    "worker_wait_seconds": (time.time() - self.worker_wait_started_at
                                             if self.worker_wait_started_at else 0),
                    "worker_wait_timeout": self.worker_wait_timeout,
                    "planner_cooldown": self._planner_cooldown_snapshot(),
                    "send_diagnosis": self.state.get("send_diagnosis"),
                    "start_steps": [dict(s) for s in (getattr(self, "_start_steps", {}) or {}).values()],
                    "flow_kind": getattr(self, "_flow_kind", None),
                    "flow_steps": [dict(s) for s in (getattr(self, "_flow_steps", {}) or {}).values()],
                    "engine_behavior": dict(getattr(self, "engine_behavior", None) or ENGINE_BEHAVIOR_DEFAULTS),
                    "loop_detector": (self.loop_detector.to_dict()
                                      if getattr(self, "loop_detector", None) is not None else None),
                    "monitoring": (self.monitoring_watcher.snapshot(self._monitoring_effective_config())
                                   if getattr(self, "monitoring_watcher", None) is not None else None),
                    "kickoff_prompt": self._startup_kickoff_text(),
                    "kickoff_default_prompt": self._default_kickoff_text(),
                    "kickoff_pending": bool(getattr(self, "_kickoff_pending", False)),
                    "current_browser_op": (dict(self._current_browser_op)
                                           if isinstance(getattr(self, "_current_browser_op", None), dict)
                                           else None),
                    "kickoff_override": bool(getattr(self, "_kickoff_prompt_override", None)),
                    "resume": {
                        "available": self.state.get("phase") == "paused",
                        "saved_phase": saved_phase,
                        "expected_speaker": self.state.get("expected_speaker"),
                        "restored": bool(getattr(self, "_restored_resume", None)),
                        "status": ("paused" if self.state.get("phase") == "paused"
                                   else "parked" if self.resume_unavailable_reason
                                   else "restored" if getattr(self, "_restored_resume", None)
                                   else "none"),
                        "reason": self.resume_unavailable_reason,
                        "reconciliation_required": bool(unresolved),
                    },
                    "planner_observation": getattr(self, "last_planner_observation", None)}
