#!/usr/bin/env python3
"""Sign a local campaign-preserving refresh. Never publishes or deploys."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from cryptography.hazmat.primitives import serialization

ROOT=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--key',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--sequence',type=int,default=1250006)
args=parser.parse_args()
if args.output.exists():raise ValueError('Output directory must be new')
spec=importlib.util.spec_from_file_location('selection_refresh_assets',ROOT/'vps/fleet-selection-refresh.py')
refresh=importlib.util.module_from_spec(spec);spec.loader.exec_module(refresh)
with tempfile.TemporaryDirectory(prefix='owrt-selection-sign-') as temp:
    bundle=Path(temp)/'bundle'
    subprocess.run([sys.executable,str(ROOT/'scripts/prepare-fleet-control.py'),'--key',str(args.key),
        '--output',str(bundle),'--sequence',str(args.sequence),'--controls-only'],check=True,timeout=120)
    args.output.mkdir(parents=True)
    for name in refresh.ASSETS:
        source=ROOT/'vps'/name if name=='fleet-selection-refresh.py' else bundle/name
        data=source.read_bytes()
        (args.output/name).write_bytes(data if name.endswith('.sig') else data.replace(b'\r\n',b'\n'))
private=serialization.load_pem_private_key(args.key.read_bytes(),password=None)
raw=json.dumps({'schema':1,'files':{name:hashlib.sha256((args.output/name).read_bytes()).hexdigest()
    for name in sorted(refresh.ASSETS)}},sort_keys=True).encode()
(args.output/'manifest.json').write_bytes(raw);(args.output/'manifest.sig').write_bytes(private.sign(raw))
print('LOCAL_SIGNED_FLEET_SELECTION_FIX_READY')
