#!/usr/bin/env python3
"""Prepare a signed, LOCAL ONLY v125 fleet control update; never deploy/publish."""
import argparse
import ast
import hashlib
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--sequence',type=int,default=1250005)
    parser.add_argument('--controls-only',action='store_true',help='Keep the installed signed router payload unchanged')
    args=parser.parse_args();output=args.output.resolve()
    if output.exists():raise ValueError('Control bundle target must be new')
    ci=load('fleet_control_copy',ROOT/'scripts/run-fleet-ci.py')
    with tempfile.TemporaryDirectory(prefix='fleet-control-source-') as temp:
        source=Path(temp)/'source';ci.copy_source(ROOT,source)
        core=source/'vps/owrt-remote-hub.py';data=core.read_bytes().replace(b'\r\n',b'\n')
        marker=b'HUB_FLEET_MIGRATION_READY = False';ready=b'HUB_FLEET_MIGRATION_READY = True'
        if data.count(marker)+data.count(ready)!=1:raise ValueError('Expected one explicit fleet readiness flag')
        core.write_bytes(data.replace(marker,ready,1))
        output.mkdir(parents=True)
        subprocess.run([sys.executable,str(ROOT/'scripts/sign-hub-release.py'),'--source',str(source),
                        '--key',str(args.key.resolve()),'--sequence',str(args.sequence),'--output',str(output)],check=True,timeout=40)
        for name in (*ci.VPS_FILES,'fleet-preflight.py','hub_fleet_local.py'):
            if name not in {'owrt-remote-hub.py','mobile_api.py','log-maintenance.py','router-models.json','hub_import.py',
                            'hub_fleet_migration.py','hub_fleet_api.py','hub_fleet_driver.py','hub_fleet_bootstrap.py','update-public-key.pem'}:
                (output/name).write_bytes((ROOT/'vps'/name).read_bytes().replace(b'\r\n',b'\n'))
        if args.controls_only:
            print('LOCAL_SIGNED_FLEET_CONTROL_BUNDLE_READY; installed router payload unchanged')
            print(str(output));return
        router=output/'router-payload';router.mkdir()
        for name in ('router-update.manifest','router-update.manifest.sig'):shutil.copyfile(ROOT/name,router/name)
        bootstrap=load('fleet_control_payload',ROOT/'vps/hub_fleet_bootstrap.py')
        for name in bootstrap.FILES:
            destination=router/'files'/name;destination.parent.mkdir(parents=True,exist_ok=True)
            value=(ROOT/'files'/name).read_bytes()
            destination.write_bytes(value if name.endswith('.sig') else value.replace(b'\r\n',b'\n'))
        public=(ROOT/'vps/update-public-key.pem').read_bytes().replace(b'\r\n',b'\n')
        if (output/'update-public-key.pem').read_bytes()!=public:raise ValueError('Signing key does not match project trust')
        manifest=(router/'router-update.manifest').read_bytes()
        bootstrap.Payload.load(router,hashlib.sha256(manifest).hexdigest(),public)
        print('LOCAL_SIGNED_FLEET_CONTROL_BUNDLE_READY')
        print(str(output))


if __name__=='__main__':main()
