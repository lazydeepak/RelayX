import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from dashboard import App, make_server, validate_settings


class FakeAdapters:
    def __init__(self, session="ses_one"):
        self.session = session
        self.planner = {"id": "planner-old", "text": "historical", "role": "assistant", "completed": True}
        self.worker = {"id": "worker-old", "text": "old reply", "role": "assistant", "completed": True}
        self.sent_worker = []
        self.sent_planner = []
        self.ambiguous_worker = False
        self.auto_ack = True
        self.n = 0

    def verify(self, url, session):
        return {"ok": True, "planner_conversation_id": url.rsplit("/", 1)[-1],
                "worker_session": session, "worker_project": "/synthetic/project"}

    def planner_latest(self, url): return dict(self.planner)
    def worker_latest(self, session): return dict(self.worker)

    def deliver_worker(self, session, text):
        self.sent_worker.append((session, text))
        if self.ambiguous_worker:
            raise RuntimeError("synthetic timeout after submit boundary")
        self.n += 1
        self.worker = {"id": f"worker-reply-{self.n}", "text": f"reply:{text}",
                       "role": "assistant", "completed": True}
        return {"confirmed": True, "destination_message_id": f"worker-user-{self.n}"}

    def deliver_planner(self, url, text):
        self.sent_planner.append((url, text))
        self.n += 1
        if self.auto_ack and self.n == 2:
            self.planner = {"id": "planner-ack", "text": "Acknowledged", "role": "assistant", "completed": True}
        return {"confirmed": True, "destination_message_id": f"planner-user-{self.n}"}


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()

    def tearDown(self): self.tmp.cleanup()

    def app(self): return App(self.tmp.name, adapters=self.adapters)

    def test_settings_and_identity_validation(self):
        app = self.app()
        self.assertEqual(app.settings["worker_session"], "ses_e68a35de3ffep9JYScN5236MsG")
        self.assertEqual(app.save({"planner_url": "https://chatgpt.com/c/test", "worker_session": "ses_switch"}),
                         {"planner_url": "https://chatgpt.com/c/test", "worker_session": "ses_switch"})
        self.assertEqual(app.relay.worker_session, "ses_switch")
        self.assertEqual(validate_settings(app.settings)["worker_session"], "ses_switch")
        with self.assertRaises(ValueError): validate_settings({"planner_url": "nope", "worker_session": "x"})

    def test_verify_and_start_gate_are_current_connection_scoped(self):
        app = self.app()
        checked = app.verify()
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["worker_session"], app.settings["worker_session"])
        app.save({"planner_url": "https://chatgpt.com/c/new", "worker_session": "ses_new"})
        with self.assertRaisesRegex(ValueError, "Verify"):
            app.mutate("start")

    def test_dashboard_to_runner_integration_shows_real_fake_activity(self):
        app = self.app()
        self.assertTrue(app.verify()["ok"])
        server = make_server(app)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            csrf = json.loads(urlopen(base + "/api/csrf").read())["csrf"]
            request = Request(base + "/api/start", data=b"{}", method="POST", headers={
                "Content-Type": "application/json", "Origin": base, "X-CSRF-Token": csrf})
            self.assertTrue(json.loads(urlopen(request).read())["ok"])
            self.adapters.planner = {"id": "planner-1", "text": "hello", "role": "assistant", "completed": True}
            deadline = time.time() + 3
            while time.time() < deadline and not self.adapters.sent_planner: time.sleep(.01)
            state = json.loads(urlopen(base + "/api/status").read())
            self.assertEqual(state["status"], "running")
            self.assertTrue(any(x["kind"] == "delivery" and "Planner → Worker" in x["message"] for x in state["timeline"]))
            request = Request(base + "/api/stop", data=b"{}", method="POST", headers={
                "Content-Type": "application/json", "Origin": base, "X-CSRF-Token": csrf})
            self.assertTrue(json.loads(urlopen(request).read())["ok"])
        finally:
            server.shutdown(); thread.join(); server.server_close()


if __name__ == "__main__": unittest.main()
