"""Server transaction uses real SQLite/files/TLS and HTTP/SSH socket I/O.

systemd is replaced by a bounded runner. The optional Xray test launches only
disposable local Xray processes; it does not touch an installed service.
"""
import copy
import datetime as dt
import http.client
import http.server
import importlib.util
import json
import os
from pathlib import Path
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from tests import hub_http_fixture as base

hub=base.hub
spec=importlib.util.spec_from_file_location('fleet_driver_test',base.ROOT/'vps/hub_fleet_driver.py')
driver_module=importlib.util.module_from_spec(spec); spec.loader.exec_module(driver_module)


def free_port():
    with socket.socket() as stream:
        stream.bind(('127.0.0.1',0)); return stream.getsockname()[1]


def certificates(root):
    now=dt.datetime.now(dt.timezone.utc)
    ca_key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    leaf_key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    ca_name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Fleet test CA')])
    ca=(x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now-dt.timedelta(minutes=5))
        .not_valid_after(now+dt.timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True,path_length=0),True)
        .sign(ca_key,hashes.SHA256()))
    leaf=(x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'hub.test')]))
          .issuer_name(ca_name).public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now-dt.timedelta(minutes=5)).not_valid_after(now+dt.timedelta(days=1))
          .add_extension(x509.SubjectAlternativeName([x509.DNSName('hub.test')]),False)
          .sign(ca_key,hashes.SHA256()))
    cert,key,authority=root/'leaf.pem',root/'key.pem',root/'ca.pem'
    cert.write_bytes(leaf.public_bytes(serialization.Encoding.PEM)+ca.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    authority.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    return cert,key,authority


class Runner:
    def __init__(self): self.calls=[]; self.fail=None; self.pid=100
    def __call__(self,args,**kwargs):
        assert kwargs.get('timeout',0)<=35 and not kwargs.get('shell')
        self.calls.append(list(args))
        code=int(bool(self.fail and self.fail in args))
        if not code and args[:2]==['systemctl','restart']: self.pid+=1
        return subprocess.CompletedProcess(args,code,b'',b'private diagnostic' if code else b'')

    def process(self): return {'pid':self.pid,'start':str(self.pid*100)}


class ServerTransportTests(unittest.TestCase):
    def setUp(self):
        if not hasattr(driver_module, 'ServerTransportDriver'):
            self.skipTest('Legacy Fleet server transport was removed in v126')
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.cert,self.key,self.ca=certificates(self.root)
        self.environment=mock.patch.dict(os.environ,{'OWRT_REMOTE_REVERSE_TLS_CERT':str(self.cert),
            'OWRT_REMOTE_REVERSE_TLS_KEY':str(self.key),'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'1'})
        self.environment.start(); self.addCleanup(self.environment.stop)
        self.app=hub.App(self.root/'hub.db','fixture-session','fixture-master','https://hub.test')
        self.now=int(time.time())
        with self.app.conn() as conn:
            hub.upsert_router(conn,{'id':'main','name':'Keep name','vps_host':'127.0.0.1','vless_port':free_port(),
                                   'entry_port':free_port(),'ssh_entry_port':free_port()})
            conn.execute('update routers set last_seen=?,notes=?',(self.now-5,'Keep notes'))
            rows=[dict(row) for row in hub.list_router_rows(conn)]
        self.app.fleet.create(rows,'a'*64,'b'*32,'owner',lambda row,node:
            self.app.fleet_api.profile(row,node,self.app.fleet_token,self.app.public_url))
        self.config=self.root/'xray.json'; self.env=self.root/'hub.env'
        self.env.write_bytes(b'OPERATOR_SETTING=keep\nOWRT_REMOTE_ALLOW_INSECURE_TRANSPORT=1\n')
        self.original_env=self.env.read_bytes()
        self.write_config()
        self.runner=Runner()
        self.driver=driver_module.ServerTransportDriver(self.app,hub,config=self.config,environment=self.env,
            binary='/usr/local/bin/xray',run=self.runner,clock=lambda:self.now,ca_file=str(self.ca),process_probe=self.runner.process,
            port_probe=lambda port:set())
        self.driver.listener=mock.Mock(return_value=True)  # actual socket I/O has separate tests below

    def row(self):
        with self.app.conn() as conn: return dict(hub.get_router(conn,'main'))

    def write_config(self):
        with self.app.conn() as conn:
            rows=hub.list_router_rows(conn)
            value=hub.make_server_xray_config(rows,listen_port=rows[0]['vless_port'])
        value['operator_setting']={'preserve':['routing','hardening']}
        value['routing']['rules'].append({'type':'field','domain':['operator.example'],'outboundTag':'direct'})
        self.config.write_text(json.dumps(value)+'\n',encoding='utf-8')
        self.original=self.config.read_bytes()

    def plan(self): return self.app.fleet.raw()
    def node(self): return self.plan()['nodes']['main']
    def prepare(self): self.driver.preflight(self.plan())
    def activate(self): self.prepare(); self.driver.activate_trial(self.plan())

    def heartbeat(self,xray='running',**changes):
        status={'agent_security_revision':1,'transport_security':'tls','tls_server_name':'hub.test','xray':xray}
        status.update(changes)
        with self.app.conn() as conn:
            conn.execute('update routers set last_seen=?,status_json=? where id=?',(self.now,json.dumps(status),'main'))

    def test_preflight_preserves_live_bytes_and_unrelated_routing(self):
        before=self.row(); self.prepare()
        self.assertEqual(self.row(),before)
        self.assertEqual(self.config.read_bytes(),self.original)

        self.assertEqual(self.env.read_bytes(),self.original_env)
        self.assertEqual(len(self.runner.calls),1)
        future=json.loads((self.driver.directory/'future.json').read_bytes())
        old=json.loads(self.original)
        self.assertEqual(future['routing'],old['routing'])
        self.assertEqual(future['operator_setting'],old['operator_setting'])
        managed=self.driver.managed(future)
        self.assertEqual(managed['streamSettings']['security'],'tls')
        self.assertEqual({c['id'] for c in managed['settings']['clients']},{self.node()['uuid'],self.node()['ssh_uuid']})
        self.prepare()  # same sealed plan is idempotent
        self.assertEqual(self.config.read_bytes(),self.original)

    def test_foreign_listener_blocks_cutover_before_any_file_or_identity_change(self):
        before=self.row()
        self.driver.port_probe=lambda port:{self.runner.pid,98765}
        with self.assertRaisesRegex(driver_module.PortConflictError,'занят другой службой'):
            self.prepare()
        self.assertEqual(self.config.read_bytes(),self.original)
        self.assertEqual(self.env.read_bytes(),self.original_env)
        self.assertEqual(self.row(),before)
        self.assertFalse((self.driver.directory/'ready.json').exists())
        self.assertFalse(self.runner.calls)

    def test_process_readiness_retries_exec_window_and_old_pid_without_weakening_identity(self):
        previous={'pid':100,'start':'10000'}
        expected={'pid':101,'start':'10100'}
        elapsed=[0]
        def wait(seconds):elapsed[0]+=seconds
        with mock.patch.object(self.driver,'process_probe',side_effect=[
                FileNotFoundError('exec pending'),ValueError('arguments not ready'),previous,expected]) as probe:
            value=self.driver.wait_new_process({'previous_process':previous},timeout=1,
                clock=lambda:elapsed[0],wait=wait)
        self.assertEqual(value,expected)
        self.assertEqual(probe.call_count,4)
        self.assertGreater(elapsed[0],0)

    def test_process_readiness_has_a_deadline_and_does_not_accept_previous_identity(self):
        previous={'pid':100,'start':'10000'}
        elapsed=[0]
        def wait(seconds):elapsed[0]+=seconds
        with mock.patch.object(self.driver,'process_probe',return_value=previous):
            with self.assertRaisesRegex(OSError,'readiness timed out'):
                self.driver.wait_new_process({'previous_process':previous},timeout=.5,
                    clock=lambda:elapsed[0],wait=wait)
        self.assertEqual(elapsed[0],.5)

    def test_activation_failure_records_fixed_stage_and_rolls_back_without_leaking_error(self):
        self.prepare()
        with mock.patch.object(self.driver,'restart',side_effect=OSError('PRIVATE-credential-in-command-output')):
            with self.assertRaises(driver_module.ActivationError) as failure:
                self.driver.activate_trial(self.plan())
        self.assertNotIn('PRIVATE',str(failure.exception))
        record=self.driver.load(self.plan())
        self.assertEqual(record['activation_failure']['step'],'service_restart')
        self.assertNotIn('PRIVATE',json.dumps(record))
        self.driver.rollback_trial(self.plan())
        self.assertEqual(self.config.read_bytes(),self.original)
        self.assertEqual(self.env.read_bytes(),self.original_env)
        self.assertEqual(self.driver.load(self.plan())['activation_failure']['step'],'service_restart')

    def test_listener_wait_retries_transient_process_reads_until_tls_is_verified(self):
        with mock.patch.object(self.driver,'listener',side_effect=[FileNotFoundError('exec pending'),False,True]) as listener:
            with mock.patch.object(driver_module.time,'sleep'):
                self.driver.wait_listener({})
        self.assertEqual(listener.call_count,3)

    def test_untracked_peer_on_shared_listener_blocks_cutover_without_changing_live_profile(self):
        value=json.loads(self.original)
        self.driver.managed(value)['settings']['clients'].append({'id':'untracked-operator-peer'})
        self.config.write_bytes(json.dumps(value).encode()); before=self.config.read_bytes()
        with self.assertRaisesRegex(ValueError,'Untracked clients'): self.prepare()
        self.assertEqual(self.config.read_bytes(),before)
        self.assertEqual(self.env.read_bytes(),self.original_env)
        self.assertFalse((self.driver.directory/'ready.json').exists())

    def test_bad_chain_hostname_key_and_custom_transport_fail_without_live_changes(self):
        with self.assertRaises(ssl.SSLError): driver_module.tls_context(self.cert,self.key,'hub.test')
        with self.assertRaises(ssl.SSLError): driver_module.tls_context(self.cert,self.key,'wrong.test',str(self.ca))
        with self.assertRaises(ssl.SSLError): driver_module.tls_context(self.cert,self.ca,'hub.test',str(self.ca))
        value=json.loads(self.original); self.driver.managed(value)['streamSettings']['network']='ws'
        self.config.write_bytes(json.dumps(value).encode()); before=self.config.read_bytes()
        with self.assertRaises(ValueError): self.prepare()
        self.assertEqual(self.config.read_bytes(),before)
        self.assertFalse((self.driver.directory/'ready.json').exists())
        self.assertEqual(self.env.read_bytes(),self.original_env)

    def test_missing_client_exposed_reverse_port_and_wrong_listener_are_rejected(self):
        for failure in ('missing','exposed','wrong-port'):
            with self.subTest(failure=failure):
                value=json.loads(self.original)
                if failure=='missing': self.driver.managed(value)['settings']['clients'].pop()
                elif failure=='exposed': value['inbounds'][1]['listen']='0.0.0.0'
                else: self.driver.managed(value)['port']+=1
                self.config.write_bytes(json.dumps(value).encode())
                with self.assertRaises(ValueError): self.prepare()
                self.assertFalse((self.driver.directory/'ready.json').exists())
        self.assertEqual(self.row()['vless_uuid'],self.node()['old_uuid'])

    def test_failed_candidate_validation_has_no_eligible_snapshot(self):
        self.runner.fail='-test'
        with self.assertRaises(OSError): self.prepare()
        self.driver.rollback_trial(self.plan())
        self.assertFalse((self.driver.directory/'ready.json').exists())
        self.assertEqual(self.config.read_bytes(),self.original)
        self.assertFalse(any('systemctl' in args for args in self.runner.calls))

    def test_activate_and_rollback_preserve_user_data_and_reset_identity_liveness(self):
        self.activate()
        self.assertEqual(self.row()['vless_uuid'],self.node()['uuid'])
        self.assertEqual(self.row()['last_seen'],0)
        self.assertIn(b'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT=0',self.env.read_bytes())
        with self.app.conn() as conn: conn.execute('update routers set notes=? where id=?',('New operator note','main'))
        self.driver.rollback_trial(self.plan())
        self.assertEqual(self.row()['vless_uuid'],self.node()['old_uuid'])
        self.assertEqual(self.row()['notes'],'New operator note')
        self.assertEqual(self.row()['name'],'Keep name')
        self.assertEqual(self.config.read_bytes(),self.original)
        self.assertEqual(self.env.read_bytes(),self.original_env)
        calls=len(self.runner.calls); self.driver.rollback_trial(self.plan())
        self.assertEqual(len(self.runner.calls),calls)

    def test_crash_at_each_destructive_boundary_restores_after_new_driver(self):
        self.prepare()
        # Each boundary starts from an identical root-private prepared snapshot.
        for target in (self.env,self.config,self.driver.directory/'ready.json'):
            with self.subTest(target=target.name):
                record=self.driver.load(self.plan()); self.driver.stage(record,'prepared')
                atomic=self.driver.atomic
                armed=[False]
                def interrupted(path,data):
                    atomic(path,data)
                    if Path(path)==target and not armed[0]:
                        armed[0]=True; raise KeyboardInterrupt('simulated process death')
                with mock.patch.object(self.driver,'atomic',side_effect=interrupted):
                    with self.assertRaises(KeyboardInterrupt): self.driver.activate_trial(self.plan())
                recovered=driver_module.ServerTransportDriver(self.app,hub,config=self.config,environment=self.env,
                    run=self.runner,clock=lambda:self.now,ca_file=str(self.ca),process_probe=self.runner.process)
                recovered.rollback_trial(self.plan())
                self.assertEqual(self.row()['vless_uuid'],self.node()['old_uuid'])
                self.assertEqual(self.config.read_bytes(),self.original)
                self.assertEqual(self.env.read_bytes(),self.original_env)

    def test_service_failure_rolls_back_and_durable_commit_forbids_rollback(self):
        self.runner.fail='restart'; self.prepare()
        with self.assertRaises(OSError): self.driver.activate_trial(self.plan())
        self.runner.fail=None; self.driver.rollback_trial(self.plan())
        self.assertEqual(self.config.read_bytes(),self.original)
        record=self.driver.load(self.plan()); self.driver.stage(record,'prepared')
        self.driver.activate_trial(self.plan()); before=self.config.read_bytes()
        stale=self.plan()
        with self.app.fleet.transaction() as state: state['commit_decided']=True
        with self.assertRaises(ValueError): self.driver.rollback_trial(stale)
        self.assertEqual(self.config.read_bytes(),before)

    def test_unknown_config_and_damaged_snapshot_never_become_rollback_targets(self):
        self.activate(); self.config.write_bytes(b'{"operator_changed":true}')
        with self.assertRaises(ValueError): self.driver.rollback_trial(self.plan())
        self.assertEqual(self.config.read_bytes(),b'{"operator_changed":true}')
        (self.driver.directory/'previous.json').write_bytes(b'damaged')
        with self.assertRaises(ValueError): self.driver.load(self.plan())

    def test_no_environment_file_is_restored_as_absent(self):
        self.env.unlink(); self.activate(); self.driver.rollback_trial(self.plan())
        self.assertFalse(self.env.exists())

    def servers(self):
        class Http(http.server.BaseHTTPRequestHandler):
            code=200
            delay=0
            def do_GET(self):
                time.sleep(self.delay)
                self.send_response(self.code); self.send_header('Content-Length','0'); self.end_headers()
            def log_message(self,*args): pass
        class Ssh(socketserver.BaseRequestHandler):
            banner=b'SSH-2.0-FleetFixture\r\n'
            def handle(self):
                self.request.sendall(self.banner[:3]); time.sleep(.01); self.request.sendall(self.banner[3:])
        web=http.server.ThreadingHTTPServer(('127.0.0.1',0),Http)
        ssh=socketserver.ThreadingTCPServer(('127.0.0.1',0),Ssh)
        self.addCleanup(ssh.server_close); self.addCleanup(web.server_close)
        for server in (web,ssh):
            threading.Thread(target=server.serve_forever,daemon=True).start(); self.addCleanup(server.shutdown)
        return web,ssh,Http,Ssh

    def test_reverse_http_can_take_longer_than_two_seconds_without_losing_identity_checks(self):
        web,ssh,Http,Ssh=self.servers()
        Http.delay=2.2
        with self.app.conn() as conn:
            conn.execute('update routers set entry_port=?,ssh_entry_port=?',
                         (web.server_port,ssh.server_address[1]))
        self.write_config();self.activate();self.heartbeat()
        node=self.node();node['intentional_stop']=False
        started=time.monotonic()
        self.assertTrue(self.driver.prove_node({},node,self.now-1))
        self.assertGreater(time.monotonic()-started,2)
        self.heartbeat(transport_security='none')
        self.assertFalse(self.driver.prove_node({},node,self.now-1))

    def test_http_timeout_and_status_have_fixed_public_categories_without_remote_output(self):
        self.activate();self.heartbeat()
        node=self.node();node['intentional_stop']=False
        with mock.patch.object(driver_module.http.client,'HTTPConnection') as client:
            client.return_value.getresponse.side_effect=TimeoutError('PRIVATE token from socket')
            self.assertFalse(self.driver.prove_node({},node,self.now-1))
            self.assertEqual(self.driver.proof_errors[node['id']],'router_http_timeout')
            self.assertEqual(client.call_args.kwargs['timeout'],8)
            client.return_value.getresponse.side_effect=None
            client.return_value.getresponse.return_value.status=503
            self.assertFalse(self.driver.prove_node({},node,self.now-1))
            self.assertEqual(self.driver.proof_errors[node['id']],'router_http_status')
        self.assertNotIn('PRIVATE',json.dumps(self.driver.proof_errors))

    def test_fresh_claims_require_actual_tls_http_and_complete_ssh_banner(self):
        web,ssh,Http,Ssh=self.servers()
        tls_server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Http)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(self.cert,self.key)
        tls_server.socket=context.wrap_socket(tls_server.socket,server_side=True)
        threading.Thread(target=tls_server.serve_forever,daemon=True).start()
        self.addCleanup(tls_server.server_close); self.addCleanup(tls_server.shutdown)
        with self.app.conn() as conn:
            conn.execute('update routers set entry_port=?,ssh_entry_port=?,vless_port=?',
                         (web.server_port,ssh.server_address[1],tls_server.server_port))
        self.driver.listener=driver_module.ServerTransportDriver.listener.__get__(self.driver)
        self.write_config(); self.activate(); self.heartbeat()
        node=self.node(); node['intentional_stop']=False
        self.assertTrue(self.driver.prove_node({},node,self.now-1))
        Http.code=503; self.assertFalse(self.driver.prove_node({},node,self.now-1)); Http.code=200
        Ssh.banner=b'not an SSH server\r\n'; self.assertFalse(self.driver.prove_node({},node,self.now-1))
        Ssh.banner=b'SSH-2.0-FleetFixture\r\n'
        self.heartbeat(transport_security='none'); self.assertFalse(self.driver.prove_node({},node,self.now-1))
        self.heartbeat(); self.now+=16; self.assertFalse(self.driver.prove_node({},node,self.now-17))
        self.now-=16
        self.config.write_bytes(self.original); self.assertFalse(self.driver.prove_node({},node,self.now-1))

    def test_successful_restart_status_cannot_substitute_new_process_identity(self):
        self.prepare()
        previous=self.runner.process()
        with mock.patch.object(self.driver,'process_probe',return_value=previous):
            with self.assertRaises(OSError): self.driver.activate_trial(self.plan())
        self.driver.rollback_trial(self.plan())
        self.assertEqual(self.config.read_bytes(),self.original)

    def test_post_commit_server_restart_requires_fresh_tls_proof_before_adopting_new_pid(self):
        web,ssh,Http,Ssh=self.servers()
        tls_server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Http)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(self.cert,self.key)
        tls_server.socket=context.wrap_socket(tls_server.socket,server_side=True)
        threading.Thread(target=tls_server.serve_forever,daemon=True).start()
        self.addCleanup(tls_server.server_close); self.addCleanup(tls_server.shutdown)
        with self.app.conn() as conn:
            conn.execute('update routers set entry_port=?,ssh_entry_port=?,vless_port=?',
                         (web.server_port,ssh.server_address[1],tls_server.server_port))
        self.driver.listener=driver_module.ServerTransportDriver.listener.__get__(self.driver)
        self.write_config(); self.activate(); self.heartbeat()
        record=self.driver.load(self.plan()); previous=copy.deepcopy(record['trial_process'])
        self.runner.pid+=1
        self.assertFalse(self.driver.listener(record))  # never adopt during trial
        self.assertEqual(self.driver.load(self.plan())['trial_process'],previous)
        with self.app.fleet.transaction() as state: state.update(commit_decided=True,phase='committing')
        node=self.node(); node['intentional_stop']=False
        self.assertTrue(self.driver.prove_node({},node,self.now-1))
        self.assertEqual(self.driver.load(self.plan())['trial_process'],self.runner.process())
        accepted=copy.deepcopy(self.runner.process()); self.runner.pid+=1
        self.env.write_bytes(b'operator changed the future environment')
        self.assertFalse(self.driver.listener(self.driver.load(self.plan())))
        self.assertEqual(self.driver.load(self.plan())['trial_process'],accepted)
        with self.assertRaisesRegex(ValueError,'COMMIT'): self.driver.rollback_trial(self.plan())

    def test_failed_tls_listener_prevents_trial_success_and_can_roll_back(self):
        self.prepare()
        with mock.patch.object(self.driver,'wait_listener',side_effect=OSError('listener not available')):
            with self.assertRaises(OSError): self.driver.activate_trial(self.plan())
        self.driver.rollback_trial(self.plan())
        self.assertEqual(self.config.read_bytes(),self.original)

    def test_intentional_stop_is_configured_not_claimed_as_a_working_tunnel(self):
        self.activate(); self.heartbeat('stopped')
        node=self.node(); node['intentional_stop']=True
        self.assertTrue(self.driver.prove_node({},node,self.now-1))
        self.driver.listener.return_value=False
        self.assertFalse(self.driver.prove_node({},node,self.now-1))
        self.driver.listener.return_value=True
        node['intentional_stop']=False
        self.assertFalse(self.driver.prove_node({},node,self.now-1))
        self.heartbeat('running'); node['intentional_stop']=True
        self.assertFalse(self.driver.prove_node({},node,self.now-1))

    @unittest.skipUnless(os.environ.get('XRAY_FLEET_TEST_BINARY'),'Set XRAY_FLEET_TEST_BINARY for disposable real reverse-tunnel test')
    def test_real_xray_trial_and_failed_tls_restore_working_reverse_streams(self):
        binary=str(Path(os.environ['XRAY_FLEET_TEST_BINARY']).resolve())
        web,ssh,Http,Ssh=self.servers()
        with self.app.conn() as conn:
            conn.execute('update routers set admin_port=?,ssh_port=?',(web.server_port,ssh.server_address[1]))
        self.write_config()
        log=(self.root/'real-xray.log').open('wb'); self.addCleanup(log.close)
        processes={'server':None,'client':None}
        systemd=os.environ.get('XRAY_FLEET_REAL_SYSTEMD')=='1'
        if systemd:
            self.assertEqual(os.name,'posix')
            self.assertEqual(os.geteuid(),0)
            self.driver.service='owrt-fleet-fixture'
            unit=Path('/etc/systemd/system/owrt-fleet-fixture.service')
            self.assertFalse(unit.exists(),'Fixture unit must not overwrite an existing service')
            unit.write_text('[Unit]\nDescription=Disposable fleet test\n[Service]\nType=simple\nExecStart='+binary+' run -config '+str(self.config)+'\n')
            subprocess.run(['systemctl','daemon-reload'],check=True,timeout=30,capture_output=True)
            def clean_unit():
                subprocess.run(['systemctl','stop',self.driver.service],capture_output=True,timeout=20)
                unit.unlink(missing_ok=True)
                subprocess.run(['systemctl','daemon-reload'],capture_output=True,timeout=30)
            self.addCleanup(clean_unit)
        def stop(kind):
            if systemd and kind=='server': return  # clean_unit owns the test service
            process=processes[kind]
            if process is not None and process.poll() is None:
                process.terminate()
                try: process.wait(timeout=5)
                except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
            processes[kind]=None
        self.addCleanup(lambda:stop('server')); self.addCleanup(lambda:stop('client'))
        def start(kind,path):
            if systemd and kind=='server':
                subprocess.run(['systemctl','restart',self.driver.service],check=True,timeout=35,capture_output=True)
                return
            stop(kind)
            subprocess.run([binary,'run','-test','-config',str(path)],check=True,capture_output=True,timeout=20)
            options={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}
            processes[kind]=subprocess.Popen([binary,'run','-config',str(path)],stdout=log,stderr=log,**options)
        def run(args,**kwargs):
            if args[0]==binary: return subprocess.run(args,**kwargs)
            self.assertEqual(args[0],'systemctl')
            if args[1]=='restart': start('server',self.config)
            code=0 if processes['server'] is not None and processes['server'].poll() is None else 1
            return subprocess.CompletedProcess(args,code,b'',b'')
        self.driver.run=subprocess.run if systemd else run
        self.driver.binary=binary
        self.driver.process_probe=self.driver.process_snapshot if systemd else lambda:{'pid':processes['server'].pid,'start':str(processes['server'].pid)}
        self.driver.listener=driver_module.ServerTransportDriver.listener.__get__(self.driver)
        def client(future=False,hostname='hub.test'):
            row=self.row()
            if future: row.update(vless_uuid=self.node()['uuid'],ssh_vless_uuid=self.node()['ssh_uuid'])
            with mock.patch.dict(os.environ,{'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'0' if future else '1',
                'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':hostname}):
                value=hub.make_router_xray_config(row)
            if future:
                for outbound in value['outbounds']:
                    stream=outbound.get('streamSettings',{})
                    if stream.get('security')=='tls':
                        stream['tlsSettings']['certificates']=[{'usage':'verify','certificateFile':str(self.ca)}]
            path=self.root/'client.json'; path.write_text(json.dumps(value),encoding='utf-8')
            start('client',path)
        def streams():
            row=self.row(); conn=http.client.HTTPConnection('127.0.0.1',row['entry_port'],timeout=1)
            try:
                conn.request('GET','/'); result=conn.getresponse()
                if result.status!=200: return False
                with socket.create_connection(('127.0.0.1',row['ssh_entry_port']),timeout=1) as stream:
                    data=b''
                    while len(data)<128 and b'\n' not in data:
                        block=stream.recv(128-len(data))
                        if not block: return False
                        data+=block
                    return data.startswith(b'SSH-2.0-')
            except (OSError,http.client.HTTPException): return False
            finally: conn.close()
        def wait_streams():
            until=time.monotonic()+20
            while time.monotonic()<until:
                if streams(): return
                time.sleep(.25)
            log.flush()
            self.fail('Real reverse streams failed:\n'+(self.root/'real-xray.log').read_text(errors='replace')[-4000:])
        start('server',self.config); client(); wait_streams()
        self.activate(); client(True); wait_streams(); self.heartbeat()
        node=self.node(); node['intentional_stop']=False
        self.assertTrue(self.driver.prove_node({},node,self.now-1))
        # A wrong TLS name keeps both streams down despite a running process
        # and an optimistic fresh heartbeat. No COMMIT may follow that claim.
        client(True,'wrong.test'); time.sleep(.3); self.heartbeat()
        self.assertFalse(self.driver.prove_node({},node,self.now-1))
        self.driver.rollback_trial(self.plan()); client(); wait_streams()
        self.assertEqual(self.row()['vless_uuid'],self.node()['old_uuid'])
        self.assertEqual(self.config.read_bytes(),self.original)
        print('REAL_XRAY_TLS_TRIAL_AND_ROLLBACK_OK',flush=True)
