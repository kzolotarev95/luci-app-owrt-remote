param(
    [string]$Vps = 'root@13.143.167.219',
    [string]$Router = 'root@192.168.2.1',
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$')][string]$ServerName = 'owrtzks95.duckdns.org',
    [ValidateSet('Check','Install','Status')][string]$Action = 'Check'
)
$ErrorActionPreference = 'Stop'
$Tls = Join-Path $PSScriptRoot 'prepare-security-tls.ps1'
$Hub = Join-Path $PSScriptRoot 'deploy-security-revision.ps1'
$Agent = Join-Path $PSScriptRoot 'deploy-router-security.ps1'
if ($Action -ne 'Status') {
    & $Tls -Vps $Vps -ServerName $ServerName -Action Check
    $RouterId = (& ssh -T -o ConnectTimeout=15 $Router 'uci -q get owrtremote.main.router_id' | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $RouterId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') { throw 'Could not read the installed router ID; no application files changed.' }
    $CheckId = @'
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect('file:/var/lib/owrt-remote/hub.db?mode=ro',uri=True)) as db:
    row=db.execute('select id from routers where id=? and coalesce(deleted_at,0)=0',(sys.argv[1],)).fetchone()
if not row: raise SystemExit('Router ID is not an active record in this VPS Hub')
print('Router record verified: '+row[0])
'@
    $CheckId | ssh -T -o ConnectTimeout=15 $Vps "python3 - '$RouterId'"
    if ($LASTEXITCODE -ne 0) { throw 'Router identity check failed; no application files changed.' }
    if ($Action -eq 'Check') { Write-Host 'SECURITY_MIGRATION_PREFLIGHT_OK (read only)'; return }
    $BackupFile = '/root/owrt-security-before-migration-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0,8) + '.tar.gz'
    & ssh -T -o ConnectTimeout=15 $Vps "/opt/owrt-remote/owrt-remote-run.sh backup --out $BackupFile"
    if ($LASTEXITCODE -ne 0) { throw 'Full Hub backup failed; migration was not started.' }
    Write-Host "Full Hub data backup: $BackupFile"
    & $Tls -Vps $Vps -ServerName $ServerName -Action Apply
    & $Hub -Vps $Vps -Action Install -SecurityMigration
    & $Agent -Router $Router -Vps $Vps -ServerName $ServerName -Action Install
    & $Tls -Vps $Vps -ServerName $ServerName -Action Activate
}
& ssh -T -o ConnectTimeout=15 $Vps 'set -e; curl --noproxy 127.0.0.1 -fsS http://127.0.0.1:8088/health?panel-update=1; systemctl is-active owrt-remote owrt-remote-xray'
if ($LASTEXITCODE -ne 0) { throw 'Hub/Xray health was not confirmed.' }
& ssh -T -o ConnectTimeout=15 $Router 'set -e; owrt-remote status; owrt-remote heartbeat'
if ($LASTEXITCODE -ne 0) { throw 'Router heartbeat was not confirmed.' }
$RouterId = (& ssh -T -o ConnectTimeout=15 $Router 'uci -q get owrtremote.main.router_id' | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $RouterId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') { throw 'Router identity was not confirmed.' }
$ProbeTool = @'
import http.client
from contextlib import closing
import json
import socket
import sqlite3
import sys
import time
with closing(sqlite3.connect('file:/var/lib/owrt-remote/hub.db?mode=ro',uri=True)) as db:
    row=db.execute('select entry_port,ssh_entry_port,last_seen,status_json from routers where id=? and coalesce(deleted_at,0)=0',(sys.argv[1],)).fetchone()
if not row or not row[2] or time.time()-row[2]>180: raise SystemExit('A fresh authenticated heartbeat was not confirmed')
print('AUTHENTICATED_HEARTBEAT_OK router='+sys.argv[1],flush=True)
if json.loads(row[3] or '{}').get('xray')!='running':
    print('Xray is stopped/unknown; start it through Settings Xray, then repeat Status. Tunnel checks skipped.')
    raise SystemExit(0)
print('Waiting for HTTP/SSH tunnels (up to 60s)...',flush=True)
deadline=time.monotonic()+60
while True:
    http_conn=None
    try:
        http_conn=http.client.HTTPConnection('127.0.0.1',int(row[0]),timeout=3)
        http_conn.request('GET','/')
        response=http_conn.getresponse(); code=response.status
        if code>=500: raise RuntimeError('Router HTTP returned '+str(code))
        with socket.create_connection(('127.0.0.1',int(row[1])),timeout=3) as ssh:
            if not ssh.recv(256).startswith(b'SSH-'): raise RuntimeError('SSH banner not received')
        print('ROUTER_TUNNELS_OK HTTP='+str(code)+' SSH=banner-received')
        break
    except (OSError,RuntimeError,http.client.HTTPException) as error:
        if time.monotonic()>=deadline: raise SystemExit('Tunnel verification failed: '+str(error))
        time.sleep(2)
    finally:
        if http_conn: http_conn.close()
'@
$ProbeTool | ssh -T -o ConnectTimeout=15 $Vps "python3 - '$RouterId'"
if ($LASTEXITCODE -ne 0) { throw 'End-to-end tunnel checks were not confirmed. See the result above.' }
Write-Host 'SECURITY_MIGRATION_STATUS_OK'
