"""An isolated TLS pair uses new UUIDs and never changes a prepared fleet."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from tests import hub_http_fixture as base
from tests.test_fleet_driver import certificates

ROOT=base.ROOT
spec=importlib.util.spec_from_file_location('isolated_tls_probe',ROOT/'scripts/probe-isolated-router-tls.py')
probe=importlib.util.module_from_spec(spec);spec.loader.exec_module(probe)


class IsolatedProbeTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup)
        self.root=Path(self.directory.name)
        self.cert,self.key,self.ca=certificates(self.root)
        self.identities={'http':'11111111-1111-4111-8111-111111111111','ssh':'22222222-2222-4222-8222-222222222222'}
        self.node={'id':'main','uuid':'33333333-3333-4333-8333-333333333333','ssh_uuid':'44444444-4444-4444-8444-444444444444'}
        row={'id':'main','vless_uuid':self.node['uuid'],'ssh_vless_uuid':self.node['ssh_uuid'],
             'entry_port':probe.free_port(),'ssh_entry_port':probe.free_port(),'vps_host':'127.0.0.1',
             'vless_port':probe.free_port(),'vless_flow':'','admin_host':'127.0.0.1','admin_port':80,
             'ssh_host':'127.0.0.1','ssh_port':22,'reverse_tag':'reverse-in','ssh_reverse_tag':'reverse-in-ssh',
             'vless_encryption':'none'}
        env={'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'0','OWRT_REMOTE_REVERSE_TLS_CERT':str(self.cert),
             'OWRT_REMOTE_REVERSE_TLS_KEY':str(self.key),'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':'hub.test'}
        with mock.patch.dict(os.environ,env):
            self.server=base.hub.make_server_xray_config([row])
            self.client=base.hub.make_router_xray_config(row)
        for outbound in self.client['outbounds']:
            if outbound.get('protocol')=='vless':
                outbound['streamSettings']['sockopt']={'mark':1048576,'interface':'wan'}
        self.ports={name:probe.free_port() for name in ('tls','http','ssh','remote')}

    def test_pair_is_private_uses_different_credentials_and_preserves_original_profiles(self):
        before=copy.deepcopy((self.server,self.client))
        server,client=probe.configurations(self.server,self.client,self.node,self.ports,self.identities)
        self.assertEqual((self.server,self.client),before)
        self.assertEqual({v['listen'] for v in server['inbounds']},{'127.0.0.1'})
        self.assertEqual({v['port'] for v in server['inbounds']},{self.ports[k] for k in ('tls','http','ssh')})
        raw=json.dumps((server,client))
        for old in (self.node['uuid'],self.node['ssh_uuid']):self.assertNotIn(old,raw)
        for value in client['outbounds']:
            if value.get('protocol')=='vless':
                self.assertEqual(value['settings']['address'],'127.0.0.1')
                self.assertEqual(value['settings']['port'],self.ports['remote'])
                self.assertEqual(value['streamSettings']['security'],'tls')
                self.assertIs(value['streamSettings']['tlsSettings']['allowInsecure'],False)
                self.assertNotIn('sockopt',value['streamSettings'])

    def test_parallel_probe_selects_the_tls_listener_with_selected_identities(self):
        tls=next(value for value in self.server['inbounds'] if value.get('protocol')=='vless')
        tls['tag']='owrt-remote-vless-port-8444'
        old=copy.deepcopy(tls);old.update(tag='owrt-remote-vless',port=8443)
        old['streamSettings']={'network':'tcp','security':'none'}
        old['settings']['clients']=[]
        self.server['inbounds'].insert(0,old)
        server,client=probe.configurations(self.server,self.client,self.node,self.ports,self.identities,wan=True,full=True)
        self.assertEqual(server['inbounds'][0]['tag'],tls['tag'])
        self.assertEqual(server['inbounds'][0]['streamSettings']['security'],'tls')
        self.assertEqual(probe.server_audit(self.server,self.node)['client_count'],2)

    def test_failed_campaign_is_probeable_only_after_all_selected_routers_rolled_back(self):
        node={'phase':'rolled_back'}
        state={'phase':'failed','commit_decided':False,'nodes':{'main':node,'later':{'phase':'prepared','deferred':True}}}
        self.assertTrue(probe.campaign_ready(state,node))
        state['nodes']['other']={'phase':'trial'}
        self.assertFalse(probe.campaign_ready(state,node))
        state['nodes'].pop('other');state['commit_decided']=True
        self.assertFalse(probe.campaign_ready(state,node))

    def test_disabled_verification_wrong_epoch_or_unexpected_listener_are_refused(self):
        for kind in ('insecure','epoch','listener'):
            with self.subTest(kind=kind):
                client=copy.deepcopy(self.client)
                if kind=='insecure':
                    next(v for v in client['outbounds'] if v.get('protocol')=='vless')['streamSettings']['tlsSettings']['allowInsecure']=True
                elif kind=='epoch':
                    next(v for v in client['outbounds'] if v.get('protocol')=='vless')['settings']['id']='foreign-epoch'
                else:client['inbounds']=[{'listen':'0.0.0.0','port':80}]
                with self.assertRaises(ValueError):probe.configurations(self.server,client,self.node,self.ports,self.identities)

    def test_wan_probe_keeps_original_destination_and_wan_sockopts_but_uses_separate_port(self):
        self.ports['tls']=8444
        before=copy.deepcopy(self.client)
        server,client=probe.configurations(self.server,self.client,self.node,self.ports,self.identities,wan=True)
        managed=next(item for item in server['inbounds'] if item['tag']=='owrt-remote-vless')
        self.assertEqual((managed['listen'],managed['port']),('0.0.0.0',8444))
        self.assertTrue(all(item['listen']=='127.0.0.1' for item in server['inbounds'] if item is not managed))
        for prior,current in zip(before['outbounds'],client['outbounds']):
            if current.get('protocol')=='vless':
                self.assertEqual(current['settings']['address'],prior['settings']['address'])
                self.assertEqual(current['settings']['port'],8444)
                self.assertEqual(current['streamSettings'],prior['streamSettings'])

    def test_unbound_wan_comparison_changes_only_temporary_socket_binding(self):
        before=copy.deepcopy(self.client)
        _,client=probe.configurations(self.server,self.client,self.node,self.ports,self.identities,wan=True,unbound=True)
        self.assertEqual(self.client,before)
        for prior,current in zip(before['outbounds'],client['outbounds']):
            if current.get('protocol')=='vless':
                self.assertNotIn('sockopt',current['streamSettings'])
                self.assertEqual(current['settings']['address'],prior['settings']['address'])
                self.assertEqual(current['streamSettings']['tlsSettings'],prior['streamSettings']['tlsSettings'])

    def test_full_server_keeps_other_client_tags_and_operator_routing_and_only_uses_probe_ids(self):
        before=copy.deepcopy(self.server)
        managed=before['inbounds'][0]
        managed['settings']['clients'].append({'id':'other-private-id','reverse':{'tag':'reverse-other'}})
        before['routing']['rules'].insert(0,{'type':'field','domain':['operator.test'],'outboundTag':'direct'})
        preserved=copy.deepcopy(before)
        server,_=probe.configurations(before,self.client,self.node,self.ports,self.identities,wan=True,full=True)
        self.assertEqual(before,preserved)
        self.assertEqual(server['routing'],before['routing'])
        clients=server['inbounds'][0]['settings']['clients']
        self.assertEqual(len(clients),3)
        self.assertEqual(clients[-1]['reverse']['tag'],'reverse-other')
        self.assertNotEqual(clients[-1]['id'],'other-private-id')
        audit=probe.server_audit(before,self.node)
        self.assertEqual(audit['client_count'],3)
        self.assertEqual(audit['rules_before_router_without_inbound_filter'],1)
        self.assertNotIn('private',json.dumps(audit))

    def test_forwarding_adds_only_loopback_and_retains_pinned_ssh_options(self):
        args=['ssh','-T','-o','StrictHostKeyChecking=yes','--','root@127.0.0.1','fixed command']
        original=list(args)
        with mock.patch.object(probe.subprocess,'run',return_value=subprocess.CompletedProcess([],0)) as run:
            probe.forwarded_run(50000,50001)(args,input=b'private',timeout=45)
        sent=run.call_args.args[0]
        self.assertEqual(args,original)
        self.assertIn('127.0.0.1:50000:127.0.0.1:50001',sent)
        self.assertIn('StrictHostKeyChecking=yes',sent)
        self.assertIn('ExitOnForwardFailure=yes',sent)
        self.assertNotIn('private',' '.join(sent))

    def test_router_operation_has_bounded_child_and_no_service_or_uci_mutation(self):
        for forbidden in ('uci set','uci commit','/etc/init.d/','service delete','mv ','cp '):
            self.assertNotIn(forbidden,probe.ROUTER_RUN)
        self.assertIn('timeout 30 "$binary" run',probe.ROUTER_RUN)
        self.assertIn('trap cleanup EXIT',probe.ROUTER_RUN)
        self.assertIn('49152',probe.ROUTER_RUN)

    @unittest.skipUnless(os.environ.get('XRAY_FLEET_TEST_BINARY'),'Real local Xray fixture required')
    def test_real_isolated_reverse_tls_pair_and_certificate_rejection(self):
        import http.server
        import socketserver
        class Web(http.server.BaseHTTPRequestHandler):
            def do_GET(self):self.send_response(200);self.send_header('Content-Length','0');self.end_headers()
            def log_message(self,*args):pass
        class SSH(socketserver.BaseRequestHandler):
            def handle(self):self.request.sendall(b'SSH-2.0-IsolatedFixture\r\n')
        web=http.server.ThreadingHTTPServer(('127.0.0.1',0),Web)
        ssh=socketserver.ThreadingTCPServer(('127.0.0.1',0),SSH)
        for service in (web,ssh):
            threading.Thread(target=service.serve_forever,daemon=True).start()
            self.addCleanup(service.server_close);self.addCleanup(service.shutdown)
        server,client=probe.configurations(self.server,self.client,self.node,self.ports,self.identities)
        # Direct loopback stands in for SSH's byte-preserving remote forward.
        for value in server['inbounds']:
            if value['tag']=='entry-main':
                value['settings'].update(rewritePort=web.server_port,port=web.server_port)
            if value['tag']=='ssh-main':
                value['settings'].update(rewritePort=ssh.server_address[1],port=ssh.server_address[1])
        for value in client['outbounds']:
            if value.get('tag')=='router-admin':
                value['settings']['redirect']='127.0.0.1:'+str(web.server_port)
                for rule in value['settings'].get('finalRules',[]):rule['port']=web.server_port
            if value.get('tag')=='router-ssh':
                value['settings']['redirect']='127.0.0.1:'+str(ssh.server_address[1])
                for rule in value['settings'].get('finalRules',[]):rule['port']=ssh.server_address[1]
            if value.get('protocol')=='vless':
                value['settings']['port']=self.ports['tls']
                value['streamSettings']['tlsSettings']['certificates']=[{'usage':'verify','certificateFile':str(self.ca)}]
        binary=str(Path(os.environ['XRAY_FLEET_TEST_BINARY']).resolve())
        processes=[]
        def start(name,config):
            path=self.root/(name+'.json');path.write_text(json.dumps(config),encoding='utf-8')
            reply=subprocess.run([binary,'run','-test','-config',str(path)],capture_output=True,timeout=10)
            self.assertEqual(reply.returncode,0)
            process=subprocess.Popen([binary,'run','-config',str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            processes.append(process);return process
        def stop(process):
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
        try:
            start('server',server);active=start('client',client)
            until=time.monotonic()+20
            result={}
            while time.monotonic()<until:
                result=probe.check_streams(self.ports)
                if result.get('http_status')==200 and result.get('ssh_banner_ok'):break
                time.sleep(.2)
            self.assertEqual(result.get('http_status'),200,result)
            self.assertTrue(result.get('ssh_banner_ok'),result)
            stop(active);processes.remove(active)
            for value in client['outbounds']:
                if value.get('protocol')=='vless':value['streamSettings']['tlsSettings']['serverName']='wrong.test'
            start('wrong-client',client);time.sleep(1)
            result=probe.check_streams(self.ports)
            self.assertNotEqual(result.get('http_status'),200,result)
        finally:
            for process in processes:stop(process)


if __name__=='__main__':unittest.main()
