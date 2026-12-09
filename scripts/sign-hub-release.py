#!/usr/bin/env python3
"""Prepare reviewable signed Hub release artifacts locally; never publishes.

The release description travels inside the signed candidate: this script injects
the description passed via --notes/--notes-file into the candidate's
HUB_UPDATE_NOTES constant before signing, so the verified build shown by the
panel carries the description of exactly that build. A build prepared without a
description ships an empty HUB_UPDATE_NOTES and the panel shows its standard
"no description" text. The manifest sequence is cross-checked against the
declared panel version and package revision (version*10000 + release).
"""
import argparse
import ast
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]

HUB_SOURCE = 'vps/owrt-remote-hub.py'
RELEASE_FILES = ('owrt-remote-hub.py', 'mobile_api.py', 'log-maintenance.py', 'router-models.json',
                 'hub_import.py', 'hub_fleet_migration.py', 'hub_fleet_api.py', 'hub_fleet_driver.py',
                 'hub_fleet_bootstrap.py')


def hub_source_version(text):
    match = re.search(r'appBannerVersion[^>]*>(v[0-9]+)', text)
    if not match:
        raise SystemExit('В сборке не указана версия панели (appBannerVersion).')
    return match[1]


def hub_source_release(text):
    match = re.search(r'(?m)^HUB_PACKAGE_RELEASE\s*=[ \t]*([1-9][0-9]*)[ \t]*(?:#.*)?\r?$', text)
    if match:
        return int(match[1])
    if re.search(r'(?m)^HUB_PACKAGE_RELEASE[ \t]*=', text):
        raise SystemExit('Некорректная ревизия сборки панели.')
    return 1


def inject_update_notes(text, notes):
    """Replace the HUB_UPDATE_NOTES constant with this release's description."""
    notes = notes.replace('\r\n', '\n').replace('\r', '\n').strip()
    replacement = 'HUB_UPDATE_NOTES = ' + repr(notes) + '\n'
    tree = ast.parse(text)
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == 'HUB_UPDATE_NOTES'):
            lines = text.splitlines(keepends=True)
            start = node.lineno - 1
            end = node.end_lineno
            return ''.join(lines[:start] + [replacement] + lines[end:])
    return text.rstrip('\n') + '\n\n' + replacement


def git_env():
    env = dict(os.environ)
    count = env.get('GIT_CONFIG_COUNT', '0')
    if count.isdecimal() and any('GIT_CONFIG_VALUE_' + str(i) not in env for i in range(min(int(count), 100))):
        env['GIT_CONFIG_COUNT'] = '0'
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key', type=Path)
    parser.add_argument('--sequence', type=int)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--generate-key', action='store_true')
    parser.add_argument('--source', type=Path, default=ROOT, help='Explicit local source copy for a control candidate')
    parser.add_argument('--notes', type=str, default=None, help='Description of this release (inline)')
    parser.add_argument('--notes-file', type=Path, default=None, help='UTF-8 file with the release description')
    parser.add_argument('--collect-notes', action='store_true',
                        help='Print non-merge commit subjects since the last tag (or --since) and exit')
    parser.add_argument('--since', type=str, default=None, help='Ref for --collect-notes (default: last tag)')
    args = parser.parse_args()
    source = args.source.resolve()
    env = git_env()

    if args.collect_notes:
        since = args.since
        if since is None:
            try:
                since = subprocess.check_output(['git', 'describe', '--tags', '--abbrev=0', 'HEAD'],
                                                cwd=source, env=env, text=True, timeout=10).strip()
            except subprocess.CalledProcessError:
                since = ''
        spec = (since + '..HEAD') if since else 'HEAD'
        try:
            out = subprocess.check_output(['git', 'log', '--no-merges', '--format=%s', spec],
                                          cwd=source, env=env, text=True, timeout=10)
        except subprocess.CalledProcessError as exc:
            raise SystemExit('Не удалось собрать коммиты: ' + str(exc))
        sys.stdout.write(out)
        return

    if args.notes is not None and args.notes_file is not None:
        raise SystemExit('Укажите либо --notes, либо --notes-file.')
    if args.key is None or args.sequence is None or args.output is None:
        raise SystemExit('Для подписания нужны --key, --sequence и --output.')
    notes = args.notes if args.notes is not None else (
        args.notes_file.read_text(encoding='utf-8') if args.notes_file else '')

    hub_text = (source / HUB_SOURCE).read_text(encoding='utf-8')
    version = hub_source_version(hub_text)
    release = hub_source_release(hub_text)
    expected_sequence = int(version[1:]) * 10000 + release
    if args.sequence != expected_sequence:
        raise SystemExit('Ревизия подписи не соответствует сборке: для ' + version + '-r' + str(release)
                         + ' ожидается sequence ' + str(expected_sequence) + ', передан ' + str(args.sequence) + '.')

    if 'HUB_LANGUAGE_BUNDLE' in hub_text:
        subprocess.run([sys.executable, str(source / 'scripts/embed-hub-language.py'), '--check'],
                       check=True, timeout=20)
    subprocess.run([sys.executable, str(source / 'scripts/embed-security-bridge.py'), '--check'],
                   check=True, timeout=20)
    if 'HUB_FILE_MANAGER_BUNDLE' in hub_text:
        subprocess.run([sys.executable, str(source / 'scripts/embed-file-manager.py'), '--check'],
                       check=True, timeout=20)

    hub_text = inject_update_notes(hub_text, notes)
    hub_bytes = hub_text.encode('utf-8').replace(b'\r\n', b'\n')
    ast.parse(hub_bytes)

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
    for name in RELEASE_FILES:
        data = hub_bytes if name == 'owrt-remote-hub.py' else (source / 'vps' / name).read_bytes().replace(b'\r\n', b'\n')
        if name.endswith('.py'):
            ast.parse(data)
        else:
            json.loads(data)
        (args.output / name).write_bytes(data)
        files[name] = {'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=source, env=env, text=True, timeout=10).strip()
    if len(commit) != 40 or any(c not in '0123456789abcdef' for c in commit):
        raise SystemExit('Immutable source commit required')
    manifest = json.dumps({'schema': 1, 'sequence': args.sequence, 'source_revision': commit, 'files': files},
                          sort_keys=True, separators=(',', ':')).encode()
    (args.output / 'hub-release.json').write_bytes(manifest)
    (args.output / 'hub-release.sig').write_bytes(key.sign(manifest))
    (args.output / 'update-public-key.pem').write_bytes(public)
    print('Signed release artifacts prepared; public key SHA256: ' + hashlib.sha256(public).hexdigest())


if __name__ == '__main__':
    main()
