param(
    [string]$Vps = 'root@13.143.167.219',
    [Parameter(Mandatory = $true)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$')][string]$ServerName,
    [ValidateSet('Check','Apply','Activate','Rollback')][string]$Action = 'Check',
    [switch]$PrepareOnly
)
$ErrorActionPreference = 'Stop'
$RemoteTool = @'
import json
from contextlib import closing
import os
from pathlib import Path
import shutil
import ssl
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.security-tls-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)

def configure(action, server_name, root=Path('/')):
    env = root / 'etc/owrt-remote/hub.env'
    hook = root / 'etc/letsencrypt/renewal-hooks/deploy/owrt-remote-reverse-tls.sh'
    backup = root / 'root/owrt-remote-tls-before-security-v125'
    if action == 'Rollback':
        if not (backup / 'complete').exists(): raise RuntimeError('TLS configuration backup not found')
        if (backup / 'absent').exists(): env.unlink(missing_ok=True)
        else: atomic(env, (backup / 'hub.env').read_bytes())
        if (backup / 'hook.absent').exists(): hook.unlink(missing_ok=True)
        elif (backup / 'hook').exists(): atomic(hook, (backup / 'hook').read_bytes()); hook.chmod(0o700)
        print('TLS_ENV_ROLLBACK_OK; restart Hub to load restored environment')
        return
    cert = root / 'etc/letsencrypt/live' / server_name / 'fullchain.pem'
    key = cert.with_name('privkey.pem')
    if not cert.is_file() or not key.is_file(): raise RuntimeError('Certbot certificate/key missing under '+str(cert.parent))
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
    for args in (['x509','-in',str(cert),'-noout','-checkend','86400'],
                 ['x509','-in',str(cert),'-noout','-checkhost',server_name],
                 ['verify','-CApath',str(root/'etc/ssl/certs'),'-untrusted',str(cert),str(cert)]):
        result = subprocess.run(['openssl', *args], capture_output=True, timeout=15)
        if result.returncode: raise RuntimeError('Certificate validity/name/trust check failed: '+(result.stdout+result.stderr).decode(errors='replace')[:300])
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with client.open('http://127.0.0.1:8088/health?panel-update=1', timeout=5) as response:
        if not json.loads(response.read(4096)).get('ok'): raise RuntimeError('Current Hub health failed')
    if root == Path('/'):
        pid = subprocess.check_output(['systemctl','show','owrt-remote','-p','MainPID','--value'],timeout=10,text=True).strip()
        if not pid.isdigit() or int(pid)<1: raise RuntimeError('Hub systemd service is not running')
        process_env = dict(item.split(b'=',1) for item in Path('/proc/'+pid+'/environ').read_bytes().split(b'\0') if b'=' in item)
        for key, expected in [('OWRT_REMOTE_STATE_DIR','/var/lib/owrt-remote'),('OWRT_REMOTE_DB','/var/lib/owrt-remote/hub.db')]:
            if process_env.get(key.encode(),expected.encode()).decode()!=expected:
                raise RuntimeError('Custom '+key+' requires a reviewed migration; no files changed')
        start = subprocess.check_output(['systemctl','show','owrt-remote-xray','-p','ExecStart','--value'],timeout=10,text=True)
        if '/etc/xray/owrt-remote.json' not in start:
            raise RuntimeError('Xray uses a custom config/service; no files changed')
        with closing(sqlite3.connect('file:/var/lib/owrt-remote/hub.db?mode=ro',uri=True)) as db:
            count=db.execute('select count(*) from routers where coalesce(deleted_at,0)=0').fetchone()[0]
        print('Active router records: '+str(count)+'; each agent needs new individual settings')
    config = root / 'etc/xray/owrt-remote.json'
    current = json.loads(config.read_bytes())
    managed = [item for item in current.get('inbounds',[]) if item.get('tag')=='owrt-remote-vless' and item.get('protocol')=='vless']
    if len(managed)!=1 or managed[0].get('streamSettings',{}).get('network','tcp')!='tcp':
        raise RuntimeError('Expected one managed TCP VLESS inbound; manual transport review required')
    if action == 'Apply':
        if env.is_symlink(): raise RuntimeError('Refusing symlink hub.env')
        if not (backup/'complete').exists():
            backup.mkdir(mode=0o700, parents=True, exist_ok=True)
            if env.exists(): atomic(backup/'hub.env', env.read_bytes())
            else: atomic(backup/'absent', b'absent\n')
            if hook.exists(): atomic(backup/'hook', hook.read_bytes())
            else: atomic(backup/'hook.absent', b'absent\n')
            atomic(backup/'complete', b'complete\n')
        values = {'OWRT_REMOTE_REVERSE_TLS_CERT':str(cert), 'OWRT_REMOTE_REVERSE_TLS_KEY':str(key),
                  'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':server_name, 'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'0'}
        lines = env.read_text(encoding='utf-8').splitlines() if env.exists() else []
        lines = [line for line in lines if line.strip().split('=',1)[0] not in values]
        atomic(env, ('\n'.join(lines+[k+'='+v for k,v in values.items()])+'\n').encode())
        atomic(hook, b'#!/bin/sh\nset -eu\nif systemctl is-active --quiet owrt-remote-xray; then systemctl try-restart owrt-remote-xray; fi\n')
        hook.chmod(0o700)
    if action == 'Activate':
        import ast
        source = root / 'opt/owrt-remote/owrt-remote-hub.py'
        tree = ast.parse(source.read_bytes())
        revision = next((ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign)
                         and any(isinstance(t,ast.Name) and t.id=='HUB_SECURITY_REVISION' for t in n.targets)), 0)
        if revision < 1: raise RuntimeError('Install the security Hub before activating reverse TLS')
        binary = shutil.which('xray') or '/usr/local/bin/xray'
        config.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix='.security-xray-', suffix='.json', dir=config.parent)
        os.close(fd)
        candidate = Path(temp)
        previous = config.read_bytes() if config.exists() else None
        changed = False
        try:
            # Change only the managed reverse transport. Keep existing client
            # identities, local ports, routing and administrator hardening.
            stream = managed[0].setdefault('streamSettings',{})
            stream['security']='tls'
            tls=stream.setdefault('tlsSettings',{})
            tls.setdefault('minVersion','1.2')
            tls['certificates']=[{'certificateFile':str(cert),'keyFile':str(key)}]
            candidate.write_text(json.dumps(current,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            subprocess.run([binary,'run','-test','-config',str(candidate)],check=True,timeout=30,capture_output=True)
            if previous is not None and not (backup/'xray-before-activation.json').exists():
                atomic(backup/'xray-before-activation.json', previous)
            atomic(config, candidate.read_bytes()); changed=True
            subprocess.run(['systemctl','restart','owrt-remote-xray'],check=True,timeout=35,capture_output=True)
            time.sleep(2)
            subprocess.run(['systemctl','is-active','--quiet','owrt-remote-xray'],check=True,timeout=10,capture_output=True)
        except Exception:
            if changed:
                if previous is None: config.unlink(missing_ok=True)
                else: atomic(config, previous)
                subprocess.run(['systemctl','restart','owrt-remote-xray'],timeout=35,capture_output=True)
            raise
        finally:
            candidate.unlink(missing_ok=True)
    print('SECURITY_TLS_'+action.upper()+'_OK server='+server_name)
    print('Backup: '+str(backup) if action in ('Apply','Activate') else 'Read-only: no configuration changed')

if __name__ == '__main__':
    configure(sys.argv[1], sys.argv[2])
'@
if ($PrepareOnly) { Write-Output $RemoteTool; return }
$RemoteTool | ssh -T -o ConnectTimeout=15 $Vps "python3 - '$Action' '$ServerName'"
if ($LASTEXITCODE -ne 0) { throw 'TLS preparation was not confirmed. Do not start the security migration.' }
