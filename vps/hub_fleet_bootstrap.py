"""Signed first-agent payload and SSH transport pinned to a known router key.

Only a loopback reverse SSH port from the registry is eligible. Passwords and
per-router profiles are data in private files/stdin, never remote shell text.
This module does not activate the fleet's server transport.
"""
from contextlib import contextmanager
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import tarfile
import tempfile
import urllib.parse
import urllib.request


def observe_host_key(row,run=subprocess.run):
    """Observe one registry-selected loopback SSH peer; never trust it here."""
    port=row.get('ssh_entry_port')
    if type(port) is not int or not 1<=port<=65535: raise ValueError('Invalid reverse SSH port')
    result=run(['ssh-keyscan','-T','3','-p',str(port),'-t','ed25519,ecdsa,rsa','127.0.0.1'],
               capture_output=True,timeout=7,check=False)
    if len(result.stdout)>32768: raise ValueError('SSH public-key reply exceeded its bound')
    found={}
    from cryptography.hazmat.primitives.serialization import load_ssh_public_key
    for line in result.stdout.splitlines():
        if line.startswith(b'#'): continue
        parts=line.split()
        if len(parts)!=3 or parts[0] not in {b'127.0.0.1',('[127.0.0.1]:'+str(port)).encode()}: continue
        kind=parts[1].decode('ascii')
        if kind not in {'ssh-ed25519','ssh-rsa','ecdsa-sha2-nistp256','ecdsa-sha2-nistp384','ecdsa-sha2-nistp521'}: continue
        key=parts[1]+b' '+parts[2]
        load_ssh_public_key(key)
        raw=base64.b64decode(parts[2],validate=True)
        found[kind]={'host_key':key.decode('ascii'),
                     'fingerprint':'SHA256:'+base64.b64encode(hashlib.sha256(raw).digest()).decode('ascii').rstrip('='),
                     'observed':True,'trusted':False}
    for kind in ('ssh-ed25519','ecdsa-sha2-nistp256','ecdsa-sha2-nistp384','ecdsa-sha2-nistp521','ssh-rsa'):
        if kind in found: return found[kind]
    raise OSError('Reverse SSH did not return a supported public key')

FILES={
    'usr/sbin/owrt-remote':'0755',
    'usr/lib/owrt-remote/wan.sh':'0644','usr/lib/owrt-remote/control.sh':'0644',
    'usr/lib/owrt-remote/apply-config.sh':'0644','usr/lib/owrt-remote/migration.sh':'0644',
    'usr/lib/owrt-remote/bootstrap.sh':'0644','usr/lib/owrt-remote/verify-xray.sh':'0644',
    'usr/lib/owrt-remote/upgrade.sh':'0644','etc/owrt-remote/xray-trusted-catalog':'0644',
    'etc/owrt-remote/xray-trusted-catalog.sig':'0644','etc/owrt-remote/xray-update-public-key.pem':'0644',
    'usr/lib/owrt-remote/tachyon.sh':'0644','usr/lib/owrt-remote/retire-logs.sh':'0644',
    'usr/lib/owrt-remote/panel-update.sh':'0644','usr/lib/owrt-remote/panel-download.sh':'0644',
    'etc/init.d/owrt-remote':'0755','etc/init.d/owrt-remote-migration':'0755',
    'etc/hotplug.d/iface/99-owrt-remote':'0755','www/cgi-bin/owrt-remote':'0755',
    'www/luci-static/resources/owrt_remote_effects.js':'0644',
    'www/luci-static/resources/owrt_remote_update.js':'0644',
    'www/luci-static/resources/view/owrt_remote.js':'0644',
    'usr/share/luci/menu.d/luci-app-owrt-remote.json':'0644',
    'usr/share/rpcd/acl.d/luci-app-owrt-remote.json':'0644','usr/share/owrt-remote/panel-version':'0644',
}
RAW='https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/'

# This command is fixed. There are no credentials or user-supplied operations
# in its text. SSH stdin is the bounded, locally verified archive.
INSTALL=r'''set -eu
umask 077
stage=$(mktemp -d /tmp/owrt-fleet-XXXXXXXX)
trap 'rm -rf "$stage"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
tar -xf - -C "$stage"
if ! command -v openssl >/dev/null 2>&1 || ! command -v flock >/dev/null 2>&1 || ! command -v timeout >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1 || ! command -v jsonfilter >/dev/null 2>&1; then
    if command -v apk >/dev/null 2>&1; then
        apk update && apk add openssl-util flock coreutils-timeout curl ca-bundle jsonfilter
    elif command -v opkg >/dev/null 2>&1; then
        opkg update && opkg install openssl-util flock coreutils-timeout curl ca-bundle jsonfilter
    else exit 1; fi
fi
openssl pkeyutl -verify -pubin -inkey "$stage/public-key.pem" -rawin -in "$stage/manifest" -sigfile "$stage/manifest.sig" >/dev/null 2>&1
hash=$(sha256sum "$stage/files/usr/lib/owrt-remote/bootstrap.sh"); hash=${hash%% *}
expected=$(awk '$3=="usr/lib/owrt-remote/bootstrap.sh" {print $1}' "$stage/manifest")
[ "$hash" = "$expected" ]
sh "$stage/files/usr/lib/owrt-remote/bootstrap.sh" install "$stage"
'''


def sha(data): return hashlib.sha256(data).hexdigest()


class PreparationError(OSError):
    """Public, fixed reason; raw SSH/helper output must never reach the UI."""
    public_preparation_error=True


# Fixed recovery operation: validate the signed helper, immutable profiles and
# the live previous configuration before resetting only the device's journal.
# No UCI write, binary replacement, service restart or credential regeneration.
REARM=r'''set -eu
umask 077
base=/etc/owrt-remote/migration
run=/tmp/owrt-remote-migration
scratch=$(mktemp -d /tmp/owrt-fleet-rearm.XXXXXX)
stage=input
trap 'code=$?; [ "$code" = 0 ] || printf "OWRT_FLEET_REARM_FAILED=%s\n" "$stage" >&2; rm -rf "$scratch"' EXIT
cat >"$scratch/expected.json"
field() { jsonfilter -i "$1" -e "@.$2"; }
digest() { sha256sum "$1" | awk '{print $1}'; }
op=$(field "$scratch/expected.json" operation)
profile=$(field "$scratch/expected.json" profile_sha256)
helper=$(field "$scratch/expected.json" helper_sha256)
case "$op$profile$helper" in *[!a-f0-9]*) exit 1;;esac
[ "${#op}" = 32 ] && [ "${#profile}" = 64 ] && [ "${#helper}" = 64 ]
stage=signed_helper
[ "$(digest /usr/lib/owrt-remote/migration.sh)" = "$helper" ]
stage=safe_paths
[ ! -L "$run/lock" ] && [ ! -L "$base/state.json" ]
exec 9>"$run/lock"
stage=lock_timeout
# BusyBox flock has -n but may not implement util-linux's -w. Keep the same
# kernel lock/inode and bound retries by monotonic uptime on both variants.
lock_until=$(awk '{print int($1)+30}' /proc/uptime)
while ! flock -n 9; do
    [ "$(awk '{print int($1)}' /proc/uptime)" -lt "$lock_until" ] || exit 1
    sleep 1
done
stage=operation
[ "$(field "$base/state.json" id)" = "$op" ]
[ "$(field "$base/state.json" profile_sha256)" = "$profile" ]
[ "$(digest "$base/profile.json")" = "$profile" ]
phase=$(field "$base/state.json" phase)
case "$phase" in rolled_back|prepared) ;;*) exit 1;;esac
stage=snapshots
(cd "$base";sha256sum -c previous.sha256 >/dev/null;sha256sum -c future.sha256 >/dev/null)
stage=live_profile
[ "$(digest /etc/config/owrtremote)" = "$(digest "$base/previous-uci")" ]
[ "$(digest /etc/xray/owrt-remote-client.json)" = "$(digest "$base/previous-xray.json")" ]
test "$(sh /usr/lib/owrt-remote/migration.sh working-profile)" = /etc/xray/owrt-remote-client.json
[ "$phase" != prepared ] || { printf 'OWRT_FLEET_REARMED\n';exit 0; }
id=$(field "$base/state.json" router_id)
stage=stopped_marker
stop=$(field "$base/state.json" intentional_stop)
case "$id" in ''|*[!A-Za-z0-9._-]*) exit 1;;esac
case "$stop" in true|false) ;;*) exit 1;;esac
if [ "$stop" = true ];then test -e /etc/owrt-remote/control/stopped;else test ! -e /etc/owrt-remote/control/stopped;fi
boot=$(cat /proc/sys/kernel/random/boot_id)
case "$boot" in ''|*[!a-f0-9-]*) exit 1;;esac
stage=journal
printf '{"schema":1,"id":"%s","router_id":"%s","profile_sha256":"%s","phase":"prepared","intentional_stop":%s,"boot":"%s","deadline":0}\n' \
  "$op" "$id" "$profile" "$stop" "$boot" >"$base/state.rearm"
chmod 600 "$base/state.rearm";mv -f "$base/state.rearm" "$base/state.json";sync
printf 'OWRT_FLEET_REARMED\n'
'''


ASKPASS_SCRIPT=b'#!/bin/sh\nexec /bin/cat -- "$OWRT_FLEET_PASSWORD_FILE"\n'
ASKPASS_DIRECTORY=Path(__file__).resolve().parent/'fleet-libexec'


def password_helper():
    # /run is normally tmpfs and may be noexec. Keep only the private password
    # there; this fixed, secret-free helper belongs beside the installed code.
    directory=ASKPASS_DIRECTORY
    if directory.is_symlink() or any(parent.is_symlink() for parent in directory.parents):
        raise ValueError('Unsafe SSH helper directory')
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if os.name!='nt':
        if directory.stat().st_uid!=os.geteuid() or directory.stat().st_mode&0o077:
            raise ValueError('Unsafe SSH helper ownership or permissions')
    helper=directory/'ssh-askpass'
    if helper.exists() or helper.is_symlink():
        status=helper.lstat()
        if (not stat.S_ISREG(status.st_mode) or helper.read_bytes()!=ASKPASS_SCRIPT or
                os.name!='nt' and (status.st_uid!=os.geteuid() or status.st_mode&0o077)):
            raise ValueError('SSH helper differs from the fixed installed operation')
    else:
        fd,pending=tempfile.mkstemp(prefix='.askpass-',dir=directory)
        try:
            with os.fdopen(fd,'wb') as stream:stream.write(ASKPASS_SCRIPT);stream.flush();os.fsync(stream.fileno())
            os.chmod(pending,0o700);os.replace(pending,helper)
        finally:Path(pending).unlink(missing_ok=True)
    helper.chmod(0o700)
    return helper


def ssh_failure(stderr):
    value=stderr.decode('utf-8','replace').lower()
    stages={'lock_timeout':'Служба миграции пока занята. Повтор через 15 секунд; рабочий профиль сохранён.',
        'signed_helper':'Не совпала подпись установленного помощника восстановления. Рабочий профиль сохранён.',
        'safe_paths':'Небезопасный путь журнала или блокировки; восстановление остановлено.',
        'operation':'Журнал роутера относится к другой операции или профилю.',
        'snapshots':'Не прошла проверка резервных файлов роутера.',
        'live_profile':'Рабочий профиль роутера отличается от сохранённого. Изменения не выполнялись.',
        'stopped_marker':'Изменилось сохранённое состояние остановки Xray.',
        'journal':'Не удалось сохранить подготовку на Flash роутера.'}
    marker=re.search(r'(?:^|\n)owrt_fleet_rearm_failed=([a-z_]+)(?:\n|$)',value)
    if marker and marker[1] in stages:return stages[marker[1]]
    if 'ssh_askpass' in value and ('exec(' in value or 'not found' in value):
        return 'SSH не смог запустить защищённый ввод пароля на VPS. Рабочий профиль роутера сохранён.'
    if 'host key verification failed' in value or 'identification has changed' in value:
        return 'SSH-ключ роутера не совпал с подтверждённым. Рабочий профиль сохранён.'
    if 'permission denied' in value or 'authentication failed' in value:
        return 'SSH роутера отклонил доступ. Проверь root-пароль этого роутера и сохрани доступ повторно.'
    if 'no matching' in value or 'no mutual' in value:
        return 'Не согласованы алгоритмы SSH с роутером. Рабочий профиль сохранён.'
    if 'connection refused' in value or 'timed out' in value or 'no route to host' in value:
        return 'SSH-туннель роутера недоступен. Подготовка не выполнена; рабочий профиль сохранён.'
    return 'Подготовка на роутере не завершена. Рабочий профиль сохранён; требуется диагностика этапа установки.'


class Payload:
    def __init__(self,manifest,signature,files,public_key,expected_manifest):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        if (not re.fullmatch('[a-f0-9]{64}',expected_manifest) or not 1<=len(manifest)<=16384 or
                sha(manifest)!=expected_manifest or len(signature)!=64):
            raise ValueError('Router payload does not match the approved Hub release')
        key=serialization.load_pem_public_key(public_key)
        if not isinstance(key,Ed25519PublicKey): raise ValueError('Ed25519 router key required')
        key.verify(signature,manifest)
        lines=manifest.decode('ascii').splitlines()
        if (len(lines)!=len(FILES)+3 or lines[0]!='OWRT_ROUTER_UPDATE 1' or
                not re.fullmatch('version [0-9]{1,6}',lines[1]) or not re.fullmatch('release [0-9]{1,6}',lines[2])):
            raise ValueError('Invalid router inventory')
        seen=set(); total=0
        for line in lines[3:]:
            match=re.fullmatch('([a-f0-9]{64}) (0[0-7]{3}) ([A-Za-z0-9_./-]+)',line)
            if not match: raise ValueError('Invalid router inventory entry')
            digest,mode,name=match.groups()
            if name in seen or FILES.get(name)!=mode: raise ValueError('Unexpected router asset')
            value=files.get(name,b'')
            if not isinstance(value,bytes) or not 1<=len(value)<=1048576 or sha(value)!=digest:
                raise ValueError('Router asset checksum mismatch')
            total+=len(value); seen.add(name)
        if total>2097152 or set(files)!=set(FILES): raise ValueError('Router payload exceeded its bounds')
        self.manifest,self.signature,self.files,self.public_key=manifest,signature,dict(files),public_key

    @classmethod
    def load(cls,directory,expected_manifest,public_key):
        directory=Path(directory)
        def read(name,limit):
            path=directory/name
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
                raise ValueError('Unsafe local router payload')
            with path.open('rb') as stream:value=stream.read(limit+1)
            if not 1<=len(value)<=limit:raise ValueError('Local router asset size exceeded')
            return value
        return cls(read('router-update.manifest',16384),read('router-update.manifest.sig',64),
                   {name:read('files/'+name,1048576) for name in FILES},public_key,expected_manifest)

    @classmethod
    def download(cls,commit,expected_manifest,public_key):
        if not re.fullmatch('[a-f0-9]{40}',commit): raise ValueError('Immutable GitHub commit required')
        def fetch(name,limit):
            request=urllib.request.Request(RAW+commit+'/'+name,headers={'User-Agent':'OWRT-Hub-Fleet-Bootstrap/1'})
            with urllib.request.urlopen(request,timeout=10) as response:
                url=urllib.parse.urlsplit(response.geturl())
                if url.scheme!='https' or url.hostname!='raw.githubusercontent.com':
                    raise ValueError('Unexpected router asset origin')
                data=response.read(limit+1)
            if len(data)>limit: raise ValueError('Router asset size exceeded')
            return data
        manifest=fetch('router-update.manifest',16384)
        if sha(manifest)!=expected_manifest: raise ValueError('Unexpected router inventory')
        signature=fetch('router-update.manifest.sig',64)
        # Verify the signature before fetching the larger asset set too.
        from cryptography.hazmat.primitives import serialization
        serialization.load_pem_public_key(public_key).verify(signature,manifest)
        return cls(manifest,signature,{name:fetch('files/'+name,1048576) for name in FILES},public_key,expected_manifest)

    def archive(self,bridge,future):
        if not isinstance(bridge,bytes) or not isinstance(future,bytes) or not 1<=len(bridge)<=16384 or not 1<=len(future)<=16384:
            raise ValueError('Invalid private profile size')
        data={'manifest':self.manifest,'manifest.sig':self.signature,'public-key.pem':self.public_key,
              'paths':('\n'.join(FILES)+'\n').encode(),'bridge.json':bridge,'future.json':future,
              'bridge.sha256':sha(bridge).encode(),'future.sha256':sha(future).encode()}
        data.update({'files/'+name:value for name,value in self.files.items()})
        stream=io.BytesIO()
        with tarfile.open(fileobj=stream,mode='w') as archive:
            for name,value in data.items():
                info=tarfile.TarInfo(name); info.size=len(value); info.mode=0o600
                archive.addfile(info,io.BytesIO(value))
        result=stream.getvalue()
        if len(result)>4194304: raise ValueError('Router archive size exceeded')
        return result


class PinnedSSH:
    def __init__(self,row,node,access,directory,run=subprocess.run,identity_file=None):
        from cryptography.hazmat.primitives import serialization
        self.ident=str(row['id']); self.op=node['op']; self.port=int(row.get('ssh_entry_port') or 0)
        if (not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}',self.ident) or
                not re.fullmatch('[a-f0-9]{32}',self.op) or not 1<=self.port<=65535):
            raise ValueError('Invalid reverse SSH destination')
        self.password=access.get('password','')
        if not isinstance(self.password,str) or len(self.password)>1024 or any(c in self.password for c in '\0\r\n'):
            raise ValueError('Invalid SSH credential')
        self.host_key=access.get('host_key','')
        serialization.load_ssh_public_key(self.host_key.encode('ascii'))
        self.directory=Path(directory); self.run=run; self.identity_file=identity_file

    @contextmanager
    def session(self):
        self.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        if self.directory.is_symlink(): raise ValueError('Invalid SSH staging directory')
        if os.name!='nt':
            if self.directory.stat().st_uid!=os.geteuid(): raise ValueError('SSH staging owner mismatch')
            self.directory.chmod(0o700)
        with tempfile.TemporaryDirectory(prefix='ssh-',dir=self.directory) as directory:
            root=Path(directory); os.chmod(root,0o700)
            def private(name,data,mode=0o600):
                file=root/name; file.write_bytes(data); file.chmod(mode); return file
            alias='owrt-'+self.ident+'-'+self.op
            known=private('known_hosts',(alias+' '+self.host_key+'\n').encode())
            global_hosts=private('global_known_hosts',b'')
            # Keep quoted file paths in OpenSSH's own config parser. Native
            # Windows OpenSSH handles literal quotes in argv differently when
            # the path has spaces, so -o path="..." can fail before connecting.
            def config_path(path):
                value=path.as_posix()
                if any(c in value for c in '\0\r\n'): raise ValueError('Invalid SSH staging path')
                return '"'+value.replace('\\','\\\\').replace('"','\\"')+'"'
            config=private('ssh_config',('Host *\n    UserKnownHostsFile '+config_path(known)+
                '\n    GlobalKnownHostsFile '+config_path(global_hosts)+'\n').encode())
            env={k:v for k,v in os.environ.items() if k not in {'SSH_ASKPASS','SSH_ASKPASS_REQUIRE','SSH_AUTH_SOCK','OWRT_FLEET_PASSWORD_FILE'}}
            args=['ssh','-T','-F',str(config),'-p',str(self.port),
                  '-o','StrictHostKeyChecking=yes',
                  '-o','HostKeyAlias='+alias,'-o','UpdateHostKeys=no','-o','IdentitiesOnly=yes',
                  '-o','NumberOfPasswordPrompts=1','-o','ConnectTimeout=5','-o','ConnectionAttempts=1',
                  '-o','ServerAliveInterval=10','-o','ServerAliveCountMax=2']
            if self.password:
                password=private('password',self.password.encode()+b'\n')
                helper=password_helper()
                env.update(SSH_ASKPASS=str(helper),SSH_ASKPASS_REQUIRE='force',DISPLAY='owrt-fleet',OWRT_FLEET_PASSWORD_FILE=str(password))
                args+=['-o','BatchMode=no','-o','PubkeyAuthentication=no','-o','PreferredAuthentications=password,keyboard-interactive']
            else:
                args+=['-o','BatchMode=yes','-o','PasswordAuthentication=no','-o','PreferredAuthentications=publickey']
                if self.identity_file: args+=['-i',str(self.identity_file)]
            def execute(command,data,timeout):
                try:
                    result=self.run(args+['--','root@127.0.0.1',command],input=data,env=env,
                                    capture_output=True,timeout=timeout,check=False,start_new_session=os.name!='nt')
                except (OSError,subprocess.TimeoutExpired):
                    raise PreparationError('SSH-проверка не завершилась вовремя. Рабочий профиль сохранён.') from None
                if result.returncode: raise PreparationError(ssh_failure(result.stderr))
                return result.stdout
            try: yield execute
            finally: self.password=''

    def install(self,payload):
        with self.session() as execute:
            if execute("printf 'OWRT_PINNED_SSH_OK\\n'",b'',15).strip()!=b'OWRT_PINNED_SSH_OK':
                raise OSError('Pinned SSH probe returned an unexpected reply')
            if b'OWRT_FLEET_PREPARED' not in execute(INSTALL,payload,150).splitlines():
                raise OSError('Router preparation receipt missing')


class AgentProvisioner:
    def __init__(self,app,payload,transport=PinnedSSH,runtime=None):
        self.app,self.payload,self.transport=app,payload,transport
        # SSH's transient plaintext input belongs on the VPS runtime tmpfs,
        # never beside the encrypted, persistent access vault.
        self.runtime=Path(runtime or '/run/owrt-remote-fleet')

    @staticmethod
    def reachable(row):
        port=int(row.get('ssh_entry_port') or 0)
        if not 1<=port<=65535: return False
        try:
            with socket.create_connection(('127.0.0.1',port),timeout=2) as stream:
                return stream.recv(256).startswith(b'SSH-')
        except OSError: return False

    def prepare_node(self,row,node,access):
        if row['id']!=node['id'] or row['vless_uuid']!=node['old_uuid'] or row['ssh_vless_uuid']!=node['old_ssh_uuid']:
            raise ValueError('Router registry identity changed')
        future=self.app.fleet_api.profile(row,node,self.app.fleet_token,self.app.public_url)
        if sha(future)!=node['profile_sha256']: raise ValueError('Router plan profile changed')
        origin=json.loads(future)['hub_url']
        bridge=(json.dumps({'schema':1,'operation':node['op'],'router_id':row['id'],'hub_url':origin,
                           'hub_token':self.app.fleet_token(row),'vless_uuid':row['vless_uuid'],
                           'ssh_vless_uuid':row['ssh_vless_uuid']},sort_keys=True,separators=(',',':'))+'\n').encode()
        archive=self.payload.archive(bridge,future)
        self.transport(row,node,access,self.runtime).install(archive)
