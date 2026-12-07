"""Переходный пакет: новый манифест обязан проходить верификатор v125-r9.

Установленный верификатор v125-r9 требует точного совпадения набора подписанных
файлов (`set(info['files']) == set(FILES)`). Резервный установщик
install-v125-recovery.py не должен попадать в подписанный набор `files` — иначе
v125-r9 отклонит релиз ещё до запуска обновления. Его точные байты встраиваются
в подписанный компонент owrt-remote-hub.py (см. scripts/embed-reserve-channel.py),
поэтому переходный манифест остаётся набором из девяти файлов без лишнего поля.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]

# openssl нужен верификатору (pkeyutl -rawin); Git for Windows поставляет его.
SH = str(Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe') if os.name == 'nt' else shutil.which('sh')
if os.name == 'nt':
    os.environ['PATH'] = str(Path(SH).parent) + os.pathsep + os.environ['PATH']


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class V125R9ManifestCompatibilityTests(unittest.TestCase):
    def setUp(self):
        # Исходный верификатор v125-r9 (реконструкция тега 43277fc), а не
        # текущий vps/hub_release.py — тест проверяет именно старый клиент.
        self.r9 = load('hub_release_v125_r9', 'tests/fixtures/hub_release_v125_r9.py')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        key = Ed25519PrivateKey.generate()
        (self.root / 'key.pem').write_bytes(key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        self.sign = key.sign
        self.signed = {name: ('data ' + name).encode() for name in self.r9.FILES}

    def _files_meta(self, files):
        return {name: {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                for name, data in files.items()}

    def _verify(self, manifest):
        signature = self.sign(manifest)
        return self.r9.verify(manifest, signature, str(self.root / 'key.pem'))

    def test_transition_manifest_passes_original_v125_r9_verifier(self):
        # Новый формат: ровно девять подписанных файлов, без лишнего поля.
        body = {'schema': 1, 'sequence': 1, 'files': self._files_meta(self.signed)}
        info = self._verify(json.dumps(body, sort_keys=True).encode())
        self.assertEqual(set(info['files']), set(self.r9.FILES))

    def test_reserve_script_inside_files_is_rejected_by_v125_r9(self):
        # Старый (сломанный) формат: лишний файл в подписанном наборе `files`
        # должен быть отклонён v125-r9 ещё до обновления.
        broken = dict(self.signed)
        broken['install-v125-recovery.py'] = b'#!/usr/bin/env python3\n# reserve\n'
        body = {'schema': 1, 'sequence': 1, 'files': self._files_meta(broken)}
        with self.assertRaisesRegex(ValueError, 'Некорректный манифест'):
            self._verify(json.dumps(body, sort_keys=True).encode())

    def test_current_verifier_accepts_the_same_transition_manifest(self):
        # Текущий vps/hub_release.py обязан принимать тот же переходный манифест
        # (набор files не изменился) и игнорировать устаревшее поле `leaf`, если
        # оно ещё встречается в ранее подписанных релизах.
        current = load('hub_release_current', 'vps/hub_release.py')
        self.assertEqual(set(current.FILES), set(self.r9.FILES))
        body = {'schema': 1, 'sequence': 1, 'files': self._files_meta(self.signed),
                'leaf': {'install-v125-recovery.py': {'size': 7, 'sha256': 'a' * 64}}}
        info = current.verify(json.dumps(body, sort_keys=True).encode(),
                              self.sign(json.dumps(body, sort_keys=True).encode()),
                              str(self.root / 'key.pem'))
        self.assertEqual(set(info['files']), set(self.signed))


if __name__ == '__main__':
    unittest.main()
