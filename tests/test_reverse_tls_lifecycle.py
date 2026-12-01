"""Real TLS/VLESS reverse: unavailable port, reconnect, restart, multiple routers.

Only loopback sockets and temporary, independently signed test certificates.
OWRT_REVERSE_SERVER selects official Xray 26.11.9; OWRT_REVERSE_CLIENTS is a
JSON list of old/current client binaries. No production host is contacted.
"""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tests.hub_http_fixture import hub
from tests.test_fleet_driver import certificates
from tests import test_host_policy as shell_tests


def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0)); return s.getsockname()[1]


class Gate(socketserver.ThreadingTCPServer):
    allow_reuse_address=True
    daemon_threads=True
    def __init__(self, backend):
        super().__init__(('127.0.0.1',0), Relay)
        self.backend=backend;self.open=False;self.links=set();self.lock=threading.Lock()
    def cut(self):
        with self.lock:
            self.open=False
            for s in list(self.links):
                try:s.shutdown(socket.SHUT_RDWR)
                except OSError:pass


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        peer=self.request
        with self.server.lock:self.server.links.add(peer)
        try:
            if not self.server.open:
                # An unreachable inbound port: no TLS bytes reach the listener.
                peer.settimeout(4)
                try:peer.recv(8192);time.sleep(2)
                except OSError:pass
                return
            with socket.create_connection(('127.0.0.1',self.server.backend),timeout=2) as backend:
                with self.server.lock:self.server.links.add(backend)
                try:
                    while self.server.open:
                        ready,_,_=select.select([peer,backend],[],[],.2)
                        for src in ready:
                            data=src.recv(65536)
                            if not data:return
                            (backend if src is peer else peer).sendall(data)
                finally:
                    with self.server.lock:self.server.links.discard(backend)
        except OSError:pass
        finally:
            with self.server.lock:self.server.links.discard(peer)


class HTTP(BaseHTTPRequestHandler):
    def do_GET(self):
        data=self.server.identity.encode();self.send_response(200)
        self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def log_message(self,*args):pass


class SSH(socketserver.BaseRequestHandler):
    def handle(self):self.request.sendall(self.server.identity.encode()+b'\r\n')


@unittest.skipUnless(os.environ.get('OWRT_REVERSE_SERVER'),'Real Xray binaries required')
class ReverseTLSLifecycleTests(unittest.TestCase):
    def test_blocked_port_then_all_channels_recover_without_client_restart(self):
        output=Path(os.environ.get('OWRT_REVERSE_TEST_OUTPUT','.test-output/reverse-lifecycle')).resolve()
        output.mkdir(parents=True,exist_ok=True)
        root=output
        cert,key,ca=certificates(root)
        binaries=[Path(x).resolve() for x in json.loads(os.environ['OWRT_REVERSE_CLIENTS'])]
        server_binary=Path(os.environ['OWRT_REVERSE_SERVER']).resolve()
        backend=port();gate=Gate(backend)
        services=[gate];processes=[];streams=[];rows=[];clients=[]
        gate_thread=threading.Thread(target=gate.serve_forever,daemon=True);gate_thread.start()
        def start(binary,name,config):
            file=root/(name+'.json');file.write_text(json.dumps(config),encoding='utf-8')
            checked=subprocess.run([str(binary),'run','-test','-config',str(file)],capture_output=True,timeout=10)
            self.assertEqual(checked.returncode,0,checked.stderr.decode(errors='replace'))
            stream=(root/(name+'.log')).open('ab');streams.append(stream)
            proc=subprocess.Popen([str(binary),'run','-config',str(file)],stdout=stream,stderr=stream)
            processes.append(proc);return proc
        def stop(proc):
            if proc.poll() is None:
                proc.terminate()
                try:proc.wait(timeout=3)
                except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=3)
        def http(row):
            c=HTTPConnection('127.0.0.1',row['entry_port'],timeout=.8)
            try:
                c.request('GET','/');r=c.getresponse();return r.status,r.read()
            finally:c.close()
        def ready(row):
            try:
                if http(row)!=(200,('HTTP-'+row['id']).encode()):return False
                with socket.create_connection(('127.0.0.1',row['ssh_entry_port']),timeout=.8) as s:
                    s.settimeout(.8);return s.recv(256)==('SSH-2.0-'+row['id']+'\r\n').encode()
            except OSError:return False
        def wait_ready(label):
            end=time.monotonic()+35
            while time.monotonic()<end:
                if all(ready(r) for r in rows):
                    print(label+'=HTTP_SSH_OK',flush=True);return
                self.assertTrue(all(p.poll() is None for p in clients),'client exited')
                time.sleep(.2)
            self.fail(label+' did not recover; see '+str(root))
        try:
            for i,binary in enumerate(binaries):
                ident='main' if i==0 else 'node-'+str(i+1)
                web=ThreadingHTTPServer(('127.0.0.1',0),HTTP);web.identity='HTTP-'+ident
                ssh=socketserver.ThreadingTCPServer(('127.0.0.1',0),SSH);ssh.identity='SSH-2.0-'+ident
                for service in (web,ssh):
                    services.append(service);threading.Thread(target=service.serve_forever,daemon=True).start()
                rows.append(dict(id=ident,name=ident,entry_port=port(),ssh_entry_port=port(),vps_host='127.0.0.1',vless_port=gate.server_address[1],vless_uuid=str(uuid.uuid4()),ssh_vless_uuid=str(uuid.uuid4()),vless_flow='',vless_encryption='none',transport_security='tls',reverse_tag='reverse-in',ssh_reverse_tag='reverse-in-ssh',admin_host='127.0.0.1',admin_port=web.server_port,ssh_host='127.0.0.1',ssh_port=ssh.server_address[1]))
            with mock.patch.dict(os.environ,{'OWRT_REMOTE_REVERSE_TLS_CERT':str(cert),'OWRT_REMOTE_REVERSE_TLS_KEY':str(key),'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':'hub.test'}):
                server_config=hub.make_server_xray_config(rows,listen_host='127.0.0.1')
                for i in server_config['inbounds']:
                    if i['protocol']=='vless':i['port']=backend
                server=start(server_binary,'server',server_config)
                for row,binary in zip(rows,binaries):
                    harness=shell_tests.RouterShellTests();harness.setUp()
                    try:
                        harness.config(enabled='1',wan_direct='0',vps_host=row['vps_host'],vps_port=row['vless_port'],transport_security='tls',tls_server_name='hub.test',vless_uuid=row['vless_uuid'],ssh_vless_uuid=row['ssh_vless_uuid'],reverse_tag=row['reverse_tag'],ssh_reverse_tag=row['ssh_reverse_tag'],admin_host='127.0.0.1',admin_port=row['admin_port'],ssh_host='127.0.0.1',ssh_port=row['ssh_port'])
                        rendered=harness.run_shell('render_client_config --stdout');self.assertEqual(rendered.returncode,0,rendered.stderr)
                        client_config=json.loads(rendered.stdout)
                    finally:harness.doCleanups()
                    for outbound in client_config['outbounds']:
                        if outbound['protocol']=='vless':
                            tls=outbound['streamSettings']['tlsSettings']
                            self.assertFalse(tls['allowInsecure']);self.assertEqual(tls['serverName'],'hub.test')
                            tls.update(disableSystemRoot=True,certificates=[{'usage':'verify','certificate':ca.read_text().splitlines()}])
                    clients.append(start(binary,row['id'],client_config))
                time.sleep(3)
                with self.assertRaises(OSError):http(rows[0])
                self.assertTrue(all(p.poll() is None for p in clients),'running does not imply connected')
                self.assertIn('non existing outTag: reverse-main',(root/'server.log').read_text(errors='replace'))
                print('BLOCKED_PORT_REPRODUCED=PROCESS_RUNNING_BUT_NO_REVERSE',flush=True)
                gate.open=True;wait_ready('INITIAL_TLS_VLESS_REGISTRATION')
                offset=(root/'server.log').stat().st_size
                for _ in range(5):self.assertTrue(all(ready(r) for r in rows))
                self.assertNotIn('non existing outTag',(root/'server.log').read_bytes()[offset:].decode(errors='replace'))
                gate.cut();time.sleep(3);gate.open=True;wait_ready('NETWORK_RECONNECT')
                stop(server);time.sleep(3);server=start(server_binary,'server',server_config);wait_ready('SERVER_RESTART')
                gate.cut();stop(server);time.sleep(3)
                server=start(server_binary,'server',server_config);gate.open=True;wait_ready('SERVER_COLD_START')
                # Adding a router regenerates the server config and preserves identities.
                before=[(r['vless_uuid'],r['ssh_vless_uuid'],r['vless_port']) for r in rows]
                fresh={**rows[0],'id':'new-router','entry_port':port(),'ssh_entry_port':port(),'vless_uuid':str(uuid.uuid4()),'ssh_vless_uuid':str(uuid.uuid4())}
                updated=hub.make_server_xray_config(rows+[fresh],listen_host='127.0.0.1')
                for i in updated['inbounds']:
                    if i['protocol']=='vless':i['port']=backend
                stop(server);server=start(server_binary,'server',updated);wait_ready('ADD_ROUTER_CFG_RELOAD')
                self.assertEqual(before,[(r['vless_uuid'],r['ssh_vless_uuid'],r['vless_port']) for r in rows])
                print('REVERSE_TLS_LIFECYCLE_OK;clients='+str(len(rows)),flush=True)
        finally:
            gate.cut()
            for proc in processes:stop(proc)
            for stream in streams:stream.close()
            for service in services:service.shutdown();service.server_close()
