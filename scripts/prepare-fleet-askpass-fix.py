#!/usr/bin/env python3
"""Create a reviewable signed helper repair; private key remains on the PC."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
from cryptography.hazmat.primitives import serialization

ROOT=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--key',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
args=parser.parse_args()
spec=importlib.util.spec_from_file_location('repair_assets',ROOT/'vps/fleet-askpass-repair.py')
repair=importlib.util.module_from_spec(spec);spec.loader.exec_module(repair)
data={'fleet-askpass-repair.py':(ROOT/'vps/fleet-askpass-repair.py').read_bytes().replace(b'\r\n',b'\n'),
      'ssh':repair.WRAPPER,'ssh-askpass':repair.PASSWORD_HELPER,'askpass.conf':repair.UNIT}
private=serialization.load_pem_private_key(args.key.read_bytes(),password=None)
public=private.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
if public!=(ROOT/'vps/update-public-key.pem').read_bytes().replace(b'\r\n',b'\n'):raise ValueError('Wrong project signing key')
args.output.mkdir(parents=True,exist_ok=False)
for name,value in data.items():(args.output/name).write_bytes(value)
manifest=json.dumps({'schema':1,'files':{name:hashlib.sha256(value).hexdigest() for name,value in data.items()}},sort_keys=True).encode()
(args.output/'manifest.json').write_bytes(manifest);(args.output/'manifest.sig').write_bytes(private.sign(manifest))
print('SIGNED_FLEET_ASKPASS_REPAIR_READY')
