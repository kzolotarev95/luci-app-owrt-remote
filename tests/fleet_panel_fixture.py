"""Disposable loopback browser fixture. No real router, SSH or systemd calls."""
import base64
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
import urllib.parse
from tests import hub_http_fixture as base
from tests.test_fleet_migration import HOST_KEY


def main():
    case=base.HubHttpFixture(); case.setUp()
    app=case.app
    with app.conn() as conn:
        for i,name in enumerate(('Дача','Квартира','Офис','Мастерская','Резерв','<img src=x onerror="window.fixtureInjected=true">'),3):
            base.hub.upsert_router(conn,{'id':'node-'+str(i),'name':name,'vps_host':'hub.example'})
        conn.execute('update routers set last_seen=?',(time.time(),))
        rows=[dict(row) for row in base.hub.list_router_rows(conn)]
    app.fleet.create(rows,'a'*64,'b'*32,'owner',lambda row,node:app.fleet_api.profile(row,node,app.fleet_token,'https://hub.example'))
    app.fleet_controls_enabled=lambda:True
    app.fleet_access_ready=lambda:True
    app.fleet_start=lambda:True
    def recover():
        with app.fleet.transaction() as state:
            state.update(phase='preparing',selection_required=True,error='')
            for node in state['nodes'].values():
                if node['phase']=='rolled_back':node.update(phase='prepared',last_receipt=time.time())
        return app.fleet.snapshot()
    app.fleet_recover=recover
    def selection(ids,confirm):
        from types import SimpleNamespace
        with app.conn() as conn:
            conn.execute('update routers set last_seen=1')
            current=[dict(row) for row in base.hub.list_router_rows(conn)]
        driver=SimpleNamespace(inventory=lambda:current,reachable=lambda row:False,parallel_port=lambda state:8444,
            planned_profile=lambda row,node:app.fleet_api.profile(row,node,app.fleet_token,'https://hub.example'))
        return app.fleet.set_selection(ids,confirm,driver)
    app.fleet_set_selection=selection
    fingerprint='SHA256:'+base64.b64encode(hashlib.sha256(base64.b64decode(HOST_KEY.split()[1])).digest()).decode().rstrip('=')
    app.fleet_host_key=lambda ident:{'host_key':HOST_KEY,'fingerprint':fingerprint,'observed':True,'trusted':False}
    counters={'get_active':0,'get_max':0,'get_count':0,'access_posts':0,'start_posts':0}
    switches={'fail_reads':False,'read_delay':.15}
    lock=threading.Lock(); stop=threading.Event()
    class Handler(base.QuietHandler):
        def request_origin(self):
            # The fixture browser uses HTTP loopback; HTTPS itself is covered
            # by the separate real-TLS API suite, not this rendering fixture.
            return 'http://127.0.0.1:'+str(self.server.server_port)
        def do_GET(self):
            path=self.parsed().path
            if path=='/preview':
                self.send_response(302)
                self.send_header('Set-Cookie','owrt_remote_session=session-test; Path=/; HttpOnly; SameSite=Strict')
                self.send_header('Location','/'); self.send_header('Content-Length','0');self.end_headers();return
            if path=='/preview/metrics':
                if self.require_owner(json_mode=True):
                    with lock: value=dict(counters)
                    self.send_json(200,{'ok':True,**value})
                return
            # This fixture models a local HTTPS terminator for the real API.
            # Browser traffic is isolated HTTP loopback; it is not a TLS test.
            self.headers['X-Forwarded-Proto']='https'
            if path=='/api/security-migration':
                with lock:
                    counters['get_active']+=1;counters['get_count']+=1
                    counters['get_max']=max(counters['get_max'],counters['get_active'])
                try:
                    time.sleep(switches['read_delay'])
                    if switches['fail_reads']: self.send_json(503,{'ok':False,'error':'Тестовый обрыв сети'});return
                    super().do_GET()
                finally:
                    with lock:counters['get_active']-=1
                return
            super().do_GET()
        def do_POST(self):
            path=self.parsed().path
            if path in {'/preview/control','/preview/stop'}:
                if not self.require_owner(json_mode=True):return
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=2048:self.send_json(400,{'ok':False});return
                data=json.loads(self.rfile.read(size))
                if path.endswith('/stop'):self.send_json(200,{'ok':True});stop.set();return
                if set(data)-{'fail_reads','read_delay','phase','prepared_parallel','completed_count','delete_router'}:self.send_json(400,{'ok':False});return
                if data.get('prepared_parallel'):
                    with app.fleet.transaction() as state:
                        state.update(phase='preparing',parallel_enabled=True,cohort='c'*32,selection_required=True)
                        for node in state['nodes'].values():node.update(phase='prepared',last_receipt=time.time(),intentional_stop=False)
                if type(data.get('completed_count')) is int:
                    identities=[]
                    with app.fleet.transaction() as state:
                        for node in list(state['nodes'].values())[:data['completed_count']]:
                            node.update(phase='confirmed',completed=True,deferred=False,error='')
                            identities.append((node['uuid'],node['ssh_uuid'],node['id']))
                    with app.conn() as conn:
                        conn.executemany('update routers set vless_uuid=?,ssh_vless_uuid=? where id=?',identities)
                if data.get('delete_router'):
                    # Fixture models an external delete so progress must filter
                    # live inventory even before its journal has been reconciled.
                    with app.conn() as conn:
                        conn.execute('update routers set deleted_at=? where id=?',(time.time(),data['delete_router']))
                if 'fail_reads' in data:switches['fail_reads']=bool(data['fail_reads'])
                if 'read_delay' in data:switches['read_delay']=max(0,min(2,float(data['read_delay'])))
                if data.get('phase') in {'preparing','trial','retiring','complete','failed'}:
                    with app.fleet.transaction() as state:
                        state['phase']=data['phase']
                        if data['phase']=='failed':
                            for node in state['nodes'].values():
                                if node['phase']!='skipped_empty':node['phase']='rolled_back'
                self.send_json(200,{'ok':True});return
            self.headers['X-Forwarded-Proto']='https'
            if path in {'/api/security-migration/access','/api/security-migration/start'}:
                with lock:counters['access_posts' if path.endswith('/access') else 'start_posts']+=1
            super().do_POST()
    case.server.RequestHandlerClass=Handler
    print(json.dumps({'url':'http://127.0.0.1:'+str(case.server.server_port)+'/preview'}),flush=True)
    try:stop.wait()
    finally:case.tearDown();case.doCleanups()


if __name__=='__main__':main()
