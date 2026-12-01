"""Hub Xray port ownership checks (signed v125 component name retained)."""
import os
from pathlib import Path
import re
import subprocess

def privileged_listener_owners(port):
    """Ask PID 1 for a bounded ownership read with root's full proc access.

    Hub intentionally lacks CAP_SYS_PTRACE. Do not grant it to the web service
    merely to inspect descriptors belonging to a root-owned Xray process.
    """
    port=int(port)
    if not 1<=port<=65535:raise ValueError('Invalid listener port')
    args=['/usr/bin/systemd-run','--quiet','--wait','--pipe','--collect',
          '--property=RuntimeMaxSec=8',
          '/usr/bin/ss','-H','-ltnp','sport = :'+str(port)]
    try:result=subprocess.run(args,capture_output=True,timeout=15,check=False)
    except (OSError,subprocess.TimeoutExpired):
        raise ValueError('Не удалось выполнить проверку владельца порта Xray через системную службу') from None
    if result.returncode or len(result.stdout)>65536:
        raise ValueError('Системная проверка владельца порта Xray не подтверждена')
    owners=set()
    for line in result.stdout.decode('utf8','replace').splitlines():
        pids={int(pid) for pid in re.findall(r'\bpid=([1-9][0-9]*)\b',line)}
        if not line.startswith('LISTEN ') or not pids:
            raise ValueError('Не удалось подтвердить владельца порта Xray')
        owners.update(pids)
    return owners


def listener_owners(port,proc=Path('/proc'),privileged_probe=None):
    """Read actual LISTEN socket ownership, including Linux SO_REUSEPORT peers.

    A successful bind, MainPID or one successful TLS handshake cannot exclude
    another process accepting connections on the same port.
    """
    def sockets():
        result=set()
        for table in ('tcp','tcp6'):
            path=proc/'net'/table
            if not path.exists() and table=='tcp6':continue
            for line in path.read_text().splitlines()[1:]:
                parts=line.split()
                if len(parts)>9 and parts[3]=='0A' and int(parts[1].rsplit(':',1)[1],16)==int(port):
                    result.add(parts[9])
        return result
    inodes=sockets()
    owners=set();found=set()
    if not inodes:return owners
    for process in proc.iterdir():
        if not process.name.isdecimal():continue
        try:
            for fd in (process/'fd').iterdir():
                try:target=os.readlink(fd)
                except (FileNotFoundError,ProcessLookupError,PermissionError):continue
                if target.startswith('socket:[') and target.endswith(']') and target[8:-1] in inodes:
                    owners.add(int(process.name));found.add(target[8:-1])
        except (FileNotFoundError,ProcessLookupError,PermissionError):continue
    if (inodes-found)&sockets():
        if privileged_probe is None and proc==Path('/proc'):
            privileged_probe=privileged_listener_owners
        if privileged_probe is None:
            raise ValueError('Не удалось подтвердить владельца порта Xray')
        confirmed=privileged_probe(int(port))
        if not confirmed and sockets():
            raise ValueError('Не удалось подтвердить владельца порта Xray')
        return confirmed
    return owners
