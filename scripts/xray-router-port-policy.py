#!/usr/bin/env python3
"""Local recovery policy: preserve per-router TLS ports on managed restarts.

Installed outside the signed application, as a root-owned systemd pre-start
hook. It never changes keys, certificates, foreign listeners or router rows.
"""
import copy
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile


def plan(config, rows, transition=None):
    config = copy.deepcopy(config)
    managed = [item for item in config['inbounds']
               if item.get('tag') == 'owrt-remote-vless' or
               str(item.get('tag', '')).startswith('owrt-remote-vless-port-')]
    if not managed:
        raise ValueError('Managed TLS inbound missing')
    template = copy.deepcopy(managed[0])
    if (template.get('protocol') != 'vless' or
            template.get('streamSettings', {}).get('security') != 'tls'):
        raise ValueError('This recovery policy requires completed TLS migration')
    shape = lambda item: {k: v for k, v in item.items() if k not in ('tag', 'port', 'settings')}
    transition = transition or {}
    target = transition.get('target_port')
    waiting = transition.get('router_ids', [])
    legacy = transition.get('legacy_ports', [])
    source_ports = transition.get('source_ports', {})
    if transition and (type(target) is not int or not 1 <= target <= 65535 or
                       not isinstance(waiting, list) or any(not isinstance(key, str) for key in waiting) or
                       not isinstance(legacy, list) or any(type(port) is not int or not 1 <= port <= 65535 for port in legacy) or
                       not isinstance(source_ports, dict) or any(key not in waiting or type(port) is not int or
                           port not in legacy for key, port in source_ports.items())):
        raise ValueError('Invalid port transition')
    ports = {}
    aliases = set()
    old_ports = {}
    for row in rows:
        port = int(row['vless_port'])
        if not 1 <= port <= 65535:
            raise ValueError('Invalid router port')
        for key in ('vless_uuid', 'ssh_vless_uuid'):
            ident = row.get(key)
            if not ident:
                continue
            if ident in ports:
                raise ValueError('Duplicate router identity')
            ports[ident] = port
            if row['id'] in waiting:
                aliases.add(ident)
                if row['id'] in source_ports:
                    old_ports[ident] = source_ports[row['id']]
    groups = {}
    seen = {}
    for inbound in managed:
        if (shape(inbound) != shape(template) or
                {k: v for k, v in inbound['settings'].items() if k != 'clients'} !=
                {k: v for k, v in template['settings'].items() if k != 'clients'}):
            raise ValueError('Managed listener policies differ; manual review required')
        for client in inbound['settings']['clients']:
            ident = client['id']
            if ident in seen:
                if ident not in aliases or seen[ident] != client or int(inbound['port']) not in {ports[ident], target, *legacy}:
                    raise ValueError('Duplicate managed client')
                continue
            seen[ident] = client
            port = ports.get(ident, int(inbound['port']))
            groups.setdefault(port, []).append(client)
    for ident in sorted(aliases):
        if ident in seen and ports[ident] != target:
            groups.setdefault(target, []).append(copy.deepcopy(seen[ident]))
        if ident in seen and old_ports.get(ident) not in (None, ports[ident], target):
            groups.setdefault(old_ports[ident], []).append(copy.deepcopy(seen[ident]))
    primary = int(template['port'])
    listeners = []
    if not groups and not rows:
        # Hub's normal renderer emits one empty TLS listener after its last
        # card is deleted. It must remain restartable while awaiting a card.
        empty = copy.deepcopy(template)
        empty.update(port=target or primary, tag='owrt-remote-vless')
        empty['settings']['clients'] = []
        listeners.append(empty)
    for port, clients in sorted(groups.items(), key=lambda item: (item[0] != primary, item[0])):
        inbound = copy.deepcopy(template)
        inbound.update(port=port, tag='owrt-remote-vless' if not listeners else
                       'owrt-remote-vless-port-' + str(port))
        inbound['settings']['clients'] = sorted(clients, key=lambda client: client['id'])
        listeners.append(inbound)
    if not listeners:
        raise ValueError('No managed clients')
    # Rules which deliberately restrict the main VLESS inbound must cover its
    # port-specific equivalents, without broadening any other rule.
    old_tags = {item['tag'] for item in managed}
    for rule in config.get('routing', {}).get('rules', []):
        tags = rule.get('inboundTag')
        if isinstance(tags, list) and old_tags.intersection(tags):
            rule['inboundTag'] = list(dict.fromkeys(
                [tag for tag in tags if tag not in old_tags] + [item['tag'] for item in listeners]))
    config['inbounds'] = listeners + [item for item in config['inbounds'] if item not in managed]
    return config


def check_ports(config, transition=None, run=subprocess.run):
    transition = transition or {}
    target = transition.get('target_port')
    # Keep only the explicitly recorded old ports during a controlled move.
    # The new port must always belong exclusively to the managed Hub service.
    compatibility = set(transition.get('legacy_ports', [])) if transition.get('router_ids') else set()
    process = run(['systemctl', 'show', '--property=MainPID', '--value', 'owrt-remote-xray'],
                  capture_output=True, timeout=5, check=False)
    value = process.stdout.decode('ascii').strip()
    allowed = {int(value)} if process.returncode == 0 and value.isdecimal() and int(value) > 1 else set()
    for inbound in config['inbounds']:
        port = int(inbound.get('port') or 0)
        if not port or (port in compatibility and port != target):
            continue
        owners = run(['ss', '-H', '-ltnp', 'sport = :' + str(port)],
                     capture_output=True, timeout=5, check=False)
        if owners.returncode:
            raise ValueError('Cannot confirm Xray port ownership')
        text = owners.stdout.decode('utf-8', 'replace')
        pids = {int(pid) for pid in re.findall(r'pid=([0-9]+)', text)}
        if (text.strip() and not pids) or pids - allowed:
            raise ValueError('Hub port is occupied by another service: ' + str(port))


def main():
    directory = Path('/etc/xray')
    path = directory / 'owrt-remote.json'
    state = Path('/var/lib/owrt-remote/security-migration/state.json')
    if state.exists() and json.loads(state.read_bytes()).get('phase') != 'complete':
        # The coordinator owns exact mixed/trial bytes. Never regenerate its
        # prepared or rollback profile from the normal registry hook.
        check_ports(json.loads(path.read_bytes()))
        return
    if path.is_symlink():
        raise ValueError('Unsafe config path')
    with sqlite3.connect('file:/var/lib/owrt-remote/hub.db?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute('select * from routers where coalesce(deleted_at,0)=0')]
    original = path.read_bytes()
    config = json.loads(original)
    transition_path = Path('/etc/owrt-remote/xray-port-transition.json')
    if transition_path.is_symlink():
        raise ValueError('Unsafe transition path')
    transition = json.loads(transition_path.read_bytes()) if transition_path.exists() else None
    result = plan(config, rows, transition)
    check_ports(result, transition)
    if result == config:
        return
    fd, name = tempfile.mkstemp(prefix='.owrt-port-policy-', suffix='.json', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write((json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode())
            output.flush()
            os.fsync(output.fileno())
        os.chmod(name, 0o600)
        checked = subprocess.run(['/usr/local/bin/xray', 'run', '-test', '-config', name],
                                 capture_output=True, timeout=15)
        if checked.returncode:
            raise ValueError('Port-specific config validation failed')
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == '__main__':
    main()
