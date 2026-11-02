"""Small, single-pair Planner <-> OpenCode relay with fail-closed delivery state."""
from __future__ import annotations

import hashlib
import fcntl
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path


def _atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        try: os.unlink(temporary)
        except FileNotFoundError: pass


def _connection_key(url, session):
    return hashlib.sha256((url + "\0" + session).encode()).hexdigest()


def _empty_state(url, session):
    return {
        "schema": 1, "planner_url": url, "worker_session": session,
        "last_planner_id": None, "last_worker_id": None,
        "expected_speaker": "planner", "pending": None,
        "last_confirmed_turn": None, "unresolved": None,
        "updated_at": time.time(), "activity": [],
    }


class LiveAdapters:
    """Real destinations. No call is made until the operator starts the relay."""
    def __init__(self, adapter_dir, opencode_bin="opencode", runner=subprocess.run):
        self.adapter_dir = Path(adapter_dir)
        self.opencode_bin = opencode_bin
        self.runner = runner

    @staticmethod
    def _json(result):
        for line in reversed((result.stdout or "").splitlines()):
            try: return json.loads(line)
            except ValueError: continue
        return {}

    def _extract(self, url):
        result = self.runner(["node", str(self.adapter_dir / "extract_chatgpt.js"), url],
                             capture_output=True, text=True, timeout=75,
                             env={**os.environ, "BOT_CHATGPT_URL": url})
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Planner extraction failed")[-1500:])
        data = self._json(result)
        from urllib.parse import urlparse
        def conv_id(value):
            parts = urlparse(value or "").path.rstrip("/").split("/")
            return parts[-1] if len(parts) >= 2 and parts[-2] == "c" else None
        expected_id = conv_id(url)
        if not expected_id or conv_id(data.get("conversation_url")) != expected_id:
            raise RuntimeError("Planner extractor observed a different conversation")
        turn = next((m for m in reversed(data.get("all_turns", [])) if m.get("id")), None)
        return {
            "id": data.get("message_identifier"), "text": data.get("extracted_text", ""),
            "role": "assistant" if data.get("latest_message_is_assistant") else "other",
            "completed": data.get("completion_status") == "completed",
            "conversation_id": data.get("conversation_id") or expected_id,
            "diagnostics": data.get("diagnostics") or {}, "all_turns": data.get("all_turns") or [],
            "turn": turn,
        }

    def verify(self, url, session):
        planner = self._extract(url)
        diagnostics = planner.get("diagnostics", {})
        if not diagnostics.get("rendered") or diagnostics.get("tab_state", {}).get("authBlocked") is not False:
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
                "worker_session": payload["id"], "worker_project": (payload.get("location") or {}).get("directory")}

    def planner_latest(self, url):
        return self._extract(url)

    def _worker_messages(self, session):
        fd, path = tempfile.mkstemp(prefix="terminalbot-export-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf8") as output:
                result = self.runner([self.opencode_bin, "session", "export", session],
                                     stdout=output, stderr=subprocess.PIPE, text=True,
                                     timeout=30, env=os.environ.copy())
            if result.returncode:
                raise RuntimeError((result.stderr or result.stdout or "Worker export failed")[-1000:])
            data = json.loads(Path(path).read_text(encoding="utf8"))
            messages = data.get("messages", [])
            return messages
        finally:
            try: os.unlink(path)
            except OSError: pass

    @staticmethod
    def _worker_text(msg):
        info = msg.get("info", {}) if isinstance(msg, dict) else {}
        parts = msg.get("content", msg.get("parts", info.get("parts", [])))
        text = msg.get("text")
        if not text:
            text = "\n".join(p.get("text", "") for p in parts
                              if isinstance(p, dict) and p.get("type") == "text")
        return (text or "").strip()

    def worker_latest(self, session):
        messages = self._worker_messages(session)
        if not messages or messages[-1].get("type") != "idle": return None
        for msg in reversed(messages):
            info = msg.get("info", {}) if isinstance(msg, dict) else {}
            role = info.get("role", msg.get("type"))
            if role != "assistant": continue
            text = self._worker_text(msg)
            done = bool((msg.get("time") or info.get("time") or {}).get("completed")) or messages[-1].get("type") == "idle"
            if text and done:
                return {"id": info.get("id", msg.get("id")), "text": text, "role": "assistant", "completed": True}
        return None

    def deliver_worker(self, session, text):
        before = self._worker_messages(session)
        old_user_ids = {m.get("id") or m.get("info", {}).get("id") for m in before
                        if isinstance(m, dict) and (m.get("type") == "user" or m.get("info", {}).get("role") == "user")}
        result = self.runner([self.opencode_bin, "run", "--session", session, "--format", "json", text],
                             capture_output=True, text=True, timeout=3600, env=os.environ.copy())
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Worker delivery outcome is uncertain")[-1500:])
        after = self._worker_messages(session)
        candidates = []
        for msg in after:
            info = msg.get("info", {}) if isinstance(msg, dict) else {}
            role = info.get("role", msg.get("type"))
            mid = info.get("id", msg.get("id"))
            if role == "user" and mid and mid not in old_user_ids and self._worker_text(msg) == text:
                candidates.append(mid)
        if len(candidates) != 1 or not candidates[0]:
            raise RuntimeError("Worker accepted payload was not uniquely confirmed in session export")
        return {"confirmed": True, "destination_message_id": candidates[0], "provenance": "opencode.session.export"}

    def deliver_planner(self, url, text):
        # The submission adapter is implemented alongside the existing verified
        # ChatGPT DOM extractor and returns exact post-submit message evidence.
        result = self.runner(["node", str(self.adapter_dir / "send_chatgpt.js"), url, text],
                             capture_output=True, text=True, timeout=180, env=os.environ.copy())
        payload = self._json(result)
        if result.returncode or payload.get("confirmed") is not True:
            raise RuntimeError(payload.get("reason") or "Planner delivery outcome is uncertain")
        return payload


class RelayRunner:
    def __init__(self, runtime, planner_url, worker_session, adapters, interval=2.0, on_event=None):
        self.runtime = Path(runtime)
        self.planner_url, self.worker_session = planner_url, worker_session
        self.adapters, self.interval, self.on_event = adapters, interval, on_event
        key = _connection_key(planner_url, worker_session)
        self.state_path = self.runtime / "connections" / (key + ".json")
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.running = False
        self._lock_fd = None
        self.state = self._load()

    def _load(self):
        try:
            state = json.loads(self.state_path.read_text(encoding="utf8"))
            if state.get("planner_url") != self.planner_url or state.get("worker_session") != self.worker_session:
                raise ValueError("connection identity mismatch")
            pending = state.get("pending") or {}
            if pending.get("stage") == "awaiting_worker":
                state["pending"] = None
            elif pending:
                state["unresolved"] = {**pending, "reason": "process restarted before delivery was confirmed"}
                state["pending"] = None
            return state
        except FileNotFoundError:
            return _empty_state(self.planner_url, self.worker_session)

    def _save(self):
        self.state["updated_at"] = time.time()
        _atomic_json(self.state_path, self.state)

    def _event(self, kind, message, level="info"):
        row = {"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
               "kind": kind, "message": message, "level": level}
        self.state.setdefault("activity", []).append(row)
        self.state["activity"] = self.state["activity"][-50:]
        self._save()
        if self.on_event: self.on_event(row)

    def verify(self):
        return self.adapters.verify(self.planner_url, self.worker_session)

    def start(self):
        with self.lock:
            if self.running: raise RuntimeError("Automation is already running")
            if self.state.get("unresolved"):
                raise RuntimeError("Unresolved delivery must be reviewed; automatic resend is disabled")
            lock_path = self.runtime / "automation.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(self._lock_fd); self._lock_fd = None
                raise RuntimeError("Another TerminalBot automation loop already owns this runtime")
            # Capture a fresh baseline before launching the poll loop. Existing
            # history is never replayed, even after settings are switched back.
            try:
                planner = self.adapters.planner_latest(self.planner_url)
                worker = self.adapters.worker_latest(self.worker_session)
                if not self.state.get("last_planner_id"):
                    self.state["last_planner_id"] = planner.get("id") if planner else None
                if not self.state.get("last_worker_id"):
                    self.state["last_worker_id"] = worker.get("id") if worker else None
                if self.state.get("pending"):
                    raise RuntimeError("Pending delivery is unresolved; refusing restart")
                self._save()
                self.stop_event.clear()
                self.running = True
                self._event("start", "Automation started from fresh conversation baselines")
                self.thread = threading.Thread(target=self._loop, name="terminalbot-relay", daemon=True)
                self.thread.start()
            except Exception:
                self._release_runtime_lock()
                raise

    def _release_runtime_lock(self):
        if self._lock_fd is not None:
            try: fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    def stop(self, timeout=10):
        with self.lock:
            if not self.running: return {"ok": True, "status": "stopped"}
            self.stop_event.set()
            thread = self.thread
        thread.join(timeout)
        with self.lock:
            if thread.is_alive():
                return {"ok": False, "status": "stopping", "warning": "Current adapter call has not returned; state is retained"}
            self.running = False
            self._event("stop", "Automation stopped gracefully")
            return {"ok": True, "status": "stopped"}

    def _loop(self):
        try:
            while not self.stop_event.is_set():
                if self.state.get("unresolved"):
                    break
                try:
                    if self.state["expected_speaker"] == "planner": self._planner_turn()
                    else: self._worker_turn()
                except Exception as exc:
                    with self.lock:
                        if self.state.get("pending"):
                            self.state["unresolved"] = {**self.state["pending"], "reason": str(exc)}
                            self.state["pending"] = None
                        self._event("error", str(exc), "error")
                    break
                self.stop_event.wait(self.interval)
        finally:
            with self.lock:
                self.running = False
                self._release_runtime_lock()

    def _planner_turn(self):
        msg = self.adapters.planner_latest(self.planner_url)
        if not msg or not msg.get("completed") or msg.get("role") != "assistant" or not msg.get("id") or not msg.get("text"):
            return
        if msg["id"] == self.state.get("last_planner_id"): return
        pending = {"direction": "planner_to_worker", "source_id": msg["id"], "stage": "submitting", "text": msg["text"]}
        with self.lock:
            self.state["pending"] = pending; self._save()
        self._event("extract", "New completed Planner assistant message extracted")
        receipt = self.adapters.deliver_worker(self.worker_session, msg["text"])
        if receipt.get("confirmed") is not True: raise RuntimeError("Worker acceptance was not confirmed")
        with self.lock:
            self.state["last_planner_id"] = msg["id"]
            self.state["pending"]["stage"] = "awaiting_worker"
            self.state["pending"]["worker_receipt"] = receipt
            self.state["expected_speaker"] = "worker"
            self._event("delivery", "Planner → Worker delivery confirmed")

    def _worker_turn(self):
        msg = self.adapters.worker_latest(self.worker_session)
        if not msg or not msg.get("completed") or msg.get("role") != "assistant" or not msg.get("id") or not msg.get("text"):
            return
        if msg["id"] == self.state.get("last_worker_id"): return
        pending = {"direction": "worker_to_planner", "source_id": msg["id"], "stage": "submitting", "text": msg["text"]}
        with self.lock:
            self.state["pending"] = pending; self._save()
        self._event("extract", "Completed Worker response extracted")
        receipt = self.adapters.deliver_planner(self.planner_url, msg["text"])
        if receipt.get("confirmed") is not True: raise RuntimeError("Planner acceptance was not confirmed")
        with self.lock:
            self.state["last_worker_id"] = msg["id"]
            self.state["last_confirmed_turn"] = {"planner_id": self.state.get("last_planner_id"),
                                                  "worker_id": msg["id"], "planner_receipt": receipt}
            self.state["pending"] = None
            self.state["expected_speaker"] = "planner"
            self._event("delivery", "Worker → Planner delivery confirmed; turn advanced")

    def status(self):
        with self.lock:
            return {"status": "running" if self.running else "stopped",
                    "expected_speaker": self.state.get("expected_speaker"),
                    "pending": self.state.get("pending"), "unresolved": self.state.get("unresolved"),
                    "last_confirmed_turn": self.state.get("last_confirmed_turn"),
                    "last_planner_id": self.state.get("last_planner_id"),
                    "last_worker_id": self.state.get("last_worker_id"),
                    "activity": list(reversed(self.state.get("activity", [])))}
