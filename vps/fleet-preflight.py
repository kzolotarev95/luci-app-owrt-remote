#!/usr/bin/env python3
"""Read-only check of an existing VPS before the automatic fleet transition.

No install, service restart, router authentication, key rotation or database
write is performed. Run from the temporary directory supplied by the PS wrapper.
"""
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import urllib.parse
from hub_legacy_bridge import Bridge,sha
from hub_fleet_driver import ServerTransportDriver,tls_context


def inspect(bridge,*,check_tls=tls_context,health=None,probe=None):
    source=bridge.app/'owrt-remote-hub.py'
    if source.is_symlink() or not source.is_file():raise ValueError('Existing standard Hub installation required')
    revision=sha(source.read_bytes())
    before=bridge.xray.read_bytes()
    service=bridge.run(['systemctl','show','--property=User','--value','owrt-remote'],capture_output=True,timeout=5,check=False)
    if service.returncode or service.stdout.decode().strip() not in {'','root'}:
        raise ValueError('Custom Hub service user requires a separate permissions review')
    _,origin,cert,key,port=bridge.environment()
    hostname=urllib.parse.urlsplit(origin).hostname
    check_tls(bridge.path(cert),bridge.path(key),hostname)
    # The same registry/transport compatibility rules used by the installer.
    rows=bridge.registry();config=json.loads(before);inbound=ServerTransportDriver.managed(config)
    known={row.get(name) for row in rows for name in ('vless_uuid','ssh_vless_uuid') if row.get(name)}
    if any(peer.get('id') not in known for peer in inbound.get('settings',{}).get('clients',[])):
        raise ValueError('Untracked clients on the managed listener require review')
    if health is None:
        connection=http.client.HTTPConnection('127.0.0.1',int(port),timeout=3)
        try:
            connection.request('GET','/health?panel-update=1',headers={'Connection':'close'})
            response=connection.getresponse();data=response.read(16385)
            if response.status!=200 or len(data)>16384:raise ValueError('Running Hub health not confirmed')
            running=json.loads(data)
        finally:connection.close()
    else:running=health()
    if not running.get('ok') or running.get('revision')!=revision:
        raise ValueError('Running Hub does not match its installed source')
    if probe is None:
        def probe(port):
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=2) as stream:
                    return stream.recv(256).startswith(b'SSH-2.0-')
            except OSError:return False
    devices=[]
    for row in rows:
        raw=row.get('ssh_entry_port');port=int(raw or 0)
        if not 1<=port<=65535:raise ValueError('Invalid reverse SSH port in registry')
        online=bool(probe(port))
        devices.append({'id':row['id'],'reverse_ssh_available':online,
                        'next_step':'confirm_router_ssh_key_and_access' if online else 'wait_for_working_reverse_ssh'})
    if bridge.xray.read_bytes()!=before or sha(source.read_bytes())!=revision:
        raise ValueError('Hub or reverse configuration changed during the check; repeat it')
    return {'ok':True,'revision':revision,'transport':inbound.get('streamSettings',{}).get('security','none'),
            'tls_certificate_valid':True,'routers':devices,'installed_or_changed':False}


def main():
    if os.geteuid()!=0:raise ValueError('Run the check as root')
    # Import is intentional: cryptography must exist before the signed bridge
    # can store temporary SSH access. No package installation happens here.
    from cryptography.fernet import Fernet
    Fernet.generate_key()
    result=inspect(Bridge())
    print(json.dumps(result,ensure_ascii=False,indent=2))
    print('FLEET_EXISTING_VPS_PREFLIGHT_OK')


if __name__=='__main__':
    try:main()
    except Exception as error:
        # Do not echo command stderr, environment, profiles or secret paths.
        print('FLEET_PREFLIGHT_FAILED: '+type(error).__name__+': '+str(error)[:240],file=sys.stderr)
        raise SystemExit(1)
