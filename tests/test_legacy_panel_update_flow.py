"""Published v125 owner HTTP check/start -> actual old worker -> signed bridge.

Real HTTP, sessions, CSRF, source validation, signatures, SQLite and files.
Release transport and systemd/health are bounded fixtures; VM suites cover I/O.
"""
import http.client
from contextlib import nullcontext
import io
import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from tests import test_legacy_security_bridge as fixture


class LegacyPanelUpdateFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):fixture.BridgeTests.setUpClass()

    def setUp(self):
        self.fx=fixture.BridgeTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.old=self.fx.published_updater();old=self.old
        old.write_json_private(old.AUTH_FILE,{'username':'owner','password_hash':'fixture-unused'})
        token=old.make_hub_session('owner','127.0.0.1','fleet-panel-fixture')[0]
        self.cookie='owrt_remote_session='+token
        self.fx.job['status']='failed';self.fx.write_job()
        self.app=old.App(self.fx.state/'hub.db','fixture-session','fixture-old-token','https://hub.test')
        self.manager=old.HubUpdateManager(target=self.fx.app/'owrt-remote-hub.py',directory=self.fx.state/'panel-update')
        self.app.hub_update=self.manager
        if os.name=='nt':
            # The immutable Linux updater imports fcntl in this one boundary.
            # Ubuntu runs this same test without replacing the kernel lock.
            patch=mock.patch.object(old,'hub_update_lock',return_value=nullcontext())
            patch.start();self.addCleanup(patch.stop)
        self.launches=[]
        def launch(args,**options):
            self.assertEqual(args[0],'systemd-run');self.assertTrue(options['check'])
            self.assertIn('panel-update-worker',args);self.assertEqual(options['timeout'],15)
            self.launches.append(args);return subprocess.CompletedProcess(args,0,b'',b'')
        patch=mock.patch.object(old,'subprocess',SimpleNamespace(run=launch));patch.start();self.addCleanup(patch.stop)
        real=old.urllib.request.urlopen
        def fetch(request,*args,**kwargs):
            if getattr(request,'full_url','')==old.RAW_REPO_BASE+'/vps/owrt-remote-hub.py':
                stream=io.BytesIO(self.fx.payload['owrt-remote-hub.py']);stream.geturl=lambda:request.full_url
                return stream
            return real(request,*args,**kwargs)
        patch=mock.patch.object(old.urllib.request,'urlopen',side_effect=fetch);patch.start();self.addCleanup(patch.stop)
        class Handler(old.Handler):
            def log_message(self,*args):pass
            def request_origin(self):return 'https://hub.test'
        self.server=old.HubHTTPServer(('127.0.0.1',0),Handler);self.server.app=self.app
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join(3)

    def call(self,path,data=None,headers=None):
        values={'Cookie':self.cookie,'Origin':'https://hub.test','Content-Type':'application/json'}
        values.update(headers or {})
        # TCG guests may spend over ten seconds validating the full published
        # candidate. Keep a bounded client deadline without changing the real
        # updater's validation, lock or service deadlines.
        client=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=60)
        try:
            client.request('GET' if data is None else 'POST',path,
                           None if data is None else json.dumps(data).encode(),values)
            response=client.getresponse();return response.status,json.loads(response.read(262144))
        finally:client.close()

    def checked(self):
        status,value=self.call('/api/hub-update');self.assertEqual(status,200,value)
        csrf=value['csrf']
        status,value=self.call('/api/hub-update/check',{},headers={'X-Hub-Update-CSRF':csrf})
        self.assertEqual(status,200,value)
        until=time.monotonic()+60
        while time.monotonic()<until:
            status,value=self.call('/api/hub-update')
            if value.get('checked') and not value.get('checking'):break
            time.sleep(.05)
        self.assertEqual(value.get('error'),'')
        self.assertTrue(value.get('available'),value)
        self.assertEqual(value['remote_revision'],fixture.bridge.sha(self.fx.payload['owrt-remote-hub.py']))
        return csrf,value

    def start(self):
        csrf,value=self.checked()
        status,value=self.call('/api/hub-update/start',{'revision':value['remote_revision']},
                               headers={'X-Hub-Update-CSRF':csrf})
        self.assertEqual(status,200,value);self.assertEqual(value['job']['status'],'starting')
        self.assertEqual(len(self.launches),1)
        self.fx.job=value['job']
        self.fx.backup=self.fx.state/'panel-update'/('log-maintenance-'+self.fx.job['id'])/'backup'
        return value

    def test_owner_button_update_uses_published_worker_and_preserves_all_router_data(self):
        value=self.start()
        self.assertEqual(self.fx.published_worker(True),0)
        job=json.loads((self.fx.state/'panel-update/job.json').read_bytes())
        self.assertEqual(job['id'],value['job']['id']);self.assertEqual(job['status'],'succeeded')
        self.fx.unchanged(aux=False)
        self.assertFalse(any(node.get('attempt_started') for node in self.fx.installed_entry().journal()['nodes'].values()))

    def test_failed_signed_hub_health_restores_existing_install_without_router_reconfiguration(self):
        self.start();self.assertEqual(self.fx.published_worker(False),1)
        self.fx.unchanged()
        self.assertFalse((self.fx.state/'agent-credentials-v2.key').exists())

    def test_wrong_csrf_origin_or_stale_candidate_cannot_start_an_update(self):
        csrf,value=self.checked();data={'revision':value['remote_revision']}
        for headers in ({'X-Hub-Update-CSRF':'bad'},
                        {'X-Hub-Update-CSRF':csrf,'Origin':'https://wrong.invalid'}):
            self.assertEqual(self.call('/api/hub-update/start',data,headers=headers)[0],403)
        self.assertEqual(self.call('/api/hub-update/start',{'revision':'0'*64},
            headers={'X-Hub-Update-CSRF':csrf})[0],400)
        self.assertEqual(self.launches,[]);self.fx.unchanged()


if __name__=='__main__':unittest.main()
