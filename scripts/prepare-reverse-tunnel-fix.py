#!/usr/bin/env python3
"""Prepare a new frozen signed Hub-only reverse firewall fix, without publishing."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from cryptography.hazmat.primitives import serialization

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key',type=Path,required=True)
    parser.add_argument('--output',type=Path,default=ROOT/'.local-hub/reverse-tunnel-s1260016')
    args=parser.parse_args()
    if args.output.exists():raise SystemExit('This reviewed bundle already exists; use a new signed sequence for changed source')
    recipe=(ROOT/'package/luci-app-owrt-remote/Makefile').read_text(encoding='utf-8')
    source_revision=int(re.search(r'PKG_VERSION:=(\d+)',recipe)[1])*10000+int(re.search(r'PKG_RELEASE:=(\d+)',recipe)[1])
    if source_revision!=1260009:raise SystemExit('The local installer is bound to source v126-r9')
    # Hub-only changes advance trust without rebuilding unchanged router packages.
    sequence=1260016
    key=serialization.load_pem_private_key(args.key.read_bytes(),password=None)
    public=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
    if public!=(ROOT/'vps/update-public-key.pem').read_bytes().replace(b'\r\n',b'\n'):raise SystemExit('Signing key differs from project trust')
    for script in ('embed-hub-language.py','embed-file-manager.py','router-update-manifest.py','embed-mobile-api.py'):
        subprocess.run([sys.executable,str(ROOT/'scripts'/script),'--check'],check=True,timeout=30)
    subprocess.run([sys.executable,str(ROOT/'scripts/sign-hub-release.py'),'--key',str(args.key),'--sequence',str(sequence),'--output',str(args.output)],check=True,timeout=60)
    raw=(args.output/'hub-release.json').read_bytes();info=json.loads(raw)
    key.public_key().verify((args.output/'hub-release.sig').read_bytes(),raw)
    for name,item in info['files'].items():
        value=(args.output/name).read_bytes()
        if len(value)!=item['size'] or hashlib.sha256(value).hexdigest()!=item['sha256']:raise SystemExit('Signed component differs: '+name)
    print('REVERSE_TUNNEL_SIGNED_LOCAL_BUNDLE_READY='+str(args.output))


if __name__=='__main__':main()
