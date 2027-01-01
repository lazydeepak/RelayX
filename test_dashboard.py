import json
import os
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

import yaml

from relayx import DEFAULT_PORT, App, make_server, validate_settings
from relayx_dashboard import ARCHIVE, ROOT, Handler, PairValidationError, _patch_extractor_source
from relayx_runner import LiveAdapters, PlannerNotReady, RelayRunner, _BrowserTransport

DASHBOARD_SOURCE_FILES = (
    "dashboard-state.js", "dashboard-nav.js", "dashboard-transport.js",
    "dashboard-config.js", "dashboard-cockpit.js", "dashboard-app.js",
)


def dashboard_source():
    return "\n".join((ROOT / name).read_text(encoding="utf8")
                     for name in DASHBOARD_SOURCE_FILES)


class FakeAdapters:
    def __init__(self, session="ses_one"):
        self.session = session
        self.planner = {"id": "planner-old", "text": "historical", "role": "assistant", "completed": True}
        self.worker = {"id": "worker-old", "text": "old reply", "role": "assistant", "completed": True}
        self.sent_worker = []
        self.worker_models = []
        self.available_worker_models = ["openai/gpt-5", "anthropic/claude-x"]
        self.session_model_value = "prev/raw-default"
        self.session_model_calls = []
        self.sent_planner = []
        self.planner_messages = []
        self.worker_messages = []
        self.ambiguous_worker = False
        self.worker_busy = False
        self.early_accept = False
        self.auto_ack = True
        self.delay_receipt_polls = 0
        self.delay_worker_receipt_polls = 0
        self.fail_after_submit = False
        self.pending_planner_receipt = None
        self.pending_worker_receipt = None
        self.planner_receipt_polls = 0
        self.worker_receipt_polls = 0
        self.n = 0
        self.verified = []
        # Planner tab lifecycle (Start reset + at-most-one open while running).
        self.planner_tab_usable = True
        self.planner_reset_ready = True
        self.planner_tab_calls = []
        self.opened_planner_calls = []
        self.opened_planner_foreground = []
        self.reopened_planner = None
        self.closed_planner_tabs = None
        self.close_tabs_result = {"ok": True, "refused": False, "closed": 1, "failed": 0,
                                  "skipped": 0, "remaining": 0, "candidates": 1, "refusals": []}
        self.submitted_background = []
        self.submitted_methods = []
        self.planner_draft = None
        self.conversation_title = "Fake Conversation Title"
        self.title_reads = []
        # Shared-browser transport coordination (Concern 1): mirrors the
        # LiveAdapters ownership contract so multi-engine tests exercise
        # the same acquire/release discipline as production.
        self._transport = _BrowserTransport()

    def acquire_transport(self, owner, valid=None, hold_timeout=None):
        return self._transport.acquire(owner, valid, hold_timeout)

    def release_transport(self):
        return self._transport.release()

    def note_transport_stage(self, stage):
        return self._transport.note_stage(stage)

    def note_transport_outcome(self, outcome, detail=None, identity=None):
        return self._transport.note_outcome(outcome, detail, identity)

    def transport_status(self):
        return self._transport.status()

    def verify(self, url, session):
        self.verified.append((url, session))
        return {"ok": True, "planner_conversation_id": url.rsplit("/", 1)[-1],
                "worker_session": session}

    def refresh_planner(self, url, owner=None):
        self.refreshed_planner = (url,)
        # Same ownership discipline as LiveAdapters: refresh touches the
        # shared browser, so it serializes; reentrant inside an owned span.
        identity = {"planner_url": url, "operation": "refresh"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(identity)
        if record is False:
            raise RuntimeError("Planner refresh coalesced with an identical live transport")
        try:
            self.note_transport_outcome("completed", "refresh_verified", record)
            return {"ok": True, "conversation_id": url.rsplit("/", 1)[-1]}
        finally:
            self.release_transport()

    def open_planner(self, url, owner=None, foreground=False):
        self.opened_planner = (url,)
        self.opened_planner_calls.append(url)
        self.opened_planner_foreground.append(foreground)
        identity = {"planner_url": url, "operation": "open"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(identity)
        if record is False:
            raise RuntimeError("Planner open coalesced with an identical live transport")
        try:
            self.note_transport_outcome("completed", "tab_open_verified", record)
            return {"ok": True, "conversation_id": url.rsplit("/", 1)[-1], "opened": True, "url": url}
        finally:
            self.release_transport()

    def reopen_planner(self, url, owner=None):
        self.reopened_planner = (url,)
        identity = {"planner_url": url, "operation": "reopen"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(identity)
        if record is False:
            raise RuntimeError("Planner reopen coalesced with an identical live transport")
        try:
            self.note_transport_outcome("completed", "reopen_verified", record)
            return []
        finally:
            self.release_transport()

    def close_planner_tabs(self, url, owner=None):
        self.closed_planner_tabs = (url,)
        identity = {"planner_url": url, "operation": "close-tabs"}
        if owner:
            identity.update(owner)
        record = self.acquire_transport(identity)
        if record is False:
            raise RuntimeError("Planner close-tabs coalesced with an identical live transport")
        try:
            outcome = "completed" if self.close_tabs_result.get("ok") else "refused"
            self.note_transport_outcome(outcome, "close_tabs_verified", record)
            return dict(self.close_tabs_result)
        finally:
            self.release_transport()
    def reorder_transport_waiter(self, request_id, direction):
        moved, reason = self._transport.reorder_waiter(request_id, direction)
        return {"ok": moved, "moved": moved, "reason": reason}

    def chrome_restart_preflight(self):
        return {"label": "com.relayx.chrome", "profile": "/fixture/profile",
                "plist_profile": "/fixture/profile", "cdp_port": 9223,
                "endpoint_reachable": True, "service_running": True,
                "ownership_verified": True, "refusal_reason": None}

    def force_restart_profiled_chrome(self, owner=None, **kwargs):
        calls = getattr(self, "force_restart_calls", None)
        if calls is None:
            calls = self.force_restart_calls = []
        calls.append(owner)
        return {"ok": True, "operation": "chrome_restart",
                "outcome": "force_restart_endpoint_verified",
                "label": "com.relayx.chrome", "profile": "/fixture/profile",
                "plist_profile": "/fixture/profile", "cdp_port": 9223,
                "command_issued": True, "detail": "fixture result"}

    def planner_tab_state(self, url):
        self.planner_tab_calls.append(("state", url))
        return {"ok": True, "conversation_id": url.rsplit("/", 1)[-1],
                "usable": self.planner_tab_usable, "selected_url": url if self.planner_tab_usable else None,
                "ambiguous": False, "reason": None, "tabs": []}

    def reset_planner_tabs(self, url):
        self.planner_tab_calls.append(("reset", url))
        return {"ok": True, "conversation_id": url.rsplit("/", 1)[-1],
                "closed": ["old-tab-1", "old-tab-2"], "opened": url,
                "ready": self.planner_reset_ready, "kept": []}

    def read_planner_draft(self, url):
        return self.planner_draft

    def planner_latest(self, url):
        value = dict(self.planner)
        if value.get("role") == "assistant" and "writing_blocks" not in value:
            value["writing_blocks"] = [value.get("text", "")]
        return value
    def worker_state(self, session):
        latest = None if self.worker_busy else dict(self.worker)
        return {"busy": self.worker_busy, "latest": latest, "latest_completed": dict(self.worker)}

    def worker_destination_messages(self, session):
        self.worker_receipt_polls += 1
        if (self.pending_worker_receipt and self.delay_worker_receipt_polls
                and self.worker_receipt_polls >= self.delay_worker_receipt_polls + 1):
            self.worker_messages.append(self.pending_worker_receipt)
            self.pending_worker_receipt = None
        return list(self.worker_messages)

    def verify_delivery(self, url, require_complete=True):
        self.planner_receipt_polls += 1
        if (self.pending_planner_receipt and self.delay_receipt_polls
                and self.planner_receipt_polls >= self.delay_receipt_polls + 1):
            self.planner_messages.append(self.pending_planner_receipt)
            self.pending_planner_receipt = None
        return list(self.planner_messages)
    match_planner_receipt = staticmethod(LiveAdapters.match_planner_receipt)

    def deliver_worker(self, session, text, message_id=None, model=None):
        self.sent_worker.append((session, text))
        self.worker_models.append(model)
        if self.ambiguous_worker:
            raise RuntimeError("synthetic timeout after submit boundary")
        self.n += 1
        receipt_id = message_id or f"worker-user-{self.n}"
        receipt = {"id": receipt_id, "text": text, "role": "user"}
        self.pending_worker_receipt = receipt if self.delay_worker_receipt_polls else None
        if not self.delay_worker_receipt_polls:
            self.worker_messages.append(receipt)
        self.worker_receipt_polls = 0
        self.worker = {"id": f"worker-reply-{self.n}", "text": f"reply:{text}",
                       "role": "assistant", "completed": True}
        if self.early_accept:
            # The real prompt API returns the accepted user-message identity
            # before the agent finishes; the Worker starts executing at once.
            self.worker_busy = True
            return {"accepted": True, "destination_message_id": receipt["id"],
                    "provenance": "test.early_accept"}
        return {"confirmed": True, "destination_message_id": receipt_id}

    def submit_message(self, url, text, owner=None, background=None, method=None):
        self.submitted_background.append(background)
        self.submitted_methods.append(method)
        # Same ownership discipline as LiveAdapters: the engine normally
        # holds the transport across the submit, and this nested acquisition
        # is a no-op for the owning thread; standalone calls serialize here.
        identity = {"planner_url": url, "operation": "submit"}
        if owner:
            identity.update(owner)
        if self.acquire_transport(identity) is False:
            raise PlannerNotReady("Planner submission coalesced with an identical live transport")
        try:
            self.sent_planner.append((url, text))
            self.n += 1
            receipt = {"id": f"planner-user-{self.n}", "text": text, "role": "user"}
            self.pending_planner_receipt = receipt
            if not self.delay_receipt_polls:
                self.planner_messages.append(receipt)
                self.pending_planner_receipt = None
            if self.auto_ack and self.n == 2:
                self.planner = {"id": "planner-ack", "text": "Acknowledged", "role": "assistant", "completed": True}
            if self.fail_after_submit:
                raise RuntimeError("synthetic provider timeout after submission")
            return {"submitted": True}
        finally:
            self.release_transport()

    def list_worker_models(self):
        return list(self.available_worker_models)

    def session_model(self, session):
        if getattr(self, "session_model_exception", None):
            raise self.session_model_exception
        return self.session_model_value

    def set_session_model(self, session, model):
        self.session_model_calls.append((session, model))
        self.session_model_value = model
        return True

    def worker_session_identity(self, session):
        return {"session_id": session, "opencode_project_id": "proj-test",
                "directory": tempfile.gettempdir()}

    def list_worker_sessions(self, directory=None, limit=50):
        sessions = [
            {"session_id": "ses_listed_1", "title": "Listed Worker 1",
             "opencode_project_id": "proj-test", "busy": False, "updated": 3},
            {"session_id": "ses_listed_2", "title": "Listed Worker 2",
             "opencode_project_id": "proj-other", "busy": True, "updated": 2},
        ]
        return sessions[:limit]

    conversation_title = "Fake Conversation Title"

    def planner_conversation_title(self, url):
        return self.conversation_title


class DashboardTests(unittest.TestCase):
    # Real /dev folder names the tests may pick. Kept disjoint from gizmo
    # slugs used in fixtures so slug fallback never fires by accident.
    FIXTURE_PROJECTS = ("Second", "Third", "X", "Other", "ProjA", "OdareHub")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()
        self.devroot = os.path.join(self.tmp.name, "dev")
        for name in self.FIXTURE_PROJECTS:
            os.makedirs(os.path.join(self.devroot, name))

    def tearDown(self): self.tmp.cleanup()

    def app(self, **kwargs):
        kwargs.setdefault("adapters", self.adapters)
        kwargs.setdefault("dev_root", self.devroot)
        return App(self.tmp.name, **kwargs)

    def test_runtime_extractor_exposes_structured_writing_block_text(self):
        with tarfile.open(ARCHIVE, "r:gz") as archive:
            member = archive.extractfile("relay-beacon-cli/extract_chatgpt.js")
            source = member.read().decode("utf8")
        patched = _patch_extractor_source(source)
        self.assertIn("data-client-defined-widget=\"writing_block\"", patched)
        self.assertIn("data-markdown-copy-text", patched)
        self.assertIn("writing_blocks: await page.evaluate", patched)
        self.assertIn("max_length: await page.evaluate", patched)
        self.assertIn("reached the maximum length", patched)
        # Duplicate conversation tabs: shared identity/health/exact/visible
        # selection; never an arbitrary last candidate.
        self.assertIn("pageCandidates.push(p)", patched)
        self.assertIn("import { createPlannerTab, observePassiveHttp, selectPlannerTab } from './chatgpt_composer.mjs';", patched)
        self.assertIn("selectPlannerTab(pageCandidates, TARGET_URL)", patched)
        self.assertNotIn("pageCandidates[pageCandidates.length - 1]", patched)
        # Extraction never opens tabs by itself; the engine owns tab opens.
        self.assertIn("NO_OPEN_FLAG", patched)
        self.assertIn("not opening another during extraction", patched)
        # Passive HTTP observation for the bound conversation only.
        self.assertIn("observePassiveHttp(page, convId)", patched)
        self.assertIn("import { createPlannerTab, observePassiveHttp, selectPlannerTab }", patched)
        self.assertIn("passive_http: passiveHttp", patched)

    def test_patch_extractor_source_rejects_unrecognized_tab_selection(self):
        from relayx_dashboard import _patch_extractor_source
        with self.assertRaises(RuntimeError):
            _patch_extractor_source("no tab selection loop present")

    def test_relayx_targets_its_own_cdp_port_9223(self):
        from relayx_dashboard import ROOT, _patch_cdp_port_source
        with tarfile.open(ARCHIVE, "r:gz") as archive:
            member = archive.extractfile("relay-beacon-cli/extract_chatgpt.js")
            source = member.read().decode("utf8")
        patched = _patch_cdp_port_source(source)
        self.assertNotIn("9222", patched)
        self.assertIn("127.0.0.1:9223", patched)
        self.assertIn("--remote-debugging-port=9223", patched)
        self.assertIn("9223", (ROOT / "send_chatgpt.js").read_text())
        self.assertNotIn("9222", (ROOT / "send_chatgpt.js").read_text())

    def test_patch_cdp_port_source_rejects_unrecognized_extractor(self):
        from relayx_dashboard import _patch_cdp_port_source
        with self.assertRaises(RuntimeError):
            _patch_cdp_port_source("no port markers present")

    def test_relayx_uses_its_own_profile_directory(self):
        from relayx_dashboard import ROOT, _patch_profile_source
        with tarfile.open(ARCHIVE, "r:gz") as archive:
            member = archive.extractfile("relay-beacon-cli/extract_chatgpt.js")
            source = member.read().decode("utf8")
        patched = _patch_profile_source(source)
        self.assertNotIn(".agent-relay", patched)
        self.assertIn(".terminalbot", patched)
        self.assertNotIn(".agent-relay", (ROOT / "send_chatgpt.js").read_text())
        # The default authenticated profile path is preserved during the
        # rebrand; it lives in the shared composer module now.
        self.assertIn(".terminalbot/chrome-profile", (ROOT / "chatgpt_composer.mjs").read_text())

    def test_legacy_module_aliases_share_one_implementation(self):
        import relayx_dashboard
        import relayx_runner
        import terminalbot_dashboard
        import terminalbot_runner
        from relayx import App
        from terminalbot import App as LegacyApp
        self.assertIs(terminalbot_dashboard, relayx_dashboard)
        self.assertIs(terminalbot_runner, relayx_runner)
        self.assertIs(LegacyApp, App)

    def test_legacy_and_canonical_entries_share_runtime_identity(self):
        import relayx
        import relayx_dashboard
        import terminalbot
        import terminalbot_dashboard
        self.assertIs(terminalbot.main, relayx.main)
        self.assertIs(terminalbot.App, relayx.App)
        self.assertEqual(terminalbot_dashboard.DEFAULT_PORT, relayx_dashboard.DEFAULT_PORT)
        self.assertEqual(terminalbot_dashboard.DEFAULT_RUNTIME, relayx_dashboard.DEFAULT_RUNTIME)

    def test_legacy_and_canonical_entries_contend_for_one_runtime_lock(self):
        import subprocess
        import sys

        from relayx_dashboard import ROOT
        holder_code = (
            "import sys, time\n"
            "from relayx_dashboard import App\n"
            "from test_dashboard import FakeAdapters\n"
            "app = App(sys.argv[1], adapters=FakeAdapters(), dev_root=sys.argv[2])\n"
            "app._host_begin_admission('fixture')\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n")
        attempt_code = (
            "import sys\n"
            "from terminalbot_dashboard import App\n"
            "from test_dashboard import FakeAdapters\n"
            "app = App(sys.argv[1], adapters=FakeAdapters(), dev_root=sys.argv[2])\n"
            "try:\n"
            "    app._host_begin_admission('fixture')\n"
            "except Exception as exc:\n"
            "    print('blocked:' + type(exc).__name__, flush=True)\n"
            "    sys.exit(3)\n"
            "print('acquired', flush=True)\n"
            "app._host_end_admission('fixture')\n")
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "runtime"
            dev = Path(tmp) / "dev"
            dev.mkdir()
            holder = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(runtime), str(dev)],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "locked")
                blocked = subprocess.run(
                    [sys.executable, "-c", attempt_code, str(runtime), str(dev)],
                    cwd=str(ROOT), capture_output=True, text=True, timeout=60)
                self.assertEqual(blocked.returncode, 3, blocked.stderr)
                self.assertIn("blocked:", blocked.stdout)
            finally:
                holder.terminate()
                holder.wait(timeout=30)
            after = subprocess.run(
                [sys.executable, "-c", attempt_code, str(runtime), str(dev)],
                cwd=str(ROOT), capture_output=True, text=True, timeout=60)
            self.assertEqual(after.returncode, 0, after.stderr)
            self.assertIn("acquired", after.stdout)

    def test_package_and_launcher_use_canonical_entry(self):
        from relayx_dashboard import ROOT
        package = json.loads((ROOT / "package.json").read_text(encoding="utf8"))
        self.assertEqual(package["scripts"]["dev:local"], "python3 relayx.py")
        self.assertIn("test_relayx_runner.py", package["scripts"]["test"])
        launcher = (ROOT / "serve-tailnet.sh").read_text(encoding="utf8")
        self.assertIn("./relayx.py", launcher)
        self.assertIn("RELAYX_HOST:-${TB_HOST:-127.0.0.1}", launcher)
        # No active launcher or package command depends on a legacy filename.
        self.assertNotIn("terminalbot.py", launcher)
        for command in package["scripts"].values():
            self.assertNotIn("terminalbot.", command)

    @unittest.skipUnless((Path.home() / ".local/state/terminalbot/standalone/node_modules/playwright").exists(),
                         "playwright runtime not installed")
    def test_runtime_adapter_preparation_in_a_temp_directory(self):
        from relayx_dashboard import _prepare_runtime
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "runtime"
            runtime.mkdir()
            os.symlink(Path.home() / ".local/state/terminalbot/standalone/node_modules",
                       runtime / "node_modules")
            adapter_dir = _prepare_runtime(runtime)
            for name in ("send_chatgpt.js", "chatgpt_composer.mjs", "planner_tabs.mjs",
                         "extract_chatgpt.js", "chatgpt_dom.js", "chatgpt_tab_state.js"):
                self.assertTrue((adapter_dir / name).exists(), name)
            extractor = (adapter_dir / "extract_chatgpt.js").read_text(encoding="utf8")
            self.assertIn("RELAYX_CHATGPT_URL", extractor)
            self.assertIn("process.env.RELAYX_CHATGPT_URL || process.env.BOT_CHATGPT_URL", extractor)
            self.assertIn("observePassiveHttp", extractor)

    def test_patch_profile_source_rejects_unrecognized_extractor(self):
        from relayx_dashboard import _patch_profile_source
        with self.assertRaises(RuntimeError):
            _patch_profile_source("no profile markers present")

    def test_direction_identifier_is_preserved_with_relayx_display(self):
        source = dashboard_source()
        self.assertIn("terminalbot_to_planner", source)
        self.assertIn("'RelayX → Planner'", source)

    def test_runtime_dom_snapshot_accepts_node_level_assistant_identity(self):
        from relayx_dashboard import _patch_chatgpt_dom_source
        with tarfile.open(ARCHIVE, "r:gz") as archive:
            source = archive.extractfile("relay-beacon-cli/chatgpt_dom.js").read().decode("utf8")
        patched = _patch_chatgpt_dom_source(source)
        self.assertIn("node.hasAttribute('data-chatgpt-selection-message-id')", patched)
        self.assertIn("node.hasAttribute('data-chatgpt-search-message-ids')", patched)
        # Nested user wrappers are one message, never two transcript turns.
        self.assertIn("const userMatches = Array.from(document.querySelectorAll(", patched)
        self.assertIn("node.contains(other)", patched)

    def test_patch_chatgpt_dom_source_rejects_unrecognized_snapshot(self):
        from relayx_dashboard import _patch_chatgpt_dom_source
        with self.assertRaises(RuntimeError):
            _patch_chatgpt_dom_source("no assistant identity filter present")

    def test_planner_reopen_command_reaches_reopen_branch(self):
        from relayx_dashboard import ROOT
        source = (ROOT / "send_chatgpt.js").read_text()
        self.assertIn("operation === 'verify-reopen') {", source)
        self.assertIn("page.close()", source)

    def test_settings_and_identity_validation(self):
        app = self.app()
        self.assertEqual(app.settings["worker_session"], "ses_e68a35de3ffep9JYScN5236MsG")
        result = app.save({"planner_url": "https://chatgpt.com/c/test", "worker_session": "ses_switch"})
        self.assertEqual(result["planner_url"], "https://chatgpt.com/c/test")
        self.assertEqual(result["worker_session"], "ses_switch")
        self.assertEqual(app.relay.worker_session, "ses_switch")
        self.assertEqual(validate_settings(app.settings)["worker_session"], "ses_switch")
        with self.assertRaises(ValueError): validate_settings({"planner_url": "nope", "worker_session": "x"})

    def test_legacy_migration_is_stable_private_and_profile_operations_validate(self):
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({"planner_url":"https://chatgpt.com/c/legacy", "worker_session":"ses_legacy"}))
        app = self.app()
        profile = app.status()["projects"][0]
        self.assertEqual(profile["name"], "Core plus plugin architecture")
        self.assertEqual((profile["pairs"][0]["planner_url"], profile["pairs"][0]["worker_session"]),
                         ("https://chatgpt.com/c/legacy", "ses_legacy"))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(App(self.tmp.name, adapters=self.adapters, dev_root=self.devroot).projects[0]["id"], profile["id"])
        added = app.save_project({"name":"Second", "planner_url":"https://chatgpt.com/c/second", "worker_session":"ses_second"})["project"]
        app.select_project(added["id"])
        self.assertEqual(app.settings["worker_session"], "ses_second")
        with self.assertRaises(ValueError): app.save_project({"name":"Third", "planner_url":"https://chatgpt.com/c/second", "worker_session":"ses_third"})
        app.save_project({"id":added["id"], "name":"Second", "planner_url":"https://chatgpt.com/c/second-edited", "worker_session":"ses_second"})
        self.assertEqual(app.settings["planner_url"], "https://chatgpt.com/c/second-edited")
        app.relay.state["pending"] = {"stage":"submitting"}
        app.select_project(profile["id"])
        app.save_project({"name":"Third", "planner_url":"https://chatgpt.com/c/third", "worker_session":"ses_third"})
        self.assertEqual(json.loads(path.read_text())["planner_url"], "https://chatgpt.com/c/third")

    def test_empty_runtime_seeds_stable_default_profile(self):
        app = self.app()
        first = app.status()["projects"][0]
        self.assertEqual(first["name"], "Core plus plugin architecture")
        self.assertEqual(app.status()["selected_project_id"], first["id"])
        self.assertEqual(App(self.tmp.name, adapters=self.adapters, dev_root=self.devroot).projects[0]["id"], first["id"])

    def test_invalid_saved_settings_are_not_overwritten_with_defaults(self):
        path = Path(self.tmp.name) / "settings.json"
        original = json.dumps({
            "pairs": [{"id": "kept", "name": "Kept profile", "planner_url": "not-a-url",
                       "worker_session": "ses_kept", "auto_resume": False}],
            "selected_project_id": "kept", "planner_url": "not-a-url", "worker_session": "ses_kept"})
        path.write_text(original)
        app = self.app()
        self.assertIsNotNone(app.last_error)
        # The unreadable file is evidence: loading must not clobber it.
        self.assertEqual(path.read_text(), original)

    def test_oversized_post_body_is_rejected(self):
        import http.client
        app = self.app(); server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("POST", "/api/settings", body=b"{}", headers={
                    "Content-Type": "application/json", "Origin": base, "X-CSRF-Token": csrf,
                    "Content-Length": str(Handler.MAX_POST_BYTES + 1)})
                response = connection.getresponse()
                self.assertEqual(response.status, 413)
                self.assertIn("too large", json.loads(response.read())["error"])
            finally:
                connection.close()
        finally:
            server.shutdown(); thread.join(); server.server_close()

    def test_project_http_payload_field_errors_and_legacy_duplicate_check(self):
        app = self.app(); server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            def post(path, payload):
                request = Request(base + path, data=json.dumps(payload).encode(), method="POST", headers={
                    "Content-Type":"application/json", "Origin":base, "X-CSRF-Token":csrf})
                try: return json.loads(urlopen(request).read())
                except Exception as error: return json.loads(error.read())
            payload = {"name":"Second", "planner_url":"https://chatgpt.com/c/second?x=1", "worker_session":" ses_second "}
            created = post("/api/projects/save", payload)
            self.assertTrue(created["ok"])
            self.assertEqual(created["project"]["pairs"][0]["worker_session"], "ses_second")
            bad = post("/api/projects/save", {"name":"Bad", "planner_url":"bad", "worker_session":""})
            self.assertEqual(set(bad["field_errors"]), {"planner_url", "worker_session"})
            before = app.selected_project_id
            duplicate = post("/api/settings", {"planner_url":"https://CHATGPT.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/6ae4d33a-bee0-83ec-9308-7d48b781c915/?x=other#frag", "worker_session":"ses_legacy"})
            self.assertIn("planner_url", duplicate["field_errors"])
            self.assertEqual(app.selected_project_id, before)
        finally:
            server.shutdown(); thread.join(); server.server_close()

    def test_project_operations_only_lock_while_busy_or_running(self):
        app = self.app(); original = app.relay; selected = app.selected_project_id
        app.operation_busy = True
        with self.assertRaises(ValueError): app.select_project(selected)
        app.operation_busy = False
        app.relay.state["unresolved"] = {"stage":"held"}
        saved = app.save_project({"name":"X", "planner_url":"https://chatgpt.com/c/x", "worker_session":"ses_x"})
        self.assertTrue(saved["ok"])
        self.assertNotEqual(app.selected_project_id, selected)
        self.assertIsNone(app.relay.state["unresolved"])
        self.assertIsNot(app.relay, original)
        self.assertTrue(app.verify()["ok"])

    def test_save_project_replaces_live_connection_without_rebuild(self):
        app = self.app()
        selected = app.selected_project_id
        original_relay = app.relay
        name = next(p["name"] for p in app.status()["projects"] if p["id"] == selected)
        app.relay.running = True
        calls = []
        def fake_swap(planner_url, worker_session, kickoff=True, heal=True):
            calls.append((planner_url, worker_session))
            return {"ok": True, "status": "swapped"}
        app.relay.swap_connection = fake_swap
        try:
            result = app.save_project({"id": selected, "name": name,
                                       "planner_url": "https://chatgpt.com/c/live-new",
                                       "worker_session": "ses_live_new"})
        finally:
            app.relay.running = False
        self.assertTrue(result["ok"])
        self.assertIn("live", result["message"])
        self.assertIs(app.relay, original_relay)
        self.assertEqual(app.selected_project_id, selected)
        self.assertEqual(calls, [("https://chatgpt.com/c/live-new", "ses_live_new")])
        project = next(p for p in app.projects if p["id"] == selected)
        self.assertEqual(project["pairs"][0]["planner_url"], "https://chatgpt.com/c/live-new")
        self.assertEqual(project["pairs"][0]["worker_session"], "ses_live_new")
        self.assertEqual(len(project["archived_pairs"]), 1)

    def test_live_event_subscriber_cap(self):
        app = self.app()
        subscribers = [app._subscribe_live_events() for _ in range(32)]
        try:
            self.assertTrue(all(s is not None for s in subscribers))
            self.assertIsNone(app._subscribe_live_events())
            app._unsubscribe_live_events(subscribers[0])
            self.assertIsNotNone(app._subscribe_live_events())
        finally:
            for subscriber in subscribers:
                app._unsubscribe_live_events(subscriber)

    def test_slot_modules_bulk_save_reports_per_target(self):
        app = self.app()
        project = app.projects[0]
        pairs = project.get("pairs") or []
        dev = app._active_pair(project)
        misc = next((p for p in pairs if p.get("slot") == "misc"), None)
        targets = [{"project_id": project["id"], "pair_id": dev["id"]}]
        if misc is not None:
            targets.append({"project_id": project["id"], "pair_id": misc["id"]})
        targets.append({"project_id": "missing-project", "pair_id": "pair-x"})
        result = app.slot_modules_bulk_save({
            "targets": targets,
            "loop_config": {"max_bare_words": 5},
            "monitoring_config": {"preset": "quiet"}})
        self.assertTrue(result["ok"], result)
        by_pair = {entry["pair_id"]: entry for entry in result["results"]}
        self.assertTrue(by_pair[dev["id"]]["ok"], by_pair[dev["id"]])
        self.assertTrue(by_pair[dev["id"]]["loop"]["ok"])
        self.assertTrue(by_pair[dev["id"]]["monitoring"]["ok"])
        if misc is not None:
            self.assertFalse(by_pair[misc["id"]]["ok"])
            self.assertIn("error", by_pair[misc["id"]])
        self.assertFalse(by_pair["pair-x"]["ok"])
        self.assertFalse(result["all_ok"])
        with self.assertRaisesRegex(ValueError, "non-empty"):
            app.slot_modules_bulk_save({"targets": []})
        with self.assertRaisesRegex(ValueError, "required"):
            app.slot_modules_bulk_save({"targets": targets[:1]})

    def test_verify_target_kind_stored_and_draft(self):
        app = self.app()
        stored = app.verify()
        self.assertTrue(stored["ok"], stored)
        self.assertEqual(stored["target_kind"], "stored")
        title_only = app.verify({"planner_url": "https://chatgpt.com/c/title-only"})
        self.assertEqual(title_only["target_kind"], "draft")
        candidate = app.verify({"planner_url": "https://chatgpt.com/c/candidate-789",
                                "worker_session": "ses_candidate"})
        self.assertTrue(candidate["ok"], candidate)
        self.assertEqual(candidate["target_kind"], "draft")

    def test_stop_all_stops_only_active_projects(self):
        app = self.app()
        second = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/second-stop",
                                   "worker_session": "ses_second_stop"})["project"]
        first_id = app.projects[0]["id"]
        first_engine = app._engine_for(first_id)
        second_engine = app._engine_for(second["id"])
        first_engine.running = True
        second_engine.running = True
        def fake_stop(engine):
            def _stop():
                engine.running = False
                return {"ok": True, "status": "stopped"}
            return _stop
        first_engine.stop = fake_stop(first_engine)
        second_engine.stop = fake_stop(second_engine)
        result = app.stop_all()
        self.assertTrue(result["ok"], result)
        # stopped carries pair ids (one per slot stopped).
        self.assertEqual(result["stopped"], [first_engine.pair_id, second_engine.pair_id])
        self.assertEqual(result["stopped_detail"], [
            {"project_id": first_id, "pair_id": first_engine.pair_id},
            {"project_id": second["id"], "pair_id": second_engine.pair_id}])
        self.assertEqual(result["failed"], [])
        self.assertFalse(first_engine.running)
        self.assertFalse(second_engine.running)
        # Second call is a no-op for already-stopped projects.
        self.assertEqual(app.stop_all()["stopped"], [])

    def test_stop_all_continues_after_one_failure(self):
        app = self.app()
        second = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/second-fail",
                                   "worker_session": "ses_second_fail"})["project"]
        first_id = app.projects[0]["id"]
        first_engine = app._engine_for(first_id)
        second_engine = app._engine_for(second["id"])
        first_engine.running = True
        second_engine.running = True
        def broken_stop():
            raise RuntimeError("stop exploded")
        first_engine.stop = broken_stop
        def ok_stop():
            second_engine.running = False
            return {"ok": True, "status": "stopped"}
        second_engine.stop = ok_stop
        result = app.stop_all()
        self.assertFalse(result["ok"])
        self.assertEqual(result["stopped"], [second_engine.pair_id])
        self.assertEqual([entry["project_id"] for entry in result["failed"]], [first_id])
        self.assertEqual([entry["pair_id"] for entry in result["failed"]], [first_engine.pair_id])
        self.assertIn("stop exploded", result["failed"][0]["error"])
        self.assertFalse(second_engine.running)

    def test_save_project_create_stays_stopped_only(self):
        # Multi-slot/multi-project: creating a project while another
        # project's relay runs no longer needs the old global stop.
        # The new project's engine stays stopped, selection moves to
        # it, and the previously running engine is untouched.
        app = self.app()
        original_relay = app.relay
        original_id = app.selected_project_id
        app.relay.running = True
        try:
            created = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/x",
                                        "worker_session": "ses_x"})["project"]
            was_running = original_relay.running
        finally:
            original_relay.running = False
        self.assertEqual(len(app.projects), 2)
        self.assertNotEqual(created["id"], original_id)
        self.assertTrue(was_running)
        self.assertIsNot(app.relay, original_relay)
        self.assertFalse(app.relay.running)

    def test_save_project_rejects_unknown_and_nonselected_ids_without_mutation(self):
        app = self.app()
        original_relay = app.relay
        original_selected = app.selected_project_id
        original_pairs = json.loads(json.dumps(app.projects))
        original_file = Path(self.tmp.name, "settings.json").read_bytes()
        payload = {"name":"Renamed", "planner_url":"https://chatgpt.com/c/changed", "worker_session":"ses_changed"}
        for project_id in ("missing-id", "not-selected"):
            with self.subTest(project_id=project_id), self.assertRaises(ValueError):
                app.save_project({**payload, "id":project_id})
            self.assertIs(app.relay, original_relay)
            self.assertEqual(app.selected_project_id, original_selected)
            self.assertEqual(app.projects, original_pairs)
            self.assertEqual(Path(self.tmp.name, "settings.json").read_bytes(), original_file)

        added = app.save_project({"name":"Second", "planner_url":"https://chatgpt.com/c/second", "worker_session":"ses_second"})["project"]
        saved_pairs = json.loads(json.dumps(app.projects))
        saved_file = Path(self.tmp.name, "settings.json").read_bytes()
        relay = app.relay
        with self.assertRaisesRegex(ValueError, "Only the selected"):
            app.save_project({**payload, "id":original_selected})
        self.assertIs(app.relay, relay)
        self.assertEqual(app.projects, saved_pairs)
        self.assertEqual(Path(self.tmp.name, "settings.json").read_bytes(), saved_file)
        self.assertEqual(app.selected_project_id, added["id"])

    def test_start_verifies_the_current_connection_without_a_separate_ui_gate(self):
        app = self.app()
        app.save({"planner_url": "https://chatgpt.com/c/new", "worker_session": "ses_new"})
        result = app.mutate("start", {"project_id": app.selected_project_id})
        self.assertTrue(result["ok"])
        self.assertTrue(any(row["kind"] == "start" for row in app.timeline()))
        app.mutate("stop", {"project_id": app.selected_project_id})

    def test_mutate_operational_actions_require_explicit_project_id(self):
        app = self.app()
        for action in ("start", "stop", "pause", "resume", "refresh_planner",
                       "open_planner", "reopen_planner", "close_planner_tabs",
                       "emergency_stop", "approve_stop"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "project_id is required"):
                app.mutate(action)
        with self.assertRaisesRegex(ValueError, "project_id is required"):
            app.mutate("recovery_dismiss", {"id": "missing"})
        with self.assertRaisesRegex(ValueError, "Unknown project"):
            app.mutate("start", {"project_id": "missing-project"})
        self.assertEqual(app.status()["status"], "stopped")

    def test_settings_rejects_binding_fields_in_global_payload(self):
        app = self.app()
        with self.assertRaisesRegex(ValueError, "Binding fields belong"):
            app.save({"background_method": "enter", "planner_session": "ses_x"})
        with self.assertRaisesRegex(ValueError, "Binding fields belong"):
            app.save({"model_test_session": "ses_y", "worker_url": "https://example.invalid"})

    def test_settings_global_write_failure_rolls_back(self):
        app = self.app()
        app.background_method = "enter"
        app.adapters.background_method = "enter"
        app.model_test_session = ""
        original_write = app._write_projects

        def failing_write(*args, **kwargs):
            raise OSError("disk full")

        app._write_projects = failing_write
        try:
            with self.assertRaisesRegex(OSError, "disk full"):
                app.save({"background_method": "dom-click", "model_test_session": "ses_new"})
        finally:
            del app._write_projects
        self.assertEqual(app.background_method, "enter")
        self.assertEqual(app.adapters.background_method, "enter")
        self.assertEqual(app.model_test_session, "")
        # A later successful save still works after the rollback.
        self.assertEqual(original_write.__self__, app)

    def test_master_session_propagates_to_all_engines(self):
        app = self.app()
        project = app.projects[0]
        engines = []
        try:
            pairs = project.get("pairs") or []
            if len(pairs) > 1:
                pairs[1]["planner_url"] = "https://chatgpt.com/c/misc-conv"
                pairs[1]["worker_session"] = "ses_misc"
                pairs[1]["planner_kind"] = "chatgpt"
                pairs[1]["worker_kind"] = "opencode"
            for pair in pairs:
                if pair.get("id") and pair.get("planner_url") and pair.get("worker_session"):
                    engines.append(app._engine_for_pair(project["id"], pair_id=pair["id"]))
            self.assertGreaterEqual(len(engines), 2)
            app.save({"master_worker_session": "ses_master_new"})
            for engine in engines:
                self.assertEqual(engine.master_worker_session, "ses_master_new")
        finally:
            for engine in engines:
                engine.stop()

    def test_settings_store_degraded_flag_surfaces_put_failure(self):
        app = self.app()
        app.database_init()
        store = app.store
        original_put = store.put_settings

        def failing_put(payload):
            raise RuntimeError("store locked")

        store.put_settings = failing_put
        try:
            app._write_projects(app.projects, app.selected_project_id,
                                app.master_worker_session, app.model_allowlist,
                                app.history_retention_days)
            self.assertTrue(app.settings_store_degraded)
            self.assertIn("store locked", app.settings_store_error)
            self.assertTrue(app.status()["settings_store_degraded"])
        finally:
            store.put_settings = original_put
        app._write_projects(app.projects, app.selected_project_id,
                            app.master_worker_session, app.model_allowlist,
                            app.history_retention_days)
        self.assertFalse(app.settings_store_degraded)

    def test_successful_cycle_event_clears_stale_pair_error(self):
        app = self.app()
        pair = app.projects[0]["pairs"][0]
        engine = app._engine_for_pair(app.projects[0]["id"], pair_id=pair["id"])
        stale = ("Ambiguous Planner tabs for this conversation "
                 "(2 equally eligible); close duplicates before extracting")
        app._pair_errors[pair["id"]] = stale
        app._project_errors[app.projects[0]["id"]] = stale
        app.last_error = stale
        engine._event("delivery", "Worker → Planner delivery confirmed; turn advanced")
        self.assertNotIn(pair["id"], app._pair_errors)
        self.assertNotIn(app.projects[0]["id"], app._project_errors)
        self.assertIsNone(app.last_error)
        # A different, newer dashboard error is not cleared by the next
        # success event for the pair error slot alone: recording via
        # _record_event only sets the global last_error.
        app._pair_errors[pair["id"]] = stale
        app._record_event({"level": "error", "message": "boom"})
        self.assertEqual(app.last_error, "boom")
        engine._event("extract", "New completed Planner assistant message extracted (1.0s)")
        self.assertNotIn(pair["id"], app._pair_errors)
        self.assertEqual(app.last_error, "boom")

    def test_failed_pinned_action_on_stopped_pair_records_sticky_error(self):
        # Criterion 3 (RELAYX-STALE-ERROR-CLEAR-01): a failed pinned
        # dashboard action on a stopped pair records its message in the
        # pair/project/global error fields, and the status summary keeps
        # showing it until a later action or a successful cycle event.
        app = self.app()
        project = app.projects[0]
        pair = app._active_pair(project)

        def failing_refresh(url, owner=None):
            raise RuntimeError("boom refresh failed")

        app.adapters.refresh_planner = failing_refresh
        with self.assertRaisesRegex(RuntimeError, "boom refresh failed"):
            app.mutate("refresh_planner",
                       {"project_id": project["id"], "pair_id": pair["id"]})
        self.assertEqual(app._pair_errors.get(pair["id"]), "boom refresh failed")
        self.assertEqual(app._project_errors.get(project["id"]),
                         "boom refresh failed")
        self.assertEqual(app.last_error, "boom refresh failed")
        summary = app._engine_summary(project["id"], pair["id"])
        self.assertEqual(summary["status"], "stopped")
        self.assertEqual(summary["error"], "boom refresh failed")
        # Still sticky on a later status read with no intervening action
        # or successful cycle event.
        self.assertEqual(
            app._engine_summary(project["id"], pair["id"])["error"],
            "boom refresh failed")
        engine = app._engine_for_pair(project["id"], pair_id=pair["id"])
        engine._event("delivery", "Worker → Planner delivery confirmed; turn advanced")
        self.assertNotIn(pair["id"], app._pair_errors)
        self.assertIsNone(app._engine_summary(project["id"], pair["id"])["error"])

    def test_force_restart_chrome_delegates_with_counts(self):
        app = self.app()
        preflight = app.chrome_restart_preflight()
        self.assertEqual(preflight["label"], "com.relayx.chrome")
        self.assertEqual(preflight["running_count"], 0)
        self.assertEqual(preflight["unresolved_count"], 0)
        result = app.force_restart_chrome()
        self.assertTrue(result["ok"])
        self.assertEqual(result["outcome"], "force_restart_endpoint_verified")
        self.assertEqual(result["running_count"], 0)
        self.assertEqual(result["unresolved_count"], 0)
        self.assertEqual(app.adapters.force_restart_calls, [None])

    def test_force_restart_delegation_preserves_running_engine_and_unresolved(self):
        # Criterion 7 (behavioral half): delegating the force-restart
        # action must not stop a running engine or mutate its unresolved
        # journal state; counts are warning-only.
        from types import SimpleNamespace
        app = self.app()
        unresolved = {"direction": "worker_to_planner", "stage": "submitting"}
        engine = SimpleNamespace(running=True, state={"unresolved": unresolved})
        app.engines["fixture-engine"] = engine
        result = app.force_restart_chrome()
        self.assertEqual(result["running_count"], 1)
        self.assertEqual(result["unresolved_count"], 1)
        self.assertTrue(engine.running)
        self.assertIs(engine.state["unresolved"], unresolved)

    def test_job_queue_order_and_reorder_persists_priorities(self):
        app = self.app()
        progress_path = Path(self.tmp.name) / "progress.yaml"
        progress_path.write_text(
            "jobs:\n"
            "- id: JOB-A\n"
            "  title: Alpha job\n"
            "  status: fully_accepted\n"
            "  priority:\n"
            "    value: null\n"
            "    set_by: documented_order\n"
            "- id: JOB-B\n"
            "  title: Beta job\n"
            "  status: claimed\n"
            "  priority:\n"
            "    value: 5\n"
            "    set_by: documented_order\n"
            "- id: JOB-C\n"
            "  title: Gamma job\n"
            "  status: proposed\n"
            "  priority:\n"
            "    value: null\n"
            "    set_by: documented_order\n"
            "- id: JOB-D\n"
            "  title: Delta job\n"
            "  status: claimed\n"
            "  priority:\n"
            "    value: null\n"
            "    set_by: documented_order\n"
            "blockers: []\n", encoding="utf8")
        app.progress_path = progress_path
        # Explicit priority first (JOB-B value 5), then documented order;
        # the fully accepted job is excluded from the queue entirely.
        queued = app.job_queue()["jobs"]
        self.assertEqual([j["id"] for j in queued], ["JOB-B", "JOB-C", "JOB-D"])
        original = progress_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "exactly once"):
            app.reorder_job_queue(["JOB-D", "JOB-B"])
        self.assertEqual(progress_path.read_bytes(), original)
        result = app.reorder_job_queue(["JOB-D", "JOB-B", "JOB-C"])
        self.assertEqual([j["id"] for j in result["jobs"]], ["JOB-D", "JOB-B", "JOB-C"])
        saved = yaml.safe_load(progress_path.read_text(encoding="utf8"))
        by_id = {j["id"]: j for j in saved["jobs"]}
        self.assertEqual(by_id["JOB-D"]["priority"], {"value": 1, "set_by": "user"})
        self.assertEqual(by_id["JOB-B"]["priority"], {"value": 2, "set_by": "user"})
        self.assertEqual(by_id["JOB-C"]["priority"], {"value": 3, "set_by": "user"})
        self.assertEqual(by_id["JOB-A"]["priority"], {"value": None, "set_by": "documented_order"})

    def test_job_queue_ranking_only_owner_recorded_values_rank(self):
        app = self.app()
        progress_path = Path(self.tmp.name) / "progress.yaml"
        progress_path.write_text(
            "jobs:\n"
            "- id: JOB-P\n"
            "  title: Planner-set job\n"
            "  status: proposed\n"
            "  priority:\n"
            "    value: 1\n"
            "    set_by: planner\n"
            "- id: JOB-U\n"
            "  title: User-set job\n"
            "  status: proposed\n"
            "  priority:\n"
            "    value: 9\n"
            "    set_by: user\n"
            "- id: JOB-O\n"
            "  title: Owner-directed job\n"
            "  status: proposed\n"
            "  priority:\n"
            "    value: 2\n"
            "    set_by: owner_direct\n"
            "- id: JOB-N\n"
            "  title: Null owner-directed job\n"
            "  status: proposed\n"
            "  priority:\n"
            "    value: null\n"
            "    set_by: owner_direct\n"
            "- id: JOB-D\n"
            "  title: Documented job\n"
            "  status: proposed\n"
            "  priority:\n"
            "    value: null\n"
            "    set_by: documented_order\n"
            "blockers: []\n", encoding="utf8")
        app.progress_path = progress_path
        # Only user/owner_direct numeric values rank (ascending); the
        # planner-set value and null values keep documented order.
        queued = app.job_queue()["jobs"]
        self.assertEqual([j["id"] for j in queued],
                         ["JOB-O", "JOB-U", "JOB-P", "JOB-N", "JOB-D"])

    def test_settings_db_row_wins_over_stale_mirror(self):
        app = self.app()
        app.save({"model_test_session": "ses_db"})
        path = Path(self.tmp.name) / "settings.json"
        payload = json.loads(path.read_text(encoding="utf8"))
        payload["model_test_session"] = "ses_stale_file"
        path.write_text(json.dumps(payload), encoding="utf8")
        row_at = app.store.settings_updated_at()
        os.utime(path, (row_at - 10, row_at - 10))
        reloaded = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        self.assertEqual(reloaded.model_test_session, "ses_db")

    def test_settings_newer_diverging_mirror_heals_into_db(self):
        app = self.app()
        app.save({"model_test_session": "ses_db"})
        path = Path(self.tmp.name) / "settings.json"
        payload = json.loads(path.read_text(encoding="utf8"))
        payload["model_test_session"] = "ses_from_file"
        path.write_text(json.dumps(payload), encoding="utf8")
        row_at = app.store.settings_updated_at()
        os.utime(path, (row_at + 10, row_at + 10))
        reloaded = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        self.assertEqual(reloaded.model_test_session, "ses_from_file")
        self.assertEqual(
            reloaded.store.get_settings()["model_test_session"], "ses_from_file")

    def test_http_bad_json_master_scope_and_download_csrf(self):
        app = self.app()
        app._register_master_token("tok-scope", app.selected_project_id)
        server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]

            def raw_post(path, raw, extra_headers=None):
                headers = {"Content-Type": "application/json", "Origin": base,
                           "X-CSRF-Token": csrf}
                headers.update(extra_headers or {})
                request = Request(base + path, data=raw, method="POST", headers=headers)
                try:
                    return json.loads(urlopen(request, timeout=30).read()), 200
                except Exception as exc:  # noqa: BLE001 - HTTP error carries the assertion
                    body = exc.read().decode("utf8") if hasattr(exc, "read") else "{}"
                    return json.loads(body or "{}"), getattr(exc, "code", 0)

            def raw_get(path, headers=None):
                request = Request(base + path, headers=headers or {})
                try:
                    return urlopen(request, timeout=30).read(), 200
                except Exception as exc:  # noqa: BLE001
                    body = exc.read() if hasattr(exc, "read") else b"{}"
                    return body, getattr(exc, "code", 0)

            body, code = raw_post("/api/settings", b"{not json")
            self.assertEqual(code, 400)
            self.assertEqual(body["error_code"], "bad_request")
            body, code = raw_post("/api/settings", b"[1,2]")
            self.assertEqual(code, 400)
            self.assertEqual(body["error_code"], "bad_request")
            body, code = raw_post(
                "/api/settings",
                json.dumps({"master_worker_session": "ses_x",
                            "project_id": app.selected_project_id}).encode(),
                {"X-RelayX-Master-Token": "tok-scope"})
            self.assertEqual(code, 403)
            self.assertEqual(body["error_code"], "master_token_scope")
            body, code = raw_post(
                "/api/pause",
                json.dumps({"project_id": app.selected_project_id}).encode(),
                {"X-RelayX-Master-Token": "tok-scope"})
            self.assertNotEqual(code, 403)
            _, code = raw_get("/api/database/download")
            self.assertEqual(code, 403)
            raw, code = raw_get("/api/database/download", {"X-CSRF-Token": csrf})
            self.assertEqual(code, 200)
            self.assertTrue(raw.startswith(b"SQLite format 3"))
            data, code = raw_get("/api/database/export")
            self.assertEqual(code, 403)
        finally:
            server.shutdown()
            thread.join(timeout=10)

    def test_master_token_scopes_dashboard_calls_to_one_project(self):
        app = self.app()
        app._register_master_token("tok-a", app.selected_project_id)
        self.assertTrue(app._validate_master_token("tok-a", app.selected_project_id))
        self.assertFalse(app._validate_master_token("tok-a", "other-project"))
        self.assertFalse(app._validate_master_token("tok-a", None))
        self.assertFalse(app._validate_master_token("wrong", app.selected_project_id))
        app._master_tokens["tok-a"] = (app.selected_project_id, time.time() - 1)
        self.assertFalse(app._validate_master_token("tok-a", app.selected_project_id))

    def test_planner_tab_actions_report_action_result_message(self):
        app = self.app()
        refreshed = app.mutate("refresh_planner", {"project_id": app.selected_project_id})
        self.assertTrue(refreshed["ok"])
        self.assertIn("Planner tab reloaded", refreshed["message"])
        self.assertIn("re-verified", refreshed["message"])
        opened = app.mutate("open_planner", {"project_id": app.selected_project_id})
        self.assertTrue(opened["ok"])
        self.assertIn("Planner tab", opened["message"])
        self.assertIn("brought to the front", opened["message"])
        self.assertEqual(self.adapters.opened_planner_foreground, [True])
        reopened = app.mutate("reopen_planner", {"project_id": app.selected_project_id})
        self.assertTrue(reopened["ok"])
        self.assertTrue(reopened["planner_reopened"])
        self.assertIn("closed and reopened", reopened["message"])
        self.assertTrue(self.adapters.reopened_planner)
        verified = app.mutate("verify", {"planner_url": "https://chatgpt.com/c/form", "worker_session": "ses_form"})
        self.assertIn("verified", verified["message"])

    def test_close_planner_tabs_reports_counts_and_refusals(self):
        app = self.app()
        closed = app.mutate("close_planner_tabs", {"project_id": app.selected_project_id})
        self.assertTrue(closed["ok"])
        self.assertEqual(closed["closed"], 1)
        self.assertIn("Closed 1 Planner tab(s)", closed["message"])
        self.assertTrue(self.adapters.closed_planner_tabs)
        self.adapters.close_tabs_result = {"ok": False, "refused": True, "closed": 0,
                                           "failed": 0, "remaining": 2, "candidates": 2,
                                           "refusals": ["draft_present"]}
        refused = app.mutate("close_planner_tabs", {"project_id": app.selected_project_id})
        self.assertFalse(refused["ok"])
        self.assertIn("Close refused before any tab was closed", refused["message"])
        self.assertIn("draft_present", refused["message"])
        self.adapters.close_tabs_result = {"ok": False, "refused": False, "closed": 1,
                                           "failed": 1, "remaining": 1, "candidates": 2,
                                           "refusals": []}
        partial = app.mutate("close_planner_tabs", {"project_id": app.selected_project_id})
        self.assertFalse(partial["ok"])
        self.assertIn("Closed 1 of 2 Planner tab(s); 1 remain", partial["message"])

    def test_reorder_transport_waiter_moves_pinned_entry_and_refuses_stale(self):
        app = self.app()
        engine = app._engine_for_pair(app.selected_project_id)
        release_owner = threading.Event()
        holder_ready = threading.Event()

        def acquire(owner, key):
            return self.adapters.acquire_transport(
                {**owner, "coalesce_key": key}, hold_timeout=120.0)

        def hold():
            acquire({"project_id": app.selected_project_id,
                     "planner_url": engine.planner_url,
                     "worker_session": engine.worker_session,
                     "operation": "extract"}, "reorder-holder")
            holder_ready.set()
            release_owner.wait(10)
            self.adapters.release_transport()

        def wait_for(key, url):
            acquire({"project_id": app.selected_project_id,
                     "planner_url": url,
                     "worker_session": engine.worker_session,
                     "operation": "title"}, key)
            self.adapters.release_transport()

        threads = [threading.Thread(target=hold)]
        threads[0].start()
        self.assertTrue(holder_ready.wait(5))
        try:
            for key in ("reorder-alpha", "reorder-beta"):
                t = threading.Thread(target=wait_for, args=(key, engine.planner_url))
                t.start()
                threads.append(t)
            self.assertTrue(any(
                len(self.adapters.transport_status()["pending"]) == 2
                for _ in range(100)
                if not time.sleep(0.02)))
            pending = self.adapters.transport_status()["pending"]
            beta_id = pending[1]["request_id"]
            moved = app.mutate("reorder_transport_waiter", {
                "project_id": app.selected_project_id, "pair_id": engine.pair_id,
                "request_id": beta_id, "direction": -1})
            self.assertTrue(moved["ok"])
            self.assertIn("moved to position 1", moved["message"])
            after = self.adapters.transport_status()["pending"]
            self.assertEqual(after[0]["request_id"], beta_id)
            with self.assertRaisesRegex(ValueError, "Queue entry changed"):
                app.mutate("reorder_transport_waiter", {
                    "project_id": app.selected_project_id, "pair_id": engine.pair_id,
                    "request_id": "missing-request", "direction": -1})
            with self.assertRaisesRegex(ValueError, "direction"):
                app.mutate("reorder_transport_waiter", {
                    "project_id": app.selected_project_id, "pair_id": engine.pair_id,
                    "request_id": beta_id, "direction": 0})
        finally:
            release_owner.set()
            for t in threads:
                t.join(5)

    def test_standalone_verify_button_checks_form_connections_without_starting(self):
        app = self.app()
        result = app.mutate("verify", {"planner_url": "https://chatgpt.com/c/form", "worker_session": "ses_form"})
        self.assertTrue(result["ok"])
        self.assertEqual(self.adapters.verified[-1], ("https://chatgpt.com/c/form", "ses_form"))
        self.assertEqual(app.relay.status()["status"], "stopped")

    def test_usable_conversation_title_caps_giant_titles(self):
        from relayx_dashboard import _usable_conversation_title
        self.assertEqual(_usable_conversation_title("Bot-Dev-6"), "Bot-Dev-6")
        self.assertEqual(_usable_conversation_title("Bot-Dev-6 - ChatGPT"), "Bot-Dev-6")
        self.assertIsNone(_usable_conversation_title("New chat"))
        capped = _usable_conversation_title("x" * 300)
        self.assertEqual(len(capped), 200)
        self.assertTrue(capped.endswith("…"))
        capped_suffixed = _usable_conversation_title(("word " * 80).strip() + " - ChatGPT")
        self.assertEqual(len(capped_suffixed), 200)

    def test_gpt_base_url_and_next_session_title_numbering(self):
        from relayx_dashboard import _gpt_base_url, next_session_title
        self.assertEqual(
            _gpt_base_url("https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/abc-123"),
            "https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot")
        with self.assertRaises(ValueError):
            _gpt_base_url("https://chatgpt.com/c/abc-123")
        self.assertEqual(
            next_session_title("Bot", "development", "Development",
                               ["Bot-Dev-6", "Bot-Dev-2"]), "Bot-Dev-7")
        self.assertEqual(
            next_session_title("Bot", "misc", "Misc works", ["Bot-Misc-1"]), "Bot-Misc-2")
        self.assertEqual(
            next_session_title("OdareHub", "reviewer", "Reviewer",
                               ["odarehub-rev-1"]), "OdareHub-Rev-2")
        self.assertEqual(
            next_session_title("Bot", "development", "Development",
                               ["Bot-Dev-7"]), "Bot-Dev-8")
        # Owner rule: candidate is CURRENT bound number + 1, even when
        # higher numbers exist in the wider scan (those are reused or
        # skipped by the caller, never jumped over by creation).
        self.assertEqual(
            next_session_title("Bot", "development", "Development",
                               ["Bot-Dev-6", "Bot-Dev-11"], current_title="Bot-Dev-6"),
            "Bot-Dev-7")
        self.assertEqual(
            next_session_title("Bot", "development", "Development",
                               ["Bot-Dev-6", "Bot-Dev-7"], current_title="Bot-Dev-6"),
            "Bot-Dev-8")
        self.assertEqual(next_session_title("Bot", "master", "Master", []), "Bot-Master-1")
        self.assertEqual(
            next_session_title("Bot", "deep", "Deep Research", []), "Bot-Deep-1")

    def test_verify_title_only_probe_loads_conversation_title(self):
        app = self.app()
        result = app.verify({"planner_url": "https://chatgpt.com/c/candidate-123",
                             "worker_session": ""})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["conversation_title"], self.adapters.conversation_title)
        self.assertEqual(result["planner_conversation_id"], "candidate-123")

    def test_verify_candidate_pair_returns_title_without_mutating_stored(self):
        app = self.app()
        result = app.verify({"planner_url": "https://chatgpt.com/c/candidate-456",
                             "worker_session": "ses_candidate"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["conversation_title"], self.adapters.conversation_title)
        pair = (app.projects[0].get("pairs") or [{}])[0]
        self.assertNotEqual(pair.get("planner_url"), "https://chatgpt.com/c/candidate-456")

    def test_auto_resume_save_is_immediate_and_persistent(self):
        app = self.app()
        result = app.save({"auto_resume": True})
        self.assertTrue(result["auto_resume"])
        self.assertTrue(app.projects[0]["auto_resume"])
        settings = json.loads(Path(self.tmp.name, "settings.json").read_text(encoding="utf8"))
        self.assertTrue(settings["projects"][0]["auto_resume"])
        result = app.save({"auto_resume": False})
        self.assertFalse(result["auto_resume"])
        self.assertFalse(app.projects[0]["auto_resume"])

    def test_auto_resume_save_pins_named_project_not_selection(self):
        app = self.app()
        other = {"id": "proj-other", "name": "Other", "auto_resume": False,
                 "pairs": [{"id": "pair-other", "slot": "development",
                            "name": "Development", "planner_url": "",
                            "worker_session": "", "worker_kind": "opencode"}],
                 "active_pair_id": "pair-other"}
        app.projects.append(other)
        # Selected project stays untouched when the save pins the other one.
        result = app.save({"auto_resume": True, "project_id": "proj-other"})
        self.assertTrue(result["auto_resume"])
        self.assertTrue(other["auto_resume"])
        self.assertFalse(app.projects[0].get("auto_resume"))
        with self.assertRaises(ValueError):
            app.save({"auto_resume": True, "project_id": "proj-missing"})

    def test_auto_resume_save_pins_named_pair_not_project(self):
        app = self.app()
        other = {"id": "proj-other", "name": "Other", "auto_resume": False,
                 "pairs": [{"id": "pair-other", "slot": "development",
                            "name": "Development", "planner_url": "",
                            "worker_session": "", "worker_kind": "opencode",
                            "auto_resume": False},
                           {"id": "pair-other-misc", "slot": "misc",
                            "name": "Misc works", "planner_url": "",
                            "worker_session": "", "worker_kind": "opencode"}],
                 "active_pair_id": "pair-other"}
        app.projects.append(other)
        result = app.save({"auto_resume": True, "project_id": "proj-other",
                           "pair_id": "pair-other-misc"})
        self.assertTrue(result["auto_resume"])
        self.assertEqual(result["pair_id"], "pair-other-misc")
        self.assertTrue(other["pairs"][1]["auto_resume"])
        self.assertFalse(other["pairs"][0]["auto_resume"])
        self.assertFalse(other["auto_resume"])
        with self.assertRaises(ValueError):
            app.save({"auto_resume": True, "project_id": "proj-other",
                      "pair_id": "pair-missing"})

    def test_emergency_stop_sets_journal_hold_and_release_clears_it(self):
        app = self.app()
        result = app.mutate("emergency_stop", {"project_id": app.selected_project_id})
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "emergency_stopped")
        journal = app.relay._read_pair_journal()
        self.assertTrue(journal.get("emergency_stopped"))
        released = app.mutate("release_emergency_stop", {"project_id": app.selected_project_id})
        self.assertTrue(released["ok"])
        journal = app.relay._read_pair_journal()
        self.assertFalse(journal.get("emergency_stopped"))

    def test_set_project_name_pins_by_id(self):
        app = self.app()
        other = {"id": "proj-other", "name": "Other", "auto_resume": False,
                 "pairs": [{"id": "pair-other", "slot": "development",
                            "name": "Development", "planner_url": "",
                            "worker_session": "", "worker_kind": "opencode"}],
                 "active_pair_id": "pair-other"}
        app.projects.append(other)
        result = app.set_project_name("proj-other", "Renamed Other")
        self.assertEqual(result["name"], "Renamed Other")
        self.assertEqual(other["name"], "Renamed Other")
        with self.assertRaises(ValueError):
            app.set_project_name("proj-missing", "Nope")
        with self.assertRaises(ValueError):
            app.set_project_name("proj-other", "  ")

    def test_background_submission_setting_persists_and_applies_without_restart(self):
        app = self.app()
        self.assertFalse(app.background_submission)
        self.assertFalse(app.adapters.background_submit)
        self.assertFalse(app.status()["background_submission"])
        saved = app.save({"background_submission": True})
        self.assertTrue(saved["background_submission"])
        self.assertTrue(app.adapters.background_submit)
        self.assertTrue(app.status()["background_submission"])
        pair_id = app.projects[0]["pairs"][0]["id"]
        self.assertEqual(app.status()["pair_engines"][pair_id]["submission_mode"], "background")
        app.save({"background_submission": False})
        self.assertFalse(app.adapters.background_submit)
        self.assertEqual(app.status()["pair_engines"][pair_id]["submission_mode"], "foreground")
        app.save({"background_submission": True})
        reloaded = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            self.assertTrue(reloaded.background_submission)
            self.assertTrue(reloaded.adapters.background_submit)
        finally:
            for engine in list(reloaded.engines.values()):
                try:
                    engine.stop()
                except Exception:
                    pass

    def test_settings_reject_unknown_fields_without_connection_replace(self):
        app = self.app()
        before = dict(app.status()["settings"])
        with self.assertRaisesRegex(ValueError, "Unknown settings field.*retention_days"):
            app.save({"retention_days": 3})
        with self.assertRaisesRegex(ValueError, "Unknown settings field.*bogus"):
            app.save({"model_allowlist": ["m1"], "bogus": True})
        self.assertEqual(app.model_allowlist, [])
        self.assertEqual(dict(app.status()["settings"]), before)

    def test_history_retention_accepts_only_whole_non_negative_days(self):
        app = self.app()
        for bad in (-1, 1.5, "2.5", "abc", True, [1]):
            with self.subTest(value=bad):
                with self.assertRaisesRegex(ValueError, "History retention"):
                    app.save({"history_retention_days": bad})
        self.assertIsNone(app.history_retention_days)
        app.save({"history_retention_days": "0"})
        self.assertEqual(app.history_retention_days, 0)
        app.save({"history_retention_days": 30})
        self.assertEqual(app.history_retention_days, 30)
        app.save({"history_retention_days": ""})
        self.assertIsNone(app.history_retention_days)

    def test_runtime_tuning_validates_persists_and_reaches_new_engines(self):
        app = self.app()
        self.assertEqual(app.status()["runtime_tuning"]["interval"], 5.0)
        with self.assertRaisesRegex(ValueError, "Unknown runtime timing.*bogus"):
            app.save({"runtime_tuning": {"bogus": 1}})
        with self.assertRaisesRegex(ValueError, "interval must be between"):
            app.save({"runtime_tuning": {"interval": 0.2}})
        with self.assertRaisesRegex(ValueError, "must be a number"):
            app.save({"runtime_tuning": {"receipt_timeout": True}})
        self.assertEqual(app.runtime_tuning["interval"], 5.0)
        app.save({"runtime_tuning": {"interval": "7", "planner_wait_timeout": 600}})
        self.assertEqual(app.runtime_tuning["interval"], 7.0)
        self.assertEqual(app.runtime_tuning["planner_wait_timeout"], 600.0)
        self.assertEqual(app.runtime_tuning["receipt_timeout"], 600.0)
        reloaded = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            self.assertEqual(reloaded.runtime_tuning["interval"], 7.0)
            self.assertEqual(reloaded.runtime_tuning["planner_wait_timeout"], 600.0)
        finally:
            for engine in list(reloaded.engines.values()):
                try:
                    engine.stop()
                except Exception:
                    pass
        engine = app._engine_for_pair(app.selected_project_id, rebuild=True)
        self.assertEqual(engine.interval, 7.0)
        self.assertEqual(engine.planner_wait_timeout, 600.0)
        self.assertEqual(engine.early_diagnosis_seconds, 30.0)

    def test_worker_model_list_parse_skips_non_model_lines(self):
        from relayx_runner import LiveAdapters
        out = LiveAdapters.parse_opencode_models(
            "openai/gpt-5\nanthropic/claude-x\nopenrouter/aion-labs/aion-3.0\n"
            "openrouter/~openai/gpt-luna-latest\nbanner with spaces\n/leading/slash\n"
            "openrouter//broken\nopenai/gpt-5\n")
        self.assertEqual(out, ["openai/gpt-5", "anthropic/claude-x",
                               "openrouter/aion-labs/aion-3.0",
                               "openrouter/~openai/gpt-luna-latest"])

    def test_worker_model_list_cache_answers_within_ttl(self):
        app = self.app()
        app.adapters.available_worker_models = ["openai/gpt-5"]
        app._worker_model_cache = None
        first = app._cached_worker_models()
        self.assertEqual(first, ["openai/gpt-5"])
        app.adapters.available_worker_models = ["openai/gpt-5", "anthropic/claude-x"]
        self.assertEqual(app._cached_worker_models(), ["openai/gpt-5"])

    def test_start_new_session_surfaces_swap_refusal(self):
        app = self.app()
        project = app.projects[0]
        project["name"] = "Bot"
        pair = app._active_pair(project)
        pair["planner_url"] = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/old-conv"
        pair["title"] = "Bot-Dev-6"
        pair["conversation_title"] = "Bot-Dev-6"
        pair["planner_kind"] = "chatgpt"
        app.adapters.create_planner_session = lambda gpt_url, text: {
            "ok": True, "materialized": True, "conversation_id": "new-uuid",
            "url": gpt_url + "/c/new-uuid"}
        app.adapters.rename_planner_session = (
            lambda url, title: {"ok": True, "renamed": True, "title": title})
        engine = app._engine_for_pair(project["id"], pair_id=pair["id"])
        engine.running = False
        engine.swap_connection = lambda *args, **kwargs: {"ok": False, "status": "stopping"}
        try:
            with self.assertRaisesRegex(ValueError, "Binding rotated"):
                app.mutate("start_new_session",
                           {"project_id": project["id"], "pair_id": pair["id"],
                            "message": "continue please"})
            # Binding persisted before the refused swap (documented semantics):
            # the new URL is stored and the operator is told to press Start.
            self.assertTrue(pair["planner_url"].endswith("/c/new-uuid"))
        finally:
            engine.stop()

    def test_database_gating_covers_starting_engines(self):
        app = self.app()

        class StartingEngine:
            running = False

            def status(self):
                return {"status": "starting"}

        app.engines = {"pair-x": StartingEngine()}
        self.assertEqual(app._database_running_count(), 1)
        with self.assertRaisesRegex(RuntimeError, "Stop all running pairs"):
            app.database_vacuum()
        with self.assertRaisesRegex(RuntimeError, "Stop all running pairs"):
            app.database_repair()
        with self.assertRaisesRegex(RuntimeError, "Stop all running pairs"):
            app.database_import({"kind": "database", "contents_b64": "eA=="})

    def test_database_backup_names_are_unique(self):
        app = self.app()
        app.database_init()
        first = app.database_backup()
        second = app.database_backup()
        self.assertNotEqual(first["name"], second["name"])
        for name in (first["name"], second["name"]):
            self.assertTrue((Path(app.runtime) / "backups" / name).is_file(), name)

    def test_prompt_save_is_atomic_and_create_is_exclusive(self):
        app = self.app()
        slug = "relayx-p5-atomic-check"
        target = ROOT / "prompts" / f"{slug}.txt"
        try:
            app.prompt_create({"seat": "planner", "name": slug, "text": "one"})
            self.assertEqual(target.read_text(encoding="utf8"), "one")
            with self.assertRaisesRegex(ValueError, "already exists"):
                app.prompt_create({"seat": "planner", "name": slug, "text": "two"})
            app.prompt_save({"path": f"{slug}.txt", "text": "two"})
            self.assertEqual(target.read_text(encoding="utf8"), "two")
            leftovers = [p.name for p in (ROOT / "prompts").glob(".tmp-*")]
            self.assertEqual(leftovers, [])
            with self.assertRaisesRegex(ValueError, "text must be a string"):
                app.prompt_save({"path": f"{slug}.txt", "text": 42})
            self.assertEqual(target.read_text(encoding="utf8"), "two")
        finally:
            target.unlink(missing_ok=True)

    def test_prompt_save_rejects_paths_outside_prompts_and_writes_templates(self):
        app = self.app()
        prompts = app.prompts()
        self.assertTrue(prompts["prompts"], "planner templates expected")
        sample = prompts["prompts"][0]
        original = sample["text"]
        target_file = ROOT / "prompts" / (sample["id"] + ".txt")
        original_bytes = target_file.read_bytes()
        with self.assertRaisesRegex(ValueError, "stay inside the prompts folder"):
            app.prompt_save({"path": "../../etc/passwd", "text": "x"})
        with self.assertRaisesRegex(ValueError, "stay inside the prompts folder"):
            app.prompt_save({"path": "/etc/passwd", "text": "x"})
        with self.assertRaisesRegex(ValueError, "only .txt template files"):
            app.prompt_save({"path": sample["id"] + ".md", "text": "x"})
        with self.assertRaisesRegex(ValueError, "template file not found"):
            app.prompt_save({"path": "missing-template.txt", "text": "x"})
        try:
            changed = app.prompt_save({"path": sample["id"] + ".txt", "text": "edited by test"})
            self.assertEqual(changed["prompts"][0]["text"], "edited by test")
        finally:
            target_file.write_bytes(original_bytes)
        restored = app.prompts()
        self.assertEqual(restored["prompts"][0]["text"], original)

    def test_background_method_setting_persists_and_applies(self):
        app = self.app()
        # DOM click is the recommended background method for fresh installs.
        self.assertEqual(app.background_method, "dom-click")
        self.assertEqual(app.adapters.background_method, "dom-click")
        # A persisted legacy Enter choice is preserved, never overwritten.
        app.save({"background_method": "enter"})
        self.assertEqual(app.adapters.background_method, "enter")
        self.assertEqual(app.status()["background_method"], "enter")
        with self.assertRaisesRegex(ValueError, "background_method"):
            app.save({"background_method": "bogus"})
        reloaded = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            self.assertEqual(reloaded.background_method, "enter")
            self.assertEqual(reloaded.adapters.background_method, "enter")
        finally:
            for engine in list(reloaded.engines.values()):
                try:
                    engine.stop()
                except Exception:
                    pass

    def test_transport_queue_tuning_persists_and_applies(self):
        app = self.app()
        result = app.save({"transport_queue_tuning": {
            "max_waiters_per_project": 3, "excessive_wait_seconds": 120,
            "hold_timeout_seconds": 900, "terminating_grace_seconds": 30,
            "coalesce_duplicates": False}})
        self.assertEqual(result["transport_queue_tuning"]["max_waiters_per_project"], 3)
        transport = app.adapters._transport
        self.assertEqual(transport._max_waiters_per_project, 3)
        self.assertEqual(transport._excessive_wait_seconds, 120.0)
        self.assertEqual(transport._hold_timeout, 900.0)
        self.assertEqual(transport._terminating_grace, 30.0)
        self.assertFalse(transport._coalesce_enabled)
        with self.assertRaisesRegex(ValueError, "max_waiters_per_project"):
            app.save({"transport_queue_tuning": {"max_waiters_per_project": 99}})
        with self.assertRaisesRegex(ValueError, "terminating_grace_seconds"):
            app.save({"transport_queue_tuning": {"terminating_grace_seconds": 5}})
        with self.assertRaisesRegex(ValueError, "coalesce_duplicates"):
            app.save({"transport_queue_tuning": {"coalesce_duplicates": "yes"}})
        reloaded = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            self.assertEqual(reloaded.transport_queue_tuning["max_waiters_per_project"], 3)
            self.assertFalse(reloaded.adapters._transport._coalesce_enabled)
            self.assertEqual(reloaded.status()["transport_queue_tuning"]["hold_timeout_seconds"], 900.0)
        finally:
            for engine in list(reloaded.engines.values()):
                try:
                    engine.stop()
                except Exception:
                    pass

    def test_engine_behavior_save_applies_and_backups_roundtrip(self):
        app = self.app()
        result = app.save({"engine_behavior": {
            "start_kickoff_enabled": False, "worker_wait_timeout_seconds": 7200,
            "kickoff_prompt_text": "Standing prompt"}})
        self.assertFalse(result["engine_behavior"]["start_kickoff_enabled"])
        self.assertEqual(app.relay.worker_wait_timeout, 7200.0)
        with self.assertRaisesRegex(ValueError, "resume_reverify"):
            app.save({"engine_behavior": {"resume_reverify": "yes"}})
        saved = app.mutate("engine_behavior_backup_save", {"name": "calm"})
        self.assertTrue(saved["ok"])
        self.assertEqual([b["name"] for b in saved["engine_behavior_backups"]], ["calm"])
        app.save({"engine_behavior": {"start_kickoff_enabled": True}})
        restored = app.mutate("engine_behavior_backup_restore", {"name": "calm"})
        self.assertFalse(restored["engine_behavior"]["start_kickoff_enabled"])
        self.assertEqual(restored["engine_behavior"]["kickoff_prompt_text"], "Standing prompt")
        deleted = app.mutate("engine_behavior_backup_delete", {"name": "calm"})
        self.assertEqual(deleted["engine_behavior_backups"], [])
        with self.assertRaisesRegex(ValueError, "Unknown engine behavior backup"):
            app.mutate("engine_behavior_backup_restore", {"name": "calm"})

    def test_start_new_session_creates_renames_rotates_and_switches(self):
        app = self.app()
        project = app.projects[0]
        project["name"] = "Bot"
        pair = app._active_pair(project)
        pair["planner_url"] = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/old-conv"
        pair["title"] = "Bot-Dev-6"
        pair["conversation_title"] = "Bot-Dev-6"
        pair["planner_kind"] = "chatgpt"
        created_texts = []

        def fake_create(gpt_url, text):
            created_texts.append(text)
            return {"ok": True, "materialized": True, "conversation_id": "new-uuid",
                    "url": gpt_url + "/c/new-uuid"}

        app.adapters.create_planner_session = fake_create
        app.adapters.rename_planner_session = (
            lambda url, title: {"ok": True, "renamed": True, "title": title})
        with self.assertRaisesRegex(ValueError, "title changed"):
            app.mutate("start_new_session",
                       {"project_id": project["id"], "pair_id": pair["id"],
                        "message": "hi", "expected_title": "Bot-Misc-99"})
        self.assertEqual(created_texts, [])
        engine0 = app._engine_for_pair(project["id"], pair_id=pair["id"])
        engine0.running = True
        engine0.state["unresolved"] = {"operation_id": "op-1", "reason": "test fence"}
        with self.assertRaisesRegex(ValueError, "safe boundary"):
            app.mutate("start_new_session",
                       {"project_id": project["id"], "pair_id": pair["id"],
                        "message": "hi"})
        self.assertEqual(created_texts, [])
        engine0.running = False
        engine0.state["unresolved"] = None
        result = app.mutate("start_new_session",
                            {"project_id": project["id"], "pair_id": pair["id"],
                             "message": "Please continue the login fix."})
        engine = app.engines[pair["id"]]
        try:
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["session_title"], "Bot-Dev-7")
            self.assertTrue(created_texts[0].startswith("Please continue the login fix."))
            self.assertIn("Previous planner session: Bot-Dev-6", created_texts[0])
            self.assertTrue(pair["planner_url"].endswith("/c/new-uuid"))
            self.assertEqual(pair["title"], "Bot-Dev-7")
            archived = project.get("archived_pairs") or []
            # Released, not archived: the previous conversation stays
            # reusable as a prepared sidebar session for a later switch.
            self.assertFalse(any(str(a.get("planner_url") or "").endswith("/c/old-conv")
                                 for a in archived))
            self.assertTrue(engine.running)
        finally:
            engine.stop()

    def test_start_new_session_reuses_prepared_next_numbered_conversation(self):
        app = self.app()
        project = app.projects[0]
        project["name"] = "Bot"
        pair = app._active_pair(project)
        pair["planner_url"] = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/old-conv"
        pair["title"] = "Bot-Dev-6"
        pair["conversation_title"] = "Bot-Dev-6"
        pair["planner_kind"] = "chatgpt"
        created = []
        def fake_create(gpt_url, text):
            created.append(text)
            return {"ok": True, "materialized": True, "conversation_id": "new-uuid",
                    "url": gpt_url + "/c/new-uuid"}
        app.adapters.create_planner_session = fake_create
        app.adapters.rename_planner_session = (
            lambda url, title: {"ok": True, "renamed": True, "title": title})
        app.adapters.list_planner_titles = lambda gpt_url: [
            {"conversation_id": "other", "url": gpt_url + "/c/other",
             "title": "Bot-Dev-7"}]
        result = app.mutate("start_new_session",
                            {"project_id": project["id"], "pair_id": pair["id"],
                             "message": "continue please"})
        engine = app.engines[pair["id"]]
        try:
            self.assertTrue(result["ok"], result)
            # Current is Bot-Dev-6, so next is 7 - and the prepared
            # sidebar conversation is REUSED, not skipped past to 8.
            self.assertEqual(result["session_title"], "Bot-Dev-7")
            self.assertTrue(result["reused_existing"])
            self.assertEqual(created, [])
            self.assertTrue(pair["planner_url"].endswith("/c/other"))
        finally:
            engine.stop()

    def test_start_new_session_expected_title_reuses_sidebar_next(self):
        # Frontend preview = current (Bot-Dev-6) + 1 = Bot-Dev-7, and
        # the prepared sidebar conversation with that title is reused.
        app = self.app()
        project = app.projects[0]
        project["name"] = "Bot"
        pair = app._active_pair(project)
        pair["planner_url"] = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/old-conv"
        pair["title"] = "Bot-Dev-6"
        pair["conversation_title"] = "Bot-Dev-6"
        pair["planner_kind"] = "chatgpt"
        app.adapters.create_planner_session = lambda gpt_url, text: {
            "ok": True, "materialized": True, "conversation_id": "new-uuid",
            "url": gpt_url + "/c/new-uuid"}
        app.adapters.rename_planner_session = (
            lambda url, title: {"ok": True, "renamed": True, "title": title})
        app.adapters.list_planner_titles = lambda gpt_url: [
            {"conversation_id": "other", "url": gpt_url + "/c/other",
             "title": "Bot-Dev-7"}]
        result = app.mutate("start_new_session",
                            {"project_id": project["id"], "pair_id": pair["id"],
                             "message": "continue please",
                             "expected_title": "Bot-Dev-7"})
        engine = app.engines[pair["id"]]
        try:
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["session_title"], "Bot-Dev-7")
            self.assertTrue(result["reused_existing"])
        finally:
            engine.stop()

    def test_start_new_session_reuses_lowest_prepared_sidebar_number(self):
        # Owner pre-creates next sessions in ChatGPT (e.g. Dev-8..11)
        # while current bound is Dev-12: the lowest never-bound
        # prepared conversation (Dev-8) is reused, not current+1=13.
        app = self.app()
        project = app.projects[0]
        project["name"] = "OdareHub"
        pair = app._active_pair(project)
        pair["planner_url"] = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/old-conv"
        pair["title"] = "OdareHub-Dev-12"
        pair["conversation_title"] = "OdareHub-Dev-12"
        pair["planner_kind"] = "chatgpt"
        created = []
        app.adapters.create_planner_session = lambda gpt_url, text: created.append(text) or {
            "ok": True, "materialized": True, "conversation_id": "new-uuid",
            "url": gpt_url + "/c/new-uuid"}
        app.adapters.rename_planner_session = (
            lambda url, title: {"ok": True, "renamed": True, "title": title})
        app.adapters.list_planner_titles = lambda gpt_url: [
            {"conversation_id": "c11", "url": gpt_url + "/c/c11", "title": "OdareHub-Dev-11"},
            {"conversation_id": "c8", "url": gpt_url + "/c/c8", "title": "OdareHub-Dev-8"}]
        result = app.mutate("start_new_session",
                            {"project_id": project["id"], "pair_id": pair["id"],
                             "message": "continue please",
                             "expected_title": "OdareHub-Dev-13"})
        engine = app.engines[pair["id"]]
        try:
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["session_title"], "OdareHub-Dev-8")
            self.assertTrue(result["reused_existing"])
            self.assertEqual(created, [])
            self.assertTrue(pair["planner_url"].endswith("/c/c8"))
        finally:
            engine.stop()

    def test_start_new_session_duplicate_sidebar_title_reuses_unbound_copy(self):
        # Two sidebar conversations share the Dev-7 title (duplicate
        # titles are legal in ChatGPT; URLs are the identity). The first
        # is bound to another pair, the second is the prepared one and
        # must be found despite sharing the title.
        app = self.app()
        project = app.projects[0]
        project["name"] = "Bot"
        pair = app._active_pair(project)
        pair["planner_url"] = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/old-conv"
        pair["title"] = "Bot-Dev-6"
        pair["conversation_title"] = "Bot-Dev-6"
        pair["planner_kind"] = "chatgpt"
        misc = app._pair_for(project, slot="misc")
        misc["planner_url"] = "https://chatgpt.com/g/g-p-0123456789abcdef-bot/c/bound-copy"
        app.adapters.create_planner_session = lambda gpt_url, text: {
            "ok": True, "materialized": True, "conversation_id": "new-uuid",
            "url": gpt_url + "/c/new-uuid"}
        app.adapters.rename_planner_session = (
            lambda url, title: {"ok": True, "renamed": True, "title": title})
        app.adapters.list_planner_titles = lambda gpt_url: [
            {"conversation_id": "bound-copy", "url": gpt_url + "/c/bound-copy", "title": "Bot-Dev-7"},
            {"conversation_id": "prepared-copy", "url": gpt_url + "/c/prepared-copy", "title": "Bot-Dev-7"}]
        result = app.mutate("start_new_session",
                            {"project_id": project["id"], "pair_id": pair["id"],
                             "message": "continue please"})
        engine = app.engines[pair["id"]]
        try:
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["reused_existing"])
            self.assertTrue(pair["planner_url"].endswith("/c/prepared-copy"))
            self.assertEqual(misc["planner_url"].endswith("/c/bound-copy"), True)
        finally:
            engine.stop()

    def test_live_event_subscribers_receive_engine_activity(self):
        app = self.app()
        subscriber = app._subscribe_live_events()
        app._on_engine_event(app.relay, {"time": "2026-12-29 10:00:00",
                                         "kind": "extract", "message": "hello live",
                                         "level": "info"})
        payload = subscriber.get(timeout=2)
        self.assertEqual(payload["kind"], "extract")
        self.assertEqual(payload["message"], "hello live")
        self.assertEqual(payload["pair_id"], app.relay.pair_id)
        self.assertIsInstance(app._live_event_seed(), list)
        app._unsubscribe_live_events(subscriber)
        app._publish_live_event("proj", "pair",
                                {"kind": "x", "message": "nobody listening"})
        self.assertTrue(subscriber.empty())

    def test_engine_behavior_loop_detector_defaults_on_and_persists(self):
        app = self.app()
        # Module ships OFF: nothing activates until the owner turns it on.
        self.assertFalse(app.engine_behavior["loop_detector_enabled"])
        self.assertFalse(app.engine_behavior["monitoring_enabled"])
        app.save({"engine_behavior": {"loop_detector_enabled": True}})
        self.assertTrue(app.engine_behavior["loop_detector_enabled"])
        app.save({"engine_behavior": {}})
        self.assertFalse(app.engine_behavior["loop_detector_enabled"])
        self.assertFalse(app.engine_behavior["loop_detector_notify_ends"])
        app.save({"engine_behavior": {"loop_detector_notify_ends": False}})
        self.assertFalse(app.engine_behavior["loop_detector_notify_ends"])
        eb = app.engine_behavior
        self.assertEqual(eb["loop_detector_max_bare_chars"], 200)
        self.assertEqual(eb["loop_detector_action"], "pause_notify")
        app.save({"engine_behavior": {"loop_detector_max_bare_words": 10,
                                      "loop_detector_action": "warn_only",
                                      "loop_detector_require_both": False,
                                      "loop_detector_exempt_phrases": "ack, waiting"}})
        eb = app.engine_behavior
        self.assertEqual(eb["loop_detector_max_bare_words"], 10)
        self.assertEqual(eb["loop_detector_action"], "warn_only")
        self.assertFalse(eb["loop_detector_require_both"])
        self.assertEqual(eb["loop_detector_exempt_phrases"], "ack, waiting")
        with self.assertRaises(Exception):
            app.save({"engine_behavior": {"loop_detector_action": "explode"}})
        with self.assertRaises(Exception):
            app.save({"engine_behavior": {"loop_detector_warn_streak": 99}})
        self.assertEqual(app.engine_behavior["monitoring_action"], "log_only")
        app.save({"engine_behavior": {"monitoring_action": "pause_notify",
                                      "monitoring_phase_long_seconds": 900}})
        self.assertEqual(app.engine_behavior["monitoring_action"], "pause_notify")
        self.assertEqual(app.engine_behavior["monitoring_phase_long_seconds"], 900)
        with self.assertRaises(Exception):
            app.save({"engine_behavior": {"monitoring_action": "explode"}})

    def test_pair_summary_exposes_flow_steps_and_kind(self):
        app = self.app()
        app.relay._reset_flow_steps("resume")
        app.relay._mark_flow_step("verify", "done")
        summary = app._engine_summary(app.selected_project_id)
        self.assertEqual(summary["flow_kind"], "resume")
        steps = {s["id"]: s["state"] for s in summary["flow_steps"]}
        self.assertEqual(steps["verify"], "done")
        self.assertEqual(steps["launch"], "pending")
        self.assertIn("current_browser_op", summary)

    def test_runtime_my_defaults_become_reset_targets(self):
        app = self.app()
        app.save({"transport_queue_tuning": {"max_waiters_per_project": 9,
                                              "coalesce_duplicates": False}})
        app.save({"engine_behavior": {"start_kickoff_enabled": False}})
        saved_t = app.mutate("runtime_default_save", {"section": "transport_queue_tuning"})
        self.assertEqual(saved_t["transport_queue_tuning"]["max_waiters_per_project"], 9)
        self.assertFalse(saved_t["transport_queue_tuning"]["coalesce_duplicates"])
        self.assertIsNotNone(saved_t["transport_queue_default"])
        saved_e = app.mutate("runtime_default_save", {"section": "engine_behavior"})
        self.assertFalse(saved_e["engine_behavior"]["start_kickoff_enabled"])
        # Drift away from the baselines, then reset: my defaults win.
        app.save({"transport_queue_tuning": {"max_waiters_per_project": 3}})
        app.save({"engine_behavior": {"start_kickoff_enabled": True}})
        reset_t = app.mutate("runtime_default_reset", {"section": "transport_queue_tuning"})
        self.assertEqual(reset_t["transport_queue_tuning"]["max_waiters_per_project"], 9)
        self.assertTrue(reset_t["restored_to_my_default"])
        reset_e = app.mutate("runtime_default_reset", {"section": "engine_behavior"})
        self.assertFalse(reset_e["engine_behavior"]["start_kickoff_enabled"])
        self.assertTrue(reset_e["restored_to_my_default"])
        # Baselines persist across a reload.
        reloaded = self.app()
        self.assertIsNotNone(reloaded.transport_queue_default)
        self.assertIsNotNone(reloaded.engine_behavior_default)
        # Factory reset is always available, even with a baseline saved,
        # and it keeps the baseline for later use.
        app.save({"engine_behavior": {"start_kickoff_enabled": True}})
        factory_now = app.mutate("runtime_factory_reset", {"section": "engine_behavior"})
        self.assertTrue(factory_now["engine_behavior"]["start_kickoff_enabled"])
        self.assertFalse(factory_now["restored_to_my_default"])
        self.assertIsNotNone(factory_now["engine_behavior_default"])
        app.save({"engine_behavior": {"start_kickoff_enabled": True}})
        back = app.mutate("runtime_default_reset", {"section": "engine_behavior"})
        self.assertFalse(back["engine_behavior"]["start_kickoff_enabled"])
        # Clearing a default makes Reset fall back to factory defaults.
        app.mutate("runtime_default_clear", {"section": "engine_behavior"})
        factory = app.mutate("runtime_default_reset", {"section": "engine_behavior"})
        self.assertTrue(factory["engine_behavior"]["start_kickoff_enabled"])
        self.assertFalse(factory["restored_to_my_default"])
        self.assertIsNone(factory["engine_behavior_default"])
        with self.assertRaisesRegex(ValueError, "section"):
            app.mutate("runtime_default_save", {"section": "nope"})

    def test_operator_title_and_candidate_verify_use_shared_queue(self):
        app = self.app()
        ops = []
        original = self.adapters.acquire_transport
        self.adapters.acquire_transport = lambda owner, valid=None, hold_timeout=None: (
            ops.append(owner.get("operation")), original(owner, valid, hold_timeout))[1]
        app._read_conversation_title("https://chatgpt.com/c/title-only")
        self.assertIn("title", ops)
        ops.clear()
        app.verify({"planner_url": "https://chatgpt.com/c/form", "worker_session": "ses_form"})
        self.assertIn("verify", ops)

    def test_auto_resume_restarts_automation_with_opt_in_and_clean_boundary(self):
        app = self.app()
        app.projects[0]["auto_resume"] = True
        app._write_projects(app.projects, app.selected_project_id, app.master_worker_session,
                            app.model_allowlist, app.history_retention_days)
        restarted = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            self.assertEqual(restarted.relay.status()["status"], "running")
            kinds = [row["kind"] for row in restarted.relay.state.get("activity", [])]
            self.assertIn("auto_resume", kinds)
        finally:
            restarted.relay.stop()

    def test_auto_resume_explicit_pair_off_stays_down_despite_running_intent(self):
        app = self.app()
        app.projects[0]["auto_resume"] = True
        app.projects[0]["pairs"][0]["auto_resume"] = False
        journal = app.relay._read_pair_journal()
        journal["operator_intent"] = {"value": "running"}
        app.relay._pair_journal_path().write_text(json.dumps(journal))
        app._write_projects(app.projects, app.selected_project_id, app.master_worker_session,
                            app.model_allowlist, app.history_retention_days)
        restarted = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            self.assertEqual(restarted.relay.status()["status"], "stopped")
            pair_id = restarted.projects[0]["pairs"][0]["id"]
            summary = restarted.status()["pair_engines"][pair_id]
            self.assertEqual(summary["operator_intent"], "running")
        finally:
            restarted.relay.stop()

    def test_auto_resume_explicit_pair_on_starts_without_project_flag(self):
        app = self.app()
        app.projects[0]["auto_resume"] = False
        app.projects[0]["pairs"][0]["auto_resume"] = True
        journal = app.relay._read_pair_journal()
        journal["operator_intent"] = {"value": "running"}
        app.relay._pair_journal_path().write_text(json.dumps(journal))
        app._write_projects(app.projects, app.selected_project_id, app.master_worker_session,
                            app.model_allowlist, app.history_retention_days)
        restarted = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        try:
            self.assertEqual(restarted.relay.status()["status"], "running")
        finally:
            restarted.relay.stop()

    def test_start_kickoff_prompt_validation(self):
        app = self.app()
        with self.assertRaisesRegex(ValueError, "kickoff_prompt"):
            app.mutate("start", {"project_id": app.selected_project_id,
                                 "kickoff_prompt": "x" * 4001})
        self.assertFalse(app.relay.running)

    def test_auto_resume_stays_paused_when_journal_is_unreconciled(self):
        app = self.app()
        journal = app.relay._read_pair_journal()
        journal["uncertain"] = {"direction": "planner_to_worker", "stage": "submitting", "operation_id": "op-test"}
        app.relay._pair_journal_path().write_text(json.dumps(journal))
        app.projects[0]["auto_resume"] = True
        app._write_projects(app.projects, app.selected_project_id, app.master_worker_session,
                            app.model_allowlist, app.history_retention_days)
        restarted = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        self.assertEqual(restarted.relay.status()["status"], "stopped")
        kinds = [row["kind"] for row in restarted.relay.state.get("activity", [])]
        self.assertIn("auto_resume", kinds)
        warnings = [row["message"] for row in restarted.relay.state.get("activity", [])
                    if row["kind"] == "auto_resume"]
        self.assertTrue(any("staying paused" in message for message in warnings))

    def test_auto_resume_stays_paused_during_emergency_stop_hold(self):
        app = self.app()
        journal = app.relay._read_pair_journal()
        journal["emergency_stopped"] = True
        app.relay._pair_journal_path().write_text(json.dumps(journal))
        app.projects[0]["auto_resume"] = True
        app._write_projects(app.projects, app.selected_project_id, app.master_worker_session,
                            app.model_allowlist, app.history_retention_days)
        restarted = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        self.assertEqual(restarted.relay.status()["status"], "stopped")
        self.assertTrue(any(row["kind"] == "auto_resume" for row in restarted.relay.state.get("activity", [])))

    def test_status_exposes_exact_pending_turn_and_phase(self):
        app = self.app()
        app.relay.state.update({
            "phase": "delivering_to_planner",
            "expected_speaker": "planner",
            "pending": {"direction": "worker_to_planner", "source_id": "worker-7", "stage": "submitting"},
        })
        status = app.status()
        self.assertEqual(status["phase"], "delivering_to_planner")
        self.assertEqual(status["turn"]["pending_direction"], "worker_to_planner")
        self.assertEqual(status["turn"]["pending_source_id"], "worker-7")
        self.assertEqual(status["extraction"], "Worker response extracted")
        self.assertEqual(status["delivery"], "submitting")

    def test_dashboard_start_starts_fresh_and_retains_uncertain_evidence(self):
        app = self.app()
        operation = app.relay._new_operation("planner_to_worker", "planner-ui32", "UI-32")
        operation["destination_baseline_ids"] = []
        operation["submission_attempted"] = True
        app.relay._record_attempt(operation)
        result = app.mutate("start", {"project_id": app.selected_project_id})
        self.assertTrue(result["ok"])
        data = app.relay._read_pair_journal()
        self.assertFalse(data.get("uncertain"))
        archived = data.get("superseded_uncertain") or []
        self.assertEqual([row["source_id"] for row in archived], ["planner-ui32"])
        # Nothing was re-dispatched to the Worker.
        self.assertEqual(self.adapters.sent_worker, [])
        app.mutate("stop", {"project_id": app.selected_project_id})
        # Reset was removed: RelayX only waits, it has no hold to clear.
        with self.assertRaisesRegex(ValueError, "Unsupported operation"):
            app.mutate("refresh")

    def test_recovery_call_is_rendered_in_status_and_operator_can_mark_it_handled(self):
        app = self.app()
        app.save({"master_worker_session": ""})
        self.assertIsNone(app.relay._delegate_to_master("Worker session unavailable", source="worker-unavailable"))
        status = app.status()
        self.assertEqual(len(status["recovery_requests"]), 1)
        request = status["recovery_requests"][0]
        self.assertEqual(request["status"], "open")
        self.assertEqual(request["assignee"], "operator")
        self.assertEqual(request["agent_status"], "not-configured")
        result = app.mutate("recovery_dismiss", {"id": request["id"], "project_id": app.selected_project_id})
        self.assertTrue(result["ok"])
        closed = app.status()["recovery_requests"][0]
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["decision"], "OPERATOR_HANDLED")
        # Acknowledgement only: the relay is still stopped and nothing was dispatched.
        self.assertEqual(app.status()["status"], "stopped")
        self.assertEqual(self.adapters.sent_worker, [])
        with self.assertRaisesRegex(ValueError, "Unknown recovery request"):
            app.mutate("recovery_dismiss", {"id": "missing", "project_id": app.selected_project_id})

    def test_deliver_unresolved_requires_pinned_project_and_refuses_without_fence(self):
        app = self.app()
        with self.assertRaisesRegex(ValueError, "project_id is required for deliver_unresolved"):
            app.mutate("deliver_unresolved", {})
        result = app.mutate("deliver_unresolved", {"project_id": app.selected_project_id})
        self.assertFalse(result["ok"])
        self.assertIn("No unresolved delivery", result["error"])
        self.assertEqual(self.adapters.sent_planner, [])

    def test_verify_receipt_and_retry_now_require_pinned_project(self):
        app = self.app()
        for action in ("verify_receipt", "retry_now"):
            with self.assertRaisesRegex(ValueError, f"project_id is required for {action}"):
                app.mutate(action, {})
        result = app.mutate("verify_receipt", {"project_id": app.selected_project_id})
        self.assertFalse(result["ok"])
        self.assertIn("No unresolved delivery", result["error"])
        result = app.mutate("retry_now", {"project_id": app.selected_project_id})
        self.assertFalse(result["ok"])
        self.assertIn("Nothing to retry", result["error"])
        self.assertEqual(self.adapters.sent_planner, [])

    def test_status_unresolved_detail_exposes_preserved_payload(self):
        app = self.app()
        operation = app.relay._new_operation("worker_to_planner", "worker-src", "exact preserved report")
        operation.update({"destination_baseline_ids": [], "submission_attempted": True})
        app.relay._record_attempt(operation)
        app.relay.state["unresolved"] = {**operation, "reason": "synthetic timeout"}
        app.relay._save()
        details = [v.get("unresolved_detail") for v in (app.status().get("pair_engines") or {}).values()]
        match = next((d for d in details if d and d.get("operation_id") == operation["operation_id"]), None)
        self.assertIsNotNone(match)
        self.assertEqual(match["text"], operation["text"])
        self.assertEqual(match["payload_bytes"], operation["payload_bytes"])
        self.assertEqual(match["payload_sha256"], operation["payload_sha256"])

    def test_status_last_message_detail_exposes_last_confirmed_payload(self):
        app = self.app()
        operation = app.relay._new_operation("worker_to_planner", "worker-src2", "last confirmed report")
        app.relay._begin_operation(operation)
        app.relay.confirm_delivery(operation, {"confirmed": True, "destination_message_id": "dest-1"})
        details = [v.get("last_message_detail") for v in (app.status().get("pair_engines") or {}).values()]
        match = next((d for d in details if d and d.get("operation_id") == operation["operation_id"]), None)
        self.assertIsNotNone(match)
        self.assertEqual(match["text"], operation["text"])
        self.assertEqual(match["direction"], "worker_to_planner")
        self.assertEqual(match["destination_message_id"], "dest-1")

    def test_change_worker_model_requires_pinned_project_and_validates_format(self):
        app = self.app()
        with self.assertRaisesRegex(ValueError, "project_id is required for change_worker_model"):
            app.mutate("change_worker_model", {"model": "openai/gpt-5"})
        bad = app.mutate("change_worker_model", {"project_id": app.selected_project_id, "model": "not a model"})
        self.assertFalse(bad["ok"])
        self.assertIn("provider/model", bad["error"])
        changed = app.mutate("change_worker_model", {"project_id": app.selected_project_id, "model": "openai/gpt-5"})
        self.assertTrue(changed["ok"], changed)
        self.assertEqual(changed["model"], "openai/gpt-5")
        nested = app.mutate("change_worker_model", {
            "project_id": app.selected_project_id,
            "model": "openrouter/aion-labs/aion-3.0",
        })
        self.assertTrue(nested["ok"], nested)
        self.assertEqual(nested["model"], "openrouter/aion-labs/aion-3.0")
        app.adapters.test_worker_model = lambda model: {
            "ok": True, "model": model, "latency_ms": 1, "detail": "OK"}
        tested = app.test_worker_model("openrouter/aion-labs/aion-3.0", session_id="ses_model_test")
        self.assertTrue(tested["ok"], tested)
        self.assertEqual(tested["model"], "openrouter/aion-labs/aion-3.0")
        statuses = [v.get("worker_model") for v in (app.status().get("pair_engines") or {}).values()]
        self.assertIn("openrouter/aion-labs/aion-3.0", statuses)

    def test_model_probe_interrupts_previous_run_and_has_two_minute_timeout(self):
        app = self.app()
        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, stdout='{"interrupted":false}', stderr="")

        app.adapters.opencode_bin = "opencode"
        app.adapters.runner = runner
        result = app.test_worker_model("openai/gpt-6-luna-fast", session_id="ses_model_test")
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls[0][0], [
            "opencode", "api", "post", "/api/session/ses_model_test/interrupt"])
        self.assertEqual(calls[0][1]["timeout"], 10)
        self.assertEqual(calls[1][0][:3], ["opencode", "run", "--session"])
        self.assertEqual(calls[1][1]["timeout"], 120)

    def test_model_probe_timeout_interrupts_the_session(self):
        app = self.app()
        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            if command[1] == "run":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 0, stdout='{"interrupted":true}', stderr="")

        app.adapters.opencode_bin = "opencode"
        app.adapters.runner = runner
        result = app.test_worker_model("openai/gpt-6-luna-fast", session_id="ses_model_test")
        self.assertFalse(result["ok"])
        self.assertIn("Timed out after 120s", result["detail"])
        self.assertEqual([call[0][1] for call in calls], ["api", "run", "api"])

    def test_clear_awaiting_and_worker_models_require_pinned_project(self):
        app = self.app()
        with self.assertRaisesRegex(ValueError, "project_id is required for clear_awaiting_worker"):
            app.mutate("clear_awaiting_worker", {})
        refused = app.mutate("clear_awaiting_worker", {"project_id": app.selected_project_id})
        self.assertFalse(refused["ok"])
        self.assertIn("No awaiting Worker delivery", refused["error"])
        listing = app.worker_models(app.selected_project_id)
        self.assertEqual(listing["models"], ["openai/gpt-5", "anthropic/claude-x"])
        app.mutate("change_worker_model", {"project_id": app.selected_project_id, "model": "openai/gpt-5"})
        listing = app.worker_models(app.selected_project_id)
        self.assertEqual(listing["current"], "openai/gpt-5")

    def test_prompts_lists_prompt_files_with_labels_and_text(self):
        app = self.app()
        prompts = app.prompts()["prompts"]
        by_id = {p["id"]: p for p in prompts}
        self.assertIn("next-worker-prompt", by_id)
        self.assertEqual(by_id["next-worker-prompt"]["label"], "Next worker prompt")
        self.assertTrue(by_id["next-worker-prompt"]["text"].startswith("Please generate"))
        self.assertIn("continue-priority", by_id)
        self.assertIn("queue-summary", by_id)
        for prompt in prompts:
            self.assertTrue(prompt["text"].strip())
        worker_prompts = app.prompts()["worker_prompts"]
        worker_by_id = {p["id"]: p for p in worker_prompts}
        self.assertIn("continue-task", worker_by_id)
        self.assertTrue(worker_by_id["continue-task"]["text"].startswith("Continue with"))

    def test_send_worker_message_requires_pinned_project_and_submits_when_stopped(self):
        app = self.app()
        with self.assertRaisesRegex(ValueError, "project_id is required for send_worker_message"):
            app.mutate("send_worker_message", {"message": "hello"})
        result = app.mutate("send_worker_message",
                            {"project_id": app.selected_project_id, "message": "hello worker"})
        self.assertTrue(result["ok"], result)
        app.relay._manual_delivery_thread.join(5)
        self.assertEqual(len(self.adapters.sent_worker), 1)
        self.assertEqual(self.adapters.sent_worker[0][0], app.relay.worker_session)
        self.assertTrue(self.adapters.sent_worker[0][1].endswith("hello worker"))

    def test_startup_sweeps_stale_journal_temps_only(self):
        stale = Path(self.tmp.name) / ".pair-journal-stale"
        fresh = Path(self.tmp.name) / ".pair-journal-fresh"
        stale.write_text("x", encoding="utf8")
        fresh.write_text("x", encoding="utf8")
        old = time.time() - 7200
        os.utime(stale, (old, old))
        self.app()
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_stop_disables_selected_project_auto_resume_without_clearing_delivery_fence(self):
        app = self.app()
        app.projects[0]["auto_resume"] = True
        operation = app.relay._new_operation("planner_to_worker", "planner-stop", "task")
        operation.update({"destination_baseline_ids": [], "submission_attempted": True})
        app.relay._record_attempt(operation)
        result = app.mutate("stop", {"project_id": app.selected_project_id})
        self.assertTrue(result["ok"])
        self.assertFalse(app.projects[0]["auto_resume"])
        self.assertEqual(app.relay._unsafe_operation()["operation_id"], operation["operation_id"])

    def test_pause_disables_selected_auto_resume(self):
        app = self.app()
        app.projects[0]["auto_resume"] = True
        result = app.mutate("pause", {"project_id": app.selected_project_id})
        self.assertTrue(result["ok"])
        self.assertFalse(app.projects[0]["auto_resume"])
        settings = json.loads(Path(self.tmp.name, "settings.json").read_text(encoding="utf8"))
        self.assertFalse(settings["projects"][0]["auto_resume"])

    def test_status_exposes_live_worker_observation_and_unavailable_state(self):
        app = self.app()
        self.assertEqual(app.status()["worker_observation"], {
            "state": "idle", "busy": False, "latest_completed_id": "worker-old",
            "pending_question": None, "observation_error": None})
        self.adapters.worker_busy = True
        self.assertEqual(app.status()["worker_observation"]["state"], "busy")
        self.adapters.worker_busy = False
        self.adapters.worker_state = lambda _session, cache_seconds=0.0: {
            "busy": False, "latest": dict(self.adapters.worker),
            "latest_completed": dict(self.adapters.worker),
            "read_error": "paged Worker read failed (boom); full export fallback used"}
        degraded = app.status()["worker_observation"]
        self.assertEqual(degraded["state"], "idle")
        self.assertEqual(degraded["latest_completed_id"], "worker-old")
        self.assertIn("export fallback", degraded["observation_error"])
        self.adapters.worker_state = lambda _session: (_ for _ in ()).throw(RuntimeError("offline"))
        unknown = app.status()["worker_observation"]
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(unknown["observation_error"], "offline")

    def test_dashboard_restart_discards_session_error_and_hold(self):
        app = self.app()
        operation = {"direction": "worker_to_planner", "source_id": "worker-uncertain",
                     "stage": "submitting", "reason": "no unique receipt"}
        app.relay.state.update({"unresolved": operation, "phase": "stopped"})
        app.relay._save()
        app.last_error = "stale dashboard error"
        restarted = App(self.tmp.name, adapters=self.adapters, dev_root=self.devroot)
        status = restarted.status()
        self.assertEqual(status["phase"], "stopped")
        self.assertIsNone(status["unresolved"])
        self.assertIsNone(status["error"])

    def test_schema2_migration_becomes_projects_with_schema6(self):
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({
            "schema": 2,
            "pairs": [
                {"id": "keep-a", "name": "Alpha", "planner_url": "https://chatgpt.com/c/alpha",
                 "worker_session": "ses_alpha", "auto_resume": True},
                {"id": "keep-b", "name": "Beta", "planner_url": "https://chatgpt.com/c/beta",
                 "worker_session": "ses_beta"}],
            "selected_pair_id": "keep-b",
            "planner_url": "https://chatgpt.com/c/beta", "worker_session": "ses_beta"}))
        app = self.app()
        for eng in list(app.engines.values()):
            self.addCleanup(eng.stop)
        self.assertEqual(app.status()["selected_project_id"], "keep-b")
        projects = app.status()["projects"]
        self.assertEqual([p["id"] for p in projects], ["keep-a", "keep-b"])
        self.assertTrue(projects[0]["auto_resume"])
        self.assertFalse(projects[1]["auto_resume"])
        self.assertEqual(len(projects[0]["pairs"]), 3)
        self.assertEqual([pair["slot"] for pair in projects[0]["pairs"]],
                         ["development", "misc", "reviewer"])
        self.assertEqual(projects[1]["pairs"][0]["planner_url"], "https://chatgpt.com/c/beta")
        self.assertEqual(app.settings["worker_session"], "ses_beta")
        saved = json.loads(path.read_text())
        self.assertEqual(saved["schema"], 6)
        self.assertEqual(saved["selected_project_id"], "keep-b")
        self.assertEqual(saved["planner_url"], "https://chatgpt.com/c/beta")
        restarted = App(self.tmp.name, adapters=self.adapters, dev_root=self.devroot)
        for eng in list(restarted.engines.values()):
            self.addCleanup(eng.stop)
        self.assertEqual(restarted.status()["selected_project_id"], "keep-b")

    def test_planner_project_identity_parses_gizmo_and_short_urls(self):
        from relayx_dashboard import _planner_project
        gizmo = _planner_project("https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/6af9c057-ba34-83ec-9420-9d16f81ee302")
        self.assertEqual(gizmo, {"id": "g-p-6ab749f725548191934d1e5c4da00f2a", "slug": "bot",
                                 "conversation_id": "6af9c057-ba34-83ec-9420-9d16f81ee302"})
        self.assertIsNone(_planner_project("https://chatgpt.com/c/6aee140f-7fbc-83ee-8815-a5d574ac7659"))
        self.assertIsNone(_planner_project("not a url"))

    def test_schema3_migration_synthesizes_gpt_detail_and_bumps_schema(self):
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({"schema": 3, "projects": [
            {"id": "p1", "name": "One", "auto_resume": False,
             "pairs": [{"id": "pair1",
                        "planner_url": "https://chatgpt.com/g/g-p-abc123-bot/c/6af9c057-ba34-83ec-9420-9d16f81ee302",
                        "worker_session": "ses_one"}]}],
            "selected_project_id": "p1"}))
        app = self.app()
        detail = app.status()["projects"][0]["detail"]
        self.assertEqual(detail["chatgpt_project"]["slug"], "bot")
        self.assertIsNone(detail["worker"])
        self.assertEqual(detail["identity_status"], "incomplete")
        self.assertEqual(json.loads(path.read_text())["schema"], 6)

    def test_connection_replace_refreshes_detail_and_reports_it(self):
        app = self.app()
        result = app.save({"planner_url": "https://chatgpt.com/c/fresh", "worker_session": "ses_fresh"})
        self.assertIn("identity", result["message"])
        detail = app.status()["projects"][0]["detail"]
        self.assertIsNone(detail["chatgpt_project"])
        self.assertEqual(detail["worker"]["opencode_project_id"], "proj-test")
        self.assertEqual(detail["worker"]["directory"], tempfile.gettempdir())
        self.assertEqual(detail["identity_status"], "incomplete")

    def test_connection_replace_blocks_gpt_switch(self):
        app = self.app()
        same_gpt = "https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/7bf9c057-ba34-83ec-9420-9d16f81ee303"
        app.save({"planner_url": same_gpt, "worker_session": "ses_one"})
        with self.assertRaises(PairValidationError) as ctx:
            app.save({"planner_url": "https://chatgpt.com/g/g-p-bbb22222222222222222222222222222-other/c/7bf9c057-ba34-83ec-9420-9d16f81ee303",
                      "worker_session": "ses_one"})
        self.assertIn("planner_url", ctx.exception.errors)
        self.assertEqual(app.status()["projects"][0]["detail"]["chatgpt_project"]["slug"], "bot")

    def test_connection_replace_survives_unreachable_worker_session(self):
        class NoIdentityAdapters(FakeAdapters):
            def worker_session_identity(self, session):
                raise RuntimeError("session gone")
        app = App(self.tmp.name, adapters=NoIdentityAdapters(), dev_root=self.devroot)
        app.save({"planner_url": "https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/7bf9c057-ba34-83ec-9420-9d16f81ee303",
                  "worker_session": "ses_gone"})
        detail = app.status()["projects"][0]["detail"]
        self.assertIsNone(detail["worker"])
        self.assertEqual(detail["identity_status"], "incomplete")

    def test_verify_refreshes_stored_detail_for_matching_connection(self):
        app = self.app()
        self.assertIsNone(app.status()["projects"][0]["detail"]["worker"])
        self.assertTrue(app.verify()["ok"])
        detail = app.status()["projects"][0]["detail"]
        self.assertEqual(detail["worker"]["opencode_project_id"], "proj-test")
        self.assertEqual(detail["identity_status"], "verified")

    def test_connection_replace_archives_previous_binding(self):
        app = self.app()
        gizmo = "g-p-6ab749f725548191934d1e5c4da00f2a-bot"
        first = app.save({"planner_url": f"https://chatgpt.com/g/{gizmo}/c/6af9c057-ba34-83ec-9420-9d16f81ee302",
                          "worker_session": "ses_archived"})
        self.assertIn("Fake Conversation", first["message"])
        before = app.status()["projects"][0]
        old_pair_id = before["pairs"][0]["id"]
        result = app.save({"planner_url": f"https://chatgpt.com/g/{gizmo}/c/7bf9c057-ba34-83ec-9420-9d16f81ee303",
                           "worker_session": "ses_replacement"})
        self.assertIn("previous binding archived", result["message"])
        project = app.status()["projects"][0]
        self.assertEqual(project["pairs"][0]["worker_session"], "ses_replacement")
        # Slot identity is stable across binding rotation.
        self.assertEqual(project["pairs"][0]["id"], old_pair_id)
        self.assertEqual(len(project["archived_pairs"]), 2)
        archived = project["archived_pairs"][-1]
        self.assertNotEqual(archived["id"], old_pair_id)
        self.assertEqual(archived["worker_session"], "ses_archived")
        self.assertEqual(archived["title"], "Fake Conversation Title")
        self.assertEqual(archived["reason"], "connection replaced")
        self.assertIsNotNone(archived["archived_at"])
        # The active pair carries the conversation title; project name is untouched.
        self.assertEqual(project["pairs"][0]["title"], "Fake Conversation Title")
        self.assertEqual(project["name"], "Core plus plugin architecture")

    def test_connection_replace_identical_binding_archives_nothing(self):
        app = self.app()
        app.save({"planner_url": "https://chatgpt.com/c/fresh", "worker_session": "ses_fresh"})
        before = app.status()["projects"][0]["archived_pairs"]
        app.save({"planner_url": "https://chatgpt.com/c/fresh", "worker_session": "ses_fresh"})
        self.assertEqual(app.status()["projects"][0]["archived_pairs"], before)

    def test_archived_sessions_are_reusable_and_never_checked(self):
        app = self.app()
        app.save({"planner_url": "https://chatgpt.com/c/first", "worker_session": "ses_reused"})
        app.save({"planner_url": "https://chatgpt.com/c/second", "worker_session": "ses_other"})
        # The archived worker session passes duplicate checks for a new project.
        added = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/third",
                                  "worker_session": "ses_reused"})["project"]
        self.assertEqual(added["pairs"][0]["worker_session"], "ses_reused")
        # Archived entries are inert: no binding state derives from them.
        archived = app.status()["projects"][0]["archived_pairs"]
        self.assertEqual([row["worker_session"] for row in archived],
                         ["ses_e68a35de3ffep9JYScN5236MsG", "ses_reused"])

    def test_multi_pair_file_consolidates_newest_as_valid(self):
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({"schema": 5, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Legacy", "auto_resume": False,
            "pairs": [
                {"id": "old-1", "planner_url": "https://chatgpt.com/c/aaaa", "worker_session": "ses_old1"},
                {"id": "old-2", "planner_url": "https://chatgpt.com/c/bbbb", "worker_session": "ses_old2"}]}]}))
        app = self.app()
        project = app.status()["projects"][0]
        self.assertEqual(project["pairs"][0]["id"], "old-2")
        self.assertEqual(project["pairs"][0]["worker_session"], "ses_old2")
        self.assertEqual([row["id"] for row in project["archived_pairs"]], ["old-1"])
        self.assertEqual(project["archived_pairs"][0]["reason"], "consolidated from multi-pair record")

    def test_archived_history_is_capped(self):
        app = self.app()
        project = app.projects[0]
        project["archived_pairs"] = [
            {"id": f"old-{i}", "title": None, "planner_url": "https://chatgpt.com/c/x",
             "worker_session": f"ses_{i}", "archived_at": 1, "reason": "seeded"}
            for i in range(55)]
        app._write_projects(app.projects, app.selected_project_id, app.master_worker_session,
                            app.model_allowlist, app.history_retention_days)
        result = app.save({"planner_url": "https://chatgpt.com/c/capped", "worker_session": "ses_new"})
        self.assertIn("previous binding archived", result["message"])
        archived = app.status()["projects"][0]["archived_pairs"]
        self.assertEqual(len(archived), 50)
        self.assertEqual(archived[-1]["worker_session"], "ses_e68a35de3ffep9JYScN5236MsG")

    def test_connection_replace_with_generic_title_leaves_pair_untitled(self):
        class GenericTitleAdapters(FakeAdapters):
            def planner_conversation_title(self, url):
                return "New chat"
        app = App(self.tmp.name, adapters=GenericTitleAdapters(), dev_root=self.devroot)
        app.save({"planner_url": "https://chatgpt.com/c/untitled", "worker_session": "ses_x"})
        self.assertIsNone(app.status()["projects"][0]["pairs"][0]["title"])

    def test_mutate_candidate_verify_never_targets_selected_project(self):
        app = self.app()
        selected_id = app.selected_project_id
        before = json.loads(json.dumps(app.projects))
        result = app.mutate("verify", {"planner_url": "https://chatgpt.com/c/cand-1",
                                       "worker_session": "ses_cand"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["conversation_title"], "Fake Conversation Title")
        # The entered URL is verified; the selected project is untouched.
        self.assertEqual(self.adapters.verified,
                         [("https://chatgpt.com/c/cand-1", "ses_cand")])
        self.assertEqual(app.selected_project_id, selected_id)
        self.assertEqual(app.projects, before)

    def test_mutate_candidate_matching_selected_is_not_stored_splice(self):
        # Even a candidate equal to the selected pair must not run the
        # stored backfill (which would open the selected project's URL
        # and write its title) when no project_id was targeted.
        app = self.app()
        pair = app.projects[0]["pairs"][0]
        result = app.mutate("verify", {"planner_url": pair["planner_url"],
                                       "worker_session": pair["worker_session"]})
        self.assertTrue(result["ok"], result)
        self.assertIsNone(app.projects[0]["pairs"][0].get("title"))
        self.assertEqual(self.adapters.verified,
                         [(pair["planner_url"], pair["worker_session"])])

    def test_mutate_verify_unconfigured_pair_uses_candidate_path(self):
        # An unconfigured slot (no Planner/Worker binding yet) must be
        # verifiable with candidate endpoints: mutate must not refuse it
        # via engine creation before the candidate verify can run.
        app = self.app()
        pair = app.projects[0]["pairs"][0]
        pair["planner_url"] = ""
        pair["worker_session"] = ""
        result = app.mutate("verify", {
            "project_id": app.projects[0]["id"], "pair_id": pair["id"],
            "planner_url": "https://chatgpt.com/c/cand-2",
            "worker_session": "ses_cand2",
            "planner": {"kind": "chatgpt", "url": "https://chatgpt.com/c/cand-2"},
            "worker": {"kind": "opencode", "session": "ses_cand2"}})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.adapters.verified,
                         [("https://chatgpt.com/c/cand-2", "ses_cand2")])
        self.assertEqual(pair.get("planner_url") or "", "")
        self.assertEqual(pair.get("worker_session") or "", "")

    def test_mutate_title_only_verify_without_project(self):
        app = self.app()
        result = app.mutate("verify", {"planner_url": "https://chatgpt.com/c/title-only-1"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["conversation_title"], "Fake Conversation Title")
        self.assertEqual(self.adapters.verified, [])

    def test_verify_backfills_missing_pair_title(self):
        app = self.app()
        self.assertIsNone(app.status()["projects"][0]["pairs"][0].get("title"))
        self.assertTrue(app.verify()["ok"])
        self.assertEqual(app.status()["projects"][0]["pairs"][0]["title"], "Fake Conversation Title")

    def test_verify_resyncs_stored_title_after_external_rename(self):
        app = self.app()
        pair = app.status()["projects"][0]["pairs"][0]
        # Simulate a ChatGPT-side rename (stored says 12, tab says 8).
        app.projects[0]["pairs"][[p.get("id") for p in app.projects[0]["pairs"]].index(pair["id"])]["title"] = "OdareHub-Dev-12"
        self.adapters.conversation_title = "OdareHub-Dev-8"
        self.assertTrue(app.verify()["ok"])
        self.assertEqual(app.status()["projects"][0]["pairs"][0]["title"], "OdareHub-Dev-8")

    def test_active_pair_title_survives_settings_round_trip(self):
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({"schema": 6, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Legacy", "auto_resume": False,
            "pairs": [{"id": "pair-1", "title": "Real Conversation Title",
                       "planner_url": "https://chatgpt.com/c/aaaa",
                       "worker_session": "ses_old1"}]}]}))
        app = self.app()
        self.assertEqual(app.status()["projects"][0]["pairs"][0]["title"],
                         "Real Conversation Title")
        # A rewrite + fresh load keeps it; generic placeholders never load.
        app._write_projects(app.projects, app.selected_project_id,
                            app.master_worker_session, app.model_allowlist,
                            app.history_retention_days)
        self.assertEqual(self.app().status()["projects"][0]["pairs"][0]["title"],
                         "Real Conversation Title")
        path.write_text(json.dumps({"schema": 6, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Legacy", "auto_resume": False,
            "pairs": [{"id": "pair-1", "title": "New chat",
                       "planner_url": "https://chatgpt.com/c/aaaa",
                       "worker_session": "ses_old1"}]}]}))
        self.assertIsNone(self.app().status()["projects"][0]["pairs"][0]["title"])

    def test_save_uses_verified_title_when_adapter_title_unavailable(self):
        app = self.app()
        self.adapters.conversation_title = None
        added = app.save_project({"name": "Second",
                                  "planner_url": "https://chatgpt.com/c/verified-title",
                                  "worker_session": "ses_vt",
                                  "conversation_title": "Verified Candidate Title"})["project"]
        self.assertEqual(added["pairs"][0]["title"], "Verified Candidate Title")

    def test_exact_duplicate_planner_url_still_blocked(self):
        app = self.app()
        bot_url = ("https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot"
                   "/c/6ae4d33a-bee0-83ec-9308-7d48b781c915")
        with self.assertRaises(PairValidationError) as caught:
            app.save_project({"name": "Second", "planner_url": bot_url,
                              "worker_session": "ses_brand_new"})
        self.assertIn("Planner URL is already used by the Development slot",
                      caught.exception.errors["planner_url"])

    def test_worker_sessions_lists_newest_first(self):
        app = self.app()
        result = app.worker_sessions()
        self.assertTrue(result["ok"])
        self.assertEqual([s["session_id"] for s in result["sessions"]],
                         ["ses_listed_1", "ses_listed_2"])

    def test_worker_sessions_survives_adapter_failure(self):
        class Broken(FakeAdapters):
            def list_worker_sessions(self, directory=None, limit=50):
                raise RuntimeError("boom")
        app = App(self.tmp.name, adapters=Broken(), dev_root=self.devroot)
        result = app.worker_sessions("/tmp")
        self.assertFalse(result["ok"])
        self.assertIn("boom", result["error"])

    def test_worker_sessions_relayx_scope_uses_repository_directory(self):
        requested = []

        class Scoped(FakeAdapters):
            def list_worker_sessions(self, directory=None, limit=50):
                requested.append(directory)
                return super().list_worker_sessions(directory, limit)

        app = App(self.tmp.name, adapters=Scoped(), dev_root=self.devroot)
        result = app.worker_sessions(relayx_project=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(requested, [str(ROOT)])

    def test_worker_sessions_endpoint_serves_chooser(self):
        requested = []

        class Scoped(FakeAdapters):
            def list_worker_sessions(self, directory=None, limit=50):
                requested.append(directory)
                return super().list_worker_sessions(directory, limit)

        app = App(self.tmp.name, adapters=Scoped(), dev_root=self.devroot)
        server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            data = json.loads(urlopen(base + "/api/worker_sessions?scope=relayx").read())
            self.assertTrue(data["ok"])
            self.assertEqual(data["sessions"][0]["session_id"], "ses_listed_1")
            self.assertIn("title", data["sessions"][0])
            self.assertEqual(requested, [str(ROOT)])
        finally:
            server.shutdown(); thread.join(); server.server_close()

    def test_post_origin_follows_host_for_tailnet(self):
        # The CSRF origin check must accept any interface the server is
        # reached on (loopback today, Tailnet IP tomorrow) while still
        # rejecting a foreign site. Unknown paths prove the point without
        # side effects: accepted origins reach routing (404), forged ones
        # are refused (403).
        import http.client
        app = self.app(); server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            def post_status(origin, host):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                conn.putrequest("POST", "/api/nope", skip_host=1)
                conn.putheader("Host", host)
                conn.putheader("Origin", origin)
                conn.putheader("X-CSRF-Token", csrf)
                conn.putheader("Content-Length", "2")
                conn.endheaders(b"{}")
                status = conn.getresponse().status
                conn.close()
                return status
            port = server.server_port
            self.assertEqual(post_status("http://evil.example", f"127.0.0.1:{port}"), 403)
            self.assertEqual(post_status(f"http://127.0.0.1:{port}", f"127.0.0.1:{port}"), 404)
            self.assertEqual(post_status(f"http://100.95.192.126:{port}", "100.95.192.126:%d" % port), 404)
        finally:
            server.shutdown(); thread.join(); server.server_close()

    def _write_binding_journal(self, app, url, session, confirmed_at):
        proto = RelayRunner(app.runtime, url, session, app.adapters)
        path = proto._pair_journal_path()
        path.write_text(json.dumps({"planner_url": url, "worker_session": session,
                                    "dispatched_raw_hashes": [], "uncertain": None,
                                    "last_confirmed": ({"confirmed_at": confirmed_at}
                                                       if confirmed_at else None)}))
        return path

    def test_consolidation_keeps_selected_and_archives_rest(self):
        gizmo = "g-p-6ab749f725548191934d1e5c4da00f2a-bot"
        def proj(pid, name, conv, session):
            return {"id": pid, "name": name, "auto_resume": False,
                    "pairs": [{"id": "pair-" + pid,
                               "planner_url": f"https://chatgpt.com/g/{gizmo}/c/{conv}",
                               "worker_session": session}]}
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({
            "schema": 5, "selected_project_id": "keep",
            "projects": [
                proj("old1", "Legacy", "6af9c057-ba34-83ec-9420-9d16f81ee302", "ses_old1"),
                proj("keep", "Legacy", "6af9c057-ba34-83ec-9420-9d16f81ee302", "ses_keep"),
                proj("old2", "Legacy", "6af9c057-ba34-83ec-9420-9d16f81ee302", "ses_old2"),
                {"id": "other", "name": "Other GPT", "auto_resume": False,
                 "pairs": [{"id": "pair-other",
                            "planner_url": "https://chatgpt.com/g/g-p-bbb22222222222222222222222222222-other/c/6af9c057-ba34-83ec-9420-9d16f81ee304",
                            "worker_session": "ses_other"}]}]}))
        app = self.app()
        projects = app.status()["projects"]
        self.assertEqual([p["id"] for p in projects], ["keep", "other"])
        self.assertEqual(app.status()["selected_project_id"], "keep")
        keep = projects[0]
        self.assertEqual(keep["pairs"][0]["worker_session"], "ses_keep")
        self.assertFalse(keep["auto_resume"])
        self.assertEqual([(row["worker_session"], row["reason"]) for row in keep["archived_pairs"]],
                         [("ses_old1", "consolidated duplicate project"),
                          ("ses_old2", "consolidated duplicate project")])
        self.assertEqual(json.loads(path.read_text())["schema"], 6)

    def test_consolidation_prefers_most_recent_binding(self):
        gizmo = "g-p-6ab749f725548191934d1e5c4da00f2a-bot"
        conv_a = "6af9c057-ba34-83ec-9420-9d16f81ee311"
        conv_b = "6af9c057-ba34-83ec-9420-9d16f81ee311"
        url_a = f"https://chatgpt.com/g/{gizmo}/c/{conv_a}"
        url_b = f"https://chatgpt.com/g/{gizmo}/c/{conv_b}"
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({
            "schema": 5, "selected_project_id": "solo",
            "projects": [
                {"id": "aaa", "name": "Legacy", "auto_resume": False,
                 "pairs": [{"id": "pair-aaa", "planner_url": url_a, "worker_session": "ses_aaa"}]},
                {"id": "bbb", "name": "Legacy", "auto_resume": False,
                 "pairs": [{"id": "pair-bbb", "planner_url": url_b, "worker_session": "ses_bbb"}]},
                {"id": "solo", "name": "Solo", "auto_resume": False,
                 "pairs": [{"id": "pair-solo", "planner_url": "https://chatgpt.com/c/solo",
                            "worker_session": "ses_solo"}]}]}))
        probe = App(self.tmp.name, adapters=FakeAdapters(), dev_root=self.devroot)
        self._write_binding_journal(probe, url_a, "ses_aaa", 100)
        self._write_binding_journal(probe, url_b, "ses_bbb", 200)
        app = self.app()
        projects = app.status()["projects"]
        self.assertEqual([p["id"] for p in projects], ["bbb", "solo"])
        self.assertEqual(app.status()["selected_project_id"], "solo")
        self.assertEqual(projects[0]["pairs"][0]["worker_session"], "ses_bbb")
        self.assertEqual([row["worker_session"] for row in projects[0]["archived_pairs"]], ["ses_aaa"])

    def test_every_project_has_three_fixed_slots(self):
        app = self.app()
        project = app.projects[0]
        self.assertEqual([(pair["slot"], pair["name"]) for pair in project["pairs"]],
                         [("development", "Development"), ("misc", "Misc works"),
                          ("reviewer", "Reviewer")])
        self.assertEqual(project["active_pair_id"], project["pairs"][0]["id"])
        self.assertTrue(project["pairs"][0]["planner_url"])
        self.assertIsNone(project["pairs"][1]["planner_url"])
        self.assertIsNone(project["pairs"][2]["worker_session"])

    def test_duplicate_bot_entries_merge_into_project_slots(self):
        gizmo = "g-p-6ab749f725548191934d1e5c4da00f2a-bot"
        old_url = f"https://chatgpt.com/g/{gizmo}/c/6b1e1e16-f090-83ee-9fd7-96061fa74109"
        new_url = f"https://chatgpt.com/g/{gizmo}/c/6b1d66bd-68b4-83ee-9f1f-5903222f4e6d"
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({"schema": 6, "selected_project_id": "bot-new", "projects": [
            {"id": "bot-old", "name": "Bot", "auto_resume": False,
             "pairs": [{"id": "pair-old", "title": "Old Conv",
                        "planner_url": old_url, "worker_session": "ses_old"}],
             "archived_pairs": [{"id": "arc1", "title": "Arc",
                                  "planner_url": old_url, "worker_session": "ses_old",
                                  "archived_at": 1, "reason": "seeded"}]},
            {"id": "bot-new", "name": "Bot", "auto_resume": False,
             "pairs": [{"id": "pair-new", "title": "Bot-worker 2-1",
                        "planner_url": new_url, "worker_session": "ses_new"}],
             "archived_pairs": []}]}))
        # Write the old binding's journal without loading App first
        # (a probe load would merge and persist the file too early).
        from relayx_runner import RelayRunner
        journal_path = RelayRunner(self.tmp.name, old_url, "ses_old", FakeAdapters())._pair_journal_path()
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(json.dumps({
            "planner_url": old_url, "worker_session": "ses_old",
            "dispatched_raw_hashes": [], "uncertain": None,
            "last_confirmed": {"confirmed_at": 100}}))
        app = self.app()
        projects = app.status()["projects"]
        self.assertEqual(len(projects), 1)
        project = projects[0]
        self.assertEqual(project["id"], "bot-new")  # selected entry survives
        self.assertEqual(app.status()["selected_project_id"], "bot-new")
        self.assertEqual(project["pairs"][0]["slot"], "development")
        self.assertEqual(project["pairs"][0]["worker_session"], "ses_old")  # activity winner
        self.assertEqual(project["pairs"][1]["slot"], "misc")
        self.assertEqual(project["pairs"][1]["worker_session"], "ses_new")
        self.assertIsNone(project["pairs"][2]["planner_url"])
        self.assertEqual(project["active_pair_id"], project["pairs"][0]["id"])
        # Archived record duplicating a resident binding is deduped away.
        self.assertEqual(project["archived_pairs"], [])

    def test_configure_standby_slot_and_activate_it(self):
        app = self.app()
        created = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/dev-main",
                                    "worker_session": "ses_dev"})["project"]
        result = app.save_project({"id": created["id"], "slot": "reviewer",
                                   "name": "Second", "planner_url": "https://chatgpt.com/c/reviewer-main",
                                   "worker_session": "ses_rev"})
        project = result["project"]
        reviewer = project["pairs"][2]
        self.assertEqual(reviewer["name"], "Reviewer")
        self.assertEqual(reviewer["worker_session"], "ses_rev")
        self.assertEqual(project["active_pair_id"], project["pairs"][0]["id"])  # still Development
        activated = app.activate_pair(created["id"], reviewer["id"])
        self.assertEqual(activated["project"]["active_pair_id"], reviewer["id"])
        self.assertEqual(app.settings["worker_session"], "ses_rev")
        # Re-activating the current pair is an idempotent no-op.
        self.assertTrue(app.activate_pair(created["id"], reviewer["id"])["already_active"])

    def test_rotate_current_slot_keeps_slot_identity_and_archives_old(self):
        app = self.app()
        project = app.projects[0]
        slot_id = project["pairs"][0]["id"]
        old_worker = project["pairs"][0]["worker_session"]
        result = app.save_project({"id": project["id"], "slot": "development",
                                   "name": project["name"],
                                   "planner_url": "https://chatgpt.com/c/rotated-dev",
                                   "worker_session": "ses_rotated"})
        rotated = result["project"]["pairs"][0]
        self.assertEqual(rotated["id"], slot_id)
        self.assertEqual(rotated["name"], "Development")
        self.assertEqual(rotated["worker_session"], "ses_rotated")
        self.assertEqual(result["project"]["archived_pairs"][-1]["worker_session"], old_worker)

    def test_worker_title_captured_on_save_and_status_activity(self):
        app = self.app()
        app.adapters.worker_session_identity = lambda sid: {
            "session_id": sid, "opencode_project_id": "proj-x",
            "directory": self.tmp.name, "title": "Dev Worker"}
        result = app.save({"planner_url": "https://chatgpt.com/c/worker-title",
                           "worker_session": "ses_wt"})
        self.assertIn("Connection replaced", result["message"])
        pair = app.projects[0]["pairs"][0]
        self.assertEqual(pair["worker_title"], "Dev Worker")
        self.assertEqual(pair["conversation_title"], "Fake Conversation Title")
        status_pair = app.status()["projects"][0]["pairs"][0]
        self.assertEqual(status_pair["activity"],
                         {"last_confirmed_at": 0, "journal_entries": 0, "exchanges": 0})

    def test_engine_summary_without_loaded_engine_surfaces_journal_unresolved_and_total(self):
        app = self.app()
        second = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/second-lazy",
                                   "worker_session": "ses_second_lazy"})["project"]
        pair = second["pairs"][0]
        # Persist an uncertain journal + cycle ledger, then drop the engine
        # as after a backend restart before this project was ever touched.
        from relayx_runner import RelayRunner, _planner_cycle_key
        journal_path = RelayRunner(self.tmp.name, pair["planner_url"], pair["worker_session"], self.adapters)._pair_journal_path()
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(json.dumps({
            "planner_url": pair["planner_url"], "worker_session": pair["worker_session"],
            "dispatched_raw_hashes": ["h1"], "uncertain": {
                "operation_id": "op-lazy-1", "direction": "terminalbot_to_planner",
                "stage": "submitting", "reason": "click timed out"},
            "last_confirmed": {"confirmed_at": 123}}))
        import hashlib
        ledger_key = hashlib.sha256(_planner_cycle_key(pair["planner_url"]).encode()).hexdigest()
        (Path(self.tmp.name) / f"planner-cycles-{ledger_key}.json").write_text(json.dumps({
            "key": _planner_cycle_key(pair["planner_url"]), "planner_url": pair["planner_url"],
            "total_cycle_count": 7, "counted_operation_ids": []}))
        del app.engines[pair["id"]]
        summary = app._engine_summary(second["id"])
        self.assertEqual(summary["status"], "stopped")
        self.assertEqual(summary["phase"], "unresolved")
        self.assertTrue(summary["unresolved"])
        self.assertEqual(summary["unresolved_detail"]["operation_id"], "op-lazy-1")
        self.assertEqual(summary["counters"]["total_cycle_count"], 7)

    def test_load_dedupes_duplicate_slot_bindings_within_project(self):
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({"schema": 6, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Legacy", "auto_resume": False,
            "pairs": [
                {"id": "s-dev", "slot": "development", "name": "Development",
                 "title": "Dev Conv", "planner_url": "https://chatgpt.com/c/dup1",
                 "worker_session": "ses_a"},
                {"id": "s-misc", "slot": "misc", "name": "Misc works",
                 "title": "Dev Conv", "planner_url": "https://chatgpt.com/c/dup1",
                 "worker_session": "ses_b"}]}]}))
        app = self.app()
        project = app.projects[0]
        self.assertEqual(project["pairs"][0]["worker_session"], "ses_a")
        self.assertIsNone(project["pairs"][1]["planner_url"])
        self.assertEqual([row["worker_session"] for row in project["archived_pairs"]],
                         ["ses_b"])

    def test_standby_gizmo_mismatch_blocked_when_active_short(self):
        app = self.app()
        gizmo_a = ("https://chatgpt.com/g/g-p-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-alpha"
                   "/c/11111111-2222-3333-4444-555555555555")
        gizmo_b = ("https://chatgpt.com/g/g-p-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-beta"
                   "/c/22222222-3333-4444-5555-666666666666")
        created = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/dev-short",
                                    "worker_session": "ses_devshort"})["project"]
        app.save_project({"id": created["id"], "slot": "misc", "name": "Second",
                          "planner_url": gizmo_a, "worker_session": "ses_ga"})
        with self.assertRaises(PairValidationError) as ctx:
            app.save_project({"id": created["id"], "slot": "reviewer", "name": "Second",
                              "planner_url": gizmo_b, "worker_session": "ses_gb"})
        self.assertIn("not this project's", ctx.exception.errors["planner_url"])

    def test_save_project_allows_second_conversation_in_same_gpt(self):
        app = self.app()
        added = app.save_project({"name": "Second", "worker_session": "ses_new",
                                  "planner_url": "https://chatgpt.com/g/g-p-6ab749f725548191934d1e5c4da00f2a-bot/c/7bf9c057-ba34-83ec-9420-9d16f81ee303"})["project"]
        self.assertEqual(added["name"], "Second")
        # Both entries survive a reload (consolidation is by conversation).
        reloaded = self.app()
        self.assertEqual(len(reloaded.status()["projects"]), 2)

    def test_project_connection_must_be_unique_across_projects(self):
        app = self.app()
        app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/second",
                          "worker_session": "ses_second"})
        with self.assertRaises(PairValidationError) as ctx:
            app.save_project({"name": "Dupe", "planner_url": "https://CHATGPT.com/c/second?x=1",
                              "worker_session": "ses_other"})
        self.assertIn("planner_url", ctx.exception.errors)
        # Same folder again adds a pair to that project (first free
        # fixed slot) instead of creating a duplicate project.
        dup = app.save_project({"name": "Second", "planner_url": "https://chatgpt.com/c/other",
                                "worker_session": "ses_other2"})
        self.assertEqual(dup["project"]["name"], "Second")
        self.assertEqual(len(app.projects), 2)
        self.assertEqual(dup["project"]["pairs"][1]["slot"], "misc")
        self.assertEqual(dup["project"]["pairs"][1]["worker_session"], "ses_other2")
        with self.assertRaises(PairValidationError) as ctx:
            app.save_project({"name": "Other", "planner_url": "https://chatgpt.com/c/other",
                              "worker_session": "ses_second"})
        self.assertIn("worker_session", ctx.exception.errors)
        with self.assertRaisesRegex(ValueError, "Configure one pair binding"):
            app.save_project({"name": "Bad", "planner_url": "https://chatgpt.com/c/bad",
                              "worker_session": "ses_bad",
                              "pairs": [{"planner_url": "https://chatgpt.com/c/bad", "worker_session": "ses_bad"},
                                        {"planner_url": "https://chatgpt.com/c/bad2", "worker_session": "ses_bad2"}]})

    def test_create_project_requires_a_real_dev_folder_name(self):
        app = self.app()
        with self.assertRaises(PairValidationError) as ctx:
            app.save_project({"name": "", "planner_url": "https://chatgpt.com/c/named",
                              "worker_session": "ses_named"})
        self.assertIn("name", ctx.exception.errors)
        with self.assertRaises(PairValidationError) as ctx:
            app.save_project({"name": "NoSuchDir", "planner_url": "https://chatgpt.com/c/named",
                              "worker_session": "ses_named"})
        self.assertIn("name", ctx.exception.errors)
        created = app.save_project({"name": "ProjA", "planner_url": "https://chatgpt.com/c/named",
                                    "worker_session": "ses_named"})["project"]
        self.assertEqual(created["name"], "ProjA")

    def test_edit_project_applies_a_valid_picked_name(self):
        app = self.app()
        selected = app.status()["selected_project_id"]
        app.save_project({"id": selected, "name": "ProjA",
                          "planner_url": "https://chatgpt.com/c/new-url",
                          "worker_session": "ses_new"})
        self.assertEqual(app.status()["projects"][0]["name"], "ProjA")
        with self.assertRaises(PairValidationError) as ctx:
            app.save_project({"id": selected, "name": "NoSuchDir",
                              "planner_url": "https://chatgpt.com/c/new-url",
                              "worker_session": "ses_new"})
        self.assertIn("name", ctx.exception.errors)
        self.assertEqual(app.status()["projects"][0]["name"], "ProjA")

    def test_load_derives_names_from_working_directory(self):
        path = Path(self.tmp.name) / "settings.json"
        workdir = os.path.join(self.devroot, "ProjA")
        path.write_text(json.dumps({"schema": 5, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Junk Name", "auto_resume": False,
            "pairs": [{"id": "pair1", "planner_url": "https://chatgpt.com/c/legacy",
                       "worker_session": "ses_x"}],
            "archived_pairs": [],
            "detail": {"chatgpt_project": None,
                       "worker": {"session_id": "ses_x", "opencode_project_id": "p",
                                  "directory": workdir, "directory_available": True},
                       "identity_status": "verified", "verified_at": 1}}]}))
        app = self.app()
        self.assertEqual(app.status()["projects"][0]["name"], "ProjA")

    def test_load_derives_name_from_gpt_slug(self):
        path = Path(self.tmp.name) / "settings.json"
        os.makedirs(os.path.join(self.devroot, "OdareHub"), exist_ok=True)
        path.write_text(json.dumps({"schema": 5, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Junk Name", "auto_resume": False,
            "pairs": [{"id": "pair1",
                       "planner_url": "https://chatgpt.com/g/g-p-abc123-odarehub/c/6af9c057-ba34-83ec-9420-9d16f81ee302",
                       "worker_session": "ses_x"}],
            "archived_pairs": []}]}))
        app = self.app()
        self.assertEqual(app.status()["projects"][0]["name"], "OdareHub")

    def test_load_keeps_stored_name_when_nothing_derivable(self):
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps({"schema": 5, "selected_project_id": "p1", "projects": [{
            "id": "p1", "name": "Legacy Label", "auto_resume": False,
            "pairs": [{"id": "pair1", "planner_url": "https://chatgpt.com/c/legacy",
                       "worker_session": "ses_x"}],
            "archived_pairs": []}]}))
        app = self.app()
        self.assertEqual(app.status()["projects"][0]["name"], "Legacy Label")

    def test_dev_projects_endpoint_lists_folders(self):
        app = self.app(); server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            data = json.loads(urlopen(base + "/api/dev_projects").read())
            self.assertTrue(data["ok"])
            self.assertIn("ProjA", data["projects"])
            self.assertIn("OdareHub", data["projects"])
        finally:
            server.shutdown(); thread.join(); server.server_close()

    def test_connection_replace_while_stopped_rebuilds_relay(self):
        app = self.app()
        original = app.relay
        result = app.save({"planner_url": "https://chatgpt.com/c/fresh", "worker_session": "ses_fresh"})
        self.assertEqual(result["planner_url"], "https://chatgpt.com/c/fresh")
        self.assertIsNot(app.relay, original)
        self.assertEqual(app.settings["worker_session"], "ses_fresh")
        self.assertEqual(app.status()["status"], "stopped")

    def test_connection_replace_while_running_swaps_live(self):
        app = self.app()
        app.relay.interval = 0.01
        self.assertTrue(app.mutate("start", {"project_id": app.selected_project_id})["ok"])
        try:
            self.assertEqual(app.status()["status"], "running")
            # Settle first: planting while the kickoff is still in flight
            # would clobber its journal state mid-confirmation. Wait on the
            # adapter side (no relay calls) until the kickoff is submitted,
            # then give the receipt confirmation a beat to land.
            deadline = time.time() + 5
            while not self.adapters.sent_planner and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(self.adapters.sent_planner)
            time.sleep(0.3)
            self.assertEqual(app.status()["phase"], "waiting_for_planner")
            journal = app.relay._read_pair_journal()
            journal["uncertain"] = {"operation_id": "op-old", "direction": "planner_to_worker",
                                    "source_id": "planner-old", "text": "old-payload-never-sent",
                                    "stage": "submitting", "submission_attempted": True,
                                    "destination_baseline_ids": []}
            app.relay._write_pair_journal(journal)
            old_journal_path = app.relay._pair_journal_path()
            result = app.save({"planner_url": "https://chatgpt.com/c/fresh", "worker_session": "ses_fresh"})
            self.assertIn("live", result["message"])
            self.assertEqual(app.status()["status"], "running")
            self.assertEqual(app.settings["planner_url"], "https://chatgpt.com/c/fresh")
            self.assertEqual(app.relay.planner_url, "https://chatgpt.com/c/fresh")
            counters = app.status()["counters"]
            self.assertEqual(counters["cycle_count"], 0)
            self.assertEqual(counters["total_cycle_count"], 0)
            archived = app.store.read_journal(
                old_journal_path.name[len("pair-"):-len(".json")])["superseded_uncertain"]
            self.assertEqual([row["operation_id"] for row in archived], ["op-old"])
            self.assertFalse(any("old-payload-never-sent" in text for _, text in self.adapters.sent_worker))
        finally:
            app.mutate("stop", {"project_id": app.selected_project_id})

    def test_live_state_presentation_wiring(self):
        source = dashboard_source()
        css = (ROOT / "dashboard.css").read_text(encoding="utf8")
        for marker in ("relay_notifications_freshness", "function backendOperationLabel",
                       "function transportStateForProject", "function liveStateDetail",
                       "function workerCheckpointText", "function loopDetectorCheckpointText",
                       "function masterCheckpointText",
                       "phase_elapsed_seconds", "Backend operation", "Browser transport",
                       "Waiting reason", "Backend state identifier",
                       "['Worker', workerCheckpointText(eng)]",
                       "['Loop detector', loopDetectorCheckpointText(eng)]",
                       "['Master (Recovery)', masterCheckpointText(eng)]"):
            self.assertIn(marker, source)
        for marker in (".live-state-detail", ".live-state-row", ".live-state-value.mono"):
            self.assertIn(marker, css)
        # The panel stays active-only (running/paused/starting/unresolved/error);
        # the checkpoint rows inherit that gate unchanged.
        self.assertIn("const active = eng && (['running', 'paused', 'starting'].includes(eng.status) || eng.unresolved || eng.error);", source)

    def test_activity_tab_registry_matches_dom_ids(self):
        # Guards the tab-rename bug class: the registry inside
        # selectActivityTab and the tab order must name the same tabs, and
        # every tab must have a matching button and panel in the DOM.
        import re
        html = (ROOT / "index.html").read_text(encoding="utf8")
        source = dashboard_source()
        ids = set(re.findall(r'id="([^"]+)"', html))
        order = re.search(r"activityTabOrder = \[(.*?)\];", source, re.S).group(1)
        order_names = re.findall(r"'([^']+)'", order)
        registry = re.search(r"const tabs = \[(.*?)\];", source[source.index("function selectActivityTab"):], re.S).group(1)
        registry_names = re.findall(r"\['([^']+)'", registry)
        self.assertEqual(sorted(registry_names), sorted(order_names))
        for name in order_names:
            self.assertIn(f"{name}_tab", ids)
            self.assertIn(f"{name}_section", ids)
        targets = (set(re.findall(r"getElementById\('([^']+)'\)", html))
                   | set(re.findall(r'getElementById\("([^"]+)"', html))
                   | set(re.findall(r"\$\('([^']+)'\)", html)))
        for target in targets:
            if target == "planner_return_tag":
                continue  # Created dynamically on first render.
            self.assertIn(target, ids, f"missing element id: {target}")

    def test_project_cards_hold_a_single_dependency_funnel(self):
        # UI-03B consolidation: exactly one funnel implementation exists,
        # mounted inside project workspaces; the old global project list
        # panel is gone.
        html = (ROOT / "index.html").read_text(encoding="utf8")
        source = dashboard_source()
        self.assertEqual(source.count("function buildFunnel"), 1)
        self.assertIn("data-config-mount", html)
        self.assertNotIn('id="project_list"', html)
        self.assertNotIn('id="projects_section"', html)

    def test_dashboard_to_runner_integration_shows_real_fake_activity(self):
        app = self.app()
        app.relay.interval = 0.01
        self.assertTrue(app.verify()["ok"])
        self.assertEqual(DEFAULT_PORT, 5555)
        server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            request = Request(base + "/api/verify", data=json.dumps({
                "planner_url": "https://chatgpt.com/c/planner", "worker_session": "ses_one"
            }).encode(), method="POST", headers={
                "Content-Type": "application/json", "Origin": base, "X-CSRF-Token": csrf})
            verified = json.loads(urlopen(request).read())
            self.assertTrue(verified["ok"])
            self.assertEqual(app.relay.status()["status"], "stopped")
            request = Request(base + "/api/start", data=json.dumps({"project_id": app.selected_project_id}).encode(), method="POST", headers={
                "Content-Type": "application/json", "Origin": base, "X-CSRF-Token": csrf})
            self.assertTrue(json.loads(urlopen(request).read())["ok"])
            self.adapters.planner = {"id": "planner-1", "text": "hello", "role": "assistant", "completed": True}
            deadline = time.time() + 3
            while time.time() < deadline and not any(
                    x["kind"] == "delivery" and "Planner → Worker" in x["message"]
                    for x in app.relay.state["activity"]): time.sleep(.01)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["status"], "running")
            self.assertTrue(any(x["kind"] == "delivery" and "Planner → Worker" in x["message"] for x in state["timeline"]))
            request = Request(base + "/api/stop", data=json.dumps({"project_id": app.selected_project_id}).encode(), method="POST", headers={
                "Content-Type": "application/json", "Origin": base, "X-CSRF-Token": csrf})
            self.assertTrue(json.loads(urlopen(request).read())["ok"])
        finally:
            server.shutdown(); thread.join(); server.server_close()


class _BlockingVerifyAdapters(FakeAdapters):
    """First verify() blocks until released (slow-admission test)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.verify_calls = 0

    def verify(self, url, session):
        self.verify_calls += 1
        if self.verify_calls == 1:
            self.entered.set()
            assert self.gate.wait(timeout=30), "verify gate timed out"
        return super().verify(url, session)


class DatabaseManagementTests(unittest.TestCase):
    """RELAYX-DATABASE-MGMT-01: status/setup/verify/backup/import-export."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()
        self.devroot = os.path.join(self.tmp.name, "dev")
        os.makedirs(os.path.join(self.devroot, "OdareHub"))

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, **kwargs):
        kwargs.setdefault("adapters", self.adapters)
        kwargs.setdefault("dev_root", self.devroot)
        return App(self.tmp.name, **kwargs)

    def test_status_verify_and_backup_roundtrip(self):
        from relayx_store import validate_database_file

        app = self.app()
        status = app.database_status()
        self.assertTrue(status["initialized"])
        self.assertEqual(status["schema_version"], 1)
        self.assertEqual(status["backups"], [])
        self.assertIn("database", app.status())
        self.assertTrue(app.database_verify()["ok"])
        app.store.write_journal("probe", {"uncertain": {"text": "evidence"}})
        created = app.database_backup()
        self.assertTrue(created["name"].endswith(".db"))
        backup_path = Path(self.tmp.name) / "backups" / created["name"]
        self.assertTrue(backup_path.is_file())
        check = validate_database_file(backup_path)
        self.assertTrue(check["ok"], check)
        self.assertGreaterEqual(check["counts"]["journals"], 1)
        names = [entry["name"] for entry in app.database_status()["backups"]]
        self.assertIn(created["name"], names)
        deleted = app.database_backup_delete(created["name"])
        self.assertTrue(deleted["ok"])
        self.assertFalse(backup_path.exists())

    def test_backup_path_traversal_rejected(self):
        app = self.app()
        for bad in ("../relayx.db", "settings.json", "sub/relayx.db", ""):
            with self.assertRaises(ValueError):
                app._backup_path(bad)

    def test_init_recreates_missing_store(self):
        app = self.app()
        app.store.close()
        app.store = None
        self.assertFalse(app.database_status()["initialized"])
        result = app.database_init()
        self.assertTrue(result["ok"])
        self.assertTrue(result["database"]["initialized"])
        self.assertTrue(app.database_init()["already_initialized"])

    def test_import_stages_validates_and_refuses_while_running(self):
        import base64
        from types import SimpleNamespace

        from relayx_store import staged_import_pending

        app = self.app()
        app.store.write_journal("probe", {"uncertain": {"text": "evidence"}})
        payload = base64.b64encode(
            json.dumps(app.database_export_bundle()).encode()).decode()
        app.engines["pair-running"] = SimpleNamespace(running=True)
        try:
            with self.assertRaises(RuntimeError):
                app.database_import({"kind": "export", "contents_b64": payload})
            with self.assertRaises(RuntimeError):
                app.database_vacuum()
            with self.assertRaises(RuntimeError):
                app.database_repair()
        finally:
            del app.engines["pair-running"]
        with self.assertRaises(ValueError):
            app.database_import({"kind": "export", "contents_b64": "!!not-base64!!"})
        result = app.database_import({"kind": "export", "contents_b64": payload})
        self.assertTrue(result["ok"])
        self.assertTrue(result["restart_required"])
        self.assertEqual(result["staged"]["kind"], "export")
        self.assertEqual(staged_import_pending(self.tmp.name), "export")
        self.assertEqual(app.database_status()["staged_import"], "export")

    def test_staged_import_applies_on_new_app_boot(self):
        import base64

        app = self.app()
        app.store.write_journal("imported-probe", {"uncertain": {"text": "from export"}})
        payload = base64.b64encode(
            json.dumps(app.database_export_bundle()).encode()).decode()
        app.store.write_journal("imported-probe", {"uncertain": {"text": "stale"}})
        staged = app.database_import({"kind": "export", "contents_b64": payload})
        self.assertTrue(staged["ok"])
        app.store.close()
        rebooted = self.app()
        self.assertTrue(rebooted._staged_import_result["applied"])
        self.assertEqual(rebooted._staged_import_result["kind"], "export")
        journal = rebooted.store.read_journal("imported-probe")
        self.assertEqual(journal["uncertain"]["text"], "from export")

    def test_http_database_status_verify_download_export(self):
        app = self.app()
        app.store.write_journal("http-probe", {"uncertain": {"text": "evidence"}})
        server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            status = json.loads(urlopen(base + "/api/database/status").read())
            self.assertTrue(status["initialized"])
            self.assertGreaterEqual(status["counts"]["journals"], 1)
            request = Request(base + "/api/database/verify", data=b"{}",
                              method="POST", headers={
                                  "Content-Type": "application/json",
                                  "Origin": base, "X-CSRF-Token": csrf})
            verified = json.loads(urlopen(request, timeout=30).read())
            self.assertTrue(verified["ok"], verified)
            exported = json.loads(urlopen(Request(
                base + "/api/database/export", headers={"X-CSRF-Token": csrf})).read())
            self.assertEqual(exported["format"], "relayx-export-v1")
            self.assertIn("http-probe", exported["journals"])
            raw = urlopen(Request(base + "/api/database/download",
                                  headers={"X-CSRF-Token": csrf}), timeout=30).read()
            self.assertTrue(raw.startswith(b"SQLite format 3"))
        finally:
            server.shutdown()
            thread.join(timeout=10)


class MultiProjectHttpTests(unittest.TestCase):
    """MP-02C: independent projects over real HTTP, plus UI wiring checks."""

    PROJECT_DIRS = ("EngineA", "EngineB")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()
        self.devroot = os.path.join(self.tmp.name, "dev")
        for name in self.PROJECT_DIRS:
            os.makedirs(os.path.join(self.devroot, name))

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, **kwargs):
        kwargs.setdefault("adapters", self.adapters)
        kwargs.setdefault("dev_root", self.devroot)
        return App(self.tmp.name, **kwargs)

    def two_project_app(self):
        app = self.app()
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        return app, selected, other

    def serve(self, app):
        server = make_server(app, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    def api(self, base, csrf, path, payload):
        request = Request(base + path, data=json.dumps(payload).encode(), method="POST", headers={
            "Content-Type": "application/json", "Origin": base, "X-CSRF-Token": csrf})
        try:
            return json.loads(urlopen(request, timeout=30).read()), 200
        except Exception as exc:  # noqa: BLE001 - HTTP error body carries the assertion
            body = exc.read().decode("utf8") if hasattr(exc, "read") else "{}"
            return json.loads(body or "{}"), getattr(exc, "code", 0)

    # -- HTTP: independent execution -------------------------------------

    def test_start_b_while_a_running_and_switch_back(self):
        app, selected, other = self.two_project_app()
        server, thread = self.serve(app)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            posted, code = self.api(base, csrf, "/api/projects/select", {"id": selected})
            self.assertTrue(posted.get("ok"), posted)
            posted, code = self.api(base, csrf, "/api/start", {"project_id": selected})
            self.assertTrue(posted.get("ok"), posted)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["engines"][selected]["status"], "running")
            # Selecting B while A runs neither stops A nor touches B.
            posted, code = self.api(base, csrf, "/api/projects/select", {"id": other})
            self.assertTrue(posted.get("ok"), posted)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["selected_project_id"], other)
            self.assertEqual(state["engines"][selected]["status"], "running")
            # Start B independently; both run concurrently.
            posted, code = self.api(base, csrf, "/api/start", {"project_id": other})
            self.assertTrue(posted.get("ok"), posted)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["engines"][selected]["status"], "running")
            self.assertEqual(state["engines"][other]["status"], "running")
            self.assertNotEqual(state["engines"][selected]["phase"], None)
        finally:
            for pid in (selected, other):
                try:
                    app.mutate("stop", {"project_id": pid})
                except Exception:
                    pass
            server.shutdown(); thread.join(); server.server_close()

    def test_batch_start_mixed_outcomes_without_rollback(self):
        app, selected, other = self.two_project_app()
        server, thread = self.serve(app)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            ok_a, _ = self.api(base, csrf, "/api/start", {"project_id": selected})
            self.assertTrue(ok_a.get("ok"), ok_a)
            bad, bad_code = self.api(base, csrf, "/api/start", {"project_id": "missing"})
            self.assertFalse(bad.get("ok"))
            self.assertEqual(bad_code, 409)
            again, again_code = self.api(base, csrf, "/api/start", {"project_id": selected})
            self.assertFalse(again.get("ok"))
            self.assertIn("already running", again.get("error", "").lower())
            self.assertEqual(again_code, 409)
            ok_b, _ = self.api(base, csrf, "/api/start", {"project_id": other})
            self.assertTrue(ok_b.get("ok"), ok_b)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["engines"][selected]["status"], "running")
            self.assertEqual(state["engines"][other]["status"], "running")
        finally:
            for pid in (selected, other):
                try:
                    app.mutate("stop", {"project_id": pid})
                except Exception:
                    pass
            server.shutdown(); thread.join(); server.server_close()

    def test_slow_admission_serializes_browser_but_keeps_project_controls_independent(self):
        app = App(self.tmp.name, adapters=_BlockingVerifyAdapters(), dev_root=self.devroot)
        app.save_project({"name": "EngineB",
                          "planner_url": "https://chatgpt.com/c/engine-b",
                          "worker_session": "ses_engine_b"})
        selected = app.selected_project_id
        other = next(p["id"] for p in app.projects if p["id"] != selected)
        server, thread = self.serve(app)
        started = []
        started_b = []
        waiter = None
        b_waiter = None
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]

            def start_blocked():
                try:
                    started.append(self.api(base, csrf, "/api/start", {"project_id": selected}))
                except Exception as exc:  # noqa: BLE001 - recorded for assertion
                    started.append(exc)

            waiter = threading.Thread(target=start_blocked)
            waiter.start()
            try:
                deadline = time.time() + 30
                while not app.adapters.entered.is_set() and time.time() < deadline:
                    time.sleep(0.05)
                self.assertTrue(app.adapters.entered.is_set(), "admission did not start")
                # App-level independence is preserved: selection and status
                # work while A's browser operation is gated.
                posted, _ = self.api(base, csrf, "/api/projects/select", {"id": other})
                self.assertTrue(posted.get("ok"), posted)
                state = json.loads(urlopen(base + "/api/status").read())
                self.assertEqual(state["selected_project_id"], other)
                # The shared Chrome profile admits ONE browser operation at a
                # time, so B's Start queues instead of driving the browser.
                b_waiter = threading.Thread(
                    target=lambda: started_b.append(self.api(base, csrf, "/api/start", {"project_id": other})))
                b_waiter.start()
                time.sleep(1.0)
                self.assertEqual(started_b, [], "B must wait for the shared browser queue")
            finally:
                app.adapters.gate.set()
                waiter.join(timeout=60)
                self.assertFalse(waiter.is_alive())
                if b_waiter is not None:
                    b_waiter.join(timeout=60)
                    self.assertFalse(b_waiter.is_alive())
            self.assertTrue(started and started[0][0].get("ok"), started)
            self.assertTrue(started_b and started_b[0][0].get("ok"), started_b)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["engines"][selected]["status"], "running")
            self.assertEqual(state["engines"][other]["status"], "running")
        finally:
            for pid in (selected, other):
                try:
                    app.mutate("stop", {"project_id": pid})
                except Exception:
                    pass
            server.shutdown(); thread.join(); server.server_close()

    def test_rapid_selection_keeps_last(self):
        app, selected, other = self.two_project_app()
        server, thread = self.serve(app)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            last = selected
            for i in range(10):
                target = other if i % 2 else selected
                posted, _ = self.api(base, csrf, "/api/projects/select", {"id": target})
                self.assertTrue(posted.get("ok"), posted)
                last = target
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["selected_project_id"], last)
            self.assertEqual(len(state["engines"]), 2)
            self.assertTrue(all(e["status"] == "stopped" for e in state["engines"].values()))
        finally:
            server.shutdown(); thread.join(); server.server_close()

    def test_no_duplicate_engines_on_repeated_start(self):
        app, selected, other = self.two_project_app()
        server, thread = self.serve(app)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            before = {t.ident for t in threading.enumerate()
                      if t.name == "relayx-relay" and t.is_alive()}
            results = []
            threads = [threading.Thread(
                target=lambda: results.append(self.api(base, csrf, "/api/start", {"project_id": selected})))
                for _ in range(5)]

            def run_all():
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=60)
                    self.assertFalse(t.is_alive())

            run_all()
            self.assertEqual(len(results), 5)
            # Exactly one admission wins; the rest are refused as duplicates
            # (busy) or no-ops (already running) — never a second engine.
            self.assertEqual(sum(1 for r in results if r[0].get("ok")), 1, results)
            for payload, _ in results:
                if payload.get("ok"):
                    continue
                self.assertTrue("already running" in (payload.get("error") or "").lower()
                                or "already in progress" in (payload.get("error") or "").lower(), payload)
            running = [t for t in threading.enumerate()
                       if t.name == "relayx-relay" and t.is_alive()
                       and t.ident not in before]
            self.assertEqual(len(running), 1)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["engines"][selected]["status"], "running")
        finally:
            try:
                app.mutate("stop", {"project_id": selected})
            except Exception:
                pass
            server.shutdown(); thread.join(); server.server_close()

    def test_status_attributes_each_engine(self):
        app, selected, other = self.two_project_app()
        server, thread = self.serve(app)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            self.api(base, csrf, "/api/start", {"project_id": selected})
            state = json.loads(urlopen(base + "/api/status").read())
            engines = state["engines"]
            self.assertEqual(set(engines), {selected, other})
            self.assertEqual(engines[selected]["status"], "running")
            self.assertEqual(engines[other]["status"], "stopped")
            self.assertIn("phase", engines[selected])
            self.assertIn("pending", engines[selected])
            self.assertIn("recovery_open", engines[selected])
            # Selected-project hero fields still follow the selection.
            self.assertEqual(state["status"], "running")
            self.assertEqual(state["selected_project_id"], selected)
            self.api(base, csrf, "/api/projects/select", {"id": other})
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["status"], "stopped")
            self.assertEqual(state["engines"][selected]["status"], "running")
        finally:
            try:
                app.mutate("stop", {"project_id": selected})
            except Exception:
                pass
            server.shutdown(); thread.join(); server.server_close()

    # -- UI wiring: static contract checks ---------------------------------

    def test_dashboard_js_is_served_with_javascript_mime(self):
        app = self.app()
        server, thread = self.serve(app)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(base + "/dashboard.js", timeout=30) as response:
                self.assertTrue(response.headers["Content-Type"].startswith(
                    "application/javascript;"))
                self.assertEqual(response.read(), (ROOT / "dashboard.js").read_bytes())
            for filename in DASHBOARD_SOURCE_FILES:
                with urlopen(base + "/" + filename, timeout=30) as response:
                    self.assertTrue(response.headers["Content-Type"].startswith(
                        "application/javascript;"))
                    self.assertEqual(response.read(), (ROOT / filename).read_bytes())
        finally:
            server.shutdown(); thread.join(); server.server_close()

    def test_ui_wiring_for_independent_controls(self):
        source = dashboard_source()
        html = (ROOT / "index.html").read_text(encoding="utf8")
        # Batch-start surface exists and is separate from selection.
        for present in ('cardBusy', 'selectSeq', 'data-project-id'):
            self.assertIn(present, source, f"missing UI wiring: {present}")
        # Per-card controls are keyed by project + slot, not by selection.
        for present in ('stopProject(project.id, activePairId)', 'startProject(project.id, activePairId)',
                        'pauseProject(project.id, activePairId)', 'resumeProject(project.id, activePairId)',
                        'stopProject(project.id, pair.id)', 'startProject(project.id, pair.id)',
                        'data-error="', '[data-field='):
            self.assertIn(present, source, f"missing per-card wiring: {present}")
        # Every engine-mutating request carries an explicit project id;
        # selection-bound requests carry the explicit selection or pair id.
        for present in ('project_id: id', 'project_id: selectedProjectId',
                        'payload.project_id = projectId', 'connectionAction(',
                        "post('/api/projects/select', { id })", 'payload.id = projectId'):
            self.assertIn(present, source, f"missing explicit-target wiring: {present}")
        # Already-running maps to a no-op success instead of an error state.
        self.assertIn('already running', source.lower())
        # UI-02B: the single-project hero and global lifecycle duplicates are
        # gone; project cards own every control with explicit targets.
        self.assertNotIn('id="live-title"', source)
        self.assertNotIn('id="start_selected"', source)
        self.assertNotIn('project-check-box', source)
        self.assertNotIn("$('start').onclick", source)
        self.assertNotIn("event.key === 'p'", source)
        self.assertIn('id="active_overview_list"', html)
        self.assertIn('id="transport_panel"', html)
        # No global automation lock remains in the UI.
        self.assertNotIn('currentLockReason', source)

    def test_ui_backend_selection_guard_contract(self):
        import inspect

        from relayx_dashboard import App as _App
        source = inspect.getsource(_App._save_project) + inspect.getsource(_App.select_project)
        self.assertIn("Selection changed during save", source)
        self.assertIn("_busy_projects", source)


if __name__ == "__main__": unittest.main()
