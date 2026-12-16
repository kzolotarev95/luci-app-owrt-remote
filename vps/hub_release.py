"""Signed release transport. Only the installed public key is trusted.

This module is installed during the explicit security migration, separately
from the update candidate; the candidate cannot replace the verifier or key.
"""
import hashlib
import json
import re
from pathlib import Path
import subprocess
import tempfile
import urllib.parse
import urllib.request

RELEASE_SOURCE = 'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download'
RELEASE_DOWNLOAD_BASE = 'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download'
# v125-r9 (sequence 1250009) и все более ранние релизы сняты с канала обновления.
# Переходная сборка v125-r9 больше не должна быть целью обновления: актуальный
# подписанный канал начинается с v201-r3 (sequence 2010003).
RETIRED_LEGACY_SEQUENCE = 1250009
# Per-file upper bounds shared by every Hub release. Kept as a map so a
# historical manifest can be validated even when its declared file set differs
# from the current release; the declared set must still be a subset of this
# universe and include the main panel file.
HUB_RELEASE_FILE_CAPS = {
    'owrt-remote-hub.py': 4194304,
    'mobile_api.py': 131072,
    'log-maintenance.py': 131072,
    'router-models.json': 4194304,
    'hub_import.py': 32768,
    'hub_fleet_migration.py': 131072,
    'hub_fleet_api.py': 65536,
    'hub_fleet_driver.py': 131072,
    'hub_fleet_bootstrap.py': 131072,
}
# Backward-compatible alias: the exact file set of the current release.
FILES = HUB_RELEASE_FILE_CAPS


def release_download_source(tag):
    """Base URL of a specific release tag (HTTPS, tag-safe)."""
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', tag):
        raise ValueError('Некорректный тег релиза.')
    return RELEASE_DOWNLOAD_BASE + '/' + tag


def _verify_signature(manifest, signature, public_key):
    if len(manifest) > 16384 or len(signature) != 64:
        raise ValueError('Некорректный размер подписанного манифеста')
    with tempfile.TemporaryDirectory(prefix='owrt-release-verify-') as temp:
        root = Path(temp)
        (root / 'manifest').write_bytes(manifest)
        (root / 'signature').write_bytes(signature)
        result = subprocess.run(['openssl', 'pkeyutl', '-verify', '-pubin', '-inkey', str(public_key),
                                 '-rawin', '-in', str(root / 'manifest'), '-sigfile', str(root / 'signature')],
                                capture_output=True, timeout=10)
        if result.returncode:
            raise ValueError('Подпись релиза не прошла проверку; файлы не заменены')


def verify(manifest, signature, public_key):
    _verify_signature(manifest, signature, public_key)
    info = json.loads(manifest)
    if 'source_revision' in info and (not isinstance(info['source_revision'], str)
                                      or not re.fullmatch('[a-f0-9]{40}', info['source_revision'])):
        raise ValueError('Invalid signed source revision')
    if (info.get('schema') != 1 or type(info.get('sequence')) is not int or info['sequence'] < 1):
        raise ValueError('Некорректный манифест релиза')
    declared = info.get('files')
    if not isinstance(declared, dict) or not declared:
        raise ValueError('Некорректный манифест релиза')
    if 'owrt-remote-hub.py' not in declared:
        raise ValueError('В релизе нет основного файла панели.')
    for name, item in declared.items():
        if name not in HUB_RELEASE_FILE_CAPS:
            raise ValueError('Некорректные метаданные: ' + name)
        maximum = HUB_RELEASE_FILE_CAPS[name]
        if (type(item.get('size')) is not int or not 1 <= item['size'] <= maximum
                or not isinstance(item.get('sha256'), str) or len(item['sha256']) != 64):
            raise ValueError('Некорректные метаданные: ' + name)
    return info


def verify_files(info, files):
    for name, item in info['files'].items():
        data = files[name]
        if (len(data) != item['size']
                or hashlib.sha256(data).hexdigest() != item['sha256']):
            raise ValueError('Контрольная сумма подписанного файла не совпала: ' + name)


def _fetch(source, name, limit):
    url = source.rstrip('/') + '/' + name
    if urllib.parse.urlsplit(url).scheme != 'https':
        raise ValueError('Релиз должен загружаться по HTTPS')
    request = urllib.request.Request(url, headers={'User-Agent': 'OWRT-Hub-Signed-Updater', 'Cache-Control': 'no-cache'})
    with urllib.request.urlopen(request, timeout=20) as response:
        if urllib.parse.urlsplit(response.geturl()).scheme != 'https':
            raise ValueError('Недопустимое перенаправление релиза')
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Превышен размер файла релиза')
    return data


def probe(source=RELEASE_SOURCE, public_key=None):
    """Download and verify only the signed manifest (no release files)."""
    manifest = _fetch(source, 'hub-release.json', 16384)
    signature = _fetch(source, 'hub-release.sig', 64)
    info = verify(manifest, signature, public_key)
    return manifest, signature, info


def download(source=RELEASE_SOURCE, public_key=None, minimum_sequence=0):
    manifest, signature, info = probe(source, public_key)
    if info['sequence'] <= RETIRED_LEGACY_SEQUENCE:
        raise ValueError('Релиз v125-r9 и старше снят с канала обновления; требуется актуальная подписанная сборка')
    if minimum_sequence and info['sequence'] < minimum_sequence:
        raise ValueError('Релиз старее последней подтверждённой сборки')
    files = {name: _fetch(source, name, HUB_RELEASE_FILE_CAPS[name]) for name in info['files']}
    verify_files(info, files)
    return files, manifest, signature, info
