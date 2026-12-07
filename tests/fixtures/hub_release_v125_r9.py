"""Реконструкция установленного верификатора v125-r9 (тег 43277fc).

Это байтовая копия vps/hub_release.py в том виде, в каком он развёрнут на
стенде до перехода на резервный SSH-канал: подписанный набор FILES из девяти
файлов, без листового install-v125-recovery.py. `verify()` требует точного
совпадения набора файлов манифеста с FILES, поэтому релиз с лишним файлом в
`files` отклоняется ещё до обновления.

Файл НЕ импортируется в проде; используется только тестом совместимости
(tests/test_hub_release_v125_r9_compat.py) как «исходный v125-r9».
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
FILES = {'owrt-remote-hub.py': 4194304, 'mobile_api.py': 131072, 'log-maintenance.py': 131072}
FILES.update({'router-models.json': 4194304, 'hub_import.py': 32768})
FILES.update({'hub_fleet_migration.py': 131072, 'hub_fleet_api.py': 65536, 'hub_fleet_driver.py': 131072})
FILES['hub_fleet_bootstrap.py'] = 131072


def verify(manifest, signature, public_key):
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
    info = json.loads(manifest)
    if 'source_revision' in info and (not isinstance(info['source_revision'], str) or not re.fullmatch('[a-f0-9]{40}', info['source_revision'])):
        raise ValueError('Invalid signed source revision')
    if (info.get('schema') != 1 or type(info.get('sequence')) is not int or info['sequence'] < 1
            or set(info.get('files', {})) != set(FILES)):
        raise ValueError('Некорректный манифест релиза')
    for name, maximum in FILES.items():
        item = info['files'][name]
        if (type(item.get('size')) is not int or not 1 <= item['size'] <= maximum
                or not isinstance(item.get('sha256'), str) or len(item['sha256']) != 64):
            raise ValueError('Некорректные метаданные: ' + name)
    return info


def verify_files(info, files):
    for name in FILES:
        data = files[name]
        if (len(data) != info['files'][name]['size']
                or hashlib.sha256(data).hexdigest() != info['files'][name]['sha256']):
            raise ValueError('Контрольная сумма подписанного файла не совпала: ' + name)


def download(source=RELEASE_SOURCE, public_key=None, minimum_sequence=0):
    def fetch(name, limit):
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
    manifest, signature = fetch('hub-release.json', 16384), fetch('hub-release.sig', 64)
    info = verify(manifest, signature, public_key)
    if info['sequence'] < minimum_sequence:
        raise ValueError('Релиз старее последней подтверждённой сборки')
    files = {name: fetch(name, FILES[name]) for name in FILES}
    verify_files(info, files)
    return files, manifest, signature, info
