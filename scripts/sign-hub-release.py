#!/usr/bin/env python3
"""Prepare reviewable signed Hub release artifacts locally; never publishes."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key', type=Path, required=True)
    parser.add_argument('--sequence', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--generate-key', action='store_true')
    parser.add_argument('--source',type=Path,default=ROOT,help='Explicit local source copy for a control candidate')
    args = parser.parse_args()
    source=args.source.resolve()
    if 'HUB_LANGUAGE_BUNDLE' in (source/'vps/owrt-remote-hub.py').read_text(encoding='utf-8'):
        subprocess.run([sys.executable,str(source/'scripts/embed-hub-language.py'),'--check'],check=True,timeout=20)
    subprocess.run([sys.executable,str(source/'scripts/embed-security-bridge.py'),'--check'],check=True,timeout=20)
    if 'HUB_FILE_MANAGER_BUNDLE' in (source/'vps/owrt-remote-hub.py').read_text(encoding='utf-8'):
        subprocess.run([sys.executable,str(source/'scripts/embed-file-manager.py'),'--check'],check=True,timeout=20)
    if args.generate_key:
        if args.key.exists():
            raise SystemExit('Existing key will not be overwritten')
        args.key.parent.mkdir(parents=True, exist_ok=True)
        key = Ed25519PrivateKey.generate()
        args.key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        args.key.chmod(0o600)
    key = serialization.load_pem_private_key(args.key.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey) or args.sequence < 1:
        raise SystemExit('Ed25519 key and positive sequence required')
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    args.output.mkdir(parents=True, exist_ok=True)
    files = {}
    for name in ('owrt-remote-hub.py', 'mobile_api.py', 'log-maintenance.py', 'router-models.json', 'hub_import.py', 'hub_fleet_migration.py', 'hub_fleet_api.py', 'hub_fleet_driver.py', 'hub_fleet_bootstrap.py'):
        data = (source / 'vps' / name).read_bytes().replace(b'\r\n', b'\n')
        if name.endswith('.py'):
            ast.parse(data)
        else:
            json.loads(data)
        (args.output / name).write_bytes(data)
        files[name] = {'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
    git_env=dict(os.environ)
    count=git_env.get('GIT_CONFIG_COUNT','0')
    if count.isdecimal() and any('GIT_CONFIG_VALUE_'+str(i) not in git_env for i in range(min(int(count),100))):
        git_env['GIT_CONFIG_COUNT']='0'
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=source,env=git_env,text=True,timeout=10).strip()
    if len(commit)!=40 or any(c not in '0123456789abcdef' for c in commit): raise SystemExit('Immutable source commit required')
    manifest = json.dumps({'schema': 1, 'sequence': args.sequence, 'source_revision':commit, 'files': files}, sort_keys=True,
                          separators=(',', ':')).encode()
    (args.output / 'hub-release.json').write_bytes(manifest)
    (args.output / 'hub-release.sig').write_bytes(key.sign(manifest))
    (args.output / 'update-public-key.pem').write_bytes(public)
    print('Signed release artifacts prepared; public key SHA256: ' + hashlib.sha256(public).hexdigest())


if __name__ == '__main__':
    main()
