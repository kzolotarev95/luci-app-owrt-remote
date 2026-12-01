#!/usr/bin/env python3
"""Short-lived raw TLS port alias to the existing Hub listener, without TLS termination."""
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import sys
import tempfile
import time

HOST = '132.243.19.232'
BACKEND_PORT = 8444
TEST_PORT = 8445
DURATION = 180


def relay(listener, duration=DURATION, backend=('127.0.0.1', BACKEND_PORT), ready=None, report=None):
    selector = selectors.DefaultSelector()
    pairs = {}
    deadline = time.monotonic() + duration
    counts = {}
    listener.setblocking(False)
    selector.register(listener, selectors.EVENT_READ)

    def close(sock):
        state = pairs.get(sock)
        sockets = (sock, state['peer']) if state else (sock,)
        for item in sockets:
            pairs.pop(item, None)
            try:
                selector.unregister(item)
            except (KeyError, ValueError):
                pass
            item.close()

    def watch(sock):
        state = pairs[sock]
        flags = (selectors.EVENT_READ if not state['eof'] and
                 len(pairs[state['peer']]['buffer']) < 65536 else 0)
        if state['buffer']:
            flags |= selectors.EVENT_WRITE
        try:
            selector.get_key(sock)
        except KeyError:
            if flags:
                selector.register(sock, flags)
        else:
            if flags:
                selector.modify(sock, flags)
            else:
                selector.unregister(sock)

    try:
        if ready:
            ready()
        while time.monotonic() < deadline:
            for key, flags in selector.select(min(.25, max(0, deadline - time.monotonic()))):
                sock = key.fileobj
                if sock is listener:
                    client, _ = listener.accept()
                    if len(pairs) >= 128:
                        client.close()
                        continue
                    try:
                        target = socket.create_connection(backend, timeout=2)
                    except OSError:
                        client.close()
                        continue
                    client.setblocking(False)
                    target.setblocking(False)
                    try:
                        original = client.getsockopt(socket.SOL_IP, 80, 16)
                        original_port = int.from_bytes(original[2:4], 'big')
                    except OSError:
                        original_port = client.getsockname()[1]
                    bucket = counts.setdefault(str(original_port), {'accepted': 0, 'client_bytes': 0, 'server_bytes': 0})
                    bucket['accepted'] += 1
                    pairs[client] = {'peer': target, 'buffer': bytearray(), 'eof': False, 'shutdown': False,
                                     'bucket': bucket, 'direction': 'client_bytes'}
                    pairs[target] = {'peer': client, 'buffer': bytearray(), 'eof': False, 'shutdown': False,
                                     'bucket': bucket, 'direction': 'server_bytes'}
                    watch(client)
                    watch(target)
                    continue
                if sock not in pairs:
                    continue
                state = pairs[sock]
                peer = state['peer']
                try:
                    if flags & selectors.EVENT_READ:
                        try:
                            value = sock.recv(16384)
                        except BlockingIOError:
                            value = None
                        if value:
                            state['bucket'][state['direction']] += len(value)
                            pairs[peer]['buffer'].extend(value)
                        elif value == b'':
                            state['eof'] = True
                    if flags & selectors.EVENT_WRITE and state['buffer']:
                        try:
                            sent = sock.send(state['buffer'])
                            del state['buffer'][:sent]
                        except BlockingIOError:
                            pass
                    for current in (sock, peer):
                        other = pairs[current]['peer']
                        if pairs[other]['eof'] and not pairs[current]['buffer'] and not pairs[current]['shutdown']:
                            current.shutdown(socket.SHUT_WR)
                            pairs[current]['shutdown'] = True
                    if state['eof'] and pairs[peer]['eof'] and not state['buffer'] and not pairs[peer]['buffer']:
                        close(sock)
                    else:
                        watch(sock)
                        watch(peer)
                except OSError:
                    close(sock)
            if report:
                report(counts)
    finally:
        for sock in list(pairs):
            close(sock)
        selector.close()
        listener.close()


def guard():
    if os.name != 'posix' or os.geteuid() != 0:
        raise ValueError('Ubuntu VPS root required')
    addresses = subprocess.check_output(['ip', '-o', '-4', 'addr', 'show', 'scope', 'global'],
                                        text=True, timeout=5)
    if HOST + '/' not in addresses:
        raise ValueError('Wrong VPS')
    pid = subprocess.check_output(['systemctl', 'show', 'owrt-remote-xray', '--property=MainPID', '--value'],
                                 text=True, timeout=5).strip()
    if not pid.isdecimal() or int(pid) <= 1:
        raise ValueError('Hub Xray is not running')
    import re
    owners = subprocess.check_output(['ss', '-H', '-ltnp', 'sport = :' + str(BACKEND_PORT)],
                                     text=True, timeout=5)
    if set(re.findall(r'pid=([0-9]+)', owners)) != {pid}:
        raise ValueError('Hub port ownership requires review')
    config = json.loads(Path('/etc/xray/owrt-remote.json').read_bytes())
    found = [i for i in config.get('inbounds', []) if i.get('port') == BACKEND_PORT and
             i.get('protocol') == 'vless' and i.get('streamSettings', {}).get('security') == 'tls']
    if len(found) != 1:
        raise ValueError('Expected existing Hub TLS listener')


def main():
    guard()
    if len(sys.argv) == 3 and sys.argv[1] == '--serve':
        metrics = Path(sys.argv[2])
        if (metrics.name != 'metrics.json' or metrics.parent.parent != Path('/tmp') or
                not metrics.parent.name.startswith('owrt-hub-tcp-front-') or metrics.parent.is_symlink()):
            raise ValueError('Invalid private metrics path')
        def report(value):
            candidate = metrics.with_name('metrics.new')
            candidate.write_text(json.dumps(value))
            os.replace(candidate, metrics)
        with socket.socket() as listener:
            listener.bind(('0.0.0.0', TEST_PORT))
            listener.listen(8)
            try:
                relay(listener, ready=lambda: print('ALTERNATE_TLS_PORT_READY=8445', flush=True), report=report)
            finally:
                metrics.unlink(missing_ok=True)
                metrics.with_name('metrics.new').unlink(missing_ok=True)
                metrics.parent.rmdir()
        return
    redirect = sys.argv[1:] == ['--redirect']
    if sys.argv[1:] and not redirect:
        raise ValueError('Unexpected arguments')
    if redirect:
        prior = subprocess.run(['nft', 'list', 'table', 'inet', 'owrt_hub_tcp_front_probe'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        if prior.returncode == 0:
            raise ValueError('Previous TCP front probe is still active')
    os.umask(0o077)
    metrics = Path(tempfile.mkdtemp(prefix='owrt-hub-tcp-front-')) / 'metrics.json'
    child = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), '--serve', str(metrics)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True)
    # The child emits only a fixed readiness line; no packet contents are logged.
    ready = selectors.DefaultSelector()
    try:
        ready.register(child.stdout, selectors.EVENT_READ)
        value = child.stdout.readline() if ready.select(10) else b''
        if value.strip() != b'ALTERNATE_TLS_PORT_READY=8445':
            child.terminate()
            child.wait(timeout=5)
            metrics.unlink(missing_ok=True)
            metrics.with_name('metrics.new').unlink(missing_ok=True)
            metrics.parent.rmdir()
            raise ValueError('Temporary port unavailable')
        if redirect:
            try:
                # Cleanup is independent of this SSH connection. It runs before
                # the relay's deadline, so no redirect can remain without it.
                nft_binary = subprocess.check_output(['sh', '-c', 'command -v nft'], text=True, timeout=3).strip()
                subprocess.run(['systemd-run', '--quiet', '--collect',
                    '--unit=owrt-hub-tcp-front-cleanup-' + str(os.getpid()), '--on-active=120s',
                    nft_binary, 'delete', 'table', 'inet', 'owrt_hub_tcp_front_probe'],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
                rule = ('table inet owrt_hub_tcp_front_probe {\n chain new_connections {\n'
                        ' type nat hook prerouting priority dstnat; policy accept;\n'
                        ' ip daddr 132.243.19.232 tcp dport 8444 counter redirect to :8445\n }\n}\n')
                subprocess.run([nft_binary, '-f', '-'], input=rule.encode(), check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except BaseException:
                child.terminate()
                child.wait(timeout=5)
                raise
            print('TCP_FRONT_PROBE_ACTIVE=8444->8445->127.0.0.1:8444; automatic_cleanup_seconds=120', flush=True)
        print('ALTERNATE_TLS_PORT_READY=8445; backend=8444; lifetime_seconds=180', flush=True)
        print('Hub and router profiles, keys and certificates are unchanged.', flush=True)
        if redirect:
            print('Manual cleanup: nft delete table inet owrt_hub_tcp_front_probe', flush=True)
        print('TCP_FRONT_OBSERVING_SECONDS=25', flush=True)
        time.sleep(25)
        if metrics.exists():
            print('TCP_FRONT_CONNECTIONS=' + metrics.read_text(), flush=True)
        if redirect:
            listing = subprocess.check_output(['nft', '-j', 'list', 'table', 'inet', 'owrt_hub_tcp_front_probe'], timeout=5)
            counters = [expr['counter'] for item in json.loads(listing).get('nftables', [])
                        for expr in item.get('rule', {}).get('expr', []) if 'counter' in expr]
            print('TCP_FRONT_NAT_COUNTERS=' + json.dumps(counters), flush=True)
    finally:
        ready.close()
        child.stdout.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('ALTERNATE_TLS_PROBE_FAILED=' + type(error).__name__, flush=True)
        raise SystemExit(1)
