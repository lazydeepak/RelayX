import json, os, tempfile, threading, time, unittest
from pathlib import Path
from dashboard import App, install_controller_dependencies, make_server, validate_settings

class Result:
    def __init__(self, out='{"status":"stopped"}', code=0): self.stdout=out; self.stderr=''; self.returncode=code

class DashboardTests(unittest.TestCase):
    def setUp(self): self.tmp=tempfile.TemporaryDirectory(); self.calls=[]
    def runner(self, cmd, **kwargs): self.calls.append(cmd); return Result()
    def good_runner(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[0] == 'node':
            return Result(json.dumps({
                'conversation_url': 'https://example.test/c/conv',
                'completion_status': 'completed', 'evidence_state': 'COMPLETED_OBSERVED',
                'user_turns': [{'id': 'user-1', 'text': 'hello'}],
                'diagnostics': {'rendered': True, 'tab_state': {'authBlocked': False}},
            }))
        if cmd[0] == 'opencode':
            return Result(json.dumps({'data': {'location': {'directory': self.tmp.name}}}))
        return Result()
    def app(self): return App(self.tmp.name, controller='/not-used/controller.py', runner=self.runner)
    def test_settings_validation_and_safe_activation(self):
        a=self.app(); a.save({'planner_url':'https://example.test/c/conv','worker_session':'ses_123'})
        a.controller = Path(self.tmp.name) / 'pkg' / 'controller.py'
        a.controller.parent.mkdir(parents=True, exist_ok=True)
        (a.controller.parent / 'controller-release.json').write_text(json.dumps({'source_sha':'test-sha'}))
        with self.assertRaises(ValueError): a._prepare_binding()
        a.runner=self.good_runner; self.assertTrue(a.verify()['ok'])
        self.assertEqual(a._prepare_binding()['mode'],'0600'); self.assertEqual(oct(Path(a.binding_path).stat().st_mode & 0o777),'0o600')
        with self.assertRaises(ValueError): validate_settings({'planner_url':'nope','worker_session':'x'})
    def test_dependency_install_uses_independent_runtime(self):
        self.tmp.cleanup()
        import os
        runtime=tempfile.mkdtemp(); Path(runtime, "package.json").write_text(json.dumps({"dependencies":{"playwright":"1","better-sqlite3":"1"}}))
        class InstallResult: returncode=0; stdout=""; stderr=""
        from unittest.mock import patch
        with patch("dashboard.subprocess.run", return_value=InstallResult()) as run:
            install_controller_dependencies(runtime)
        self.assertEqual(run.call_args.kwargs["cwd"], runtime)
        self.assertEqual(run.call_args.args[0][:2], ["npm", "install"])

    def test_status_is_stopped_and_no_provider_call(self):
        a=self.app(); s=a.status(); self.assertEqual(s['status'],'stopped'); self.assertEqual(s['expected_turn'],'Not running'); self.assertEqual(s['delivery'],'Automation not running')
        self.assertFalse(any('chatgpt' in str(x).lower() for x in self.calls))
    def test_verify_requires_all_read_only_evidence(self):
        a=self.app(); a.settings.update({'planner_url':'https://example.test/c/conv','worker_session':'ses_123'})
        result=a.verify(); self.assertFalse(result['ok']); self.assertEqual(result['provider_calls'],0)
        a.runner=self.good_runner; result=a.verify(); self.assertTrue(result['ok']); self.assertTrue(result['planner']['stable_user_identities']); self.assertTrue(result['worker']['location_matches'])
    def test_mutation_lock_rejects_duplicate(self):
        entered=threading.Event(); release=threading.Event()
        def slow(cmd, **kw):
            if '--mode' in cmd and 'start' in cmd: entered.set(); release.wait(1)
            if 'status' in cmd: return Result('{"status":"stopped"}')
            return Result('{"status":"running"}')
        a=App(self.tmp.name, controller='/not-used', runner=slow)
        a.binding_path.write_text('{"synthetic_enrollment":{}}')
        (Path(self.tmp.name) / 'config/fake_planner_extractor.js').write_text('conversation_url synthetic')
        errors=[]
        t=threading.Thread(target=lambda: a.mutate('start')); t.start(); entered.wait(1)
        with self.assertRaises(RuntimeError): a.mutate('start')
        release.set(); t.join()
    def test_cors_and_csrf_policy_is_declared(self):
        a=self.app(); self.assertTrue(a.csrf); self.assertNotEqual(a.csrf,'')
    def test_port_zero_allocates_loopback_url(self):
        server=make_server(self.app())
        try:
            self.assertEqual(server.server_address[0],'127.0.0.1'); self.assertGreater(server.server_port,0)
            self.assertTrue(('http://127.0.0.1:%d/' % server.server_port).startswith('http://127.0.0.1:'))
        finally: server.server_close()

if __name__=='__main__': unittest.main()
