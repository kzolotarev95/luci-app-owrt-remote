#!/usr/bin/env python3
"""Server fleet tests in a disposable overlay of a LOCAL Ubuntu test VM.

SSH is hardcoded to loopback, a fresh overlay preserves the supplied base disk,
and the systemd/Xray test service exists only inside the guest. No real VPS or
router is contacted. The archive's expected SHA256 is a required argument.
"""
import argparse
import ast
import hashlib
import http.server
import io
import os
from pathlib import Path
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('qemu','disk','key','xray-archive'): parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--seed',type=Path,help='Optional existing cloud-init fixture for a pristine cloud disk')
    parser.add_argument('--icount',action=argparse.BooleanOptionalAction,default=True,
                        help='Use deterministic TCG timer emulation; required by the tested Ubuntu kernel on Windows')
    parser.add_argument('--bootstrap-tests',action='store_true',help='Also test first-agent signatures and real SSH password/host-key checks')
    parser.add_argument('--bootstrap-only',action='store_true',help='Focused repeat of the SSH/payload suite, without repeating the completed driver/maintenance suites')
    parser.add_argument('--bridge-only',action='store_true',help='Focused published-v125 adapter/signature/rollback contract, with disposable system calls')
    parser.add_argument('--panel-only',action='store_true',help='Repeat only the real owner HTTP check/start flow of the published v125 updater')
    parser.add_argument('--candidate-commit',type=str,
                        help='Package vps/ files from this commit (e.g. fd2afe1) instead of the working tree')
    parser.add_argument('--two-hop',action='store_true',
                        help='Also run the signed v125-r9 -> v126-r10 hop-2 test with login/DB/heartbeat checks')
    parser.add_argument('--xray-sha256',required=True)
    args=parser.parse_args()
    if args.two_hop:
        args.bridge_only=True
        if not args.candidate_commit: args.candidate_commit='fd2afe1'
    if args.panel_only: args.bridge_only=True
    if args.bridge_only and (args.bootstrap_tests or args.bootstrap_only): raise SystemExit('Choose one focused VM suite')
    if args.bootstrap_only: args.bootstrap_tests=True
    # Existing test data is the only eligible backing store or SSH identity.
    for path in (args.disk,args.key,args.xray_archive):
        if not path.resolve().is_relative_to((ROOT/'.test-output').resolve()):
            raise SystemExit('Only workspace .test-output fixtures may be used')
    if args.seed and not args.seed.resolve().is_relative_to((ROOT/'.test-output').resolve()):
        raise SystemExit('Only workspace .test-output cloud-init fixtures may be used')
    data=args.xray_archive.read_bytes()
    if hashlib.sha256(data).hexdigest()!=args.xray_sha256: raise SystemExit('Xray fixture checksum mismatch')
    with zipfile.ZipFile(io.BytesIO(data)) as archive: binary=archive.read('xray')
    output=ROOT/('.test-output/fleet-two-hop-ubuntu' if args.two_hop else
                 '.test-output/fleet-legacy-panel-ubuntu' if args.panel_only else
                 '.test-output/fleet-legacy-bridge-ubuntu' if args.bridge_only else
                 '.test-output/fleet-bootstrap-ssh-ubuntu' if args.bootstrap_only else
                 '.test-output/fleet-bootstrap-ubuntu' if args.bootstrap_tests else '.test-output/fleet-server-ubuntu')
    output.mkdir(parents=True,exist_ok=True)
    for marker in ('result.txt','driver-result.txt','maintenance-result.txt','bootstrap-result.txt','bridge-result.txt'):
        (output/marker).unlink(missing_ok=True)
    (output/'serial.log').unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='owrt-fleet-ubuntu-') as directory:
        work=Path(directory); disk=work/'disk.qcow2'
        subprocess.run([str(args.qemu.with_name('qemu-img.exe' if os.name=='nt' else 'qemu-img')),
                        'create','-f','qcow2','-F','qcow2','-b',str(args.disk.resolve()),str(disk)],
                       check=True,capture_output=True,timeout=30)
        payload=work/'payload.tar'
        with tarfile.open(payload,'w') as archive:
            def add(name,blob,mode=0o600):
                info=tarfile.TarInfo(name); info.size=len(blob); info.mode=mode
                archive.addfile(info,io.BytesIO(blob))
            def vps_bytes(name):
                if args.candidate_commit:
                    return subprocess.check_output(['git','show',args.candidate_commit+':vps/'+name],
                                                   cwd=ROOT).replace(b'\r\n',b'\n')
                return (ROOT/'vps'/name).read_bytes().replace(b'\r\n',b'\n')
            for name in ('owrt-remote-hub.py','hub_fleet_migration.py','hub_fleet_api.py','hub_fleet_driver.py',
                         'hub_release.py','hub_import.py','hub_extensions.py','mobile_api.py','router-models.json',
                         'hub_fleet_bootstrap.py','hub_fleet_entry.py',
                         'log-maintenance.py','update-public-key.pem'):
                add('vps/'+name,vps_bytes(name))
            add('tests/__init__.py',b'')
            for name in ('hub_http_fixture.py','test_fleet_driver.py','test_log_maintenance.py'):
                add('tests/'+name,(ROOT/'tests'/name).read_bytes().replace(b'\r\n',b'\n'))
            if args.bridge_only:
                for name in ('hub_legacy_bridge.py','owrt-remote-run.sh','owrt-remote-fleet.service'):
                    add('vps/'+name,vps_bytes(name))
                add('scripts/embed-security-bridge.py',(ROOT/'scripts/embed-security-bridge.py').read_bytes().replace(b'\r\n',b'\n'))
                for name in ('test_legacy_security_bridge.py','test_legacy_panel_update_flow.py'):
                    add('tests/'+name,(ROOT/'tests'/name).read_bytes().replace(b'\r\n',b'\n'))
                environment=dict(os.environ); environment['GIT_CONFIG_COUNT']='0'
                tree=ast.parse((ROOT/'tests/test_legacy_security_bridge.py').read_bytes())
                reference={node.targets[0].id:ast.literal_eval(node.value) for node in tree.body
                           if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
                           and node.targets[0].id in {'PUBLISHED_SOURCE_REVISION','PUBLISHED_SOURCE_SHA256'}}
                source=subprocess.check_output(['git','show',reference['PUBLISHED_SOURCE_REVISION']+':vps/owrt-remote-hub.py'],cwd=ROOT,env=environment)
                if hashlib.sha256(source).hexdigest()!=reference['PUBLISHED_SOURCE_SHA256']:
                    raise SystemExit('Immutable published v125 fixture changed')
                add('tests/fixtures/published-v125.py',source)
                add('tests/fixtures/published-v125.sha256',hashlib.sha256(source).hexdigest().encode())
            if args.two_hop:
                for commit in ('fd2afe1','c461dfc'):
                    for name in ('owrt-remote-hub.py','mobile_api.py','log-maintenance.py','router-models.json',
                                 'hub_import.py','hub_fleet_migration.py','hub_fleet_api.py','hub_fleet_driver.py',
                                 'hub_fleet_bootstrap.py','hub_release.py'):
                        add('fixtures/'+commit+'/'+name,
                            subprocess.check_output(['git','show',commit+':vps/'+name],cwd=ROOT).replace(b'\r\n',b'\n'))
                add('tests/test_two_hop_v126.py',(ROOT/'tests/test_two_hop_v126.py').read_bytes().replace(b'\r\n',b'\n'))
                add('scripts/install-hub-v126.py',(ROOT/'scripts/install-hub-v126.py').read_bytes().replace(b'\r\n',b'\n'))
            if args.bootstrap_tests:
                add('tests/test_fleet_bootstrap.py',(ROOT/'tests/test_fleet_bootstrap.py').read_bytes().replace(b'\r\n',b'\n'))
                add('tests/test_fleet_worker.py',(ROOT/'tests/test_fleet_worker.py').read_bytes().replace(b'\r\n',b'\n'))
                add('scripts/router-update-manifest.py',(ROOT/'scripts/router-update-manifest.py').read_bytes().replace(b'\r\n',b'\n'))
                add('package/luci-app-owrt-remote/Makefile',(ROOT/'package/luci-app-owrt-remote/Makefile').read_bytes().replace(b'\r\n',b'\n'))
                for name in ('router-update.manifest','router-update.manifest.sig'): add(name,(ROOT/name).read_bytes())
                for file in (ROOT/'files').rglob('*'):
                    if file.is_file():
                        value=file.read_bytes()
                        add('files/'+file.relative_to(ROOT/'files').as_posix(),value if file.name.endswith('.sig') else value.replace(b'\r\n',b'\n'))
            add('xray',binary,0o755)
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path!='/payload.tar': self.send_error(404); return
                self.send_response(200); self.send_header('Content-Length',str(payload.stat().st_size)); self.end_headers()
                with payload.open('rb') as stream:
                    while chunk:=stream.read(65536): self.wfile.write(chunk)
            def log_message(self,*args): pass
        web=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=web.serve_forever,daemon=True).start()
        with socket.socket() as stream: stream.bind(('127.0.0.1',0)); port=stream.getsockname()[1]
        ssh_config=work/'ssh_config';ssh_config.write_bytes(b'')
        ssh=['ssh','-T','-p',str(port),'-i',str(args.key.resolve()),'-F',str(ssh_config),
             '-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','ConnectTimeout=15',
             '-o','StrictHostKeyChecking=accept-new','-o','UserKnownHostsFile='+str(work/'known_hosts'),'root@127.0.0.1']
        log=(output/'transactions.log').open('w',encoding='utf-8')
        def remote(command,check=True,timeout=60,stream=False):
            try:
                if stream:
                    process=subprocess.Popen(ssh+[command],stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
                    chunks=[]
                    def drain():
                        for chunk in iter(process.stdout.readline,b''):
                            chunks.append(chunk); log.write(chunk.decode('utf-8','replace')); log.flush()
                    reader=threading.Thread(target=drain,daemon=True); reader.start()
                    try: code=process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        process.kill(); process.wait(timeout=15); reader.join(timeout=5)
                        raise subprocess.TimeoutExpired(ssh,timeout,output=b''.join(chunks)) from None
                    reader.join(timeout=5); process.stdout.close()
                    result=subprocess.CompletedProcess(ssh,code,b''.join(chunks),b'')
                else: result=subprocess.run(ssh+[command],capture_output=True,timeout=timeout)
            except subprocess.TimeoutExpired as error:
                output=(error.stdout or b'')+(error.stderr or b'')
                log.write(output.decode('utf-8','replace')+'\nGUEST_COMMAND_TIMEOUT\n'); log.flush()
                if check: raise
                result=subprocess.CompletedProcess(ssh,255,b'',b'Guest SSH is not ready yet\n')
            text=(result.stdout+result.stderr).decode('utf-8','replace'); log.write(text+'\n'); log.flush()
            if check and result.returncode: raise AssertionError('Guest command failed:\n'+text[-6000:])
            return result
        flags={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}
        with (output/'qemu.log').open('wb') as qlog:
            vm_args=[str(args.qemu),'-accel','tcg','-m','1024','-smp','1','-machine','pc',
                '-cpu','max','-display','none','-monitor','none','-serial','file:'+str(output/'serial.log'),
                '-drive','file='+str(disk)+',if=virtio,format=qcow2','-netdev',
                f'user,id=lan,hostfwd=tcp:127.0.0.1:{port}-:22','-device','virtio-net-pci,netdev=lan']
            if args.seed: vm_args+=['-drive','file='+str(args.seed.resolve())+',if=virtio,format=raw,readonly=on']
            if args.icount: vm_args+=['-icount','shift=auto,sleep=on']
            vm=subprocess.Popen(vm_args,
                stdout=qlog,stderr=qlog,stdin=subprocess.DEVNULL,**flags)
            try:
                print('Booting isolated Ubuntu overlay…',flush=True)
                until=time.monotonic()+420
                while time.monotonic()<until:
                    if vm.poll() is not None: raise AssertionError('QEMU exited; see qemu.log')
                    serial=output/'serial.log'
                    if serial.exists() and b'Kernel panic' in serial.read_bytes():
                        raise AssertionError('Ubuntu fixture kernel stopped before Hub tests; see serial.log')
                    if remote('true',False,30).returncode==0: break
                    time.sleep(2)
                else: raise AssertionError('Ubuntu fixture boot timed out')
                for attempt in range(3):
                    result=remote('cat /etc/os-release; systemctl --version | head -n 1',False,60)
                    if result.returncode==0: break
                else: raise AssertionError('Guest SSH was not stable after initial boot')
                # The existing local image has an old Certbot integration vhost
                # referring to a disposable /tmp certificate. Recreate only
                # that known test fixture after reboot, before the baseline
                # check; never disable validation or change Nginx/log rights.
                if not args.bootstrap_only and not args.bridge_only:
                    remote("set -e; if command -v nginx >/dev/null; then "
                           "if [ ! -s /tmp/certbot-update-test/cert.pem ]; then "
                           "umask 077; mkdir -p /tmp/certbot-update-test; "
                           "openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1 "
                           "-keyout /tmp/certbot-update-test/key.pem -out /tmp/certbot-update-test/cert.pem "
                           "-subj /CN=hub-test.invalid >/dev/null 2>&1; fi; nginx -t; fi",timeout=60)
                # Package changes apply only to the disposable guest overlay.
                remote("python3 -c 'import cryptography' >/dev/null 2>&1 || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-cryptography)",timeout=240)
                if args.bootstrap_tests:
                    remote("python3 -c 'import paramiko' >/dev/null 2>&1 || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-paramiko)",timeout=240)
                stage='/opt/owrt-fleet-fixture'
                remote('set -e; test ! -e /etc/systemd/system/owrt-fleet-fixture.service; mkdir -p '+stage+
                       '; curl --noproxy 10.0.2.2 -fsS --retry 3 --max-time 60 http://10.0.2.2:'+str(web.server_port)+
                       '/payload.tar -o /tmp/owrt-fleet-test.tar; tar -xf /tmp/owrt-fleet-test.tar -C '+stage,timeout=100)
                if not args.bootstrap_only and not args.bridge_only:
                    command='cd '+stage+' && XRAY_FLEET_TEST_BINARY='+stage+'/xray XRAY_FLEET_REAL_SYSTEMD=1 python3 -m unittest tests.test_fleet_driver -v'
                    print('Checking SQLite, TLS, real systemd process and Xray reverse streams…',flush=True)
                    result=remote(command,timeout=360)
                    print((result.stdout+result.stderr).decode('utf-8','replace')[-2000:],flush=True)
                    (output/'driver-result.txt').write_text('UBUNTU_FLEET_DRIVER_OK\n',encoding='utf-8')
                if args.bootstrap_tests:
                    print('Checking signed agent payload and actual SSH password/host-key boundaries…',flush=True)
                    result=remote('cd '+stage+' && python3 -m unittest tests.test_fleet_bootstrap tests.test_fleet_worker -v',timeout=240)
                    print((result.stdout+result.stderr).decode('utf-8','replace')[-2200:],flush=True)
                    (output/'bootstrap-result.txt').write_text('UBUNTU_BOOTSTRAP_SSH_PASSWORD_AND_HOSTKEY_OK\n',encoding='utf-8')
                if args.bridge_only:
                    print('Checking the published v125 worker, adapter, signatures and safe rollback on Linux…',flush=True)
                    names=('test_published_worker_success_waits_for_final_old_job_receipt',
                           'test_published_worker_failure_restores_legacy_hub_without_switching_a_router',
                           'test_interrupted_copy_is_recovered_before_overwriting_the_source_snapshot',
                           'test_legacy_systemd_https_origin_is_recovered_without_printing_other_environment',
                           'test_parent_symlink_is_not_a_live_install_or_rollback_target',
                           'test_worker_cannot_start_before_legacy_success_and_cannot_use_changed_helpers')
                    suite=('tests.test_legacy_panel_update_flow' if args.panel_only else
                           ' '.join('tests.test_legacy_security_bridge.BridgeTests.'+name for name in names)+' tests.test_legacy_panel_update_flow')
                    result=remote('cd '+stage+' && python3 -W ignore::SyntaxWarning -m unittest '+suite+' -v',timeout=900,stream=True)
                    print((result.stdout+result.stderr).decode('utf-8','replace')[-2200:],flush=True)
                    (output/'bridge-result.txt').write_text('UBUNTU_LEGACY_BRIDGE_CONTRACT_OK\n',encoding='utf-8')
                if args.two_hop:
                    print('Checking signed v125-r9 -> v126-r10 update preserves login, DB and heartbeat…',flush=True)
                    result=remote('cd '+stage+' && python3 -W ignore::SyntaxWarning -m unittest tests.test_two_hop_v126 -v',timeout=600,stream=True)
                    print((result.stdout+result.stderr).decode('utf-8','replace')[-2200:],flush=True)
                    (output/'two-hop-result.txt').write_text('UBUNTU_TWO_HOP_V126_OK\n',encoding='utf-8')
                if not args.bootstrap_only and not args.bridge_only:
                    print('Checking log maintenance under actual Linux permissions and locks…',flush=True)
                    result=remote('cd '+stage+' && python3 -m unittest tests.test_log_maintenance -v',timeout=240)
                    print((result.stdout+result.stderr).decode('utf-8','replace')[-500:],flush=True)
                    (output/'maintenance-result.txt').write_text('UBUNTU_MAINTENANCE_TESTS_OK\n',encoding='utf-8')
                remote('test ! -e /etc/systemd/system/owrt-fleet-fixture.service'+
                       ('; if command -v nginx >/dev/null; then nginx -t; fi' if not args.bootstrap_only and not args.bridge_only else ''))
                marker=('UBUNTU_TWO_HOP_V126_OK' if args.two_hop else
                        'UBUNTU_LEGACY_BRIDGE_CONTRACT_OK' if args.bridge_only else
                        'UBUNTU_BOOTSTRAP_SSH_ONLY_OK' if args.bootstrap_only else 'UBUNTU_FLEET_SERVER_XRAY_SYSTEMD_OK')
                (output/'result.txt').write_text(marker+'\n',encoding='utf-8')
                print(marker,flush=True)
            finally:
                if vm.poll() is None:
                    vm.terminate()
                    try: vm.wait(timeout=15)
                    except subprocess.TimeoutExpired: vm.kill(); vm.wait(timeout=15)
                web.shutdown(); web.server_close(); log.close()


if __name__=='__main__': main()
