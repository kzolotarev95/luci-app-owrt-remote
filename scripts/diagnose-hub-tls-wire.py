#!/usr/bin/env python3
"""Bounded, read-only Hub configuration and TLS record metadata diagnostic.

Packet contents, UUIDs, tokens and raw process environments are never printed
or saved. Existing reverse connection retries supply the observed traffic.
"""
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import socket
import sqlite3
import ssl
import struct
import subprocess
import time
from urllib.parse import urlsplit

VPS = '132.243.19.232'
HOST = 'bronsvn.developer.li'
PORT = 8444
CAPTURE_SECONDS = 20
STREAM_LIMIT = 32768


def emit(label, value):
    print(label + '=' + json.dumps(value, ensure_ascii=True, separators=(',', ':')), flush=True)


class Stream:
    def __init__(self):
        self.base = None
        self.syn = False
        self.data = bytearray(STREAM_LIMIT)
        self.seen = bytearray(STREAM_LIMIT)
        self.contiguous = 0
        self.packets = self.payload_packets = self.max_payload = 0
        self.reset = False
        self.mss = None

    def add(self, seq, flags, options, payload):
        self.packets += 1
        self.reset |= bool(flags & 4)
        if flags & 2:
            self.syn = True
            self.base = (seq + 1) & 0xffffffff
            pos = 0
            while pos < len(options):
                kind = options[pos]
                if kind == 0:
                    break
                if kind == 1:
                    pos += 1
                    continue
                if pos + 2 > len(options) or options[pos + 1] < 2:
                    break
                size = options[pos + 1]
                if kind == 2 and size == 4 and pos + size <= len(options):
                    self.mss = int.from_bytes(options[pos + 2:pos + 4], 'big')
                pos += size
        if not payload:
            return
        self.payload_packets += 1
        self.max_payload = max(self.max_payload, len(payload))
        if self.base is None:
            self.base = seq
        offset = (seq - self.base) & 0xffffffff
        if flags & 2:
            offset = 0
        if offset >= STREAM_LIMIT:
            return
        amount = min(len(payload), STREAM_LIMIT - offset)
        self.data[offset:offset + amount] = payload[:amount]
        self.seen[offset:offset + amount] = b'\1' * amount
        while self.contiguous < STREAM_LIMIT and self.seen[self.contiguous]:
            self.contiguous += 1

    def summary(self):
        result = {'syn_seen': self.syn, 'syn_mss': self.mss, 'packets': self.packets,
                  'payload_packets': self.payload_packets, 'max_payload': self.max_payload,
                  'unique_bytes': self.seen.count(1), 'contiguous_bytes': self.contiguous,
                  'reset': self.reset}
        if self.contiguous < 5:
            return result
        # Only classify the first record; never emit its payload or hashes.
        kind = self.data[0]
        size = int.from_bytes(self.data[3:5], 'big')
        plausible = kind in (20, 21, 22, 23) and self.data[1] == 3 and 0 < size <= 18432
        result['tls_record_header'] = plausible
        if plausible:
            result.update(first_record_type=kind, first_record_bytes=5 + size,
                          first_record_complete=self.contiguous >= 5 + size)
            if kind == 22 and self.contiguous >= 9:
                result['handshake_type'] = self.data[5]
                result['handshake_bytes'] = 4 + int.from_bytes(self.data[6:9], 'big')
        return result


def tcp_packet(frame):
    if len(frame) < 14:
        return None
    offset = 14
    kind = int.from_bytes(frame[12:14], 'big')
    for _ in range(2):
        if kind not in (0x8100, 0x88a8):
            break
        if len(frame) < offset + 4:
            return None
        kind = int.from_bytes(frame[offset + 2:offset + 4], 'big')
        offset += 4
    if kind != 0x0800 or len(frame) < offset + 20:
        return None
    data = frame[offset:]
    ihl = (data[0] & 15) * 4
    total = int.from_bytes(data[2:4], 'big')
    if (data[0] >> 4 != 4 or ihl < 20 or data[9] != 6 or
            int.from_bytes(data[6:8], 'big') & 0x3fff or
            total < ihl + 20 or len(data) < total):
        return None
    tcp = data[ihl:total]
    header = (tcp[12] >> 4) * 4
    if header < 20 or len(tcp) < header:
        return None
    source, dest, seq, ack = struct.unpack('!HHII', tcp[:12])
    return (socket.inet_ntoa(data[12:16]), socket.inet_ntoa(data[16:20]),
            source, dest, seq, ack, tcp[13], tcp[20:header], tcp[header:])


def process_environment(service):
    pid = subprocess.check_output(['systemctl', 'show', service, '--property=MainPID', '--value'],
                                  timeout=5, text=True).strip()
    if not pid.isdecimal() or int(pid) <= 1:
        raise ValueError('Required Hub service is not running')
    allowed = {'OWRT_REMOTE_PUBLIC_URL', 'OWRT_REMOTE_VLESS_PORT',
               'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME', 'OWRT_REMOTE_TLS_SERVER_NAME',
               'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT'}
    values = {}
    for line in Path('/proc/' + pid + '/environ').read_bytes().split(b'\0'):
        name, sep, value = line.partition(b'=')
        key = name.decode('ascii', 'replace')
        if sep and key in allowed:
            values[key] = value.decode('utf8', 'replace')
    return pid, values


def configuration():
    config = json.loads(Path('/etc/xray/owrt-remote.json').read_bytes())
    _, env = process_environment('owrt-remote')
    xray_pid, _ = process_environment('owrt-remote-xray')
    owners = subprocess.check_output(['ss', '-H', '-ltnp', 'sport = :' + str(PORT)],
                                     timeout=5, text=True)
    if set(re.findall(r'pid=([0-9]+)', owners)) != {xray_pid}:
        raise ValueError('Hub TLS listener ownership is not exclusive')
    default = env.get('OWRT_REMOTE_VLESS_PORT', '8443')
    emit('HUB_DEFAULTS', {'port': int(default) if default.isdecimal() else 'invalid',
        'public_url_matches_friend': urlsplit(env.get('OWRT_REMOTE_PUBLIC_URL', '')).hostname == HOST,
        'tls_name_matches_friend': (env.get('OWRT_REMOTE_REVERSE_TLS_SERVER_NAME') or
                                   env.get('OWRT_REMOTE_TLS_SERVER_NAME') or HOST) == HOST,
        'legacy_transport_allowed': env.get('OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT') == '1'})
    managed = [i for i in config.get('inbounds', []) if i.get('protocol') == 'vless' and
               (i.get('tag') == 'owrt-remote-vless' or str(i.get('tag', '')).startswith('owrt-remote-vless-port-'))]
    for listener in managed:
        stream = listener.get('streamSettings', {})
        emit('HUB_LISTENER', {'port': listener.get('port'), 'security': stream.get('security'),
            'network': stream.get('network', 'tcp'),
            'clients': len(listener.get('settings', {}).get('clients', [])),
            'proxy_protocol': stream.get('sockopt', {}).get('acceptProxyProtocol', False),
            'tls_min': stream.get('tlsSettings', {}).get('minVersion', ''),
            'tls_max': stream.get('tlsSettings', {}).get('maxVersion', '')})
    connection = sqlite3.connect('file:/var/lib/owrt-remote/hub.db?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in connection.execute('select * from routers')]
    finally:
        connection.close()
    for row in rows:
        if row.get('deleted_at') or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', row['id']):
            continue
        ports = [i for i in managed if i.get('port') == row.get('vless_port')]
        clients = [c for i in ports for c in i.get('settings', {}).get('clients', [])]
        emit('ROUTER_REGISTRY', {'id': row['id'], 'port': row.get('vless_port'),
            'transport': row.get('transport_security'),
            'host_matches_friend': row.get('vps_host') in (HOST, VPS),
            'host_points_to_own_vps': row.get('vps_host') in ('13.143.167.219', 'owrtzks95.duckdns.org'),
            'http_identity_in_listener': any(c.get('id') == row.get('vless_uuid') for c in clients),
            'ssh_identity_in_listener': any(c.get('id') == row.get('ssh_vless_uuid') for c in clients)})
    for version in ('TLSv1_2', 'TLSv1_3'):
        context = ssl.create_default_context()
        context.minimum_version = context.maximum_version = getattr(ssl.TLSVersion, version)
        try:
            with socket.create_connection(('127.0.0.1', PORT), timeout=4) as raw:
                with context.wrap_socket(raw, server_hostname=HOST) as tls:
                    emit('LOCAL_TLS', {'version': version, 'verified': True, 'negotiated': tls.version()})
        except (OSError, ssl.SSLError) as error:
            emit('LOCAL_TLS', {'version': version, 'verified': False, 'error': type(error).__name__})
    command = json.loads(Path('/var/lib/owrt-remote/security-migration/state.json').read_bytes())
    emit('FLEET_PHASE', command.get('phase'))


def observe():
    flows = {}
    peers = {}
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as receiver:
        receiver.setblocking(False)
        emit('TLS_WIRE_OBSERVING_SECONDS', CAPTURE_SECONDS)
        deadline = time.monotonic() + CAPTURE_SECONDS
        while time.monotonic() < deadline:
            ready, _, _ = select.select([receiver], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            packet = tcp_packet(receiver.recv(65535))
            if packet is None:
                continue
            source, dest, sport, dport, seq, ack, flags, options, payload = packet
            incoming = dest == VPS and dport == PORT and source != VPS
            outgoing = source == VPS and sport == PORT and dest != VPS
            if not (incoming or outgoing):
                continue
            peer, peer_port = (source, sport) if incoming else (dest, dport)
            if not ipaddress.ip_address(peer).is_global:
                continue
            key = (peer, peer_port)
            if key not in flows:
                if len(flows) >= 48:
                    continue
                peers.setdefault(peer, len(peers) + 1)
                flows[key] = {'peer': peers[peer], 'client': Stream(), 'server': Stream(), 'acked': 0}
            flow = flows[key]
            flow['client' if incoming else 'server'].add(seq, flags, options, payload)
            if outgoing and flags & 16 and flow['client'].base is not None:
                amount = (ack - flow['client'].base) & 0xffffffff
                if amount < 1048576:
                    flow['acked'] = max(flow['acked'], amount)
    for number, flow in enumerate(flows.values(), 1):
        emit('TLS_WIRE_FLOW', {'flow': number, 'peer': flow['peer'],
            'client': flow['client'].summary(), 'server': flow['server'].summary(),
            'server_acknowledged_client_bytes': flow['acked']})
    emit('TLS_WIRE_TOTAL', {'flows': len(flows), 'peers': len(peers)})


def main():
    if os.name != 'posix' or os.geteuid() != 0:
        raise ValueError('Run on the Ubuntu VPS as root')
    addresses = subprocess.check_output(['ip', '-o', '-4', 'addr', 'show', 'scope', 'global'],
                                        timeout=5, text=True)
    if VPS + '/' not in addresses:
        raise ValueError('Wrong VPS')
    configuration()
    observe()
    emit('TLS_WIRE_READ_ONLY_DONE', True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        emit('TLS_WIRE_DIAGNOSTIC_FAILED', type(error).__name__)
        raise SystemExit(1)
