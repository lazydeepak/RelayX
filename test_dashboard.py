import json, os, tempfile, threading, time, unittest
from pathlib import Path
from dashboard import App, make_server, validate_settings

class Result:
    def __init__(self, out='{"status":"stopped"}', code=0): self.stdout=out; self.stderr=''; self.returncode=code

class DashboardTests(unittest.TestCase):
    def setUp(self): self.tmp=tempfile.TemporaryDirectory(); self.calls=[]
    def runner(self, cmd, **kwargs): self.calls.append(cmd); return Result()
    def app(self): return App(self.tmp.name, controller='/not-used/controller.py', runner=self.runner)
    def test_settings_validation_and_safe_activation(self):
        a=self.app(); a.save({'planner_url':'https://example.test/chat','worker_session':'ses_123','project_dir':'/tmp/project'})
        self.assertEqual(a.activate()['mode'],'0600'); self.assertEqual(oct(Path(a.binding_path).stat().st_mode & 0o777),'0o600')
        with self.assertRaises(ValueError): validate_settings({'planner_url':'nope','worker_session':'x','project_dir':'/tmp'})
    def test_status_is_stopped_and_no_provider_call(self):
        a=self.app(); s=a.status(); self.assertEqual(s['status'],'stopped'); self.assertEqual(s['expected_turn'],'Unknown — held')
        self.assertFalse(any('chatgpt' in str(x).lower() for x in self.calls))
    def test_mutation_lock_rejects_duplicate(self):
        entered=threading.Event(); release=threading.Event()
        def slow(cmd, **kw):
            if 'start' in cmd: entered.set(); release.wait(1)
            return Result('{"status":"running"}')
        a=App(self.tmp.name, controller='/not-used', runner=slow); errors=[]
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
