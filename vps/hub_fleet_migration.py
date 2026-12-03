"""Durable fleet transaction. Device preparation never authorizes cutover.

The driver performs signed file transfer, TLS preflight and actual tunnel
probes. This module owns the commit decision; it never infers success from
an SSH exit status or a process merely being present.
"""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
import uuid

PROTOCOL = 1
PREPARING = {'preparing', 'waiting_access', 'waiting_devices', 'arming'}
ACTIVE = PREPARING | {'recovering', 'activating', 'trial', 'committing', 'retiring', 'rolling_back'}
EXCLUDED = {'not_installed', 'removed', 'skipped_empty'}
CONFIRMED = {'confirmed', 'configured_stopped'} | EXCLUDED
HEX = re.compile(r'^[a-f0-9]{64}$')
FRESH_SECONDS = 15
PROOF_MESSAGES={'router_missing':'Карточка роутера не найдена.',
    'trial_ack':'Агент не подтвердил применение подготовленного TLS-профиля.',
    'identity_epoch':'Новая идентичность роутера не подтверждена в базе.',
    'heartbeat_stale':'Не получен свежий Heartbeat с новым индивидуальным ключом.',
    'heartbeat_metadata':'Heartbeat не подтвердил TLS и имя сервера.',
    'server_tls':'Не подтверждены TLS-порт и процесс Xray на VPS.',
    'xray_state':'Агент сообщил другое состояние Xray.',
    'router_http':'Не прошла проверка HTTP-туннеля к роутеру.',
    'router_ssh':'Не прошла проверка SSH-туннеля к роутеру.'}


def participants(state):
    return [node for node in state['nodes'].values() if node['phase'] not in EXCLUDED]


def fresh(timestamp, now):
    # Clock corrections must not turn a future timestamp into a fresh receipt.
    return 0 <= now-timestamp < FRESH_SECONDS


def ready(state, phase, now):
    return all(node['phase']==phase and fresh(node['last_receipt'],now) for node in participants(state))


def prove(driver, row, node, started):
    try: return driver.prove_node(row,node,started)
    except (OSError,ValueError,KeyError,TypeError): return False


def identity(row):
    return hashlib.sha256(('\0'.join(str(row.get(k) or '') for k in
                         ('id', 'vless_uuid', 'ssh_vless_uuid'))).encode()).hexdigest()


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink(): raise ValueError('Refusing migration state symlink')
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        if os.name != 'nt':
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(directory_fd)
            finally: os.close(directory_fd)
    finally:
        Path(temp).unlink(missing_ok=True)


class AccessVault:
    """Temporary secrets are encrypted separately from public progress state."""
    def __init__(self, directory): self.directory = Path(directory)

    def cipher(self):
        from cryptography.fernet import Fernet
        key = self.directory / 'access.key'
        if key.is_symlink(): raise ValueError('Refusing migration key symlink')
        if not key.exists(): atomic(key, Fernet.generate_key())
        return Fernet(key.read_bytes())

    def read(self):
        path = self.directory / 'access.fernet'
        if path.is_symlink(): raise ValueError('Refusing migration vault symlink')
        return json.loads(self.cipher().decrypt(path.read_bytes())) if path.exists() else {}

    def put(self, node, password, host_key, now):
        if not isinstance(password, str) or len(password) > 1024 or any(c in password for c in '\0\r\n'):
            raise ValueError('Неверный SSH-пароль')
        if not isinstance(host_key, str) or not re.fullmatch(r'(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/=]{32,2048}', host_key):
            raise ValueError('Нужен подтверждённый публичный SSH host key роутера')
        from cryptography.hazmat.primitives.serialization import load_ssh_public_key
        try: load_ssh_public_key(host_key.encode('ascii'))
        except (ValueError,TypeError): raise ValueError('Неверный формат публичного SSH-ключа роутера') from None
        values = self.read()
        values[node] = {'password': password, 'host_key': host_key, 'expires': now + 86400}
        atomic(self.directory / 'access.fernet', self.cipher().encrypt(json.dumps(values).encode()))

    def get(self, node, now):
        values=self.read()
        valid={ident:value for ident,value in values.items() if value['expires']>now}
        if len(valid)!=len(values):
            if valid: atomic(self.directory/'access.fernet',self.cipher().encrypt(json.dumps(valid).encode()))
            else: self.clear()
        value=valid.get(node)
        if not value: return None
        return value

    def clear(self):
        (self.directory / 'access.fernet').unlink(missing_ok=True)
        (self.directory / 'access.key').unlink(missing_ok=True)


class FleetMigrationCoordinator:
    def __init__(self, directory, clock=time.time):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.is_symlink(): raise ValueError('Refusing migration directory symlink')
        if os.name != 'nt': os.chmod(self.directory, 0o700)
        self.clock = clock
        self.lock = threading.RLock()
        self.path = self.directory / 'state.json'
        self.vault = AccessVault(self.directory)

    @contextmanager
    def transaction(self):
        with self.lock:
            if (self.directory / 'lock').is_symlink() or self.path.is_symlink():
                raise ValueError('Refusing migration state symlink')
            with (self.directory / 'lock').open('a+b') as lock:
                if os.name == 'nt':
                    import msvcrt
                    if lock.tell() == 0: lock.write(b'0'); lock.flush()
                    lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    state = json.loads(self.path.read_bytes()) if self.path.exists() else {}
                    before = copy.deepcopy(state)
                    yield state
                    if state != before:
                        state['updated_at'] = self.clock()
                        atomic(self.path, json.dumps(state, ensure_ascii=False).encode())
                finally:
                    if os.name == 'nt':
                        lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                    else: fcntl.flock(lock, fcntl.LOCK_UN)

    def create(self, routers, target_revision, request_id, owner, make_profile):
        if not HEX.fullmatch(target_revision) or not re.fullmatch('[a-f0-9]{32}', request_id):
            raise ValueError('Неверное подтверждение миграции')
        with self.transaction() as state:
            if state and state.get('phase') in ACTIVE:
                if state['request_id'] == request_id: return self.public(state)
                raise ValueError('Переход уже выполняется')
            if state and state.get('phase') == 'failed':
                raise ValueError('Сначала подтвердите восстановление прежней попытки')
            campaign = secrets.token_hex(16)
            nodes = {}
            for row in routers:
                key = str(row['id'])
                if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', key): raise ValueError('Неверный ID')
                if row.get('deleted_at'): continue
                if key in nodes: raise ValueError('Повторяющийся ID')
                required = bool(row.get('last_seen'))
                node = {'id': key, 'name': str(row.get('custom_name') or row.get('name') or key),
                        'source_identity': identity(row), 'old_uuid': row['vless_uuid'],
                        'old_ssh_uuid': row.get('ssh_vless_uuid') or '', 'op': secrets.token_hex(16),
                        'uuid': str(uuid.uuid4()), 'ssh_uuid': str(uuid.uuid4()),
                        'phase': 'waiting_access' if required else 'not_installed',
                        'last_receipt': 0, 'error': '', 'intentional_stop': None}
                if required:
                    profile = make_profile(dict(row), dict(node))
                    if not isinstance(profile, bytes): raise ValueError('Profile must be bytes')
                    node['profile_sha256'] = hashlib.sha256(profile).hexdigest()
                nodes[key] = node
            state.clear()
            state.update(schema=1, id=campaign, request_id=request_id, owner=owner,
                         target_revision=target_revision, phase='preparing', nodes=nodes,
                         started_at=self.clock(), commit_decided=False, legacy_retired=False,
                         legacy_expires=self.clock()+3600, error='')
            return self.public(state)

    def raw(self):
        with self.transaction() as state: return copy.deepcopy(state)

    @staticmethod
    def public(state):
        if not state: return {'phase': 'idle', 'nodes': [], 'confirmed': 0, 'total': 0}
        nodes = [{key: value for key, value in node.items() if key in
                  {'id', 'name', 'phase', 'last_receipt', 'error', 'intentional_stop'}}
                 for node in state['nodes'].values()]
        for node in nodes:
            node['selected'] = node['phase'] not in EXCLUDED
            private = state['nodes'][node['id']]
            if not node.get('error') and private.get('proof_error') in PROOF_MESSAGES:
                node['error']=PROOF_MESSAGES[private['proof_error']]
            node['selection_locked'] = (node['phase'] not in {'waiting_access','offline','queued','skipped_empty'} or
                                        bool(private.get('attempt_started') or private.get('last_receipt')))
        counted = [node for node in nodes if node['selected']]
        return {'id': state['id'], 'phase': state['phase'], 'nodes': nodes,
                'confirmed': sum(node['phase'] in CONFIRMED for node in counted),
                'total': len(counted), 'skipped': sum(node['phase']=='skipped_empty' for node in nodes),
                'prepared': sum(node['phase'] in
                    {'prepared','armed','trial','verified','committed','confirmed','configured_stopped'} for node in counted),
                'commit_decided': state['commit_decided'], 'error': state.get('error', ''),
                'selection_required':bool(state.get('selection_required')),
                'started_at': state['started_at'], 'updated_at': state.get('updated_at', state['started_at'])}

    def snapshot(self):
        with self.transaction() as state: return self.public(state)

    def set_selection(self, selected_ids, empty_confirmed, driver):
        if (not isinstance(selected_ids,list) or not selected_ids or len(selected_ids)>4096 or
                any(not isinstance(key,str) for key in selected_ids) or len(set(selected_ids))!=len(selected_ids) or
                empty_confirmed is not True):
            raise ValueError('Выберите роутеры и подтвердите, что остальные карточки пустые.')
        selected = set(selected_ids)
        # Serialize against the whole worker tick, including network preflight.
        # A receipt alone cannot slip a device past this exclusion check.
        with self.worker_guard() as acquired:
            if not acquired: raise ValueError('Идёт проверка роутеров. Повторите сохранение через несколько секунд.')
            rows = {row['id']:row for row in driver.inventory()}
            with self.transaction() as state:
                if (state.get('phase') not in PREPARING-{'arming'} or state.get('commit_decided') or
                        (self.directory/'server/ready.json').exists()):
                    raise ValueError('Выбор уже зафиксирован для переключения. Рабочие профили сохранены.')
                if not selected <= state['nodes'].keys(): raise ValueError('Неизвестный роутер в выборе.')
                checks=[]
                for key,node in state['nodes'].items():
                    row=rows.get(key)
                    if not self.current(node,row,state['phase']): raise ValueError('Состав роутеров изменился.')
                    excluded = node['phase'] in EXCLUDED
                    if (key in selected)==(not excluded): continue
                    if key in selected:
                        if node['phase']!='skipped_empty': raise ValueError('Карточка ещё не включена в этот переход.')
                    else:
                        if (node['phase'] not in {'waiting_access','offline','queued'} or
                                node.get('attempt_started') or node.get('last_receipt')):
                            raise ValueError('Подготовленного или устанавливаемого агента нельзя пропустить: '+key)
                        seen=float(row.get('last_seen') or 0)
                        if seen and self.clock()-seen<90:
                            raise ValueError('Роутер недавно был на связи; его нельзя считать пустым: '+key)
                        if driver.reachable(row):
                            raise ValueError('SSH-туннель роутера работает; его нельзя считать пустым: '+key)
                    checks.append((key,row))
                for key,row in checks:
                    node=state['nodes'][key]
                    if key in selected:
                        node.update(phase='waiting_access',error='')
                        node.pop('excluded_last_seen',None)
                    else:
                        node.update(phase='skipped_empty',error='',excluded_last_seen=row.get('last_seen') or 0)
                state['selection_updated_at']=self.clock()
                state['selection_required']=False
                return self.public(state)

    def request_recovery(self,driver):
        with self.worker_guard() as acquired:
            if not acquired:raise ValueError('Проверка ещё выполняется. Повторите через несколько секунд.')
            state=self.raw()
            if (state.get('phase')!='failed' or state.get('commit_decided') or
                    not participants(state) or any(n['phase']!='rolled_back' for n in participants(state))):
                raise ValueError('Сначала нужен подтверждённый откат всех выбранных агентов без COMMIT.')
            driver.check_recovery(state)
            for node in participants(state):
                if not self.vault.get(node['id'],self.clock()):
                    raise ValueError('Истёк подтверждённый SSH-доступ: '+node['id'])
            recovery=secrets.token_hex(16)
            history=self.directory/'attempts'/recovery
            atomic(history/'failed-state.json',json.dumps(state,ensure_ascii=False).encode())
            with self.transaction() as actual:
                if actual['phase']!='failed' or actual.get('commit_decided'):raise ValueError('Состояние перехода изменилось.')
                actual.update(phase='recovering',recovery_id=recovery,selection_required=True,error='')
                for node in participants(actual):node['error']=''
            return self.snapshot()

    def set_access(self, node_id, password, host_key):
        with self.transaction() as state:
            if state.get('phase') not in PREPARING - {'arming'}: raise ValueError('Сейчас доступ не изменяется')
            node = state['nodes'].get(node_id)
            if not node or node['phase'] not in {'waiting_access','offline','queued'}:
                raise ValueError('Узел не ожидает подготовки')
            self.vault.put(node_id, password, host_key, self.clock())
            node.update(phase='queued', error='')

    @staticmethod
    def current(node, row, phase):
        if not row or row.get('deleted_at'): return False
        if identity(row) == node['source_identity']: return True
        return phase not in PREPARING and row['vless_uuid'] == node['uuid'] and row.get('ssh_vless_uuid') == node['ssh_uuid']

    def accept_receipt(self, row, payload):
        """Caller has already verified the future per-router bearer over HTTPS."""
        with self.transaction() as state:
            return self._accept_receipt(state,row,payload)

    def _accept_receipt(self,state,row,payload):
        node = state.get('nodes', {}).get(row['id'])
        if (not node or not self.current(node, row, state['phase']) or payload.get('id') != node['op']
                or payload.get('profile_sha256') != node.get('profile_sha256')):
            return False
        phase = payload.get('phase')
        allowed = {'prepared': {'queued','installing','waiting_agent','prepared'},
                   'armed': {'prepared','armed'}, 'trial': {'armed','trial','verified'},
                   'committed': {'armed','trial','verified','committed','confirmed','configured_stopped','rolled_back'},
                   'rolled_back': {'prepared','armed','trial','verified','rolled_back'},
                   'failed': {'queued','installing','waiting_agent','prepared','armed','trial'}}
        if phase=='prepared' and state['phase']=='recovering':allowed['prepared'].add('rolled_back')
        if phase not in allowed or node['phase'] not in allowed[phase]: return False
        if phase == 'committed' and not state['commit_decided']: return False
        if phase == 'trial' and state['phase'] != 'trial': return False
        if phase == 'armed' and state['phase'] not in {'arming','activating'}: return False
        if phase == 'prepared' and state['phase'] not in PREPARING|{'recovering'}: return False
        if phase == 'failed' and state['commit_decided']: return False
        if phase == 'rolled_back' and state['phase'] not in {'trial','rolling_back','failed','committing'}: return False
        intentional_stop = payload.get('intentional_stop')
        if not isinstance(intentional_stop, bool): return False
        if node['intentional_stop'] is not None and node['intentional_stop'] != intentional_stop:
            return False
        # Repeated receipts refresh liveness, never undo a proven transition.
        retain = ((node['phase']=='verified' and phase=='trial') or
                  (node['phase'] in {'confirmed','configured_stopped'} and phase=='committed'))
        next_phase=node['phase'] if retain else phase
        received=self.clock()
        # Liveness has a 15s budget. Coalesce unchanged fast polls rather than
        # fsync the full VPS journal on every duplicate delivery.
        previous=node['last_receipt']
        if next_phase==node['phase'] and 0<=received-previous<5: received=previous
        node.update(phase=next_phase, last_receipt=received,
                    intentional_stop=intentional_stop,
                    error='Агент сообщил об ошибке' if phase == 'failed' else '')
        if phase=='trial' and not node.get('trial_received_at'):node['trial_received_at']=self.clock()
        return True

    def command(self, row):
        with self.transaction() as state:
            return self._command(state,row)

    def _command(self,state,row):
        node = state.get('nodes', {}).get(row['id'])
        if not node or node['phase'] in EXCLUDED or not self.current(node, row, state['phase']): return None
        phase = state['phase']
        action = ('commit' if state['commit_decided'] else
                  'rollback' if phase in {'rolling_back','failed'} else
                  'go' if phase == 'trial' else 'arm' if phase == 'arming' else 'wait')
        if phase in {'retiring','complete'}: action = 'retire'
        if phase == 'trial' and self.clock() >= state['deadline'] and not state['commit_decided']:
            action = 'rollback'
        if node['phase'] in {'failed','rolled_back'} and not state['commit_decided'] and phase!='recovering':
            action = 'rollback'
        return {'id': node['op'], 'action': action,
                'profile_sha256': node.get('profile_sha256', ''), 'rollback_after': 150}

    def exchange(self,row,payload,credential,derive_token,admit=None):
        """Authenticate, record and select a command in one transaction.

        Only the planned future identity authenticates here; neither the shared
        legacy token nor the normal bridge identity can claim preparation.
        A stale but correlated receipt must still receive a durable decision.
        """
        with self.transaction() as state:
            node=state.get('nodes',{}).get(row['id']) if row else None
            if (not node or not self.current(node,row,state['phase']) or
                    node['phase'] in EXCLUDED or payload.get('router_id')!=row['id'] or
                    payload.get('id')!=node['op'] or payload.get('profile_sha256')!=node.get('profile_sha256') or
                    not isinstance(credential,str) or not HEX.fullmatch(credential)):
                raise PermissionError('bad router migration credential')
            future=dict(row,vless_uuid=node['uuid'])
            if not secrets.compare_digest(credential,derive_token(future)):
                raise PermissionError('bad router migration credential')
            if admit is not None: admit(row['id'])
            accepted=self._accept_receipt(state,row,payload)
            result=self._command(state,row)
            # RETIRE is valid only once this device confirms its durable local
            # COMMIT. A returning older journal first needs COMMIT, even if the
            # server already completed the campaign with its previous receipt.
            if state['commit_decided'] and payload.get('phase')!='committed':
                result['action']='commit'
            return dict(result,ok=True,acknowledged=accepted)

    def legacy_allowed(self, row, payload):
        with self.transaction() as state:
            if not state or state['legacy_retired'] or self.clock() > state['legacy_expires']: return False
            node = state['nodes'].get(row['id'])
            if (not node or not self.current(node, row, state['phase']) or
                    node['phase'] not in {'waiting_access','queued','installing','waiting_agent','offline'}): return False
            expected = hashlib.sha256(str(row['vless_uuid']).encode()).hexdigest()
            received = payload.get('agent_identity')
            return isinstance(received,str) and secrets.compare_digest(expected,received)

    def block_unsafe_update(self):
        phase = self.snapshot()['phase']
        if phase not in {'idle','complete'}:
            raise ValueError('Сначала завершите подготовку удалённых агентов; рабочие профили сохранены')

    def fail(self, driver, reason):
        with self.transaction() as state:
            if state.get('commit_decided'):
                state['error'] = 'Решение о переключении уже принято; ожидается восстановление связи'
                return
            state.update(phase='rolling_back', error=reason)
        driver.rollback_trial(self.raw())
        with self.transaction() as state: state['phase'] = 'failed'

    def tick(self, driver):
        """One worker calls tick at a time; request handlers only store receipts.

        Drivers MUST bound network calls, verify signed preparation artifacts,
        and prove the new identity plus fresh authenticated heartbeat and tunnel
        I/O. The coordinator is not a deployment driver and cannot replace those
        checks. All driver mutations must be idempotent after process death.
        """
        with self.worker_guard() as acquired:
            if acquired: self._tick(driver)

    @contextmanager
    def worker_guard(self):
        path=self.directory/'worker.lock'
        if path.is_symlink(): raise ValueError('Refusing migration worker lock symlink')
        with path.open('a+b') as worker:
            if os.name == 'nt':
                import msvcrt
                if worker.tell()==0: worker.write(b'0'); worker.flush()
                worker.seek(0)
                try: msvcrt.locking(worker.fileno(),msvcrt.LK_NBLCK,1)
                except OSError:
                    yield False
                    return
            else:
                import fcntl
                try: fcntl.flock(worker,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                    return
            try: yield True
            finally:
                if os.name == 'nt':
                    worker.seek(0); msvcrt.locking(worker.fileno(),msvcrt.LK_UNLCK,1)
                else: fcntl.flock(worker,fcntl.LOCK_UN)

    def _tick(self, driver):
        state = self.raw()
        if not state or state['phase'] in {'complete','failed'}: return
        rows = {row['id']: row for row in driver.inventory()}
        added = [row for key,row in rows.items() if key not in state['nodes'] and not row.get('deleted_at')]
        if added:
            self.fail(driver,'Состав узлов изменился; сначала завершите текущий переход')
            return
        for node in state['nodes'].values():
            row = rows.get(node['id'])
            if not row or row.get('deleted_at'):
                self.fail(driver,'Узел удалён во время перехода; рабочие профили сохранены')
                return
            if not self.current(node,row,state['phase']):
                self.fail(driver,'Состав или идентичность узлов изменились; переход остановлен')
                return
            if node['phase']=='not_installed' and row.get('last_seen'):
                self.fail(driver,'Новый агент вышел на связь; требуется повторная подготовка списка')
                return
            if (node['phase']=='skipped_empty' and state['phase'] in PREPARING and
                    (row.get('last_seen') or 0)!=node.get('excluded_last_seen',0)):
                self.fail(driver,'Пропущенный роутер вышел на связь; проверьте выбор устройств')
                return
        state = self.raw()
        nodes = participants(state)
        if state['phase']=='recovering':
            driver.check_recovery(state)
            for node in nodes:
                if node['phase']!='rolled_back':continue
                if self.clock()<node.get('recover_retry_at',0):continue
                access=self.vault.get(node['id'],self.clock())
                try:
                    if not access:raise ValueError('Confirmed access expired')
                    driver.recover_node(rows[node['id']],node,access)
                except Exception as error:
                    with self.transaction() as actual:
                        message=str(error)[:240] if getattr(error,'public_preparation_error',False) is True else 'Не подтверждено восстановление через SSH; рабочий профиль сохранён.'
                        actual['nodes'][node['id']].update(error=message,recover_retry_at=self.clock()+15)
                    return
                with self.transaction() as actual:
                    current=actual['nodes'][node['id']]
                    if current['phase']=='rolled_back':current.update(phase='waiting_agent',error='')
                    current.pop('recover_retry_at',None)
                return
            if ready(state,'prepared',self.clock()):
                driver.archive_recovered(state)
                with self.transaction() as actual:
                    actual.update(phase='preparing',error='',selection_required=True)
                    for node in participants(actual):
                        node.pop('verified_at',None);node.pop('proof_error',None)
                        node.pop('trial_received_at',None)
                    for key,node in actual['nodes'].items():
                        if node['phase']=='skipped_empty':node['excluded_last_seen']=rows[key].get('last_seen') or 0
            return
        if not state['commit_decided'] and any(n['phase']=='failed' for n in nodes):
            self.fail(driver,'Агент сообщил об ошибке; переход остановлен, рабочий профиль восстановлен')
            return
        if state['phase'] in PREPARING:
            # Preparation may be repeated after a worker crash. It must never
            # be treated as an agent acknowledgement or authorize TLS cutover.
            with self.transaction() as actual:
                for node in actual['nodes'].values():
                    if (node['phase'] in {'installing','waiting_agent'} and
                            self.clock()-node.get('attempt_started',self.clock()) >= 180):
                        node.update(phase='queued',error='Повторная проверка после прерванной подготовки')
            state=self.raw(); nodes=participants(state)
            for node in nodes:
                if node['phase'] not in {'queued','offline'}: continue
                access = self.vault.get(node['id'],self.clock())
                if not access:
                    with self.transaction() as actual: actual['nodes'][node['id']]['phase']='waiting_access'
                    continue
                try: reachable = driver.reachable(rows[node['id']])
                except (OSError, TimeoutError): reachable = False
                if not reachable:
                    with self.transaction() as actual: actual['nodes'][node['id']]['phase']='offline'
                    continue
                with self.transaction() as actual:
                    actual['nodes'][node['id']].update(phase='installing',attempt_started=self.clock())
                try:
                    driver.prepare_node(rows[node['id']],copy.deepcopy(node),access)
                except Exception as error:
                    with self.transaction() as actual:
                        current=actual['nodes'][node['id']]
                        if current['phase']=='installing':
                            message=(str(error)[:240] if getattr(error,'public_preparation_error',False) is True else
                                     'Подготовка не завершена; рабочий профиль сохранён')
                            current.update(phase='waiting_access',error=message)
                    return
                finally: access = None
                with self.transaction() as actual:
                    if actual['nodes'][node['id']]['phase']=='installing': actual['nodes'][node['id']]['phase']='waiting_agent'
                return  # One bounded device operation per tick.
            state = self.raw(); nodes = participants(state)
            if state['phase'] != 'arming' and not state.get('selection_required') and ready(state,'prepared',self.clock()):
                try: driver.preflight(state)
                except Exception:
                    with self.transaction() as actual:
                        actual.update(error='Проверка сервера не пройдена; действующие подключения сохранены')
                    return
                # Preflight may have waited on network I/O while handlers
                # accepted new receipts. Recheck under the transaction lock.
                with self.transaction() as actual:
                    failed=any(n['phase']=='failed' for n in participants(actual))
                    if actual['phase'] in PREPARING-{'arming'} and ready(actual,'prepared',self.clock()):
                        actual.update(phase='arming',legacy_retired=True,error='')
                if failed: self.fail(driver,'Агент сообщил об ошибке во время проверки сервера')
                return
            if state['phase']=='arming' and ready(state,'armed',self.clock()):
                with self.transaction() as actual:
                    if actual['phase']!='arming' or not ready(actual,'armed',self.clock()): return
                    actual['phase']='activating'
                try: driver.activate_trial(self.raw())
                except Exception:
                    self.fail(driver,'Пробное переключение сервера не выполнено; восстановлен рабочий профиль'); return
                with self.transaction() as actual:
                    actual.update(phase='trial', trial_started=self.clock(), deadline=self.clock()+90)
                return
        elif state['phase']=='activating':
            # A previous worker vanished at the destructive boundary.
            self.fail(driver,'Перезапуск во время переключения; восстановлен рабочий профиль')
        elif state['phase']=='trial':
            with self.transaction() as actual:
                if actual['phase']=='trial':
                    for node in participants(actual):
                        if node['phase']=='armed':node['proof_error']='trial_ack'
            if self.clock()>=state['deadline'] or any(n['phase'] in {'rolled_back','failed'} for n in nodes):
                self.fail(driver,'Нет подтверждения всех роутеров; восстановлен рабочий профиль'); return
            pending=[node for node in nodes if node['phase'] in {'trial','verified'} and not
                     (node['phase']=='verified' and fresh(node.get('verified_at',0),self.clock()))]
            def check(node):
                result=prove(driver,rows[node['id']],node,state['trial_started'])
                errors=getattr(driver,'proof_errors',{})
                reason=errors.get(node['id'],'') if isinstance(errors,dict) else ''
                return result,self.clock(),reason
            # A serial RTT walk across 28 remote routers can age out the
            # first proof before the last one completes. Bound concurrency,
            # retain each actual completion time, and keep the same deadline.
            if pending:
                with ThreadPoolExecutor(max_workers=min(4,len(pending)),thread_name_prefix='fleet-proof') as pool:
                    futures={pool.submit(check,copy.deepcopy(node)):node for node in pending}
                    for future in as_completed(futures):
                        node=futures[future]; passed,completed,reason=future.result()
                        with self.transaction() as actual:
                            current=actual['nodes'][node['id']]
                            if actual['phase']=='trial' and reason in PROOF_MESSAGES:current['proof_error']=reason
                            if not passed:continue
                            if (actual['phase']=='trial' and self.clock()<actual['deadline'] and fresh(completed,self.clock()) and
                                    current['phase'] in {'trial','verified'} and current['op']==node['op']):
                                current.update(phase='verified',verified_at=completed)
                                current.pop('proof_error',None)
            with self.transaction() as actual:
                current = participants(actual)
                failed = actual['phase']=='trial' and (self.clock()>=actual['deadline'] or
                         any(n['phase'] in {'rolled_back','failed'} for n in current))
                if (actual['phase']=='trial' and not failed and ready(actual,'verified',self.clock()) and
                        all(fresh(n.get('verified_at',0),self.clock()) for n in current)):
                    # Irreversible durable decision precedes the first COMMIT.
                    actual.update(phase='committing',commit_decided=True)
            if failed: self.fail(driver,'Пробная проверка прервана или истёк срок; рабочий профиль восстановлен')
        elif state['phase']=='committing':
            for node in nodes:
                if node['phase']=='committed' and prove(driver,rows[node['id']],node,state['trial_started']):
                    with self.transaction() as actual:
                        actual['nodes'][node['id']]['phase']='configured_stopped' if node['intentional_stop'] else 'confirmed'
            with self.transaction() as actual:
                complete = all(n['phase'] in CONFIRMED for n in actual['nodes'].values())
                if complete: actual.update(phase='retiring',error='')
        elif state['phase']=='retiring':
            driver.retire(self.raw())
            with self.transaction() as actual:
                self.vault.clear()
                actual.update(phase='complete',error='')
        elif state['phase']=='rolling_back':
            self.fail(driver,state.get('error') or 'Восстановление после прерванного перехода')
