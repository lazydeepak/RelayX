#!/usr/bin/env python3
"""Safe, local-only dashboard for the packaged Terminal Bot controller."""
from __future__ import annotations
import argparse, json, os, secrets, subprocess, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
DEFAULT_CONTROLLER = Path.home() / "Library/Application Support/TerminalBotController/03c8e1f/revisions/47bb3b7/extracted/relay-beacon-cli/controller.py"
DEFAULT_RUNTIME = Path.home() / ".local/state/terminal-bot-dashboard"
DEFAULTS = {"planner_url": "https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/6ae4d33a-bee0-83ec-9308-7d48b781c915", "worker_session": "ses_e633ab8d1ffe1C0ztZtJXXfI0t", "project_dir": "/Users/lazydeepak/dev/Bot-architecture-recovery"}

def validate_settings(data):
    from urllib.parse import urlparse
    u, s, p = data.get("planner_url", "").strip(), data.get("worker_session", "").strip(), data.get("project_dir", "").strip()
    if urlparse(u).scheme not in ("http", "https") or not urlparse(u).netloc: raise ValueError("Planner URL must be an http(s) URL")
    if not s or any(c.isspace() for c in s): raise ValueError("Worker session is required and may not contain spaces")
    if not p or not os.path.isabs(p): raise ValueError("Project directory must be an absolute path")
    return {"planner_url": u, "worker_session": s, "project_dir": p}

class App:
    def __init__(self, runtime=None, controller=DEFAULT_CONTROLLER, runner=None):
        self.runtime = Path(runtime or DEFAULT_RUNTIME).expanduser(); self.runtime.mkdir(parents=True, exist_ok=True)
        self.settings_path, self.binding_path, self.timeline_path = self.runtime/"settings.json", self.runtime/"binding.json", self.runtime/"timeline.jsonl"
        self.controller = Path(controller); self.runner = runner or subprocess.run
        self.lock = threading.Lock(); self.busy = False; self.csrf = secrets.token_urlsafe(32); self.last_verification = None
        self.settings = dict(DEFAULTS)
        if self.settings_path.exists():
            try: self.settings.update(json.loads(self.settings_path.read_text()))
            except (OSError, ValueError): pass
    def event(self, kind, message, level="info"):
        row={"time":time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),"kind":kind,"message":message,"level":level}
        with self.timeline_path.open("a", encoding="utf8") as f: f.write(json.dumps(row)+"\n")
    def timeline(self):
        if not self.timeline_path.exists(): return []
        rows=[]
        for line in self.timeline_path.read_text().splitlines()[-30:]:
            try: rows.append(json.loads(line))
            except ValueError: pass
        return list(reversed(rows))
    def status(self):
        try:
            r=self.runner([sys.executable,str(self.controller),"--runtime",str(self.runtime),"status","relay"], capture_output=True,text=True,timeout=5)
            raw=(r.stdout or "").strip(); data=json.loads(raw) if raw else {}
        except Exception as e: data={"status":"unknown","error":str(e)}
        state=data.get("status","unknown"); active=state in ("running","starting")
        known = state in ("stopped", "running", "starting")
        return {"status":state if known else "unknown","controller":data,"expected_turn":"Planner" if active else "Unknown — held","extraction":"Source unknown — identity not verified","latest_preview":"No safe preview available","delivery":"Streaming / held" if active else "Held — controller not running","pending":"unverified" if not known else 0,"ambiguous":"unverified" if not known else 0,"timeline":self.timeline(),"settings":self.settings,"binding_active":self.binding_path.exists()}
    def mutate(self, action):
        if not self.lock.acquire(False): raise RuntimeError("Another controller operation is already in progress")
        self.busy=True
        try:
            if action == "start": args=["start","relay"]; msg="Synthetic controller start requested"
            elif action == "stop": args=["stop","relay"]; msg="Graceful controller stop requested"
            else: raise ValueError("Unsupported operation")
            r=self.runner([sys.executable,str(self.controller),"--runtime",str(self.runtime),"--mode","synthetic",*args],capture_output=True,text=True,timeout=20)
            self.event(action,msg,"info" if r.returncode==0 else "error")
            return {"ok":r.returncode==0,"output":(r.stdout or r.stderr or "").strip()}
        finally: self.busy=False; self.lock.release()
    def save(self, data):
        if self.status()["status"] not in ("stopped","unknown"): raise ValueError("Settings can only be saved while stopped")
        self.settings=validate_settings(data); self.last_verification=None; self.settings_path.write_text(json.dumps(self.settings,indent=2)+"\n"); os.chmod(self.settings_path,0o600); self.event("settings","Settings saved"); return self.settings
    def _json_stdout(self, result):
        """Parse the last JSON line, keeping extractor diagnostics on stderr."""
        for line in reversed((result.stdout or "").splitlines()):
            try: return json.loads(line)
            except ValueError: continue
        return {}

    def verify(self):
        """Perform read-only evidence checks; never submit a provider message."""
        self.last_verification = None
        try:
            settings = validate_settings(self.settings)
        except ValueError as exc:
            result = {"ok": False, "planner": {"error": str(exc)}, "worker": {"error": "settings invalid"}, "provider_calls": 0}
            self.event("verify", "Verification incomplete", "error")
            return result
        requested = settings["planner_url"]
        expected_id = (urlparse(requested).path.rstrip("/").split("/")[-1]
                       if "/c/" in urlparse(requested).path else "")
        planner = {"requested_url": requested, "conversation_id": expected_id,
                   "conversation_url": None, "exact_url": False,
                   "exact_conversation": False, "authBlocked": None,
                   "rendered": False, "stable_user_identities": False,
                   "completion_status": None, "evidence_state": None,
                   "error": None}
        worker = {"session_id": settings["worker_session"], "location": None,
                  "location_matches": False, "error": None}
        try:
            extractor = self.controller.parent / "extract_chatgpt.js"
            env = os.environ.copy()
            env["BOT_CHROME_PROFILE"] = env.get("BOT_CHROME_PROFILE") or str(Path.home() / ".agent-relay/chrome-profile")
            result = self.runner(["node", str(extractor), requested], capture_output=True,
                                 text=True, timeout=75, env=env)
            payload = self._json_stdout(result)
            diagnostics = payload.get("diagnostics") or {}
            tab_state = diagnostics.get("tab_state") or {}
            observed_url = payload.get("conversation_url")
            planner.update({
                "conversation_url": observed_url,
                "exact_url": observed_url == requested,
                "exact_conversation": bool(expected_id and observed_url and
                    urlparse(observed_url).path.rstrip("/").endswith("/c/" + expected_id)),
                "authBlocked": tab_state.get("authBlocked"),
                "rendered": bool(diagnostics.get("rendered")),
                "stable_user_identities": bool(payload.get("user_turns")) and
                    all(bool(turn.get("id")) for turn in payload.get("user_turns", [])),
                "completion_status": payload.get("completion_status"),
                "evidence_state": payload.get("evidence_state"),
                "error": payload.get("error_reason") or (result.stderr or "").strip() or None,
            })
        except Exception as exc:
            planner["error"] = str(exc)
        try:
            result = self.runner([os.environ.get("OPENCODE_BIN", "opencode"), "api", "session.get",
                                  "--param", "sessionID=" + settings["worker_session"]],
                                 capture_output=True, text=True, timeout=15, env=os.environ.copy())
            payload = self._json_stdout(result)
            metadata = payload.get("data", payload)
            location = (metadata.get("location") or {}).get("directory")
            worker.update({"location": location, "location_matches": bool(location) and
                           os.path.realpath(location) == os.path.realpath(settings["project_dir"])})
            if not location: worker["error"] = "OpenCode session has no location"
        except Exception as exc:
            worker["error"] = str(exc)
        ok = (planner["exact_url"] and planner["exact_conversation"] and
              planner["completion_status"] == "completed" and planner["authBlocked"] is False and
              planner["rendered"] and planner["stable_user_identities"] and worker["location_matches"])
        verification = {"ok": ok, "planner": planner, "worker": worker, "provider_calls": 0}
        if ok: self.last_verification = {"settings": dict(settings), "result": verification}
        self.event("verify", "Read-only verification completed" if ok else "Verification incomplete", "info" if ok else "error")
        return verification
    def activate(self):
        if self.status()["status"] != "stopped": raise ValueError("Binding can only be activated while stopped")
        if not self.last_verification or self.last_verification["settings"] != validate_settings(self.settings):
            raise ValueError("A latest successful read-only verification is required before activation")
        self.binding_path.write_text(json.dumps(self.settings)+"\n"); os.chmod(self.binding_path,0o600); self.event("activate","Binding activated with mode 0600"); return {"ok":True,"mode":"0600"}

class Handler(BaseHTTPRequestHandler):
    server_version="TerminalBotDashboard/1.0"
    def app(self): return self.server.app
    def json(self, code, value):
        body=json.dumps(value).encode(); self.send_response(code); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        path=urlparse(self.path).path
        if path=="/api/status": return self.json(200,self.app().status())
        if path=="/api/csrf": return self.json(200,{"csrf":self.app().csrf})
        if path=="/": path="/index.html"
        if path=="/favicon.ico":
            self.send_response(204); self.end_headers(); return
        if path=="/index.html":
            body=(ROOT/"index.html").read_bytes(); self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body); return
        self.send_error(404)
    def do_POST(self):
        origin=self.headers.get("Origin")
        # Browser mutations must prove both provenance and intent.  Requiring
        # Origin (rather than merely accepting a missing header) also keeps a
        # remote page from using a permissive non-browser client as a CSRF shim.
        if origin not in ("http://127.0.0.1:%d"%self.server.server_port,"http://localhost:%d"%self.server.server_port): return self.json(403,{"error":"same-origin request required"})
        if self.headers.get("X-CSRF-Token") != self.app().csrf: return self.json(403,{"error":"csrf token required"})
        try:
            n=int(self.headers.get("Content-Length",0)); data=json.loads(self.rfile.read(n) or b"{}")
            path=urlparse(self.path).path
            if path=="/api/start" or path=="/api/stop": out=self.app().mutate(path.rsplit("/",1)[1])
            elif path=="/api/settings": out={"ok":True,"settings":self.app().save(data)}
            elif path=="/api/verify": out=self.app().verify()
            elif path=="/api/activate": out=self.app().activate()
            else: return self.json(404,{"error":"not found"})
            self.json(200,out)
        except Exception as e: self.json(409,{"error":str(e)})
    def log_message(self,*args): pass

def make_server(app):
    """Create an unstarted loopback server; port 0 lets the OS allocate it."""
    http=ThreadingHTTPServer(("127.0.0.1",0),Handler); http.app=app; return http

def main():
    p=argparse.ArgumentParser(); p.add_argument("--runtime",default=str(DEFAULT_RUNTIME)); p.add_argument("--open",action="store_true"); args=p.parse_args()
    app=App(args.runtime); http=make_server(app)
    url="http://127.0.0.1:%d/"%http.server_port; print(url,flush=True)
    if args.open: webbrowser.open(url)
    try: http.serve_forever()
    except KeyboardInterrupt: pass
    finally: http.server_close()
if __name__=="__main__": main()
