#!/usr/bin/env python3
"""Run fleet VM checks in an isolated source copy with a disposable signing key.

Downloads are pinned to SHA256. Neither a project signing secret nor a production
host is accepted. The source checkout and its signing keys remain untouched.
"""
import argparse
import ast
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT=Path(__file__).resolve().parents[1]
IMAGE_URL='https://downloads.openwrt.org/releases/25.12.6/targets/x86/64/openwrt-25.12.6-x86-64-generic-ext4-combined.img.gz'
IMAGE_SHA='f8538784d0288b4133a99ac2a68443e4922ffde6343e80df56a5882364b9d499'
XRAY_URL='https://github.com/XTLS/Xray-core/releases/download/v26.10.21/Xray-linux-64.zip'
XRAY_SHA='0eec3ed4163c273d8c8bf821f7d219e257921cf584aa3fb970715e458e631978'
VPS_FILES=('owrt-remote-hub.py','mobile_api.py','log-maintenance.py','router-models.json','hub_import.py',
    'hub_fleet_migration.py','hub_fleet_api.py','hub_fleet_driver.py','hub_fleet_bootstrap.py',
    'hub_release.py','hub_extensions.py','hub_fleet_entry.py','owrt-remote-run.sh',
    'owrt-remote-fleet.service','hub_legacy_bridge.py','update-public-key.pem')
SCRIPTS=('test-fleet-end-to-end-vm.py','embed-security-bridge.py','router-update-manifest.py','router-download.sh','sign-router-manifest.py')


def sha(data):return hashlib.sha256(data).hexdigest()


def validate_receipt(receipt,scenario):
    if receipt.get('ok') is not True or receipt.get('actual_openwrt') is not True:
        raise ValueError('Missing complete OpenWrt VM receipt')
    if scenario=='rearm-lock':
        if not all(receipt.get(name) is True for name in ('actual_flock','old_flock_w_failure_reproduced',
                   'portable_thirty_second_wait_passed','working_uci_preserved')):
            raise ValueError('Incomplete BusyBox lock compatibility receipt')
        return
    if receipt.get('routers')!=2 or receipt.get('actual_xray') is not True:
        raise ValueError('Missing complete two-router Xray receipt')
    if scenario=='selection' and receipt.get('empty_cards_skipped')!=4:
        raise ValueError('Selection receipt must preserve and skip four empty cards')
    if scenario=='recovery' and receipt.get('recovered_failed_trial') is not True:
        raise ValueError('Recovery receipt must confirm the retried failed trial')


def download(url,digest,destination,limit):
    if destination.exists() and sha(destination.read_bytes())==digest:return
    destination.parent.mkdir(parents=True,exist_ok=True)
    pending=destination.with_suffix(destination.suffix+'.download')
    try:
        request=urllib.request.Request(url,headers={'User-Agent':'OWRT-Hub-fleet-CI/1'})
        with urllib.request.urlopen(request,timeout=45) as response,pending.open('wb') as stream:
            if not response.geturl().startswith('https://'):raise ValueError('HTTPS fixture required')
            count=0
            while chunk:=response.read(1048576):
                count+=len(chunk)
                if count>limit:raise ValueError('Fixture exceeded its download bound')
                stream.write(chunk)
        if sha(pending.read_bytes())!=digest:raise ValueError('Fixture SHA256 mismatch')
        pending.replace(destination)
    finally:pending.unlink(missing_ok=True)


def copy_source(source,directory):
    # A local shared object store gives git show the immutable v125 reference,
    # without fetching a branch, changing a ref, or committing local edits.
    env=dict(os.environ);env['GIT_CONFIG_COUNT']='0'
    subprocess.run(['git','clone','--quiet','--shared','--no-checkout',str(source),str(directory)],
                   check=True,timeout=30,env=env)
    for parent,names in (('vps',VPS_FILES),('scripts',SCRIPTS),('tests',('hub_http_fixture.py','test_fleet_driver.py')),
                        ('package/luci-app-owrt-remote',('Makefile',))):
        (directory/parent).mkdir(parents=True,exist_ok=True)
        for name in names:shutil.copyfile(source/parent/name,directory/parent/name)
    (directory/'tests/__init__.py').write_bytes(b'')
    shutil.copytree(source/'files',directory/'files')
    # A shallow Actions checkout can expose the fetched historical commit in
    # its own object database without making its tree usable in a shared clone.
    # Materialize only pinned legacy fixture files before leaving that checkout.
    tree=ast.parse((source/'scripts/test-fleet-end-to-end-vm.py').read_bytes())
    constants={}
    for node in tree.body:
        if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name):
            name=node.targets[0].id
            if name in {'REFERENCE','REFERENCE_SHA'}:constants[name]=ast.literal_eval(node.value)
            if name=='LEGACY_FILES':
                constants[name]={ast.literal_eval(k):(constants[v.id] if isinstance(v,ast.Name) else ast.literal_eval(v))
                                 for k,v in zip(node.value.keys,node.value.values)}
    for name,digest in constants['LEGACY_FILES'].items():
        result=subprocess.run(['git','show',constants['REFERENCE']+':'+name],cwd=source,env=env,
                              capture_output=True,timeout=20)
        target=directory/'tests/fixtures/published-v125'/name
        target.parent.mkdir(parents=True,exist_ok=True)
        if result.returncode:
            # Historical fixture pin, intentionally not the standalone repo: these
            # published v125 artefacts live only in the commit that shipped them,
            # and the standalone repository never contained that commit. The
            # download is still checked against the recorded SHA-256 above.
            download('https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/'+
                     constants['REFERENCE']+'/'+name,digest,target,4194304)
        else:
            if sha(result.stdout)!=digest:raise ValueError('Published v125 fixture checksum mismatch: '+name)
            target.write_bytes(result.stdout)


def prepare_source(source,directory):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    copy_source(source,directory)
    key=Ed25519PrivateKey.generate()
    private=directory/'.fixture-signing-key.pem'
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    private.chmod(0o600)
    public=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
    (directory/'vps/update-public-key.pem').write_bytes(public)
    subprocess.run([sys.executable,str(directory/'scripts/embed-security-bridge.py')],check=True,timeout=30)
    subprocess.run([sys.executable,str(directory/'scripts/router-update-manifest.py')],check=True,timeout=30)
    subprocess.run([sys.executable,str(directory/'scripts/sign-router-manifest.py'),'--key',str(private)],check=True,timeout=30)
    subprocess.run([sys.executable,str(directory/'scripts/router-update-manifest.py'),'--check'],check=True,timeout=30)
    return private


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario',choices=('complete','rollback','selection','recovery','rearm-lock'),required=True)
    parser.add_argument('--qemu',type=Path)
    parser.add_argument('--host-xray',type=Path,help='Optional existing local Windows fixture for checking this runner')
    parser.add_argument('--cache',type=Path,default=ROOT/'.test-output/fleet-ci-cache')
    parser.add_argument('--report-dir',type=Path,default=ROOT/'.test-output/fleet-ci-results')
    parser.add_argument('--prepare-only',action='store_true')
    args=parser.parse_args()
    (ROOT/'.test-output').mkdir(exist_ok=True)
    cache=args.cache.resolve();report=args.report_dir.resolve()/args.scenario
    report.mkdir(parents=True,exist_ok=True)
    (report/'result.json').unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='owrt-fleet-ci-',dir=ROOT/'.test-output') as temp:
        directory=Path(temp)/'source';key=prepare_source(ROOT,directory)
        if args.prepare_only:
            print('ISOLATED_FLEET_SOURCE_AND_DISPOSABLE_KEY_OK');return
        if not args.qemu or not args.qemu.is_file():raise ValueError('QEMU executable required')
        image=cache/'openwrt.img.gz';archive=cache/'Xray-linux.zip'
        download(IMAGE_URL,IMAGE_SHA,image,33554432)
        download(XRAY_URL,XRAY_SHA,archive,67108864)
        tools=directory/'.test-output/ci-tools';tools.mkdir(parents=True)
        with gzip.open(image,'rb') as compressed,(tools/'openwrt.img').open('wb') as output:
            shutil.copyfileobj(compressed,output)
        shutil.copyfile(archive,tools/'Xray-linux.zip')
        with zipfile.ZipFile(archive) as package:(tools/'xray').write_bytes(package.read('xray'))
        (tools/'xray').chmod(0o755)
        # Linux CI runs both Hub and Xray as real Linux processes. The VM
        # harness still adapts systemd calls; the separate Ubuntu suite covers
        # actual systemd behavior. Release signing secrets never enter this job.
        host_xray=tools/'xray'
        if args.host_xray:
            supplied=args.host_xray.resolve()
            if not supplied.is_file() or not supplied.is_relative_to((ROOT/'.test-output').resolve()):
                raise ValueError('Only an existing local .test-output Xray fixture is eligible')
            host_xray=tools/'xray.exe';shutil.copyfile(supplied,host_xray)
        elif sys.platform!='linux':raise ValueError('Linux or an explicit local host Xray test fixture required')
        command=[sys.executable,'-W','ignore::SyntaxWarning',str(directory/'scripts/test-fleet-end-to-end-vm.py'),
            '--scenario',args.scenario,'--qemu',str(args.qemu.resolve()),'--image',str(tools/'openwrt.img'),
            '--host-xray',str(host_xray),'--linux-xray-archive',str(tools/'Xray-linux.zip'),
            '--linux-xray-sha256',XRAY_SHA,'--key',str(key)]
        result=subprocess.run(command,cwd=directory,timeout=1500,check=False)
        output=directory/('.test-output/fleet-end-to-end-vm'+('-'+args.scenario if args.scenario!='complete' else ''))
        # Upload only public receipts. Never the temporary source, private
        # signing key, VM disks, SSH keys, access vault or bootstrap profiles.
        for name in ('result.json','events.jsonl','tested-release.json','tested-release.sig',
                     'node-1-package-prepare.log','node-2-package-prepare.log'):
            path=output/name
            if path.is_file():shutil.copyfile(path,report/name)
        if result.returncode:raise RuntimeError('Fleet VM scenario failed: '+args.scenario)
        receipt=json.loads((report/'result.json').read_bytes())
        validate_receipt(receipt,args.scenario)
        print('ISOLATED_FLEET_CI_'+args.scenario.upper()+'_OK')


if __name__=='__main__':main()
