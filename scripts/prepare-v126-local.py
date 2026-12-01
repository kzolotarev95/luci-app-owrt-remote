#!/usr/bin/env python3
"""Prepare signed local v126 sources for review; no release packages or push."""
import argparse
import hashlib
import importlib.util
from pathlib import Path
import shutil
import re
import subprocess
import sys
from cryptography.hazmat.primitives import serialization

ROOT=Path(__file__).resolve().parents[1]


def prepare(output,key):
    private=serialization.load_pem_private_key(key.read_bytes(),None)
    public=private.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
    if public!=(ROOT/'vps/update-public-key.pem').read_bytes().replace(b'\r\n',b'\n'):
        raise ValueError('Signing key differs from project trust')
    output.mkdir(parents=True,exist_ok=False)
    router=output/'router';router.mkdir()
    for name in ('router-update.manifest','router-update.manifest.sig'):
        shutil.copyfile(ROOT/name,router/name)
    spec=importlib.util.spec_from_file_location('v126_inventory',ROOT/'scripts/router-update-manifest.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    for name in module.FILES:
        data=(ROOT/'files'/name).read_bytes()
        if not name.endswith('.sig'):data=data.replace(b'\r\n',b'\n')
        path=router/'files'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
    script=(ROOT/'scripts/router-v126-local.sh').read_bytes().replace(b'\r\n',b'\n')
    (router/'install.sh').write_bytes(script)
    raw=('OWRT_LOCAL_ROUTER_V126 1\n'+hashlib.sha256(script).hexdigest()+'  install.sh\n'+
         hashlib.sha256((router/'router-update.manifest').read_bytes()).hexdigest()+'  router-update.manifest\n').encode()
    (router/'local.manifest').write_bytes(raw);(router/'local.manifest.sig').write_bytes(private.sign(raw))
    recipe=(ROOT/'package/luci-app-owrt-remote/Makefile').read_text(encoding='utf-8')
    sequence=int(re.search(r'PKG_VERSION:=(\d+)',recipe)[1])*10000+int(re.search(r'PKG_RELEASE:=(\d+)',recipe)[1])
    subprocess.run([sys.executable,str(ROOT/'scripts/sign-hub-release.py'),'--key',str(key),'--sequence',str(sequence),
                    '--output',str(output/'hub')],check=True,timeout=60)
    print('V126_LOCAL_SIGNED_SOURCES_READY='+str(output))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();prepare(args.output,args.key)
