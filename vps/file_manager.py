"""Router files via bounded SSH commands; source/assets are embedded in signed Hub."""
import base64
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import unicodedata

ASSETS = globals().get('ASSETS', {})
MAX_FILE = 32 * 1024 * 1024
MAX_TEXT = 1024 * 1024
MAX_JSON = MAX_TEXT * 2 + 8192
TTL = 900
ERRORS = {
    'missing': (404, 'Файл или папка не найдены. Обновите список.'),
    'exists': (409, 'Файл с таким именем уже существует.'),
    'changed': (409, 'Объект изменился после открытия. Обновите его перед повтором.'),
    'path': (400, 'Некорректный путь.'), 'not_directory': (400, 'Это не папка.'),
    'not_file': (400, 'Для этой операции нужен обычный файл.'),
    'permission': (403, 'Роутер не разрешил операцию с этим файлом.'),
    'space': (507, 'На роутере недостаточно свободного места для записи.'),
    'protected': (403, 'Эту системную папку удалять или изменять нельзя.'),
    'symlink': (409, 'Откройте целевой файл ссылки перед изменением.'),
    'too_large': (413, 'Файл превышает допустимый размер этой операции.'),
    'recursive': (400, 'Подтвердите удаление папки вместе с содержимым.'),
    'unsupported': (502, 'На роутере отсутствуют необходимые команды BusyBox.'),
    'dependency_manager': (502, 'Для подготовки файлового менеджера нужен пакетный менеджер apk или opkg.'),
    'dependency_index': (502, 'Не удалось обновить список пакетов роутера. Проверьте доступ роутера к репозиторию пакетов.'),
    'dependency_install': (502, 'Не удалось установить недостающие команды coreutils. Проверьте свободное место и репозиторий пакетов роутера.'),
    'dependency_timeout': (502, 'На роутере нужна команда timeout из пакета coreutils-timeout.'),
    'dependency_stat': (502, 'Установленная команда stat не поддерживает формат метаданных. Нужен пакет coreutils-stat.'),
    'dependency_base64': (502, 'Установленная команда base64 не работает. Нужен пакет coreutils-base64.'),
    'payload': (502, 'Роутер не подтвердил целостность переданного файла.'),
    'wrong_device': (502, 'SSH-туннель ведёт к другому устройству. Проверьте карточку роутера.'),
}


class FileError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def path_value(value):
    if not isinstance(value, str) or not value.startswith('/') or len(value.encode('utf-8')) > 2048:
        raise FileError(400, 'path', 'Укажите абсолютный путь к файлу или папке.')
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise FileError(400, 'path', 'Управляющие символы в путях не поддерживаются.')
    return '/' + posixpath.normpath(value).lstrip('/')


def expected_value(value):
    if not isinstance(value, str) or not re.fullmatch(r'missing|sha256:[a-f0-9]{64}|stat:[0-9a-f:]{5,160}', value):
        raise FileError(400, 'revision', 'Обновите список файлов перед изменением.')
    return value


def script_for(action, path, data=b'', expected='missing', recursive=False, prepare=False):
    if action not in {'list', 'info', 'read', 'download', 'write', 'upload', 'mkdir', 'delete'}:
        raise FileError(400, 'action', 'Неизвестная операция с файлами.')
    path = path_value(path)
    if action in {'write', 'upload', 'mkdir', 'delete'}:
        expected = expected_value(expected)
    limit = MAX_TEXT if action == 'read' else MAX_FILE
    if len(data) > (MAX_TEXT if action == 'write' else MAX_FILE):
        raise FileError(413, 'too_large', 'Файл превышает допустимый размер.')
    values = {'op': action, 'path': path, 'limit': str(limit), 'expected': expected,
              'prepare': '1' if prepare else '0',
              'recursive': '1' if recursive else '0', 'payload_size': str(len(data)),
              'payload_sha': hashlib.sha256(data).hexdigest()}
    prefix = '\n'.join(k + '=' + shlex.quote(v) for k, v in values.items()) + '\n'
    return (prefix + ASSETS['remote'].replace('__FILE_PAYLOAD__', base64.b64encode(data).decode())).encode('utf-8')


def decode_path(value):
    try: return path_value(base64.b64decode(value, validate=True).decode('utf-8'))
    except (ValueError, UnicodeError): raise FileError(502, 'protocol', 'Некорректный ответ файловой системы.') from None


def parse_output(action, output):
    parts = output.split(b'\n', 3)
    if len(parts) < 3 or parts[0] != b'OWRTFM1':
        raise FileError(502, 'protocol', 'Роутер не подтвердил выполнение операции.')
    if parts[1].startswith(b'ERROR\t'):
        code = parts[1].split(b'\t', 1)[1].decode('ascii', 'replace')
        if code.startswith('missing:'):
            tools = code.removeprefix('missing:').split(',')
            allowed = {'stat','base64','sha256sum','head','readlink','mktemp'}
            if set(tools) <= allowed:
                raise FileError(502, 'dependencies', 'На роутере не найдены команды: ' + ', '.join(tools) + '. Переподключитесь для автоматической установки.')
        status, message = ERRORS.get(code, (502, 'Роутер не выполнил операцию.'))
        raise FileError(status, code, message)
    if parts[1] != b'OK' or not parts[2].startswith(b'PATH\t'):
        raise FileError(502, 'protocol', 'Некорректный ответ роутера.')
    path = decode_path(parts[2][5:])
    tail = parts[3] if len(parts) > 3 else b''
    if action in {'read', 'download'}:
        record, sep, data = tail.partition(b'\n')
        fields = record.split(b'\t')
        if not sep or len(fields) != 3 or fields[0] != b'DATA' or not fields[1].isdigit():
            raise FileError(502, 'protocol', 'Роутер не подтвердил чтение файла.')
        if len(data) != int(fields[1]) or hashlib.sha256(data).hexdigest().encode() != fields[2]:
            raise FileError(409, 'changed', 'Файл изменился во время чтения. Откройте его заново.')
        result = {'path': path, 'size': len(data), 'revision': 'sha256:' + fields[2].decode()}
        if action == 'download': return dict(result, data=data)
        try:
            if b'\x00' in data: raise UnicodeError()
            text = data.decode('utf-8')
        except UnicodeError:
            raise FileError(415, 'binary', 'Файл не является текстом UTF-8. Его можно скачать.') from None
        return dict(result, text=text, newline='CRLF' if b'\r\n' in data else 'LF')
    result = {'path': path, 'entries': [], 'truncated': False}
    for line in tail.splitlines():
        fields = line.split(b'\t')
        try:
            if fields[0] == b'ENTRY' and len(fields) == 5:
                name = base64.b64decode(fields[4], validate=True).decode('utf-8')
                child = path_value(posixpath.join(path, name))
                if name in {'.', '..'} or '/' in name or not name: raise ValueError()
                size, modified, mode = fields[2].decode().split()
                result['entries'].append({'name': name, 'path': child, 'kind': fields[1].decode(),
                    'size': int(size), 'modified': int(modified), 'mode': mode,
                    'revision': expected_value('stat:' + fields[3].decode())})
            elif fields[0] == b'INFO' and len(fields) == 4:
                size, modified, mode = fields[2].decode().split()
                result.update(kind=fields[1].decode(), size=int(size), modified=int(modified), mode=mode,
                              revision=expected_value('stat:' + fields[3].decode()))
            elif fields[0] == b'TARGET' and len(fields) == 3:
                result.update(target=decode_path(fields[2]), target_kind=fields[1].decode())
            elif fields[0] == b'TRUNCATED': result['truncated'] = True
            elif fields[0] == b'SPACE':
                total, used, free = map(int, fields[1].split())
                result['space'] = {'total': total * 1024, 'used': used * 1024, 'free': free * 1024}
            elif fields[0] == b'SAVED' and len(fields) == 3:
                result.update(size=int(fields[1]), revision='sha256:' + fields[2].decode())
        except (ValueError, UnicodeError, FileError):
            if fields[0] == b'ENTRY': result['truncated'] = True
            else: raise FileError(502, 'protocol', 'Некорректные сведения о файле.') from None
    result['entries'].sort(key=lambda item: (item['kind'] != 'directory', item['name'].casefold()))
    return result


def account_scope(profile):
    if profile.get('is_owner'): return 'owner:' + str(profile.get('username') or '')
    return 'account:' + str(profile.get('id') or profile.get('username') or '')


class Manager:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.secret = secrets.token_bytes(32)
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(2)
        self.transfers = threading.BoundedSemaphore(1)
        self.uploads = threading.BoundedSemaphore(1)
        self.sessions = {}
        self.active_routers = set()

    def csrf(self, session):
        return hmac.new(self.secret, ('csrf:' + session).encode(), 'sha256').hexdigest()

    def identity(self, row):
        return hashlib.sha256((str(row['id']) + ':' + str(row['vless_uuid']) + ':' + str(row['ssh_entry_port'])).encode()).hexdigest()

    def key(self, session, row):
        return hashlib.sha256(session.encode()).hexdigest(), self.identity(row)

    def forget(self, session, row):
        with self.lock: self.sessions.pop(self.key(session, row), None)

    def password_path(self, scope, row):
        key = hashlib.sha256((scope + ':' + self.identity(row)).encode()).hexdigest()
        return self.directory / ('password-' + key + '.fernet')

    def remembered(self, scope, row):
        with self.lock:
            path = self.password_path(scope, row)
            return path.is_file() and not path.is_symlink()

    def saved_password(self, scope, row, password=None):
        """Persist only explicit opt-ins; passwords never enter HTML or API replies."""
        with self.lock:
            path = self.password_path(scope, row)
            master = self.directory / 'passwords.key'
            if password is None and not path.exists(): return None
            try:
                from cryptography.fernet import Fernet, InvalidToken
            except ImportError:
                raise FileError(502, 'password_store', 'Для сохранения пароля на Hub нужен модуль cryptography.') from None
            try:
                if self.directory.is_symlink() or path.is_symlink() or master.is_symlink(): raise ValueError()
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not master.exists():
                    if password is None: raise ValueError()
                    descriptor = os.open(master, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(descriptor, 'wb') as stream: stream.write(Fernet.generate_key())
                if master.stat().st_size > 128: raise ValueError()
                cipher = Fernet(master.read_bytes())
                binding = {'account': hashlib.sha256(scope.encode()).hexdigest(), 'router': self.identity(row)}
                if password is None:
                    if path.stat().st_size > 16384: raise ValueError()
                    record = json.loads(cipher.decrypt(path.read_bytes()))
                    if any(record.get(key) != value for key, value in binding.items()): raise ValueError()
                    value = record.get('password')
                    if not isinstance(value, str) or not value or len(value) > 2048: raise ValueError()
                    return value
                payload = cipher.encrypt(json.dumps({**binding, 'password': password}).encode())
                descriptor, temporary = tempfile.mkstemp(prefix='.password-', dir=self.directory)
                try:
                    with os.fdopen(descriptor, 'wb') as stream:
                        stream.write(payload);stream.flush();os.fsync(stream.fileno())
                    os.replace(temporary, path)
                    path.chmod(0o600)
                finally:
                    if os.path.exists(temporary): os.unlink(temporary)
            except (OSError, ValueError, TypeError, InvalidToken):
                raise FileError(502, 'password_store', 'Не удалось прочитать или сохранить SSH-пароль. Удалите сохранённый пароль и введите его заново.') from None

    def forget_saved(self, scope, row, clear_sessions=True):
        with self.lock:
            path = self.password_path(scope, row)
            if self.directory.is_symlink() or path.is_symlink():
                raise FileError(502, 'password_store', 'Не удалось удалить сохранённый пароль.')
            path.unlink(missing_ok=True)
            if clear_sessions:
                identity = self.identity(row)
                self.sessions = {key: value for key, value in self.sessions.items()
                    if not (key[1] == identity and value.get('scope') == scope)}

    def credentials(self, session, row):
        now = time.monotonic()
        with self.lock:
            self.sessions = {k: v for k, v in self.sessions.items() if now - v['at'] < TTL}
            record = self.sessions.get(self.key(session, row))
            if record is None: raise FileError(401, 'ssh_auth', 'Подключитесь к роутеру по SSH.')
            record['at'] = now
            return record['password']

    def expire(self):
        now = time.monotonic()
        with self.lock:
            self.sessions = {k: v for k, v in self.sessions.items() if now - v['at'] < TTL}

    def pin(self, row):
        alias = 'owrt-file-' + self.identity(row)
        target = self.directory / (alias + '.known_hosts')
        with self.lock:
            if self.directory.is_symlink() or target.is_symlink():
                raise FileError(502, 'host_key', 'Не удалось проверить SSH-ключ роутера.')
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not target.exists():
                try:
                    result = subprocess.run(['ssh-keyscan', '-T', '3', '-t', 'ed25519,rsa', '-p', str(int(row['ssh_entry_port'])),
                                             '127.0.0.1'], capture_output=True, timeout=8)
                except (OSError, subprocess.TimeoutExpired):
                    raise FileError(502, 'unreachable', 'SSH-туннель роутера не отвечает.') from None
                keys = []
                for line in result.stdout[:32768].decode('ascii', 'replace').splitlines():
                    fields = line.split()
                    if len(fields) == 3 and fields[1] in {'ssh-ed25519', 'ssh-rsa'}:
                        try: base64.b64decode(fields[2], validate=True)
                        except ValueError: continue
                        keys.append(alias + ' ' + fields[1] + ' ' + fields[2] + '\n')
                if not keys: raise FileError(502, 'unreachable', 'Не удалось получить SSH-ключ роутера через туннель.')
                with target.open('x', encoding='ascii') as stream: stream.writelines(keys)
                target.chmod(0o600)
        return alias, target

    def execute(self, handler, row, action, path, password='', **kwargs):
        if not 1 <= int(row['ssh_entry_port'] or 0) <= 65535:
            raise FileError(502, 'unreachable', 'У роутера не настроен SSH-туннель.')
        script = script_for(action, path, **kwargs)
        # Confirm the device behind the allocated tunnel before touching its
        # filesystem. A misconfigured registry port must never expose VPS files.
        identity = hashlib.sha256((str(row['id']) + '\0' + str(row['vless_uuid'])).encode()).hexdigest()
        guard = """export PATH="/usr/bin:/usr/sbin:/bin:/sbin:${PATH:-}"
fm_wrong_device() { printf 'OWRTFM1\\nERROR\\twrong_device\\n'; exit 0; }
command -v uci >/dev/null 2>&1 || fm_wrong_device
fm_router=$(uci -q get owrtremote.main.router_id) || fm_wrong_device
fm_uuid=$(uci -q get owrtremote.main.vless_uuid) || fm_wrong_device
fm_identity=$(printf '%s\\000%s' "$fm_router" "$fm_uuid" | sha256sum | cut -d ' ' -f1)
[ "$fm_identity" = '__IDENTITY__' ] || fm_wrong_device
unset fm_router fm_uuid fm_identity
""".replace('__IDENTITY__', identity)
        script = guard.encode() + script
        if not self.slots.acquire(blocking=False):
            raise FileError(429, 'busy', 'Hub выполняет другие операции с файлами. Повторите через несколько секунд.')
        askpass = None
        transfer = False
        active = False
        identity_key = self.identity(row)
        try:
            with self.lock:
                if identity_key in self.active_routers:
                    raise FileError(423, 'busy', 'Другая операция с файлами этого роутера ещё выполняется.')
                self.active_routers.add(identity_key)
                active = True
            if action in {'upload','download'}:
                transfer = self.transfers.acquire(blocking=False)
                if not transfer: raise FileError(429, 'busy', 'Дождитесь завершения текущей передачи файла.')
            alias, known = self.pin(row)
            env = os.environ.copy()
            args = ['ssh', '-T', '-o', 'ConnectTimeout=6', '-o', 'ConnectionAttempts=1',
                    '-o', 'NumberOfPasswordPrompts=1', '-o', 'StrictHostKeyChecking=yes',
                    '-o', 'UserKnownHostsFile=' + str(known), '-o', 'GlobalKnownHostsFile=/dev/null',
                    '-o', 'HostKeyAlias=' + alias, '-o', 'LogLevel=ERROR',
                    '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2']
            args += ['-o', 'PreferredAuthentications=publickey,password,keyboard-interactive'] if password else ['-o', 'BatchMode=yes']
            args += ['-p', str(int(row['ssh_entry_port'])), 'root@127.0.0.1', 'sh -s']
            askpass = handler.prepare_ssh_askpass(env, password)
            try:
                result = subprocess.run(args, input=script, capture_output=True, timeout=125 if kwargs.get('prepare') else 65 if action in {'upload','download'} else 30,
                                        env=env, start_new_session=bool(password))
            except subprocess.TimeoutExpired:
                raise FileError(504, 'timeout', 'Роутер не ответил вовремя. Обновите папку и проверьте результат перед повтором.') from None
            except OSError:
                raise FileError(502, 'ssh_missing', 'Не удалось запустить SSH на Hub.') from None
            if result.returncode:
                if b'HOST IDENTIFICATION HAS CHANGED' in result.stderr or b'Host key verification failed' in result.stderr:
                    raise FileError(409, 'host_key', 'SSH-ключ роутера изменился. Проверьте устройство перед повторным подключением.')
                if b'Permission denied' in result.stderr:
                    raise FileError(401, 'ssh_auth', 'Нужен SSH-пароль root или доступ по ключу Hub.')
                raise FileError(502, 'unreachable', 'SSH-туннель роутера закрыл соединение. Проверьте доступ к устройству.')
            if len(result.stdout) > MAX_FILE + 1048576:
                raise FileError(502, 'protocol', 'Ответ роутера превышает допустимый размер.')
            return parse_output(action, result.stdout)
        finally:
            if askpass: shutil.rmtree(askpass, ignore_errors=True)
            if active:
                with self.lock: self.active_routers.discard(identity_key)
            if transfer: self.transfers.release()
            self.slots.release()

    def connect(self, handler, row, session, password, scope='', remember=None, use_saved=False):
        if remember is not None and not isinstance(remember, bool) or not isinstance(use_saved, bool):
            raise FileError(400, 'password', 'Некорректный выбор сохранения пароля.')
        if not isinstance(password, str) or len(password) > 2048 or '\x00' in password or '\n' in password or '\r' in password:
            raise FileError(400, 'password', 'Некорректный SSH-пароль.')
        if use_saved and not password: password = self.saved_password(scope, row) or ''
        self.execute(handler, row, 'info', '/', password, prepare=True)
        if remember and password: self.saved_password(scope, row, password)
        elif remember is False: self.forget_saved(scope, row, clear_sessions=False)
        with self.lock:
            if len(self.sessions) >= 128: self.sessions.pop(next(iter(self.sessions)))
            self.sessions[self.key(session, row)] = {'password': password, 'at': time.monotonic(), 'scope': scope}
        return {'connected': True, 'remembered': self.remembered(scope, row)}


def script_json(value):
    return json.dumps(value, ensure_ascii=True).replace('<', '\\u003c')


def router_picture(router, catalog):
    """Use the dashboard's bundled hardware aliases, never names or remote URLs."""
    def normalize(value):
        value = unicodedata.normalize('NFKD', str(value or '').lower())
        value = re.sub(r'\([^)]*(?:openwrt|u-?boot|layout|stock|ubi)[^)]*\)', '', value)
        return re.sub('[^a-z0-9]', '', value)

    status = router.get('status')
    status = status if isinstance(status, dict) else {}
    hardware = [status.get('model'), status.get('board'), router.get('model')]
    label = next((str(value) for value in hardware if value), 'OpenWrt')
    models = [model for model in catalog if re.fullmatch(
        r'/router-model-photos/[a-z0-9.-]+\.webp', str(model.get('photo') or ''))]
    for model in models:
        for alias, display in model.get('display_aliases', {}).items():
            if normalize(alias) == normalize(label): label = display; break
    for value in hardware:
        if not isinstance(value, str) or re.fullmatch(r'(unknown|generic|openwrt|unavailable|неизвестно)?', value.strip(), re.I):
            continue
        key = normalize(value)
        if not key: continue
        exact = next((model for model in models if any(normalize(alias) == key
            for alias in model.get('aliases', [model.get('model')]))), None)
        match = exact or next((model for model in models if any(re.fullmatch(
            re.escape(normalize(alias)) + r'v[0-9]+', key)
            for alias in model.get('revision_aliases', []))), None)
        return {'model': label, 'photo': match['photo'] if match else ''}
    return {'model': label, 'photo': ''}


def page(row, csrf, picture=None, remembered=False):
    config = {'id': row['id'], 'name': row['name'] or row['id'], 'csrf': csrf,
              'max_file': MAX_FILE, 'max_text': MAX_TEXT, 'remembered': remembered, **(picture or {})}
    return '''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Файлы · __TITLE__ · OWRT Hub</title><link rel="stylesheet" href="/file-manager/assets/file-manager.css">
<body class="fm-page"><div id="fm-root"></div><script type="application/json" id="fm-config">__CONFIG__</script>
<script src="/file-manager/assets/file-manager.js" defer></script></body></html>'''.replace('__TITLE__', html.escape(config['name'])).replace('__CONFIG__', script_json(config))


def dashboard_assets():
    return '<link rel="stylesheet" href="/file-manager/assets/file-manager.css"><script src="/file-manager/assets/file-manager.js" defer></script>'


def dispatch(handler, hub):
    route = handler.parsed().path
    if not (route.startswith('/file-manager/') or route.startswith('/api/file-manager/')): return False
    if route in {'/file-manager/assets/file-manager.css', '/file-manager/assets/file-manager.js'}:
        name = route.rsplit('/', 1)[1]
        handler.send_bytes(200, ASSETS['css' if name.endswith('css') else 'js'].encode(),
                           'text/css; charset=utf-8' if name.endswith('css') else 'text/javascript; charset=utf-8',
                           [('X-Content-Type-Options','nosniff')])
        return True
    profile = handler.current_account_profile()
    if not profile:
        handler.send_json(401, {'ok':False,'error':'Нужен вход в Hub.','code':'login'})
        return True
    if route == '/api/file-manager/routers':
        if handler.command != 'GET': handler.send_json(405, {'ok':False,'error':'Метод не поддерживается.'});return True
        with handler.app.conn() as conn:
            rows = handler.visible_routers(conn, profile)
        rows = [r for r in rows if hub.account_has_router_flag(profile, r['id'], 'B')]
        handler.send_json(200, {'ok':True,'routers':[{'id':r['id'],'name':r.get('name') or r['id'],
            'group':r.get('group_name') or '', 'agent_online':bool(r.get('online')),
            **router_picture(r, hub.HUB_ROUTER_MODEL_CATALOG)} for r in rows]})
        return True
    match = re.fullmatch(r'/(file-manager|api/file-manager)/([^/]+)(?:/([a-z]+))?/?', route)
    if not match:
        handler.send_json(404, {'ok':False,'error':'Страница не найдена.'});return True
    router_id = urllib.parse.unquote(match[2])
    if not handler.require_router_access(router_id, 'B', json_mode=True): return True
    with handler.app.conn() as conn: row = hub.get_active_router(conn, router_id)
    if row is None:
        handler.send_json(404, {'ok':False,'error':'Роутер удалён или недоступен.'});return True
    manager = handler.app.file_manager
    session = handler.current_session_token()
    scope = account_scope(profile)
    if match[1] == 'file-manager' and handler.command == 'GET':
        router = hub.row_to_router(row)
        handler.send_bytes(200, page(router, manager.csrf(session), router_picture(router, hub.HUB_ROUTER_MODEL_CATALOG), manager.remembered(scope, row)).encode(), 'text/html; charset=utf-8',
            [('X-Content-Type-Options','nosniff'),('X-Frame-Options','SAMEORIGIN'),
             ('Content-Security-Policy',"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'self'")])
        return True
    if match[1] != 'api/file-manager' or handler.command != 'POST':
        handler.send_json(405, {'ok':False,'error':'Метод не поддерживается.'});return True
    action = match[3] or ''
    upload_slot = False
    try:
        if not hmac.compare_digest(handler.headers.get('X-File-Manager-CSRF',''), manager.csrf(session)) or (
            handler.headers.get('Origin') and handler.headers['Origin'] != handler.request_origin()):
            raise FileError(403, 'csrf', 'Обновите вкладку файлового менеджера и повторите действие.')
        length = handler.headers.get('Content-Length','')
        maximum = MAX_FILE if action == 'upload' else MAX_JSON
        if handler.headers.get('Transfer-Encoding') or not length.isdecimal() or not 0 <= int(length) <= maximum:
            raise FileError(413, 'too_large', 'Некорректный или слишком большой запрос.')
        media = handler.headers.get('Content-Type','').split(';')[0].strip().lower()
        if media != ('application/octet-stream' if action == 'upload' else 'application/json'):
            raise FileError(415, 'content_type', 'Неподдерживаемый формат запроса.')
        if action == 'upload':
            upload_slot = manager.uploads.acquire(blocking=False)
            if not upload_slot: raise FileError(429, 'busy', 'Дождитесь завершения текущей загрузки файла.')
        handler.connection.settimeout(35)
        raw = handler.rfile.read(int(length))
        if len(raw) != int(length): raise FileError(400, 'body', 'Загрузка запроса прервалась.')
        data = {} if action == 'upload' else json.loads(raw)
        if not isinstance(data, dict): raise FileError(400, 'body', 'Ожидается объект JSON.')
        if action == 'connect':
            if (data.get('password') or data.get('use_saved')) and handler.request_scheme() != 'https' and handler.request_host_name() not in {'127.0.0.1','localhost','::1'}:
                raise FileError(403, 'https', 'Для передачи SSH-пароля откройте Hub по HTTPS.')
            result = manager.connect(handler, row, session, data.get('password',''), scope,
                data.get('remember'), data.get('use_saved', False))
        elif action == 'forget':
            manager.forget_saved(scope, row);result={'remembered':False,'connected':False}
        elif action == 'disconnect':
            manager.forget(session, row);result={'connected':False}
        else:
            password = manager.credentials(session, row)
            path = handler.query().get('path',[''])[0] if action == 'upload' else data.get('path')
            kwargs = {}
            if action in {'write','upload','mkdir','delete'}:
                kwargs['expected'] = handler.query().get('expected',['missing'])[0] if action == 'upload' else data.get('expected','missing')
                if action == 'write':
                    if not isinstance(data.get('text'),str): raise FileError(400,'text','Ожидается текст файла.')
                    kwargs['data'] = data['text'].encode('utf-8')
                if action == 'upload': kwargs['data'] = raw
                if action == 'delete':
                    if data.get('confirm_path') != path: raise FileError(400,'confirmation','Подтвердите точный путь удаляемого объекта.')
                    kwargs['recursive'] = data.get('recursive') is True
            result = manager.execute(handler, row, action, path, password, **kwargs)
        if action == 'download':
            name = posixpath.basename(result['path'])
            handler.send_bytes(200, result['data'], 'application/octet-stream',
                [('Content-Disposition', "attachment; filename=download; filename*=UTF-8''" + urllib.parse.quote(name, safe='')),
                 ('X-Content-Type-Options','nosniff')])
        else: handler.send_json(200, {'ok':True, **result})
        if action in {'write','upload','mkdir','delete'}:
            handler.log_message('file-manager action=%s router=%s result=success', action, router_id)
    except FileError as error:
        if error.code == 'ssh_auth': manager.forget(session, row)
        handler.send_json(error.status, {'ok':False,'error':str(error),'code':error.code})
    except (ValueError, UnicodeError, TypeError):
        handler.send_json(400, {'ok':False,'error':'Некорректный запрос файлового менеджера.','code':'body'})
    except Exception:
        handler.log_message('file-manager action=%s router=%s result=failed', action, router_id)
        handler.send_json(502, {'ok':False,'error':'Не удалось выполнить операцию. Проверьте соединение с роутером.','code':'unreachable'})
    finally:
        if upload_slot: manager.uploads.release()
    return True
