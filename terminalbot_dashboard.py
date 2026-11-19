#!/usr/bin/env python3
"""Loopback-only dashboard for the independent single-pair relay."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from terminalbot_runner import LiveAdapters, RelayRunner, _empty_state

ROOT = Path(__file__).resolve().parent
ARCHIVE = ROOT / "controller/releases/47bb3b7/safeguarded-cli.tar.gz"
CHECKSUM = ROOT / "controller/releases/47bb3b7/safeguarded-cli.tar.gz.sha256"
DEFAULT_RUNTIME = Path.home() / ".local/state/terminalbot/standalone"
DEFAULT_PORT = 5555
DEFAULTS = {
    "planner_url": "https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/6ae4d33a-bee0-83ec-9308-7d48b781c915",
    "worker_session": "ses_e68a35de3ffep9JYScN5236MsG",
}


def validate_settings(data):
    data = data or {}
    url = str(data.get("planner_url") or "").strip()
    session = str(data.get("worker_session") or "").strip()
    parsed = urlparse(url)
    errors = {}
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or "/c/" not in parsed.path or not parsed.path.split("/c/", 1)[1].strip("/"):
        errors["planner_url"] = "Planner URL must be an http(s) conversation URL"
    if not session or any(c.isspace() for c in session):
        errors["worker_session"] = "Worker session ID is required and may not contain spaces"
    if errors: raise PairValidationError(errors)
    return {"planner_url": url, "worker_session": session}


def normalize_planner_url(value):
    parsed = urlparse(str(value).strip())
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/").lower(), "", "", ""))


def _patch_extractor_source(text):
    text = text.replace("conversation_url: page.url(),", "conversation_url: page.url(),\n        conversation_id: convId,\n        latest_message_is_assistant: snap?.latest_message_is_assistant === true,")
    prompt_anchor = "        extracted_text: snap.text,"
    prompt_field = '''        extracted_text: snap.text,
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
    """Point the pinned extractor at TerminalBot's dedicated CDP port (9223).

    TerminalBot always uses its own dedicated automation browser; Agent's
    automation Chrome occupies 9222, so the two must never share a port.
    """
    patched = text.replace("9222", "9223")
    if patched == text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported CDP port format")
    return patched


def _patch_profile_source(text):
    """Point the pinned extractor at TerminalBot's own browser profile.

    The pinned adapter predates the split from Agent and still names the
    shared ``.agent-relay`` directory, which reads as if the profile belonged
    to Agent. TerminalBot's profile lives in ``.terminalbot``; ownership
    verification compares this path against the CDP browser's
    ``--user-data-dir``, so the extractor and LaunchAgent must agree.
    """
    patched = text.replace(".agent-relay", ".terminalbot")
    if patched == text:
        raise RuntimeError("pinned ChatGPT extractor has an unsupported profile path format")
    return patched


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
            target.write_text(text, encoding="utf8")
    shutil.copy2(ROOT / "send_chatgpt.js", adapter_dir / "send_chatgpt.js")
    shutil.copy2(ROOT / "chatgpt_composer.mjs", adapter_dir / "chatgpt_composer.mjs")
    package = runtime / "package.json"
    if not package.exists():
        package.write_text(json.dumps({"private": True, "type": "module", "dependencies": {"playwright": "1.64.0"}}, indent=2) + "\n")
        os.chmod(package, 0o600)
    if not (runtime / "node_modules/playwright").exists():
        result = subprocess.run(["npm", "install", "--omit=dev", "--no-audit", "--no-fund"],
                                cwd=runtime, capture_output=True, text=True, timeout=300)
        if result.returncode:
            raise RuntimeError("TerminalBot adapter dependency installation failed: " + (result.stderr or result.stdout)[-1200:])
    return adapter_dir


class App:
    def __init__(self, runtime=None, runner=None, adapters=None):
        self.runtime = Path(runtime or DEFAULT_RUNTIME).expanduser().resolve()
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.settings_path = self.runtime / "settings.json"
        self.lock = threading.RLock()
        self.operation_busy = False
        self.csrf = secrets.token_urlsafe(32)
        self.last_error = None
        self.master_worker_session = "ses_e34da61ecffe4PcKzQQtuYp64P"
        self._proc_runner = runner or subprocess.run
        self.adapter_dir = _prepare_runtime(self.runtime) if adapters is None else self.runtime / "adapters"
        self.adapters = adapters or LiveAdapters(self.adapter_dir, runner=self._proc_runner)
        self.pairs = []
        self.selected_pair_id = None
        self.model_allowlist = []
        self.history_retention_days = None
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf8"))
            if isinstance(saved, dict):
                legacy = validate_settings(saved)
                self.pairs = list(saved.get("pairs") or [])
                if saved.get("master_worker_session"):
                    self.master_worker_session = str(saved.get("master_worker_session")).strip()
                self.model_allowlist = [str(item).strip() for item in (saved.get("model_allowlist") or []) if str(item).strip()]
                retention = saved.get("history_retention_days")
                self.history_retention_days = int(retention) if retention not in (None, "") else None
                selected = saved.get("selected_pair_id")
                if not self.pairs:
                    self.pairs = [{"id": secrets.token_urlsafe(18), "name": "Core plus plugin architecture", **legacy, "auto_resume": False}]
                    selected = self.pairs[0]["id"]
                    self._write_profiles(self.pairs, selected, self.master_worker_session, self.model_allowlist, self.history_retention_days)
                for pair in self.pairs:
                    pair.setdefault("auto_resume", False)
                self.selected_pair_id = selected if any(p.get("id") == selected for p in self.pairs) else self.pairs[0]["id"]
                selected_pair = next(p for p in self.pairs if p["id"] == self.selected_pair_id)
                self.settings = validate_settings(selected_pair)
        except FileNotFoundError: pass
        except (ValueError, TypeError): self.last_error = "Saved settings are invalid; review both connection fields"
        if not hasattr(self, "settings"):
            self.settings = dict(DEFAULTS)
            self.pairs = [{"id": secrets.token_urlsafe(18), "name": "Core plus plugin architecture", **self.settings, "auto_resume": False}]
            self.selected_pair_id = self.pairs[0]["id"]
            self._write_profiles(self.pairs, self.selected_pair_id, self.master_worker_session, self.model_allowlist, self.history_retention_days)
        self.relay = self._make_relay()
        self._maybe_auto_resume()

    def _maybe_auto_resume(self):
        """Resume automation after a dashboard restart, but only with the
        operator's per-pair opt-in AND a verified clean boundary.

        Any doubt leaves the relay paused and records a warning; nothing is
        re-sent or retried. Stop/Pause remain the operator's escape hatch and
        continue to reset the opt-in, per the documented policy."""
        pair = next((p for p in self.pairs if p.get("id") == self.selected_pair_id), None)
        if not pair or not pair.get("auto_resume"):
            return
        relay = self.relay
        try:
            journal = relay._read_pair_journal()
        except Exception as exc:
            relay._event("auto_resume", f"Auto-resume skipped; staying paused: pair journal unreadable ({exc})", "warning")
            return
        if bool(journal.get("emergency_stopped")) or relay.emergency_stopped:
            relay._event("auto_resume", "Auto-resume skipped; staying paused: an Emergency Stop hold is in place", "warning")
            return
        if relay._unsafe_operation() or relay.state.get("pending") or relay.state.get("unresolved"):
            relay._event("auto_resume",
                         "Auto-resume skipped; staying paused: an operation or delivery is unreconciled",
                         "warning")
            return
        try:
            relay.start()
        except Exception as exc:
            relay._event("auto_resume", f"Auto-resume could not start automation; staying paused: {exc}", "error")
            return
        relay._event("auto_resume", "Auto-resume: automation restarted on dashboard startup (boundary verified clean)")

    def _write_profiles(self, pairs, selected_id, master_worker_session=None, model_allowlist=None, history_retention_days=None):
        selected = next(p for p in pairs if p["id"] == selected_id)
        if master_worker_session is None:
            master_worker_session = getattr(self, "master_worker_session", None)
        if model_allowlist is None:
            model_allowlist = getattr(self, "model_allowlist", [])
        if history_retention_days is None:
            history_retention_days = getattr(self, "history_retention_days", None)
        payload = {"schema": 2, "pairs": pairs, "selected_pair_id": selected_id,
                   "planner_url": selected["planner_url"], "worker_session": selected["worker_session"],
                   "master_worker_session": master_worker_session,
                   "model_allowlist": model_allowlist,
                   "history_retention_days": history_retention_days}
        fd, temporary = tempfile.mkstemp(prefix=".settings-", dir=self.runtime)
        try:
            with os.fdopen(fd, "w", encoding="utf8") as stream:
                json.dump(payload, stream, indent=2); stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
            os.chmod(temporary, 0o600); os.replace(temporary, self.settings_path)
        finally:
            try: os.unlink(temporary)
            except FileNotFoundError: pass

    def _make_relay(self):
        return RelayRunner(self.runtime, self.settings["planner_url"], self.settings["worker_session"],
                           self.adapters, on_event=self._record_event,
                           master_worker_session=self.master_worker_session,
                           approved_worker_models=self.model_allowlist)

    def _record_event(self, row):
        if row.get("level") == "error": self.last_error = row.get("message")

    def timeline(self):
        return self.relay.status()["activity"]

    def status(self):
        relay = self.relay.status()
        worker_observation = {"state": "unknown", "busy": None, "latest_completed_id": None}
        try:
            observed_worker = self.adapters.worker_state(self.settings["worker_session"])
            busy = bool(observed_worker.get("busy"))
            latest = observed_worker.get("latest_completed") or observed_worker.get("latest")
            worker_observation = {
                "state": "busy" if busy else "idle",
                "busy": busy,
                "latest_completed_id": latest.get("id") if isinstance(latest, dict) else None,
            }
        except Exception:
            # Status rendering must remain available when OpenCode cannot be
            # queried; the UI can distinguish unavailable from observed idle.
            pass
        pending = relay["pending"]
        if isinstance(pending, dict) and isinstance(pending.get("text"), str) and len(pending["text"]) > 256:
            pending = {**pending, "text": pending["text"][:256] + "…"}
        unresolved = relay["unresolved"]
        phase = "unresolved" if unresolved else (relay.get("phase") or "stopped")
        if phase == "unresolved":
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
        }
        return {"status": relay["status"], "expected_turn": relay["expected_speaker"],
                "worker_observation": worker_observation,
                "pending": pending, "phase": phase, "turn": turn,
                "unresolved": unresolved,
                "last_confirmed_delivery": relay["last_confirmed_delivery"],
                "last_confirmed_turn": relay["last_confirmed_turn"],
                "last_planner_id": relay["last_planner_id"], "last_worker_id": relay["last_worker_id"],
                "master_worker_session": self.master_worker_session,
                "master_approved_stop": relay.get("master_approved_stop", False),
                "emergency_stopped": relay.get("emergency_stopped", False),
                "operator_intent": relay.get("operator_intent", "unknown"),
                "last_stop_all": relay.get("last_stop_all"),
                "master_issues": relay.get("master_issues", []),
                "master_chat": relay.get("master_chat", []),
                "extraction": extraction,
                "delivery": (unresolved.get("stage") or "Delivery unresolved — held") if unresolved else
                    (pending["stage"] if pending else ("Worker prompt not available" if phase == "worker_prompt_unavailable" else
                     "No pending delivery" if phase != "planner_timeout" else "Planner response timed out")),
                # Errors and holds belong only to this process/session.
                "error": self.last_error,
                "timeline": relay["activity"], "pairs": self.pairs, "selected_pair_id": self.selected_pair_id,
                "settings": self.settings, "model_allowlist": self.model_allowlist,
                "history_retention_days": self.history_retention_days,
                "now": time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime())}

    def save(self, data):
        data = data or {}
        master_only = ("master_worker_session" in data
                       and "planner_url" not in data and "worker_session" not in data
                       and "model_allowlist" not in data and "history_retention_days" not in data
                       and "auto_resume" not in data)
        global_only = (("model_allowlist" in data or "history_retention_days" in data or "auto_resume" in data)
                       and "planner_url" not in data and "worker_session" not in data)
        with self.lock:
            if not (master_only or global_only):
                self._ensure_unlocked()
            if "master_worker_session" in data:
                self.master_worker_session = str(data.get("master_worker_session") or "").strip()
            if "model_allowlist" in data:
                value = data.get("model_allowlist")
                if isinstance(value, str):
                    self.model_allowlist = [line.strip() for line in value.splitlines() if line.strip()]
                elif isinstance(value, list):
                    self.model_allowlist = [str(item).strip() for item in value if str(item).strip()]
            if "history_retention_days" in data:
                value = data.get("history_retention_days")
                if value in (None, ""):
                    self.history_retention_days = None
                else:
                    self.history_retention_days = int(value)
            if "auto_resume" in data:
                current = next(p for p in self.pairs if p["id"] == self.selected_pair_id)
                current["auto_resume"] = bool(data.get("auto_resume"))
            if master_only:
                self._write_profiles(self.pairs, self.selected_pair_id, self.master_worker_session,
                                     self.model_allowlist, self.history_retention_days)
                if self.relay is not None:
                    self.relay.master_worker_session = self.master_worker_session
                self.last_error = None
                return {"master_worker_session": self.master_worker_session}
            if global_only:
                self._write_profiles(self.pairs, self.selected_pair_id, self.master_worker_session,
                                     self.model_allowlist, self.history_retention_days)
                self.last_error = None
                message = ("Auto-resume for the next restart is now " +
                           ("ON" if bool(data.get("auto_resume")) else "OFF")) if "auto_resume" in data else "Settings saved"
                return {"model_allowlist": self.model_allowlist,
                        "history_retention_days": self.history_retention_days,
                        "auto_resume": next((p for p in self.pairs if p["id"] == self.selected_pair_id), {}).get("auto_resume", False),
                        "message": message}
            settings = validate_settings(data)
            current = next(p for p in self.pairs if p["id"] == self.selected_pair_id)
            candidate = {**current, **settings}
            self._check_duplicate(candidate, current)
            pairs = [candidate if p is current else p for p in self.pairs]
            self._write_profiles(pairs, self.selected_pair_id, self.master_worker_session,
                                 self.model_allowlist, self.history_retention_days)
            self.pairs = pairs; self.settings = settings; self.relay = self._make_relay()
            self.last_error = None
            return dict(settings)

    def _ensure_unlocked(self, check_busy=True):
        state = self.relay.status()
        if (check_busy and self.operation_busy) or state["status"] != "stopped" or state.get("pending") or state.get("unresolved"):
            raise ValueError("Stop automation and resolve pending delivery before changing pair profiles")

    def save_pair(self, data):
        with self.lock:
            return self._save_pair(data)

    def _check_duplicate(self, profile, exclude=None):
        errors = {}
        for p in self.pairs:
            if p is exclude: continue
            if p["name"].strip().casefold() == profile["name"].strip().casefold(): errors["name"] = "Name is already used"
            if normalize_planner_url(p["planner_url"]) == normalize_planner_url(profile["planner_url"]): errors["planner_url"] = "Planner URL is already used"
            if p["worker_session"].strip() == profile["worker_session"].strip(): errors["worker_session"] = "Worker session ID is already used"
        if errors: raise PairValidationError(errors)

    def _save_pair(self, data):
        self._ensure_unlocked()
        name = str(data.get("name", "")).strip()
        settings = validate_settings(data)
        pair_id = data.get("id")
        existing = next((p for p in self.pairs if p["id"] == pair_id), None) if pair_id else None
        if pair_id and not existing: raise ValueError("Unknown pair profile")
        if existing and existing["id"] != self.selected_pair_id:
            raise ValueError("Only the selected pair profile can be updated")
        auto_resume = bool(data.get("auto_resume", existing.get("auto_resume") if existing else False))
        profile = {"id": existing["id"] if existing else secrets.token_urlsafe(18), "name": name, **settings,
                   "auto_resume": auto_resume}
        if not name: raise PairValidationError({"name": "Name is required"})
        self._check_duplicate(profile, existing)
        pairs = [profile if p is existing else p for p in self.pairs]
        if not existing: pairs.append(profile)
        selected = profile["id"] if not existing or profile["id"] == self.selected_pair_id else self.selected_pair_id
        self._write_profiles(pairs, selected, self.master_worker_session, self.model_allowlist, self.history_retention_days)
        self.pairs, self.selected_pair_id = pairs, selected
        self.settings = validate_settings(next(p for p in pairs if p["id"] == selected))
        self.relay = self._make_relay()
        return {"ok": True, "pair": profile}

    def select_pair(self, pair_id):
        with self.lock:
            self._ensure_unlocked()
            profile = next((p for p in self.pairs if p["id"] == pair_id), None)
            if not profile: raise ValueError("Unknown pair profile")
            self._write_profiles(self.pairs, pair_id, self.master_worker_session, self.model_allowlist, self.history_retention_days)
            self.selected_pair_id = pair_id; self.settings = validate_settings(profile); self.relay = self._make_relay()
            return {"ok": True, "settings": self.settings}


    def _archive_uncertain_evidence(self):
        archive_dir = self.runtime / "evidence-archive"
        archive_dir.mkdir(exist_ok=True, mode=0o700)
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        moved = []
        names = ["dispatched_hashes.json", "unresolved_state.json", self.relay._pair_journal_path().name]
        for name in names:
            src = self.runtime / name
            if src.exists():
                dst = archive_dir / f"{timestamp}-{name}"
                shutil.move(str(src), str(dst))
                moved.append(name)
        return moved

    def verify(self, data=None):
        try:
            self._ensure_unlocked(check_busy=False)
            settings = validate_settings(data or self.settings)
            result = self.adapters.verify(settings["planner_url"], settings["worker_session"])
            if result.get("ok") is not True: raise RuntimeError(result.get("error") or "Connection verification failed")
            self.last_error = None
            self.relay._event("verify", "Planner conversation and Worker session identities verified")
            return {"ok": True, **result}
        except Exception as exc:
            self.last_error = str(exc)
            self.relay._event("verify", str(exc), "error")
            return {"ok": False, "error": str(exc)}

    def mutate(self, action, data=None):
        with self.lock:
            if self.operation_busy: raise RuntimeError("Another dashboard operation is already in progress")
            self.operation_busy = True
        try:
            if action == "verify":
                result = self.verify(data)
                if not result.get("ok"):
                    raise ValueError(result.get("error") or "Connection verification failed")
                return {"message": "Planner conversation and Worker session identities verified", **result}
            if action == "refresh_planner":
                self.adapters.refresh_planner(self.settings["planner_url"])
                self.relay._event("verify", "Planner tab refreshed by operator")
                return {"ok": True, "planner_refreshed": True,
                        "message": "Planner tab reloaded; conversation identity re-verified"}
            if action == "open_planner":
                result = self.adapters.open_planner(self.settings["planner_url"])
                self.relay._event("open", "Planner tab opened by operator")
                message = ("Planner tab opened in TerminalBot's browser and brought to the front" if result.get("opened")
                           else "Planner tab was already open in TerminalBot's browser; brought to the front")
                return {"ok": True, **result, "message": message}
            if action == "refresh":
                relay_status = self.relay.status()
                if relay_status["status"] != "stopped":
                    raise RuntimeError("Stop automation before resetting to a fresh start state")
                unsafe = self.relay._unsafe_operation() or relay_status.get("pending") or relay_status.get("unresolved")
                discard = bool((data or {}).get("discard_uncertain"))
                if unsafe and not discard:
                    raise RuntimeError("Uncertain delivery must be reconciled before Reset; evidence was retained")
                archived = self._archive_uncertain_evidence() if unsafe else []
                cleared = bool(unsafe)
                self.relay.state = _empty_state(self.settings["planner_url"], self.settings["worker_session"])
                self.relay.master_issues = []
                self.relay.dispatched_planner_payloads = set()
                self.last_error = None
                try:
                    self.adapters.refresh_planner(self.settings["planner_url"])
                except Exception as exc:
                    self.last_error = str(exc)
                    self.relay._event("refresh", f"Session state cleared; Planner refresh failed: {exc}", "error")
                    raise
                self.relay._event("refresh", "Planner page reset; pending and unresolved session state cleared")
                return {"ok": True, "status": "stopped", "planner_refreshed": True,
                        "session_state_cleared": True, "previous_hold_cleared": cleared,
                        "evidence_archived": archived}
            if action == "start":
                self.relay.start()
                self.last_error = None
                return {"ok": True, "status": "running", "warning": "Live ChatGPT/OpenCode messaging is enabled"}
            if action == "stop":
                result = self.relay.stop()
                self._disable_selected_auto_resume()
                if not result["ok"]: self.last_error = result.get("warning")
                return result
            if action == "pause":
                result = self.relay.graceful_pause()
                self._disable_selected_auto_resume()
                return result
            if action == "emergency_stop":
                result = self.relay.stop()
                self._disable_selected_auto_resume()
                return result
            if action == "emergency_stop_all":
                # One-time Stop All maps to the only active pair in this engine.
                # This adapter has no ownership-scoped Worker termination API.
                result = self.relay.stop()
                self._disable_all_auto_resume()
                termination = self.relay.record_stop_all([pair["id"] for pair in self.pairs])
                result["termination"] = termination["termination_status"]
                self.relay._event(
                    "stop_all",
                    "Stop All stopped relay transport; Bot-owned Worker termination is unsupported and remains unverified",
                    "warning",
                )
                return result
            if action == "resume":
                result = self.relay.resume()
                if not result["ok"]: self.last_error = result.get("error") or result.get("status")
                return result
            if action == "approve_stop":
                result = self.relay.approve_stop()
                return result
            raise ValueError("Unsupported operation")
        except Exception as exc:
            self.last_error = str(exc)
            raise
        finally:
            with self.lock: self.operation_busy = False

    def _disable_selected_auto_resume(self):
        selected = next(p for p in self.pairs if p["id"] == self.selected_pair_id)
        if selected.get("auto_resume"):
            pairs = [{**p, "auto_resume": False} if p["id"] == self.selected_pair_id else p
                     for p in self.pairs]
            self._write_profiles(pairs, self.selected_pair_id)
            self.pairs = pairs

    def _disable_all_auto_resume(self):
        if any(pair.get("auto_resume") for pair in self.pairs):
            pairs = [{**pair, "auto_resume": False} for pair in self.pairs]
            self._write_profiles(pairs, self.selected_pair_id)
            self.pairs = pairs


class PairValidationError(ValueError):
    def __init__(self, errors): self.errors = errors; super().__init__("Pair validation failed")


class Handler(BaseHTTPRequestHandler):
    server_version = "RelayLoop/2.0"
    def app(self): return self.server.app
    def json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try: self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError): pass
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/status": return self.json(200, self.app().status())
            if path == "/api/csrf": return self.json(200, {"csrf": self.app().csrf})
            if path == "/": path = "/index.html"
            if path == "/index.html":
                body = (ROOT / "index.html").read_bytes(); self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try: self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError): pass
                return
            self.send_error(404)
        except Exception as exc:
            try: self.json(500, {"error": str(exc)})
            except (BrokenPipeError, ConnectionResetError): pass
    def do_POST(self):
        expected = {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}
        if self.headers.get("Origin") not in expected: return self.json(403, {"error": "same-origin request required"})
        if self.headers.get("X-CSRF-Token") != self.app().csrf: return self.json(403, {"error": "CSRF token required"})
        try:
            size = int(self.headers.get("Content-Length", "0")); data = json.loads(self.rfile.read(size) or b"{}")
            path = urlparse(self.path).path
            if path == "/api/settings": result = {"ok": True, "settings": self.app().save(data)}
            elif path == "/api/pairs/save": result = self.app().save_pair(data)
            elif path == "/api/pairs/select": result = self.app().select_pair(data.get("id"))
            elif path in ("/api/start", "/api/stop", "/api/pause", "/api/verify", "/api/refresh", "/api/refresh_planner", "/api/open_planner", "/api/approve_stop", "/api/emergency_stop", "/api/emergency_stop_all", "/api/resume"): result = self.app().mutate(path.rsplit("/", 1)[1], data)
            else: return self.json(404, {"error": "not found"})
            return self.json(200, result)
        except Exception as exc: return self.json(409, {"error": str(exc), **({"field_errors": exc.errors} if isinstance(exc, PairValidationError) else {})})
    def log_message(self, *args): pass


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

def make_server(app, port=DEFAULT_PORT):
    server = _ReusableThreadingHTTPServer(("127.0.0.1", port), Handler); server.app = app; return server


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("--runtime", default=str(DEFAULT_RUNTIME)); parser.add_argument("--port", type=int, default=DEFAULT_PORT); parser.add_argument("--open", action="store_true")
    args = parser.parse_args(); app = App(args.runtime)
    try: server = make_server(app, args.port)
    except OSError as exc: print(f"Failed to bind port {args.port}: {exc}", flush=True); raise SystemExit(1)
    url = f"http://127.0.0.1:{server.server_port}/"; print(url, flush=True)
    if args.open: webbrowser.open(url)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        app.relay.stop(); server.server_close()


if __name__ == "__main__": main()
