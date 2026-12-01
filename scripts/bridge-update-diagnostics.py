#!/usr/bin/env python3
"""Read-only, secret-free classification of a failed legacy Hub update."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import urllib.error
import urllib.request

STATE=Path('/var/lib/owrt-remote')
APP=Path('/opt/owrt-remote')

def read(path,limit=4194304):
    if path.is_symlink() or not path.is_file():return {}
    with path.open('rb') as stream:data=stream.read(limit+1)
    if len(data)>limit:return {}
    try:value=json.loads(data)
    except (ValueError,UnicodeDecodeError):return {}
    return value if isinstance(value,dict) else {}

def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else ''

def code(value,allowed):return value if value in allowed else 'unknown'


def refresh_bridge_checks(fleet,record,base,installed):
    """Exact gates from Entry.verified; report booleans, never journal secrets."""
    checks={
        'migration_bridge_present':bool(record),
        'migration_bridge_schema_supported':record.get('schema')==1,
        'migration_bridge_ready':record.get('stage')=='ready',
        'base_bridge_ready':base.get('stage')=='ready',
        'bridge_job_ids_match':bool(record.get('job_id')) and record.get('job_id')==base.get('job_id'),
        'bridge_campaign_matches':bool(record.get('campaign')) and record.get('campaign')==fleet.get('id'),
        'bridge_revision_matches_state':bool(record.get('target_revision')) and record.get('target_revision')==fleet.get('target_revision'),
        'bridge_revision_matches_installed':bool(installed) and record.get('target_revision')==installed,
    }
    return {'checks':checks,'failed_checks':[name for name,value in checks.items() if not value]}

def failures(job):
    """Classify the first crash, not the repetitive final missing-file crash."""
    started=job.get('started_at',0)
    if not isinstance(started,(int,float)) or started<1:return {}
    ident=job.get('id','')
    if not isinstance(ident,str) or not re.fullmatch('[a-f0-9]{32}',ident):return {}
    result={}
    allowed={'owrt-remote-hub.py','router-models.json','mobile_api.py','hub_release.py','hub_import.py',
             'hub_extensions.py','hub_fleet_api.py','hub_fleet_migration.py','hub_fleet_driver.py','hub_fleet_bootstrap.py'}
    for label,unit in [('hub','owrt-remote'),('worker','owrt-remote-panel-update-'+ident)]:
        reply=subprocess.run(['journalctl','-u',unit,'--since','@'+str(int(started)-3),
                              '-n','3000','--no-pager','-o','json'],capture_output=True,timeout=15)
        entries=[]
        for line in reply.stdout.splitlines():
            try:message=json.loads(line).get('MESSAGE','')
            except ValueError:continue
            if not isinstance(message,str):continue
            match=re.match(r'(FileNotFoundError|PermissionError|ModuleNotFoundError|ImportError|NameError|AttributeError|TypeError|ValueError|RuntimeError|OSError):',message)
            if match:
                item={'exception':match[1]}
                names=[name for name in allowed if name in message]
                if names:item['components']=sorted(names)
                if match[1] in {'NameError','ModuleNotFoundError','AttributeError'}:
                    symbol=re.search(r"(?:name|module|attribute) '([A-Za-z0-9_.]+)'",message)
                    if symbol:item['symbol']=symbol[1]
                if not entries or item!=entries[-1]:entries.append(item)
            for text,category in [('timed out','timeout'),('Result: timeout','timeout'),('SIGTERM','terminated'),
                                  ('runtime time limit','runtime_limit'),('status=9/KILL','killed')]:
                if text in message:
                    item={'service_event':category}
                    if item not in entries:entries.append(item)
        result[label+'_first_failures']=entries[:8]
    return result

def main():
    job=read(STATE/'panel-update/job.json')
    bridge=read(STATE/'security-bridge/ready.json')
    fleet=read(STATE/'security-migration/state.json')
    source=APP/'owrt-remote-hub.py'
    data=source.read_bytes() if source.is_file() and not source.is_symlink() else b''
    nodes=fleet.get('nodes',{})
    if not isinstance(nodes,dict):nodes={}
    result={'diagnostic':'legacy_bridge_update','installed_revision':digest(source),
        'job_status':code(job.get('status'),{'starting','installing','restarting','succeeded','failed','rollback'}),
        'job_targets_installed':bool(job.get('revision') and job.get('revision')==digest(source)),
        'job_previous_is_installed':bool(job.get('previous_revision') and job.get('previous_revision')==digest(source)),
        'legacy_bridge_failure_message':'Переходная установка Hub не завершена' in str(job.get('message','')),
        'bridge_present':bool(bridge),'bridge_stage':code(bridge.get('stage'),{'preparing','ready','rolled_back'}),
        'bridge_job_matches':bool(bridge and bridge.get('job_id')==job.get('id')),
        'fleet_phase':code(fleet.get('phase'),{'preparing','waiting_access','waiting_devices','arming','activating',
            'trial','recovering','committing','retiring','complete','rolling_back','failed','bridge_reset'}),
        'commit_decided':fleet.get('commit_decided') is True,
        'device_attempts':sum(isinstance(n,dict) and bool(n.get('attempt_started')) for n in nodes.values()),
        'cryptography_system_available':importlib.util.find_spec('cryptography') is not None}
    result['local_refresh_bridge']=refresh_bridge_checks(fleet,read(STATE/'security-migration/bridge.json'),bridge,digest(source))
    revision=re.search(rb'(?m)^HUB_PACKAGE_RELEASE\s*=\s*([0-9]+)',data)
    result['package_release']=int(revision[1]) if revision else 1
    result['protected_updater']=b'HUB_SECURITY_REVISION = 1' in data
    result.update(failures(job))
    snapshots=sorted(STATE.glob('recovery-incomplete-update-*'),reverse=True)
    if snapshots:
        earlier=read(snapshots[0]/'job.json',16384)
        if earlier and earlier.get('id')!=job.get('id'):
            result['recovered_failed_attempt']={'status':code(earlier.get('status'),
                {'starting','installing','restarting','succeeded','failed','rollback'}),
                'target_was_same':earlier.get('revision')==job.get('revision'),
                **failures(earlier)}
    result['components_present']={name:(APP/name).is_file() for name in [
        'router-models.json','hub_release.py','hub_import.py','hub_extensions.py',
        'hub_fleet_migration.py','hub_fleet_api.py','hub_fleet_driver.py','hub_fleet_bootstrap.py']}
    for label,python in [('service_venv',APP/'venv/bin/python')]:
        if python.is_file():
            check=subprocess.run([str(python),'-B','-c',
                'import importlib.util;print(int(importlib.util.find_spec("cryptography") is not None))'],
                capture_output=True,timeout=15)
            result['cryptography_'+label+'_available']=check.returncode==0 and check.stdout.strip()==b'1'
    config=read(Path('/etc/xray/owrt-remote.json'))
    inbound=next((v for v in config.get('inbounds',[]) if isinstance(v,dict) and v.get('tag')=='owrt-remote-vless'),{})
    result['reverse_transport']=code(inbound.get('streamSettings',{}).get('security','none'),{'none','tls'})
    try:
        with urllib.request.urlopen('http://127.0.0.1:8088/health?panel-update=1',timeout=8) as reply:
            health=json.loads(reply.read(65536))
        result['running_matches_installed']=health.get('revision')==digest(source)
        result['panel_update_health']=health.get('ok') is True
    except (OSError,ValueError):result['panel_update_health']=False
    url='https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download/hub-release.json'
    try:
        with urllib.request.urlopen(url,timeout=15) as reply:release=json.loads(reply.read(16385))
        result['release_metadata_http']=200
        result['published_sequence']=release.get('sequence') if type(release.get('sequence')) is int else 0
        result['published_hub_matches_job']=release.get('files',{}).get('owrt-remote-hub.py',{}).get('sha256')==job.get('revision')
    except urllib.error.HTTPError as error:result['release_metadata_http']=error.code
    except (OSError,ValueError):result['release_metadata_http']='unavailable'
    print(json.dumps(result,ensure_ascii=False,indent=2))
    print('BRIDGE_UPDATE_READ_ONLY_OK')

if __name__=='__main__':main()
