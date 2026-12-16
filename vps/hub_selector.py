#!/usr/bin/env python3
"""OWRT Hub version selector — a standalone, release-independent service.

This is a *bootstrap* service installed by the local installer (vps/install.sh)
and is deliberately NOT part of the signed Hub release set. Installing or
rolling back a Hub release therefore never replaces it, so the version selector
keeps working on any Hub release — including old releases that have no selector
of their own.

It listens on 127.0.0.1:8089 and serves the same API the panel frontend already
expects under /api/hub-update/{list,select,start,check}:

    GET  /api/hub-update              -> check + snapshot (polling)
    POST /api/hub-update/check        -> re-check the latest signed release
    POST /api/hub-update/list         -> force-refresh the release catalog
    POST /api/hub-update/select {tag} -> download+verify a specific release tag
    POST /api/hub-update/start {tag}  -> install/rollback the selected tag
    POST /api/hub-update/start {revision} -> install the latest-checked release

Trust model is unchanged: it reuses the version-independent verifier
hub_release.py (Ed25519 signature + per-file SHA256) and the installed public
key update-public-key.pem. Both are installer bootstrap files, not release
files. Owner privilege is checked against the shared panel session store
(hub-sessions.json / hub-auth.json), so it does not depend on the installed Hub
release either.

Only files declared in a signed release manifest are backed up and replaced;
the selector, verifier, key and other bootstrap files are left untouched.
"""
import argparse
import ast
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import warnings
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ----------------------------------------------------------------------------
# Paths and constants. APP_DIR is the directory containing the installed Hub
# release files; hub_release.py and update-public-key.pem live next to them.
# ----------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("OWRT_REMOTE_STATE_DIR", "/var/lib/owrt-remote"))
HUB_FILE = APP_DIR / "owrt-remote-hub.py"
VERIFIER_FILE = APP_DIR / "hub_release.py"
KEY_FILE = APP_DIR / "update-public-key.pem"
AUTH_FILE = STATE_DIR / "hub-auth.json"
SESSIONS_FILE = STATE_DIR / "hub-sessions.json"
SELECTOR_DIR = STATE_DIR / "selector"
JOB_FILE = SELECTOR_DIR / "job.json"
TRUSTED_FILE = SELECTOR_DIR / "trusted-release.json"
ROLLBACK_DIR = SELECTOR_DIR / "backup"  # rolling previous copies, one per file
# The Hub may have committed an anti-rollback record before the selector was
# introduced; seed from it once so the latest channel keeps the same policy.
HUB_LEGACY_TRUSTED_FILE = STATE_DIR / "panel-update" / "trusted-release.json"

SESSION_COOKIE = "owrt_remote_session"
SESSION_TTL_SECONDS = int(os.environ.get("OWRT_REMOTE_SESSION_TTL", str(30 * 24 * 60 * 60)))

HUB_HEALTH_URL = os.environ.get("OWRT_REMOTE_HUB_HEALTH_URL", "http://127.0.0.1:8088/health")
HUB_RELEASES_API = "https://api.github.com/repos/kzolotarev95/luci-app-owrt-remote/releases"
HUB_RELEASE_DOWNLOAD_BASE = "https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download"
HUB_UPDATE_LIMIT = 4 * 1024 * 1024
HUB_UPDATE_ACTIVE = {"starting", "installing", "restarting", "rollback"}
RETIRED_LEGACY_SEQUENCE = 1250009
DATED_BACKUP_LIMIT = 5

SELECTOR_BIND = os.environ.get("OWRT_SELECTOR_BIND", "127.0.0.1")
SELECTOR_PORT = int(os.environ.get("OWRT_SELECTOR_PORT", "8089"))


# ----------------------------------------------------------------------------
# Small self-contained helpers (no dependency on the installed Hub source).
# ----------------------------------------------------------------------------
def now_ts():
    return int(time.time())


def atomic_write(path, data, mode=0o600):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def parse_cookies(header):
    result = {}
    for chunk in str(header or "").split(";"):
        if "=" not in chunk:
            continue
        key, _, value = chunk.partition("=")
        key = key.strip()
        if key:
            result[key] = urllib.parse.unquote(value.strip())
    return result


def hub_update_version(data):
    match = re.search(rb'appBannerVersion[^>]*>(v[0-9]+)', data)
    return match[1].decode('ascii') if match else 'последняя сборка'


def hub_update_release(data):
    match = re.search(rb'(?m)^HUB_PACKAGE_RELEASE\s*=[ \t]*([1-9][0-9]*)[ \t]*(?:#.*)?\r?$', data)
    if match:
        return int(match[1])
    if re.search(rb'(?m)^HUB_PACKAGE_RELEASE[ \t]*=', data):
        raise ValueError('Некорректная ревизия сборки панели.')
    return 1


def hub_update_sequence(data):
    match = re.search(rb'appBannerVersion[^>]*>v([0-9]+)', data)
    if not match:
        raise ValueError('В сборке не указана версия панели.')
    return int(match[1]) * 10000 + hub_update_release(data)


def hub_update_tag_sequence(tag):
    match = re.fullmatch(r'v([0-9]+)(?:-r([0-9]+))?', tag)
    if not match:
        return None
    return int(match[1]) * 10000 + (int(match[2]) if match[2] else 1)


def hub_update_notes(data):
    try:
        tree = ast.parse(data.decode('utf-8'))
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == 'HUB_UPDATE_NOTES'):
                value = ast.literal_eval(node.value)
                if isinstance(value, str):
                    return value.replace('\r\n', '\n').replace('\r', '\n').strip()[:4000]
    except (UnicodeDecodeError, SyntaxError, ValueError):
        pass
    return ''


def hub_update_older_version(candidate_version, installed_version, candidate_release=1, installed_release=1):
    candidate = re.fullmatch(r'v([0-9]+)', candidate_version)
    installed = re.fullmatch(r'v([0-9]+)', installed_version)
    return bool(candidate and installed
                and (int(candidate[1]), candidate_release) < (int(installed[1]), installed_release))


def validate_hub_source(data):
    """The candidate must look like a Hub panel and compile cleanly."""
    if not HUB_UPDATE_LIMIT >= len(data) >= 50000:
        raise ValueError('Некорректный размер файла обновления панели.')
    source = data.decode('utf-8')
    if not all(marker in source for marker in ('class App:', 'class Handler(', 'def dashboard_html(', 'def main():')):
        raise ValueError('Источник вернул файл, не похожий на панель Hub.')
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', SyntaxWarning)
        compile(source, 'owrt-remote-hub.py', 'exec', dont_inherit=True)
    return data


def security_baseline(data):
    """Refuse any release below the minimum security policy (mirrors the Hub)."""
    tree = ast.parse(data.decode('utf-8'))
    values = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in ('HUB_SECURITY_REVISION', 'MIN_PASSWORD_LENGTH')):
            values[node.targets[0].id] = ast.literal_eval(node.value)
    return (values.get('HUB_SECURITY_REVISION', 0) >= 1 and values.get('MIN_PASSWORD_LENGTH', 0) >= 12
            and not any(isinstance(node, ast.FunctionDef) and node.name == 'legacy_admin_ok' for node in ast.walk(tree)))


def hub_update_health(url, revision, attempts=30):
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(url + '?panel-update=1', timeout=2) as response:
                data = json.loads(response.read(4096))
            if data.get('ok') and data.get('revision') == revision:
                return True
        except (OSError, ValueError):
            pass
        time.sleep(2)
    return False


def signed_release_module():
    import importlib.util
    if not VERIFIER_FILE.is_file():
        raise ValueError('Нужна установка модуля подписанных релизов через локальный установщик.')
    spec = importlib.util.spec_from_file_location('owrt_signed_release', VERIFIER_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hub_update_fetch_releases():
    releases = []
    page = 1
    while page <= 10:
        url = HUB_RELEASES_API + '?per_page=100&page=' + str(page)
        request = urllib.request.Request(url, headers={
            'User-Agent': 'OWRT-Hub-Signed-Updater', 'Accept': 'application/vnd.github+json', 'Cache-Control': 'no-cache'})
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read(10 * 1024 * 1024))
        if not isinstance(data, list) or not data:
            break
        releases.extend(data)
        if len(data) < 100:
            break
        page += 1
    return releases


# ----------------------------------------------------------------------------
# Independent owner check against the shared panel session/auth state.
# ----------------------------------------------------------------------------
def owner_username():
    try:
        data = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("username") or "admin")
    except Exception:
        pass
    return "admin"


def session_for_token(token):
    if not token:
        return None
    wanted = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        data = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    sessions = data.get("sessions", []) if isinstance(data, dict) else []
    if not isinstance(sessions, list):
        return None
    now = now_ts()
    for session in sessions:
        if not isinstance(session, dict):
            continue
        if not secrets.compare_digest(str(session.get("token_hash", "")), wanted):
            continue
        if int(session.get("expires_at") or 0) <= now:
            return None
        return session
    return None


def owner_session(token):
    session = session_for_token(token)
    if not session:
        return None
    if secrets.compare_digest(str(session.get("username", "")), owner_username()):
        return session
    return None


class SelectorServiceError(Exception):
    """Короткое сообщение для пользователя + полный технический detail."""

    def __init__(self, message, detail=''):
        super().__init__(message)
        self.detail = detail


# ----------------------------------------------------------------------------
# Selector manager.
# ----------------------------------------------------------------------------
class SelectorManager:
    check_interval = 300

    def __init__(self):
        self.target = HUB_FILE
        self.csrf = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.checked_at = 0
        self.checking = False
        self.error = ''
        self.source_incompatible = ''
        self.candidate = None
        self.remote_revision = ''
        self.remote_version = ''
        self.remote_release = 1
        self.remote_notes = ''
        self.signed_release = None
        self.health_url = HUB_HEALTH_URL
        self.source = HUB_RELEASE_DOWNLOAD_BASE
        # Catalog + explicit selection state.
        self.releases = []
        self.releases_error = ''
        self.releases_checked_at = 0
        self.listing = False
        self.selected_tag = ''
        self.selected_sequence = 0
        SELECTOR_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)

    # -- anti-rollback / trusted release -------------------------------------
    def load_trusted(self):
        path = TRUSTED_FILE
        if not path.exists() and HUB_LEGACY_TRUSTED_FILE.exists():
            path = HUB_LEGACY_TRUSTED_FILE
        if not path.exists():
            return {'sequence': 0, 'manifest_sha256': ''}
        value = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or type(value.get('sequence')) is not int or value['sequence'] < 1
                or not isinstance(value.get('manifest_sha256'), str)
                or not re.fullmatch('[0-9a-f]{64}', value['manifest_sha256'])):
            raise ValueError('Повреждена запись доверенного релиза; обновление заблокировано.')
        return value

    def save_trusted(self, sequence, manifest_sha256):
        atomic_write(TRUSTED_FILE, json.dumps(
            {'sequence': sequence, 'manifest_sha256': manifest_sha256}).encode(), 0o600)

    # -- persisted job -------------------------------------------------------
    def load_job(self):
        if not JOB_FILE.exists():
            return {}
        try:
            data = json.loads(JOB_FILE.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_job(self, job):
        atomic_write(JOB_FILE, json.dumps(job, ensure_ascii=False).encode(), 0o600)

    # -- installed identity --------------------------------------------------
    def current_identity(self):
        source = self.target.read_bytes()
        return {
            'revision': hashlib.sha256(source).hexdigest(),
            'version': hub_update_version(source),
            'release': hub_update_release(source),
            'sequence': hub_update_sequence(source),
            'notes': hub_update_notes(source),
        }

    # -- candidate fetch -----------------------------------------------------
    def fetch_candidate(self, tag=None):
        verifier = signed_release_module()
        if not KEY_FILE.is_file():
            raise ValueError('Не установлен доверенный ключ подписи обновлений.')
        trusted = self.load_trusted()
        if tag is None:
            source = getattr(verifier, 'RELEASE_SOURCE', HUB_RELEASE_DOWNLOAD_BASE)
            minimum = trusted['sequence']
        else:
            source = verifier.release_download_source(tag)
            minimum = 0  # explicit owner-confirmed rollback is allowed
        release = verifier.download(public_key=KEY_FILE, minimum_sequence=minimum, source=source)
        if (release[3]['sequence'] == trusted['sequence']
                and trusted['manifest_sha256'] != hashlib.sha256(release[1]).hexdigest()):
            raise ValueError('Номер релиза уже использован другой сборкой')
        self.signed_release = release
        return release[0]['owrt-remote-hub.py']

    # -- catalog -------------------------------------------------------------
    def list_releases(self, force=False):
        with self.lock:
            job = self.load_job()
            if self.listing or job.get('status') in HUB_UPDATE_ACTIVE:
                return
            if self.releases_checked_at and time.monotonic() - self.releases_checked_at < (15 if force else 300):
                return
            self.listing = True
        try:
            threading.Thread(target=self._list_releases, name='owrt-selector-release-list', daemon=True).start()
        except Exception:
            with self.lock:
                self.listing = False
            raise

    def _release_catalog_entry(self, release, verifier, key, current_sequence):
        tag = release.get('tag_name', '')
        entry = {'tag': tag, 'version': '', 'release': 1, 'sequence': 0,
                 'published_at': release.get('published_at', ''),
                 'installed': False, 'available': False, 'reason': ''}
        match = re.fullmatch(r'v([0-9]+)(?:-r([0-9]+))?', tag)
        if match:
            entry['version'] = 'v' + match[1]
            entry['release'] = int(match[2]) if match[2] else 1
        if release.get('draft') or release.get('prerelease'):
            return None
        assets = {a.get('name') for a in release.get('assets', [])}
        if not {'hub-release.json', 'hub-release.sig'} <= assets:
            return None
        try:
            _, _, info = verifier.probe(verifier.release_download_source(tag), public_key=key)
            entry['sequence'] = info['sequence']
            declared = set(info['files'].keys())
            missing = sorted(declared - assets)
            expected_sequence = hub_update_tag_sequence(tag)
            if missing:
                entry['reason'] = 'Неполный набор файлов релиза: ' + ', '.join(missing)
            elif expected_sequence is not None and info['sequence'] != expected_sequence:
                entry['reason'] = 'Сборка не соответствует подписанному манифесту.'
            elif info['sequence'] <= getattr(verifier, 'RETIRED_LEGACY_SEQUENCE', RETIRED_LEGACY_SEQUENCE):
                entry['reason'] = 'Снят с канала обновления (v125-r9 и старше).'
            else:
                entry['available'] = True
        except urllib.error.HTTPError as exc:
            entry['reason'] = 'Не удалось загрузить манифест релиза: ' + str(exc)[:160]
        except ValueError as exc:
            entry['reason'] = str(exc)[:300]
        except Exception as exc:
            entry['reason'] = 'Не удалось проверить релиз: ' + str(exc)[:160]
        entry['installed'] = bool(entry['sequence'] and entry['sequence'] == current_sequence)
        return entry

    def _list_releases(self):
        error = ''
        catalog = []
        try:
            verifier = signed_release_module()
            key = KEY_FILE
            if not key.is_file():
                raise ValueError('Не установлен доверенный ключ подписи обновлений.')
            current_sequence = self.current_identity()['sequence']
            for release in hub_update_fetch_releases():
                entry = self._release_catalog_entry(release, verifier, key, current_sequence)
                if entry is not None:
                    catalog.append(entry)
        except Exception as exc:
            error = 'Не удалось получить список релизов: ' + str(exc)[:300]
        with self.lock:
            self.releases = catalog
            self.releases_error = error
            self.releases_checked_at = time.monotonic()
            self.listing = False

    # -- select --------------------------------------------------------------
    def select(self, tag):
        with self.lock:
            job = self.load_job()
            if job.get('status') in HUB_UPDATE_ACTIVE:
                raise RuntimeError('Обновление панели уже выполняется.')
            if self.checking:
                raise RuntimeError('Уже выполняется проверка обновления.')
            entry = next((r for r in self.releases if r.get('tag') == tag), None)
            if entry is None:
                raise ValueError('Версия не найдена в списке релизов.')
            if not entry.get('available'):
                raise ValueError(entry.get('reason') or 'Версия недоступна для установки.')
            if entry.get('sequence') == self.current_identity()['sequence']:
                raise ValueError('Эта версия панели уже установлена.')
        data = self.fetch_candidate(tag=tag)
        release = self.signed_release
        try:
            validate_hub_source(data)
            if not security_baseline(data):
                raise ValueError('Релиз не соответствует минимальной политике безопасности.')
            info = release[3]
            if type(info.get('sequence')) is int and hub_update_sequence(data) != info['sequence']:
                raise ValueError('Версия или ревизия сборки не соответствует подписанному манифесту.')
        except Exception:
            with self.lock:
                self.signed_release = None
                self.candidate = None
            raise
        with self.lock:
            self.selected_tag = tag
            self.selected_sequence = info['sequence']
            self.signed_release = release
            self.source = HUB_RELEASE_DOWNLOAD_BASE + '/' + tag
            self.candidate = data
            self.remote_revision = hashlib.sha256(data).hexdigest()
            self.remote_version = hub_update_version(data)
            self.remote_release = hub_update_release(data)
            self.remote_notes = hub_update_notes(data)
            self.error = ''
            self.source_incompatible = ''
        return self.snapshot()

    # -- check (latest channel) ---------------------------------------------
    def check(self, force=False):
        with self.lock:
            job = self.load_job()
            if self.checking or job.get('status') in HUB_UPDATE_ACTIVE:
                return
            if self.checked_at and time.monotonic() - self.checked_at < (15 if force else self.check_interval):
                return
            self.checking = True
        try:
            threading.Thread(target=self._check, name='owrt-selector-check', daemon=True).start()
        except Exception:
            with self.lock:
                self.checking = False
            raise

    def _check(self):
        data, error, incompatibility = None, '', ''
        release = 1
        try:
            data = self.fetch_candidate()
            validate_hub_source(data)
            if not security_baseline(data):
                raise ValueError('Релиз не соответствует минимальной политике безопасности.')
            release = hub_update_release(data)
            info = self.signed_release[3]
            if type(info.get('sequence')) is int and hub_update_sequence(data) != info['sequence']:
                raise ValueError('Версия или ревизия сборки не соответствует подписанному манифесту.')
        except urllib.error.HTTPError as exc:
            endpoint = urllib.parse.urlsplit(str(getattr(exc, 'url', '') or ''))
            if (exc.code == 404 and endpoint.scheme == 'https' and endpoint.hostname == 'github.com'
                    and endpoint.path.startswith('/kzolotarev95/luci-app-owrt-remote/releases/')
                    and endpoint.path.rsplit('/', 1)[-1] == 'hub-release.json'):
                incompatibility = 'Подписанный релиз обновления ещё не опубликован. Установленная сборка продолжает работать; проверку можно повторить позже.'
            else:
                error = 'Не удалось проверить обновление: ' + str(exc)[:300]
        except Exception as exc:
            error = 'Не удалось проверить обновление: ' + str(exc)[:300]
        with self.lock:
            self.checked_at = time.monotonic()
            self.error = error
            self.source_incompatible = incompatibility
            self.candidate = data if not error and not incompatibility else None
            self.remote_revision = hashlib.sha256(data).hexdigest() if data is not None and not error else ''
            self.remote_version = hub_update_version(data) if data is not None and not error else ''
            self.remote_release = release if not error else 1
            self.remote_notes = hub_update_notes(data) if data is not None and not error else ''
            self.checking = False

    # -- snapshot ------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            job = self.load_job()
            worker_active = job.get('status') in HUB_UPDATE_ACTIVE
            if worker_active and time.time() - job.get('started_at', 0) > 420:
                job.update(status='failed', message='Процесс обновления прерван. Итог не подтверждён; проверь сервис owrt-remote на VPS.')
                self.save_job(job)
                worker_active = False
            identity = self.current_identity()
            revision = identity['revision']
            source_older = hub_update_older_version(
                self.remote_version, identity['version'], self.remote_release, identity['release'])
            retry_available = bool(job.get('status') == 'failed' and self.candidate
                                   and self.remote_revision == revision and not self.error
                                   and not self.source_incompatible and not worker_active)
            need_listing = not self.releases and not self.listing and not self.releases_checked_at
            result = {'checking': self.checking, 'error': self.error, 'source': self.source,
                      'current_revision': revision, 'current_version': identity['version'],
                      'current_release': identity['release'], 'current_sequence': identity['sequence'],
                      'remote_release': self.remote_release,
                      'current_notes': identity['notes'], 'remote_notes': self.remote_notes,
                      'remote_revision': self.remote_revision, 'source_older': source_older,
                      'source_incompatible': bool(self.source_incompatible), 'notice': self.source_incompatible,
                      'remote_version': self.remote_version, 'checked': bool(self.checked_at),
                      'retry_available': retry_available,
                      'available': bool(self.remote_revision and (self.remote_revision != revision or retry_available)
                                        and not source_older and not self.source_incompatible),
                      'selected_tag': self.selected_tag,
                      'listing': self.listing, 'releases_error': self.releases_error,
                      'releases': self.releases,
                      'job': job, 'csrf': self.csrf}
        if need_listing:
            self.list_releases()
        return result

    # -- start ---------------------------------------------------------------
    def start(self, tag=None, revision=None):
        with self.lock:
            job = self.load_job()
            if job.get('status') in HUB_UPDATE_ACTIVE:
                raise RuntimeError('Обновление панели уже выполняется.')
            if self.source_incompatible:
                raise ValueError(self.source_incompatible)
            if tag is not None:
                if (tag != self.selected_tag or not self.candidate or not self.signed_release
                        or self.error or self.checking or not self.selected_sequence):
                    raise ValueError('Результат выбора устарел. Выбери версию ещё раз.')
                if (self.signed_release[3].get('sequence') != self.selected_sequence
                        or hub_update_sequence(self.candidate) != self.selected_sequence):
                    raise ValueError('Результат выбора устарел. Выбери версию ещё раз.')
                target_revision = self.remote_revision
                target_sequence = self.selected_sequence
                current_sequence = hub_update_sequence(self.target.read_bytes())
                rollback = type(target_sequence) is int and type(current_sequence) is int and target_sequence < current_sequence
            else:
                if not revision or revision != self.remote_revision or not self.candidate or self.error or self.checking:
                    raise ValueError('Результат проверки устарел. Проверь обновление ещё раз.')
                if revision == hashlib.sha256(self.target.read_bytes()).hexdigest() and job.get('status') != 'failed':
                    raise ValueError('Эта сборка панели уже установлена.')
                target_revision = revision
                rollback = False
            validate_hub_source(self.candidate)
            if not security_baseline(self.candidate):
                raise ValueError('Релиз не соответствует минимальной политике безопасности.')
            if shutil.disk_usage(self.target.parent).free < HUB_UPDATE_LIMIT * 3:
                raise RuntimeError('Недостаточно свободного места для обновления и резервной копии.')
            if shutil.disk_usage(SELECTOR_DIR).free < HUB_UPDATE_LIMIT * 3:
                raise RuntimeError('Недостаточно свободного места для резервной копии панели.')
            if not self.signed_release:
                raise ValueError('Нет проверенного подписанного релиза.')
            files, manifest, signature, info = self.signed_release
            if files['owrt-remote-hub.py'] != self.candidate:
                raise ValueError('Подтверждение не соответствует подписанному релизу.')
            identity = self.current_identity()
            job = {'id': secrets.token_hex(16), 'status': 'starting', 'started_at': time.time(),
                   'message': 'Запускается обновление панели…', 'revision': target_revision,
                   'version': self.remote_version, 'previous_revision': identity['revision'],
                   'health_url': self.health_url, 'rollback': rollback, 'tag': tag or ''}
            self.save_job(job)
            threading.Thread(target=self._install_worker, name='owrt-selector-install', daemon=True,
                             args=(job, files, manifest, signature, info)).start()
        return job

    # -- install/rollback worker --------------------------------------------
    def _report(self, job, status, message, detail=None):
        job.update(status=status, message=message, updated_at=time.time())
        if detail is not None:
            job['detail'] = detail
        self.save_job(job)

    def _restart_panel(self):
        """Перезапуск owrt-remote: при сбое — короткое сообщение + технический detail."""
        try:
            subprocess.run(['systemctl', 'restart', 'owrt-remote'], check=True,
                           capture_output=True, timeout=35)
        except subprocess.CalledProcessError as exc:
            detail = ('systemctl restart owrt-remote: exit code ' + str(exc.returncode)
                      + '\nstdout: ' + (exc.stdout or b'').decode('utf-8', 'replace').strip()
                      + '\nstderr: ' + (exc.stderr or b'').decode('utf-8', 'replace').strip())
            raise SelectorServiceError(
                'Не удалось перезапустить сервис панели (systemctl restart owrt-remote).', detail) from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise SelectorServiceError(
                'Не удалось перезапустить сервис панели (systemctl restart owrt-remote).',
                'systemctl restart owrt-remote: ' + str(exc)) from exc

    def _service_active(self):
        """True, если systemctl is-active owrt-remote сообщает active."""
        try:
            proc = subprocess.run(['systemctl', 'is-active', 'owrt-remote'],
                                  capture_output=True, timeout=10)
            return (proc.stdout or b'').decode('utf-8', 'replace').strip() == 'active'
        except (subprocess.SubprocessError, OSError):
            return False

    def _install_worker(self, job, files, manifest, signature, info):
        verifier = None
        previous = {}   # name -> bytes or None (absent)
        try:
            time.sleep(2)  # let the initiating HTTP response return its job id
            verifier = signed_release_module()
            info = verifier.verify(manifest, signature, KEY_FILE)
            verifier.verify_files(info, files)
            data = files['owrt-remote-hub.py']
            if type(info.get('sequence')) is int and hub_update_sequence(data) != info['sequence']:
                raise ValueError('Версия или ревизия сборки не соответствует подписанному манифесту.')
            if info['sequence'] <= getattr(verifier, 'RETIRED_LEGACY_SEQUENCE', RETIRED_LEGACY_SEQUENCE):
                raise ValueError('Релиз v125-r9 и старше снят с канала обновления; установка запрещена')
            validate_hub_source(data)
            if not security_baseline(data):
                raise ValueError('Релиз не соответствует минимальной политике безопасности.')
            if hashlib.sha256(data).hexdigest() != job.get('revision'):
                raise RuntimeError('Контрольная сумма обновления не совпала; файл не заменён.')
            manifest_digest = hashlib.sha256(manifest).hexdigest()
            if not hub_update_health(job['health_url'], job['previous_revision'], attempts=2):
                raise ValueError('Текущая сборка не прошла проверку работоспособности; обновление и создание точки отката отменены.')
            self._report(job, 'installing', 'Создаётся резервная копия текущих файлов релиза…')
            stamp = time.strftime('%Y%m%d-%H%M%S', time.gmtime(now_ts()))
            version_label = hub_update_version(self.target.read_bytes())
            release_label = hub_update_release(self.target.read_bytes())
            dated_dir = SELECTOR_DIR / ('backup-' + version_label + '-r' + str(release_label) + '-' + stamp)
            dated_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            for name, item in info['files'].items():
                installed = self.target.with_name(name)
                previous[name] = installed.read_bytes() if installed.exists() else None
                if previous[name] is not None:
                    atomic_write(ROLLBACK_DIR / ('previous-' + name), previous[name], 0o600)
                    atomic_write(dated_dir / name, previous[name], 0o600)
            # Bound dated history.
            dated_backups = sorted(
                (p for p in SELECTOR_DIR.iterdir()
                 if p.is_dir() and not p.is_symlink()
                 and re.fullmatch(r'backup-v[0-9]+-r[0-9]+-[0-9]{8}-[0-9]{6}', p.name)),
                key=lambda p: p.name, reverse=True)
            for path in dated_backups[DATED_BACKUP_LIMIT:]:
                shutil.rmtree(path, ignore_errors=True)
            self._report(job, 'installing', 'Устанавливается новая сборка панели…')
            for name, item in info['files'].items():
                destination = self.target.with_name(name)
                atomic_write(destination, files[name], 0o755 if name == 'owrt-remote-hub.py' else 0o644)
            self._report(job, 'restarting', 'Панель перезапускается; ожидается проверка новой сборки…')
            self._restart_panel()
            if not hub_update_health(job['health_url'], job['revision']):
                raise RuntimeError('Новая сборка не прошла проверку работоспособности.')
            self.save_trusted(info['sequence'], manifest_digest)
            with self.lock:
                self.releases = []
                self.releases_checked_at = 0
            self._report(job, 'succeeded', 'Панель обновлена. Страница будет перезагружена.')
            return
        except Exception as exc:
            if isinstance(exc, SelectorServiceError):
                reason = str(exc)
                detail = exc.detail
            else:
                reason = str(exc)[:500]
                detail = ''
            op_done = 'Откат не выполнен' if job.get('rollback') else 'Обновление не выполнено'
            restored_files = False
            restored_label = ''
            service_ok = False
            if previous:
                try:
                    self._report(job, 'rollback', 'Ошибка обновления; восстанавливается предыдущая сборка…')
                except OSError:
                    pass
                try:
                    for name, data in previous.items():
                        destination = self.target.with_name(name)
                        if data is None:
                            destination.unlink(missing_ok=True)
                        else:
                            atomic_write(destination, data, 0o755 if name == 'owrt-remote-hub.py' else 0o644)
                    restored_files = True
                    try:
                        self._restart_panel()
                    except SelectorServiceError as restart_exc:
                        detail = (detail + '\n' + restart_exc.detail) if detail else restart_exc.detail
                    service_ok = self._service_active()
                    try:
                        restored_identity = self.current_identity()
                        restored_label = str(restored_identity.get('version', '')) + '-r' + str(restored_identity.get('release', 1))
                    except Exception:
                        restored_label = ''
                except Exception as rollback_exc:
                    rollback_detail = 'Не удалось завершить откат: ' + str(rollback_exc)[:300]
                    detail = (detail + '\n' + rollback_detail) if detail else rollback_detail
            if restored_files:
                with self.lock:
                    self.releases = []
                    self.releases_checked_at = 0
            if restored_files and restored_label:
                message = op_done + ', восстановлена ' + restored_label
                if not service_ok:
                    message += '; сервис панели не активен'
            else:
                message = op_done + ': ' + reason
            self._report(job, 'failed', message, detail=detail or None)


# ----------------------------------------------------------------------------
# HTTP handler.
# ----------------------------------------------------------------------------
def origin_from_parts(scheme, host):
    scheme = str(scheme or '').strip().lower()
    host = str(host or '').strip()
    if not scheme or not host:
        return ''
    parts = urllib.parse.urlsplit(f"{scheme}://{host}")
    if not parts.scheme or not parts.hostname:
        return ''
    default_port = 443 if parts.scheme == 'https' else 80 if parts.scheme == 'http' else None
    netloc = parts.hostname
    if parts.port and parts.port != default_port:
        netloc = f"{netloc}:{parts.port}"
    return f"{parts.scheme}://{netloc}"


def append_forwarded_port(scheme, host, forwarded_port=""):
    scheme = str(scheme or '').strip().lower()
    host = str(host or '').strip()
    forwarded_port = str(forwarded_port or '').split(',', 1)[0].strip()
    if not host:
        return ''
    try:
        parts = urllib.parse.urlsplit(f"{scheme or 'http'}://{host}")
    except Exception:
        return host
    if not parts.hostname:
        return host
    if parts.port:
        return parts.netloc or host
    try:
        port = int(forwarded_port)
    except (TypeError, ValueError):
        return host
    default_port = 443 if scheme == 'https' else 80
    return f"{host}:{port}" if port != default_port else host


class SelectorHandler(BaseHTTPRequestHandler):
    server_version = "owrt-remote-selector/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def manager(self):
        return self.server.manager

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), fmt % args))

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    def current_session_token(self):
        return parse_cookies(self.headers.get("Cookie", "")).get(SESSION_COOKIE, "")

    def owner_ok(self):
        return owner_session(self.current_session_token()) is not None

    def require_owner(self):
        if self.owner_ok():
            return True
        token = self.current_session_token()
        if not session_for_token(token):
            self.send_json(401, {"ok": False, "error": "not authorized"})
        else:
            self.send_json(403, {"ok": False, "error": "Недостаточно прав"})
        return False

    def request_scheme(self):
        forwarded = str(self.headers.get("X-Forwarded-Proto", "")).split(",", 1)[0].strip().lower()
        if forwarded in {"http", "https"}:
            return forwarded
        return "http"

    def request_host(self):
        scheme = self.request_scheme()
        host = str(self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",", 1)[0].strip()
        forwarded_port = self.headers.get("X-Forwarded-Port", "")
        return append_forwarded_port(scheme, host, forwarded_port)

    def request_origin(self):
        return origin_from_parts(self.request_scheme(), self.request_host())

    def read_payload(self):
        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not length.isdigit() or int(length) > 2048:
            return None
        try:
            raw = self.rfile.read(int(length))
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def hub_update_api(self, action=''):
        if not self.require_owner():
            return
        manager = self.manager
        if action:
            if not secrets.compare_digest(self.headers.get("X-Hub-Update-CSRF", ""), manager.csrf):
                self.send_json(403, {"ok": False, "error": "Обнови страницу панели и повтори."})
                return
            origin = self.headers.get("Origin", "")
            if origin and origin != self.request_origin():
                self.send_json(403, {"ok": False, "error": "Недопустимый источник запроса."})
                return
            if "application/json" not in self.headers.get("Content-Type", ""):
                self.send_json(400, {"ok": False, "error": "Ожидается небольшой запрос JSON."})
                return
            payload = self.read_payload()
            if not isinstance(payload, dict):
                self.send_json(400, {"ok": False, "error": "Ожидается объект JSON."})
                return
            try:
                if action == 'list':
                    manager.list_releases(force=True)
                elif action == 'select':
                    tag = payload.get('tag')
                    if not isinstance(tag, str) or not tag:
                        raise ValueError('Не указан тег версии.')
                    manager.select(tag)
                elif action == 'start':
                    tag = payload.get('tag')
                    manager.start(tag=tag if isinstance(tag, str) and tag else None,
                                  revision=payload.get('revision'))
                else:
                    manager.check(force=True)
            except ValueError as exc:
                self.send_json(400, {"ok": False, "error": str(exc)})
                return
            except (RuntimeError, OSError) as exc:
                self.send_json(409, {"ok": False, "error": str(exc)})
                return
        else:
            manager.check()
        self.send_json(200, {"ok": True, **manager.snapshot()})

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            self.send_json(200, {"ok": True, "service": "owrt-remote-selector"})
            return
        if path == "/api/hub-update":
            self.hub_update_api()
            return
        self.send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in {"/api/hub-update/check", "/api/hub-update/start", "/api/hub-update/list", "/api/hub-update/select"}:
            self.hub_update_api(path.rsplit("/", 1)[-1])
            return
        self.send_json(404, {"ok": False, "error": "not found"})


class SelectorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, manager, bind, port):
        self.manager = manager
        super().__init__((bind, port), SelectorHandler)


def main():
    parser = argparse.ArgumentParser(description="OWRT Hub version selector service")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "check"])
    args = parser.parse_args()
    manager = SelectorManager()
    if args.command == "check":
        snapshot = manager.snapshot()
        snapshot.pop("csrf", None)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0
    server = SelectorServer(manager, SELECTOR_BIND, SELECTOR_PORT)
    sys.stderr.write("owrt-remote-selector listening on %s:%s\n" % (SELECTOR_BIND, SELECTOR_PORT))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
