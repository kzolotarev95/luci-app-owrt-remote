"""Real SQLite/config transactions preserve deferred and earlier TLS cohorts."""
import copy
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from tests import test_fleet_driver as base
import unittest
from unittest import mock


class ParallelDriverTests(unittest.TestCase):
    setUp=base.ServerTransportTests.setUp
    row=base.ServerTransportTests.row
    write_config=base.ServerTransportTests.write_config
    plan=base.ServerTransportTests.plan
    node=base.ServerTransportTests.node
    prepare=base.ServerTransportTests.prepare
    servers=base.ServerTransportTests.servers

    def start(self):
        with self.app.conn() as conn:
            first=self.row()
            base.hub.upsert_router(conn,{'id':'later','vps_host':'127.0.0.1','vless_port':first['vless_port'],
                                        'entry_port':base.free_port(),'ssh_entry_port':base.free_port()})
            conn.execute('update routers set last_seen=?',(self.now-5,))
            rows=[dict(row) for row in base.hub.list_router_rows(conn)]
        self.app.fleet.path.unlink()
        self.app.fleet.create(rows,'a'*64,'b'*32,'owner',lambda row,node:
            self.app.fleet_api.profile(row,node,self.app.fleet_token,self.app.public_url),parallel=True)
        with self.app.fleet.transaction() as state:
            state['parallel_port']=base.free_port()
            for key,node in state['nodes'].items():
                node.update(phase='prepared',last_receipt=self.now,intentional_stop=False)
                if key=='later':node['deferred']=True
                else:node['target_port']=state['parallel_port']
        self.write_config()

    def test_selected_tls_has_own_port_and_deferred_clients_remain_on_original_transport(self):
        self.start();before={row['id']:row for row in self.driver.inventory()}
        self.prepare();state=self.plan();record=self.driver.load(state)
        future=json.loads((self.driver.directory/'future.json').read_bytes())
        listeners=[item for item in future['inbounds'] if item.get('protocol')=='vless']
        self.assertEqual(len(listeners),2)
        tls=next(item for item in listeners if item['port']==state['parallel_port'])
        old=next(item for item in listeners if item is not tls)
        self.assertEqual(tls['streamSettings']['security'],'tls')
        self.assertEqual(old['streamSettings']['security'],'none')
        self.assertEqual({c['id'] for c in old['settings']['clients']},
                         {before['later']['vless_uuid'],before['later']['ssh_vless_uuid']})
        self.assertEqual(set(record['identities']),{'main'})
        self.driver.activate_trial(state)
        after={row['id']:row for row in self.driver.inventory()}
        self.assertEqual(after['later']['vless_uuid'],before['later']['vless_uuid'])
        self.assertEqual(after['later']['vless_port'],before['later']['vless_port'])
        self.assertEqual(after['later']['transport_security'],'none')
        self.assertEqual(after['main']['transport_security'],'tls')
        self.assertEqual(after['main']['vless_port'],state['parallel_port'])
        self.driver.rollback_trial(state)
        restored={row['id']:row for row in self.driver.inventory()}
        for key in ('main','later'):
            for name in ('vless_uuid','ssh_vless_uuid','vless_port','transport_security','notes','name'):
                self.assertEqual(restored[key][name],before[key][name])

    def test_earlier_confirmed_router_is_not_rotated_by_next_cohort(self):
        self.start();state=self.plan()
        # Model a router already completed in the first cohort. It remains a
        # client of the TLS listener while `main` joins it in the next one.
        later=state['nodes']['later'];row=next(r for r in self.driver.inventory() if r['id']=='later')
        config=json.loads(self.config.read_bytes());first=self.driver.managed(config)
        completed=copy.deepcopy(first);completed.update(tag='owrt-remote-vless-port-'+str(state['parallel_port']),port=state['parallel_port'])
        completed['streamSettings']={'network':'tcp','security':'tls'}
        ids={row['vless_uuid'],row['ssh_vless_uuid']}
        completed['settings']['clients']=[c for c in first['settings']['clients'] if c['id'] in ids]
        first['settings']['clients']=[c for c in first['settings']['clients'] if c['id'] not in ids]
        config['inbounds'].append(completed)
        self.config.write_text(json.dumps(config));self.original=self.config.read_bytes()
        with self.app.fleet.transaction() as actual:
            actual['nodes']['later'].update(completed=True,deferred=False,phase='confirmed')
        with self.app.conn() as conn:
            conn.execute('update routers set vless_port=?,transport_security=? where id=?',(state['parallel_port'],'tls','later'))
        before=next(r for r in self.driver.inventory() if r['id']=='later')
        self.prepare();self.driver.activate_trial(self.plan());self.driver.rollback_trial(self.plan())
        after=next(r for r in self.driver.inventory() if r['id']=='later')
        self.assertEqual(after,before)

    def test_foreign_owner_on_retained_legacy_port_blocks_changes_to_deferred_routers(self):
        self.start();before=self.config.read_bytes();rows=self.driver.inventory()
        port=next(row['vless_port'] for row in rows if row['id']=='later')
        self.driver.port_probe=lambda candidate:{98765} if candidate==port else set()
        with self.assertRaises(base.driver_module.PortConflictError):self.prepare()
        self.assertEqual(self.config.read_bytes(),before)
        self.assertEqual(self.driver.inventory(),rows)
        self.assertFalse((self.driver.directory/'ready.json').exists())

    def test_archived_cohort_retry_requires_the_exact_proven_live_profile(self):
        self.start();self.prepare();state=self.plan();record=self.driver.load(state)
        self.driver.activate_trial(state)
        self.driver.stage(self.driver.load(state),'retired')
        with self.app.fleet.transaction() as current:current['phase']='partial'
        state=self.plan();self.driver.begin_cohort(state)
        self.assertFalse(self.driver.directory.exists())
        self.driver.begin_cohort(state)  # lost reply before next state write
        self.config.write_bytes(self.config.read_bytes()+b'\n')
        with self.assertRaisesRegex(ValueError,'Archived cohort mismatch'):self.driver.begin_cohort(state)

    @unittest.skipUnless(os.environ.get('XRAY_FLEET_TEST_BINARY'),'Set XRAY_FLEET_TEST_BINARY for real local tunnels')
    def test_real_selected_tls_and_deferred_plain_tunnels_then_rollback(self):
        binary=str(Path(os.environ['XRAY_FLEET_TEST_BINARY']).resolve())
        self.start();web,ssh,_,_=self.servers()
        with self.app.conn() as conn:
            conn.execute('update routers set admin_port=?,ssh_port=?',(web.server_port,ssh.server_address[1]))
        self.write_config()
        log=(self.root/'parallel-xray.log').open('wb');self.addCleanup(log.close)
        processes={}
        def stop(name):
            value=processes.pop(name,None)
            if value and value.poll() is None:
                value.terminate()
                try:value.wait(timeout=5)
                except subprocess.TimeoutExpired:value.kill();value.wait(timeout=5)
        self.addCleanup(lambda:[stop(name) for name in tuple(processes)])
        def start(name,path):
            stop(name)
            subprocess.run([binary,'run','-test','-config',str(path)],check=True,capture_output=True,timeout=20)
            processes[name]=subprocess.Popen([binary,'run','-config',str(path)],stdout=log,stderr=log,
                **({'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}))
        def run(args,**kwargs):
            if args[0]==binary:return subprocess.run(args,**kwargs)
            self.assertEqual(args[0],'systemctl')
            if args[1]=='restart':start('server',self.config)
            return subprocess.CompletedProcess(args,0 if processes.get('server') and processes['server'].poll() is None else 1,b'',b'')
        self.driver.run=run;self.driver.binary=binary
        self.driver.process_probe=lambda:{'pid':processes['server'].pid,'start':str(processes['server'].pid)}
        self.driver.listener=base.driver_module.ServerTransportDriver.listener.__get__(self.driver)
        def client(ident,wrong=False):
            row=next(row for row in self.driver.inventory() if row['id']==ident)
            with mock.patch.dict(os.environ,{'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':'wrong.test' if wrong else 'hub.test'}):
                value=base.hub.make_router_xray_config(row)
            for outbound in value['outbounds']:
                stream=outbound.get('streamSettings',{})
                if stream.get('security')=='tls':
                    stream['tlsSettings']['certificates']=[{'usage':'verify','certificateFile':str(self.ca)}]
            path=self.root/(ident+'-client.json');path.write_text(json.dumps(value))
            start(ident,path)
        def streams(ident):
            row=next(row for row in self.driver.inventory() if row['id']==ident)
            conn=http.client.HTTPConnection('127.0.0.1',row['entry_port'],timeout=.7)
            try:
                conn.request('GET','/')
                if conn.getresponse().status!=200:return False
                with socket.create_connection(('127.0.0.1',row['ssh_entry_port']),timeout=.7) as s:
                    data=b''
                    while b'\n' not in data and len(data)<128:
                        part=s.recv(128-len(data))
                        if not part:return False
                        data+=part
                    return data.startswith(b'SSH-2.0-')
            except (OSError,http.client.HTTPException):return False
            finally:conn.close()
        def wait_both():
            until=time.monotonic()+25
            while time.monotonic()<until:
                if streams('main') and streams('later'):return
                time.sleep(.25)
            log.flush();self.fail((self.root/'parallel-xray.log').read_text(errors='replace')[-3500:])
        start('server',self.config);client('main');client('later');wait_both()
        deferred_pid=processes['later'].pid
        self.prepare();self.driver.activate_trial(self.plan());client('main');wait_both()
        self.assertEqual(processes['later'].pid,deferred_pid)
        client('main',wrong=True);time.sleep(.5)
        self.assertTrue(streams('later'))
        self.assertFalse(streams('main'))
        self.driver.rollback_trial(self.plan());client('main');wait_both()
        self.assertEqual(processes['later'].pid,deferred_pid)
        self.assertEqual(self.config.read_bytes(),self.original)
        print('REAL_PARALLEL_TLS_DEFERRED_HTTP_SSH_AND_ROLLBACK_OK',flush=True)

    @unittest.skipUnless(os.environ.get('XRAY_FLEET_TEST_BINARY'),'Real local Xray binaries required')
    def test_nine_concurrent_tls_clients_keep_tenth_plain_client_and_roll_back(self):
        binary=str(Path(os.environ['XRAY_FLEET_TEST_BINARY']).resolve())
        client_binary=str(Path(os.environ.get('XRAY_FLEET_CLIENT_BINARY',binary)).resolve())
        web,ssh,_,_=self.servers()
        with self.app.conn() as conn:
            first=self.row()
            for i in range(2,11):
                base.hub.upsert_router(conn,{'id':'node-'+str(i),'vps_host':'127.0.0.1',
                    'vless_port':first['vless_port'],'entry_port':base.free_port(),'ssh_entry_port':base.free_port()})
            conn.execute('update routers set admin_port=?,ssh_port=?,last_seen=?',(web.server_port,ssh.server_address[1],self.now-1))
            rows=[dict(row) for row in base.hub.list_router_rows(conn)]
        self.app.fleet.path.unlink()
        self.app.fleet.create(rows,'a'*64,'b'*32,'owner',lambda row,node:
            self.app.fleet_api.profile(row,node,self.app.fleet_token,self.app.public_url),parallel=True)
        with self.app.fleet.transaction() as state:
            state['parallel_port']=base.free_port()
            for key,node in state['nodes'].items():
                node.update(phase='prepared',last_receipt=self.now,intentional_stop=False)
                if key=='node-10':node['deferred']=True
                else:node['target_port']=state['parallel_port']
        self.write_config()
        if os.environ.get('XRAY_FLEET_BULK_DEBUG')=='1':
            value=json.loads(self.config.read_bytes());value['log']={'loglevel':'debug'}
            self.config.write_text(json.dumps(value));self.original=self.config.read_bytes()
        log=(self.root/'bulk-xray.log').open('wb');self.addCleanup(log.close)
        processes={}
        def stop(name):
            process=processes.pop(name,None)
            if process and process.poll() is None:
                process.terminate()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
        self.addCleanup(lambda:[stop(name) for name in tuple(processes)])
        def start(name,path,executable):
            stop(name)
            subprocess.run([executable,'run','-test','-config',str(path)],capture_output=True,check=True,timeout=15)
            processes[name]=subprocess.Popen([executable,'run','-config',str(path)],stdout=log,stderr=log,
                **({'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}))
        def run(args,**kwargs):
            if args[0]==binary:return subprocess.run(args,**kwargs)
            self.assertEqual(args[0],'systemctl')
            if args[1]=='restart':start('server',self.config,binary)
            return subprocess.CompletedProcess(args,0,b'',b'')
        self.driver.run=run;self.driver.binary=binary
        self.driver.process_probe=lambda:{'pid':processes['server'].pid,'start':str(processes['server'].pid)}
        self.driver.listener=base.driver_module.ServerTransportDriver.listener.__get__(self.driver)
        def clients(identifiers):
            for row in self.driver.inventory():
                if row['id'] not in identifiers:continue
                with mock.patch.dict(os.environ,{'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':'hub.test'}):
                    value=base.hub.make_router_xray_config(row)
                value['log']={'loglevel':'debug'}
                for outbound in value['outbounds']:
                    if outbound.get('streamSettings',{}).get('security')=='tls':
                        outbound['streamSettings']['tlsSettings']['certificates']=[{'usage':'verify','certificateFile':str(self.ca)}]
                        outbound['streamSettings']['tlsSettings']['disableSystemRoot']=True
                path=self.root/(row['id']+'-bulk.json');path.write_text(json.dumps(value))
                start(row['id'],path,client_binary)
        def streams(row):
            conn=http.client.HTTPConnection('127.0.0.1',row['entry_port'],timeout=.5)
            try:
                conn.request('GET','/')
                if conn.getresponse().status!=200:return False
                with socket.create_connection(('127.0.0.1',row['ssh_entry_port']),timeout=.5) as stream:
                    data=b''
                    while b'\n' not in data and len(data)<128:
                        part=stream.recv(128-len(data))
                        if not part:return False
                        data+=part
                    return data.startswith(b'SSH-2.0-')
            except (OSError,http.client.HTTPException):return False
            finally:conn.close()
        def wait_all():
            deadline=time.monotonic()+35
            while time.monotonic()<deadline:
                pending=[row['id'] for row in self.driver.inventory() if not streams(row)]
                if not pending:return
                time.sleep(.2)
            log.flush()
            output=Path('.test-output/bulk-xray-failure.log');output.parent.mkdir(parents=True,exist_ok=True)
            output.write_bytes((self.root/'bulk-xray.log').read_bytes())
            for path in self.root.glob('*-bulk.json'):
                (output.parent/path.name).write_bytes(path.read_bytes())
            (output.parent/'bulk-server.json').write_bytes(self.config.read_bytes())
            self.fail('Nonresponding routers '+str(pending)+'\n'+output.read_text(errors='replace')[-2500:])
        ids={row['id'] for row in rows};selected=ids-{'node-10'}
        start('server',self.config,binary);clients(ids);wait_all()
        deferred_pid=processes['node-10'].pid
        self.prepare();self.driver.activate_trial(self.plan());clients(selected);wait_all()
        self.assertEqual(processes['node-10'].pid,deferred_pid)
        self.driver.rollback_trial(self.plan());clients(selected);wait_all()
        self.assertEqual(processes['node-10'].pid,deferred_pid)
        self.assertEqual(self.config.read_bytes(),self.original)
        print('REAL_NINE_TLS_ONE_DEFERRED_REVERSE_AND_ROLLBACK_OK',flush=True)


if __name__=='__main__':unittest.main()
