"""Real signatures and campaign files; service calls use a disposable runner."""
import copy
import http.server
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
import unittest
from unittest import mock
from tests import test_legacy_security_bridge as fixture

spec=importlib.util.spec_from_file_location('selection_refresh_test',fixture.ROOT/'vps/fleet-selection-refresh.py')
refresh=importlib.util.module_from_spec(spec);spec.loader.exec_module(refresh)


class SelectionRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):fixture.BridgeTests.setUpClass()

    def setUp(self):
        self.fx=fixture.BridgeTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.bridge.install(self.fx.backup);self.fx.copy_new_core(status='succeeded')
        self.before=self.fx.installed_entry().verified()[0]
        with (self.fx.state/'security-migration/state.json').open('w',encoding='utf8') as stream:
            self.before['nodes']['main'].update(phase='prepared',last_receipt=1,intentional_stop=False)
            json.dump(self.before,stream)
        self.directory=self.fx.root/'refresh';self.directory.mkdir()
        self.payload=copy.deepcopy(self.fx.payload)
        self.payload['owrt-remote-hub.py']+=b'\n# signed selection refresh fixture\n'
        info=copy.deepcopy(self.fx.info);info['sequence']+=1
        info['files']={name:{'size':len(data),'sha256':refresh.sha(data)} for name,data in self.payload.items()}
        for name,data in self.payload.items():(self.directory/name).write_bytes(data)
        manifest=json.dumps(info,sort_keys=True).encode()
        (self.directory/'hub-release.json').write_bytes(manifest)
        (self.directory/'hub-release.sig').write_bytes(self.fx.key.sign(manifest))
        (self.directory/'update-public-key.pem').write_bytes(self.fx.public)
        (self.directory/'fleet-selection-refresh.py').write_bytes((fixture.ROOT/'vps/fleet-selection-refresh.py').read_bytes())
        self.sign_outer()
        self.calls=[]
        def run(args,**kwargs):
            self.calls.append(args)
            return subprocess.CompletedProcess(args,0,b'',b'')
        self.elapsed=0
        self.worker=refresh.Refresh(self.fx.app,self.fx.state,self.fx.root/'root',run=run,health=lambda _:True,
            clock=lambda:self.elapsed,wait=self.advance,health_timeout=3,config=self.fx.xray)
        self.environment=self.fx.env.read_bytes()

    def advance(self,seconds):self.elapsed+=seconds

    def sign_outer(self):
        raw=json.dumps({'schema':1,'files':{name:refresh.sha((self.directory/name).read_bytes()) for name in refresh.ASSETS}},sort_keys=True).encode()
        (self.directory/'manifest.json').write_bytes(raw)
        (self.directory/'manifest.sig').write_bytes(self.fx.key.sign(raw))

    def test_refresh_preserves_campaign_prepared_operation_and_signed_payload(self):
        result=self.worker.install(self.directory)
        self.assertTrue(result['ok']);self.assertEqual(result['prepared_preserved'],1)
        state,record=self.worker.entry.verified()
        self.assertEqual(state['nodes'],self.before['nodes'])
        self.assertEqual(state['id'],self.before['id'])
        self.assertTrue(state['selection_required'])
        self.assertEqual(record['sequence'],1250006)
        self.assertEqual(self.fx.rows(),self.fx.original_rows)
        self.assertEqual(self.fx.xray.read_bytes(),self.fx.original_reverse)
        self.assertEqual(self.fx.env.read_bytes(),self.environment)
        self.assertFalse(any('xray' in ' '.join(args) for args in self.calls))
        self.assertFalse((self.worker.fleet/'selection-refresh.active').exists())
        self.assertEqual(json.loads((self.fx.state/'panel-update/trusted-release.json').read_bytes())['sequence'],1250006)
        self.assertEqual(self.worker.install(self.directory)['status'],'already_installed')

    def test_failed_health_restores_exact_previous_signed_hub_and_prepared_state(self):
        originals={path:path.read_bytes() for path in self.worker.paths()}
        self.worker.entry.health=lambda _:(_ for _ in ()).throw(OSError('fixture health failure'))
        with self.assertRaises(OSError):self.worker.install(self.directory)
        for path,data in originals.items():self.assertEqual(path.read_bytes(),data,str(path))
        self.worker.entry.verified()
        self.assertFalse((self.worker.fleet/'selection-refresh.active').exists())

    def completed_campaign(self):
        path=self.worker.fleet/'state.json';state=json.loads(path.read_bytes())
        state.update(phase='complete',commit_decided=True,selection_required=False)
        for node in state['nodes'].values():node.update(phase='confirmed',completed=True)
        path.write_text(json.dumps(state))
        config=json.loads(self.fx.xray.read_bytes())
        for inbound in config.get('inbounds',[]):
            if inbound.get('protocol')=='vless':
                inbound['streamSettings']={'network':'tcp','security':'tls'}
                inbound['port']=8444
        self.fx.xray.write_text(json.dumps(config))
        return state

    def test_completed_tls_campaign_refresh_never_reopens_transition_or_changes_working_port(self):
        state=self.completed_campaign();config=self.fx.xray.read_bytes()
        self.worker.install(self.directory)
        after,_=self.worker.entry.verified()
        self.assertEqual(after['phase'],'complete')
        self.assertTrue(after['commit_decided']);self.assertFalse(after['selection_required'])
        self.assertEqual(after['nodes'],state['nodes'])
        self.assertEqual(self.fx.xray.read_bytes(),config)
        self.assertEqual(self.fx.env.read_bytes(),self.environment)
        self.assertFalse(any('xray' in ' '.join(args) for args in self.calls))

    def test_failed_completed_campaign_refresh_restores_signed_control_files_only(self):
        self.completed_campaign();originals={p:p.read_bytes() for p in self.worker.paths()}
        self.worker.entry.health=lambda _:False
        with self.assertRaises(OSError):self.worker.install(self.directory)
        for path,data in originals.items():self.assertEqual(path.read_bytes(),data)
        self.assertEqual(self.worker.entry.verified()[0]['phase'],'complete')

    def later_signed_panel_after_completed_bridge(self):
        state=self.completed_campaign()
        code=copy.deepcopy(self.fx.payload);code['owrt-remote-hub.py']+=b'\n# later confirmed signed panel\n'
        info=copy.deepcopy(self.fx.info);info['sequence']=1250006
        info['files']={name:{'size':len(data),'sha256':refresh.sha(data)} for name,data in code.items()}
        raw=json.dumps(info,sort_keys=True).encode();update=self.fx.state/'panel-update'
        (update/'release.json').write_bytes(raw);(update/'release.sig').write_bytes(self.fx.key.sign(raw))
        (update/'trusted-release.json').write_text(json.dumps({'sequence':info['sequence'],'manifest_sha256':refresh.sha(raw)}))
        job=json.loads((update/'job.json').read_bytes())
        job.update(id='c'*32,status='succeeded',revision=refresh.sha(code['owrt-remote-hub.py']))
        (update/'job.json').write_text(json.dumps(job))
        for name,data in code.items():(self.fx.app/name).write_bytes(data)
        candidate=json.loads((self.directory/'hub-release.json').read_bytes());candidate['sequence']=1250007
        raw=json.dumps(candidate,sort_keys=True).encode()
        (self.directory/'hub-release.json').write_bytes(raw);(self.directory/'hub-release.sig').write_bytes(self.fx.key.sign(raw))
        self.sign_outer()
        return state,code

    def test_refresh_completed_bridge_after_later_confirmed_signed_panel_update(self):
        before,code=self.later_signed_panel_after_completed_bridge()
        with self.assertRaisesRegex(ValueError,'mismatched'):self.worker.entry.verified()
        config=self.fx.xray.read_bytes();rows=self.fx.rows()
        result=self.worker.install(self.directory)
        state,record=self.worker.entry.verified()
        self.assertEqual((state['phase'],state['commit_decided'],state['selection_required']),('complete',True,False))
        self.assertEqual(state['nodes'],before['nodes'])
        self.assertEqual(record['job_id'],'c'*32)
        self.assertEqual(record['sequence'],1250007)
        self.assertEqual(self.fx.xray.read_bytes(),config);self.assertEqual(self.fx.env.read_bytes(),self.environment)
        self.assertEqual(self.fx.rows(),rows)
        saved=Path(result['backup'])
        self.assertEqual(json.loads((saved/'code-release.json').read_bytes())['sequence'],1250006)
        self.assertFalse(any('xray' in ' '.join(args) for args in self.calls))

    def test_failed_refresh_of_later_signed_panel_restores_exact_code_and_historical_journals(self):
        self.later_signed_panel_after_completed_bridge()
        previous={path:path.read_bytes() for path in self.worker.paths()}
        self.worker.entry.health=lambda _:False
        with self.assertRaises(OSError):self.worker.install(self.directory)
        for path,data in previous.items():self.assertEqual(path.read_bytes(),data,str(path))
        state,record=self.worker.current()
        self.assertEqual(state['phase'],'complete');self.assertEqual(record['sequence'],1250006)

    def test_completed_bridge_exception_rejects_untrusted_code_signatures_and_watermarks(self):
        self.later_signed_panel_after_completed_bridge()
        update=self.fx.state/'panel-update'
        for path in (self.fx.app/'owrt-remote-hub.py',update/'release.sig',update/'trusted-release.json'):
            original=path.read_bytes()
            path.write_bytes(original+b'corrupt')
            with self.assertRaises((ValueError,KeyError)):self.worker.install(self.directory)
            path.write_bytes(original)
            self.assertEqual(self.calls,[])

    def test_modified_signature_or_asset_is_rejected_before_service_changes(self):
        (self.directory/'hub_fleet_api.py').write_bytes(b'# corrupted')
        with self.assertRaises(ValueError):self.worker.install(self.directory)
        self.assertEqual(self.calls,[])
        self.sign_outer()  # Outer signature alone cannot override the release's hashes.
        with self.assertRaises(ValueError):self.worker.install(self.directory)
        self.assertEqual(self.calls,[])

    def test_arming_and_active_device_installation_refuse_refresh(self):
        path=self.worker.fleet/'state.json'
        for phase,nodephase in (('arming','prepared'),('preparing','installing'),('preparing','waiting_agent')):
            value=copy.deepcopy(self.before);value['phase']=phase;value['nodes']['main']['phase']=nodephase
            path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):self.worker.install(self.directory)
        self.assertEqual(self.calls,[])

    def test_successful_refresh_cannot_restore_older_release(self):
        self.worker.install(self.directory)
        with self.assertRaisesRegex(ValueError,'downgrade'):self.worker.restore(self.worker.backup(self.before))

    def test_signed_new_revision_can_update_a_confirmed_failed_trial_without_restarting_xray(self):
        self.check_trial_refresh('failed',1250007)

    def test_signed_refresh_resumes_partially_recovered_campaign_without_resetting_prepared_nodes(self):
        self.check_trial_refresh('recovering',1250008)

    def check_trial_refresh(self,phase,sequence):
        self.worker.install(self.directory)
        path=self.worker.fleet/'state.json';state=json.loads(path.read_bytes())
        state['phase']=phase;state['nodes']['main']['phase']='prepared' if phase=='recovering' else 'rolled_back';path.write_text(json.dumps(state))
        server=self.worker.fleet/'server';server.mkdir()
        (server/'ready.json').write_text(json.dumps({'stage':'rolled_back','revision':state['target_revision'],
            'files':{'previous.json':refresh.sha(self.fx.xray.read_bytes()),'previous.env':refresh.sha(self.fx.env.read_bytes())}}))
        self.payload['owrt-remote-hub.py']+=b'\n# next signed recovery revision\n'
        (self.directory/'owrt-remote-hub.py').write_bytes(self.payload['owrt-remote-hub.py'])
        info=json.loads((self.directory/'hub-release.json').read_bytes());info['sequence']=sequence
        info['files']['owrt-remote-hub.py']={'size':len(self.payload['owrt-remote-hub.py']),
            'sha256':refresh.sha(self.payload['owrt-remote-hub.py'])}
        manifest=json.dumps(info).encode();(self.directory/'hub-release.json').write_bytes(manifest)
        (self.directory/'hub-release.sig').write_bytes(self.fx.key.sign(manifest));self.sign_outer()
        result=self.worker.install_or_resume(self.directory)
        self.assertEqual(result['status'],'installed')
        self.assertIn('-s'+str(sequence),result['backup'])
        current,record=self.worker.entry.verified()
        self.assertEqual(current['phase'],phase)
        self.assertEqual(current['nodes'],state['nodes'])
        self.assertEqual(json.loads((server/'ready.json').read_bytes())['revision'],record['target_revision'])
        self.assertFalse(any('xray' in ' '.join(args) for args in self.calls))

    def test_connection_refused_during_startup_is_retried_without_rollback(self):
        probes=iter([ConnectionRefusedError(111,'refused'),False,True])
        def health(record):
            value=next(probes)
            if isinstance(value,Exception):raise value
            return value
        self.worker.entry.health=health
        result=self.worker.install(self.directory)
        self.assertEqual(result['status'],'installed')
        self.assertEqual(self.elapsed,1)
        self.assertEqual(self.calls.count(['systemctl','stop','owrt-remote']),1)
        self.assertEqual(self.worker.entry.verified()[0]['nodes'],self.before['nodes'])

    def test_timed_out_startup_rolls_back_then_install_retries_preserving_old_snapshot(self):
        self.worker.entry.health=lambda _:(_ for _ in ()).throw(ConnectionRefusedError(111,'refused'))
        with self.assertRaisesRegex(OSError,'within 3 seconds'):self.worker.install_or_resume(self.directory)
        backup=self.worker.backup(self.before)
        original_snapshot=(backup/'snapshot.json').read_bytes()
        self.assertEqual(json.loads(original_snapshot)['status'],'rolled_back')
        self.worker.entry.health=lambda _:True
        result=self.worker.install_or_resume(self.directory)
        self.assertEqual(result['status'],'installed')
        archived=Path(result['previous_backup'])
        self.assertEqual((archived/'snapshot.json').read_bytes(),original_snapshot)
        self.assertEqual(self.worker.entry.verified()[0]['nodes'],self.before['nodes'])
        self.assertEqual(self.worker.install_or_resume(self.directory)['status'],'complete')

    def test_real_health_endpoint_opens_after_initial_socket_failure(self):
        # Actual TCP, HTTP, JSON and Entry.local_health revision/PID checks.
        # Only systemd service execution is simulated in this Windows test.
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',0));port=probe.getsockname()[1]
        first_probe=threading.Event();ready=threading.Event();stop=threading.Event();values={}
        payload=json.dumps({'ok':True,'pid':os.getpid(),'security_revision':1,
            'revision':refresh.sha(self.payload['owrt-remote-hub.py']),
            'migration_id':self.before['id']}).encode()
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200);self.send_header('Content-Length',str(len(payload)))
                self.end_headers();self.wfile.write(payload)
            def log_message(self,*args):pass
        def server():
            if not first_probe.wait(60) or stop.wait(.3):return
            with http.server.ThreadingHTTPServer(('127.0.0.1',port),Handler) as httpd:
                values['server']=httpd;ready.set();httpd.serve_forever(poll_interval=.05)
        thread=threading.Thread(target=server,daemon=True);thread.start()
        refusals=[]
        def health(record):
            try:return self.worker.entry.local_health(record)
            except OSError:
                refusals.append(True);first_probe.set();raise
        runner=self.worker.entry.run
        def service(args,**kwargs):
            if args[:2]==['systemctl','show']:
                return subprocess.CompletedProcess(args,0,str(os.getpid()).encode(),b'')
            return runner(args,**kwargs)
        self.worker.entry.run=service;self.worker.entry.health=health
        self.worker.clock=time.monotonic;self.worker.wait=time.sleep;self.worker.health_timeout=8
        try:
            with mock.patch.dict(os.environ,{'OWRT_REMOTE_PORT':str(port)}):
                result=self.worker.install(self.directory)
            self.assertEqual(result['status'],'installed')
            self.assertTrue(refusals)
            self.assertTrue(ready.is_set())
            self.assertEqual(self.calls.count(['systemctl','stop','owrt-remote']),1)
        finally:
            stop.set();first_probe.set()
            if ready.wait(.5):values['server'].shutdown()
            thread.join(2)


if __name__=='__main__':unittest.main()
