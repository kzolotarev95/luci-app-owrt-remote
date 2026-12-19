#!/usr/bin/env python3
"""OWRT Veil — gateway (VPS).

Резервный транспорт управления OpenWrt: принимает исходящие соединения
роутеров, проверяет их долговременные Ed25519-ключи, устанавливает защищённую
сессию (X25519 + AEAD, см. docs/OWRT-VEIL-PROTOCOL.md) и предоставляет
оператору:

- регистрацию устройств (allowlist + подписанный грант);
- очередь команд (например, `restart-xray`) с идемпотентностью;
- health/status API (loopback HTTP);
- SSH proxy (loopback TCP на роутер dropbear);
- LuCI HTTP proxy (loopback HTTP на роутер LuCI);
- Tachyon HTTP proxy (loopback HTTP на standalone-панель Tachyon роутера,
  `127.0.0.1:1680`, через выделенный поток `0xFFFF`);
- журналирование без секретов;
- graceful restart (SIGTERM/SIGINT, SIGHUP reload);
- backup/rollback конфигурации.

Только проверенная библиотека `cryptography` (через пакет `veil/`).
Собственной криптографии нет. Xray и его порты/конфигурация не изменяются.

Запуск:
    OWRT_VEIL_STATE_DIR=/var/lib/owrt-veil python3 owrt-veil-gateway.py serve
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import base64
import binascii
import datetime as dt
import errno
import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue

# Локализуем пакет `veil` относительно корня репозитория (vps/ -> ../veil).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from veil import (  # noqa: E402
    CONTROL_STREAM,
    GatewayHandshake,
    Peer,
    Session,
    ed25519_keypair,
    ed25519_public,
    gateway_accept_registration,
    gateway_verify_registration,
)
from veil.frames import decode_frame  # noqa: E402
from veil.handshake import decode_device_hello  # noqa: E402
from veil.session import ReplayError  # noqa: E402

APP_NAME = "OWRT Veil Gateway"
VERSION = "1.0.0"

DEFAULT_STATE_DIR = "/var/lib/owrt-veil"
DEFAULT_BIND = "0.0.0.0"
DEFAULT_PORT = 8446            # публичный порт Veil (новый; Xray VLESS = 8443 не трогаем)
DEFAULT_API_BIND = "127.0.0.1"  # операторский API/health — только loopback
DEFAULT_API_PORT = 8098
DEFAULT_SSH_PROXY_BIND = "127.0.0.1"
DEFAULT_SSH_PROXY_BASE = 22100
DEFAULT_PING_INTERVAL = 30.0
DEFAULT_PING_TIMEOUT = 10.0
DEFAULT_COMMAND_TIMEOUT = 120.0
DEFAULT_CONNECT_TIMEOUT = 15.0
DEFAULT_STREAM_TIMEOUT = 20.0

MAX_DEVICE_ID = 255
MAX_HTTP_REQUEST_BODY = 8 * 1024 * 1024
MAX_HTTP_RESPONSE_BODY = 16 * 1024 * 1024
DATA_CHUNK = 60 * 1024

FRAME_HEADER_LEN = 28
FRAME_PREFIX_LEN = 16
FRAME_NONCE_LEN = 12
MAGIC = b"VE"

# Соглашение маршрутизации потоков (протокол OPEN без payload; политику задаёт
# приложение, см. docs/OWRT-VEIL-PROTOCOL.md §11):
#   stream_id 1..0x7FFF      — LuCI HTTP-прокси (поток на запрос);
#   stream_id 0x8000..0xFFFE — SSH-поток (долгоживущий);
#   stream_id 0xFFFF         — Tachyon HTTP-прокси (поток на запрос, единственный
#                              выделенный идентификатор; устройство маппит его на
#                              loopback 127.0.0.1:1680 и не публикует наружу).
#   0 — управление.
LUCI_STREAM_MIN = 1
LUCI_STREAM_MAX = 0x7FFF
SSH_STREAM_MIN = 0x8000
SSH_STREAM_MAX = 0xFEFF
SSCLASH_STREAM_MIN = 0xFF00
SSCLASH_STREAM_MAX = 0xFFFE
TACHYON_STREAM = 0xFFFF

_CLOSE_SENTINEL = object()

# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------


def _now_ts() -> int:
    return int(time.time())


def _iso(ts: int | None = None) -> str:
    value = ts if ts is not None else _now_ts()
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()


def _hex(value: bytes) -> str:
    return value.hex()


def _from_hex(value: str) -> bytes:
    return bytes.fromhex(str(value or "").strip())


def _fp_bytes(value: bytes) -> str:
    if not value:
        return ""
    return value.hex()[:12] + "…"


def _fp(value: str | bytes) -> str:
    if isinstance(value, bytes):
        return _fp_bytes(value)
    value = str(value)
    return value[:10] + "…" if len(value) > 10 else value


def read_exact(sock: socket.socket, size: int) -> bytes:
    buf = b""
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("connection closed while reading")
        buf += chunk
    return buf


def read_frame(sock: socket.socket, first_two: bytes = b"") -> bytes:
    if first_two:
        header = first_two + read_exact(sock, FRAME_HEADER_LEN - 2)
    else:
        header = read_exact(sock, FRAME_HEADER_LEN)
    if header[0:2] != MAGIC:
        raise ValueError("bad frame magic")
    length = int.from_bytes(header[14:16], "little")
    payload = read_exact(sock, length)
    return header + payload


def load_env_file(path: Path | None) -> None:
    """Загружает простой KEY=VALUE-файл в os.environ (для локального запуска).

    systemd сам подставляет EnvironmentFile; здесь только fallback для dev/QA.
    """
    if not path or not Path(path).is_file():
        return
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    state_dir: Path
    db_path: Path
    bind: str
    port: int
    api_bind: str
    api_port: int
    api_token: str
    ssh_proxy_bind: str
    ssh_proxy_base: int
    allowlist_path: str
    auto_register: bool
    ping_interval: float
    ping_timeout: float
    command_timeout: float
    connect_timeout: float
    stream_timeout: float

    @classmethod
    def from_env(cls) -> "Config":
        state_dir = Path(os.environ.get("OWRT_VEIL_STATE_DIR", DEFAULT_STATE_DIR))
        return cls(
            state_dir=state_dir,
            db_path=Path(os.environ.get("OWRT_VEIL_DB", str(state_dir / "veil.db"))),
            bind=os.environ.get("OWRT_VEIL_BIND", DEFAULT_BIND),
            port=_env_int("OWRT_VEIL_PORT", DEFAULT_PORT),
            api_bind=os.environ.get("OWRT_VEIL_API_BIND", DEFAULT_API_BIND),
            api_port=_env_int("OWRT_VEIL_API_PORT", DEFAULT_API_PORT),
            api_token=os.environ.get("OWRT_VEIL_API_TOKEN", ""),
            ssh_proxy_bind=os.environ.get("OWRT_VEIL_SSH_PROXY_BIND", DEFAULT_SSH_PROXY_BIND),
            ssh_proxy_base=_env_int("OWRT_VEIL_SSH_PROXY_BASE", DEFAULT_SSH_PROXY_BASE),
            allowlist_path=os.environ.get("OWRT_VEIL_ALLOWLIST", ""),
            auto_register=_env_bool("OWRT_VEIL_AUTO_REGISTER", False),
            ping_interval=_env_float("OWRT_VEIL_PING_INTERVAL", DEFAULT_PING_INTERVAL),
            ping_timeout=_env_float("OWRT_VEIL_PING_TIMEOUT", DEFAULT_PING_TIMEOUT),
            command_timeout=_env_float("OWRT_VEIL_COMMAND_TIMEOUT", DEFAULT_COMMAND_TIMEOUT),
            connect_timeout=_env_float("OWRT_VEIL_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT),
            stream_timeout=_env_float("OWRT_VEIL_STREAM_TIMEOUT", DEFAULT_STREAM_TIMEOUT),
        )


_SECRET_HINTS = (
    "key", "secret", "token", "signature", "sig", "nonce", "password",
    "priv", "material", "shared", "grant", "credential",
)


def log_event(level: str, event: str, **fields) -> None:
    """Структурный лог в stderr без секретов (journald подхватит как строку)."""
    safe: dict = {}
    for key, value in fields.items():
        low = key.lower()
        if any(hint in low for hint in _SECRET_HINTS) or isinstance(value, (bytes, bytearray)):
            # Публичные ключи показываем как отпечаток, остальное — redacted.
            if key in {"device_pub", "hub_pub", "session_id"}:
                safe[key] = _fp_bytes(bytes(value)) if isinstance(value, (bytes, bytearray)) else _fp(value)
            else:
                safe[key] = "[redacted]"
        else:
            safe[key] = value
    record = {"ts": _iso(), "level": level, "event": event, **safe}
    print(json.dumps(record, ensure_ascii=False, separators=(",", ":")), file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Хранилище (SQLite): устройства + очередь команд
# ---------------------------------------------------------------------------


class Registry:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def _open(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._conn = conn
            self._init_schema(conn)
        return self._conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            create table if not exists veil_devices (
                device_id text primary key,
                device_pub text not null default '',
                allowed integer not null default 1,
                ssh_proxy_port integer not null default 0,
                registered_at integer not null,
                updated_at integer not null,
                last_seen integer,
                status_json text not null default '{}'
            )
            """
        )
        conn.execute(
            """
            create table if not exists veil_commands (
                id text primary key,
                device_id text not null,
                command text not null,
                params text not null default '',
                status text not null default 'queued',
                result text not null default '',
                created_at integer not null,
                started_at integer not null default 0,
                delivered_at integer not null default 0,
                completed_at integer not null default 0
            )
            """
        )
        conn.execute(
            "create index if not exists veil_commands_device_idx on veil_commands(device_id, created_at)"
        )

    def get_device(self, device_id: str) -> dict | None:
        with self._lock:
            row = self._open().execute(
                "select * from veil_devices where device_id = ?", (device_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_device_pub(self, device_id: str) -> bytes | None:
        device = self.get_device(device_id)
        if not device or not device.get("device_pub"):
            return None
        try:
            return _from_hex(device["device_pub"])
        except ValueError:
            return None

    def upsert_device(self, device_id: str, device_pub_hex: str, allowed: int = 1) -> None:
        ts = _now_ts()
        with self._lock:
            conn = self._open()
            existing = conn.execute(
                "select device_pub from veil_devices where device_id = ?", (device_id,)
            ).fetchone()
            if existing:
                conn.execute(
                    "update veil_devices set device_pub = ?, allowed = ?, updated_at = ? where device_id = ?",
                    (device_pub_hex, allowed, ts, device_id),
                )
            else:
                conn.execute(
                    "insert into veil_devices (device_id, device_pub, allowed, registered_at, updated_at) "
                    "values (?, ?, ?, ?, ?)",
                    (device_id, device_pub_hex, allowed, ts, ts),
                )

    def enroll_device(self, device_id: str, device_pub: str) -> bool:
        now = _now_ts()
        with self._lock:
            cursor = self._open().execute(
                """insert into veil_devices (device_id, device_pub, allowed, registered_at, updated_at)
                   values (?, ?, 1, ?, ?)
                   on conflict(device_id) do update set device_pub=excluded.device_pub, updated_at=excluded.updated_at
                   where veil_devices.allowed=1 and veil_devices.device_pub in ('', excluded.device_pub)""",
                (device_id, device_pub, now, now),
            )
            return cursor.rowcount == 1

    def touch_seen(self, device_id: str, status: dict | None = None) -> None:
        ts = _now_ts()
        status_json = json.dumps(status or {}, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._open().execute(
                "update veil_devices set last_seen = ?, status_json = ? where device_id = ?",
                (ts, status_json, device_id),
            )

    def get_ssh_port(self, device_id: str) -> int:
        device = self.get_device(device_id)
        return int(device["ssh_proxy_port"] or 0) if device else 0

    def set_ssh_port(self, device_id: str, port: int) -> None:
        with self._lock:
            self._open().execute(
                "update veil_devices set ssh_proxy_port = ?, updated_at = ? where device_id = ?",
                (port, _now_ts(), device_id),
            )

    def next_ssh_port(self, base: int) -> int:
        with self._lock:
            row = self._open().execute(
                "select coalesce(max(ssh_proxy_port), 0) as m from veil_devices"
            ).fetchone()
        current = int(row["m"] or 0)
        return max(base, current + 1)

    def list_devices(self) -> list[dict]:
        with self._lock:
            rows = self._open().execute(
                "select * from veil_devices order by device_id"
            ).fetchall()
        return [dict(row) for row in rows]

    # --- очередь команд ---

    def enqueue(self, device_id: str, command: str, params: bytes) -> str:
        command_id = secrets.token_bytes(16).hex()
        ts = _now_ts()
        with self._lock:
            self._open().execute(
                "insert into veil_commands (id, device_id, command, params, status, created_at) "
                "values (?, ?, ?, ?, 'queued', ?)",
                (command_id, device_id, command, _hex(params), ts),
            )
        return command_id

    def next_pending(self, device_id: str) -> dict | None:
        with self._lock:
            row = self._open().execute(
                "select * from veil_commands where device_id = ? "
                "and status in ('queued', 'delivered', 'unconfirmed') "
                "order by created_at limit 1",
                (device_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_command(self, command_id: str) -> dict | None:
        with self._lock:
            row = self._open().execute(
                "select * from veil_commands where id = ?", (command_id,)
            ).fetchone()
        return dict(row) if row else None

    def mark_delivered(self, command_id: str) -> None:
        ts = _now_ts()
        with self._lock:
            self._open().execute(
                "update veil_commands set status = 'delivered', delivered_at = ?, "
                "started_at = case when started_at = 0 then ? else started_at end where id = ?",
                (ts, ts, command_id),
            )

    def mark_result(self, command_id: str, status: int, result_text: str) -> None:
        final = "succeeded" if status == 0 else "failed"
        ts = _now_ts()
        with self._lock:
            self._open().execute(
                "update veil_commands set status = ?, result = ?, completed_at = ? where id = ?",
                (final, result_text, ts, command_id),
            )

    def mark_unconfirmed(self, command_id: str) -> None:
        with self._lock:
            self._open().execute(
                "update veil_commands set status = 'unconfirmed' where id = ? and status = 'delivered'",
                (command_id,),
            )

    def list_commands(self, device_id: str | None = None, limit: int = 100) -> list[dict]:
        with self._lock:
            if device_id:
                rows = self._open().execute(
                    "select * from veil_commands where device_id = ? order by created_at desc limit ?",
                    (device_id, limit),
                ).fetchall()
            else:
                rows = self._open().execute(
                    "select * from veil_commands order by created_at desc limit ?", (limit,)
                ).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


# ---------------------------------------------------------------------------
# Канал потока (для SSH/LuCI proxy)
# ---------------------------------------------------------------------------


@dataclass
class StreamChannel:
    stream_id: int
    incoming: Queue = field(default_factory=Queue)
    ready: threading.Event = field(default_factory=threading.Event)
    closed: threading.Event = field(default_factory=threading.Event)


# ---------------------------------------------------------------------------
# Сессия устройства
# ---------------------------------------------------------------------------


class DeviceSession:
    """Одна установленная сессия устройства (handshake завершён)."""

    def __init__(self, gateway: "Gateway", device_id: str, session_id: bytes, sock: socket.socket, peer: Peer):
        self.gateway = gateway
        self.device_id = device_id
        self.session_id = session_id
        self.sock = sock
        self.peer = peer
        self._send_lock = threading.RLock()
        self._stream_lock = threading.Lock()
        self.tachyon_http_lock = threading.Lock()
        self._streams: dict[int, StreamChannel] = {}
        self._next_stream_id = 0
        self._alive = threading.Event()
        self._alive.set()
        self.last_recv = time.monotonic()
        self.last_heartbeat_at = time.time()  # wall-clock: последний принятый кадр (ping/pong/data)
        self.pending_ping_id: int | None = None
        self.ping_sent_at = 0.0

    # --- отправка ---

    def _send(self, frame: bytes) -> None:
        with self._send_lock:
            self.sock.sendall(frame)

    def send_pong(self, ping_id: int) -> None:
        with self._send_lock:
            self._send(self.peer.send_pong(ping_id))

    def send_ping(self) -> int:
        with self._send_lock:
            ping_id, frame = self.peer.send_ping()
            self._send(frame)
            return ping_id

    def send_open(self, stream_id: int) -> None:
        with self._send_lock:
            self._send(self.peer.send_open(stream_id))

    def send_close(self, stream_id: int) -> None:
        with self._send_lock:
            self._send(self.peer.send_close(stream_id))

    def send_data(self, stream_id: int, payload: bytes) -> None:
        with self._send_lock:
            self._send(self.peer.send_data(stream_id, payload))

    def send_command(self, command_id: bytes, command: str, params: bytes) -> None:
        with self._send_lock:
            self._send(self.peer.send_command(command_id, command, params))

    # --- потоки ---

    def _alloc_stream_id(self, start: int, end: int) -> int:
        with self._stream_lock:
            for candidate in range(start, end + 1):
                if candidate not in self._streams:
                    return candidate
        raise RuntimeError("stream ids exhausted")

    def open_stream(self, kind: str = "luci") -> tuple[int, StreamChannel]:
        if kind == "ssh":
            stream_id = self._alloc_stream_id(SSH_STREAM_MIN, SSH_STREAM_MAX)
        elif kind == "luci":
            stream_id = self._alloc_stream_id(LUCI_STREAM_MIN, LUCI_STREAM_MAX)
        elif kind == "ssclash":
            stream_id = self._alloc_stream_id(SSCLASH_STREAM_MIN, SSCLASH_STREAM_MAX)
        elif kind == "tachyon":
            # Один выделенный stream_id на сессию — второй одновременный
            # Tachyon-поток отклоняется (см. docs/OWRT-VEIL-PROTOCOL.md §11).
            stream_id = TACHYON_STREAM
        else:
            raise ValueError("unknown stream kind")
        with self._stream_lock:
            if stream_id in self._streams:
                raise RuntimeError("stream already open")
            channel = StreamChannel(stream_id)
            self._streams[stream_id] = channel
        self.send_open(stream_id)
        return stream_id, channel

    def close_stream(self, stream_id: int) -> None:
        with self._stream_lock:
            channel = self._streams.pop(stream_id, None)
        if channel is not None:
            channel.closed.set()
            channel.incoming.put(_CLOSE_SENTINEL)

    # --- цикл чтения ---

    def run(self) -> None:
        self.sock.settimeout(self.gateway.config.ping_interval)
        while self._alive.is_set():
            try:
                frame_bytes = read_frame(self.sock)
            except socket.timeout:
                self._check_liveness()
                continue
            except (ConnectionError, OSError) as exc:
                log_event("info", "session_read_end", device_id=_fp(self.device_id), reason=type(exc).__name__)
                break
            self.last_recv = time.monotonic()
            self.last_heartbeat_at = time.time()
            try:
                events = self.peer.feed(frame_bytes)
            except ReplayError:
                log_event("warn", "session_replay_rejected", device_id=_fp(self.device_id))
                break
            except Exception as exc:  # повреждённый кадр / неверный тег
                log_event("warn", "session_frame_rejected", device_id=_fp(self.device_id), reason=type(exc).__name__)
                break
            try:
                self._dispatch(events)
            except Exception as exc:
                log_event("warn", "session_dispatch_error", device_id=_fp(self.device_id), reason=type(exc).__name__)
                break
            self._check_liveness()
        self.shutdown()

    def _check_liveness(self) -> None:
        now = time.monotonic()
        if self.pending_ping_id is not None:
            if now - self.ping_sent_at >= self.gateway.config.ping_timeout:
                log_event("warn", "session_ping_timeout", device_id=_fp(self.device_id))
                self._alive.clear()
            return
        if now - self.last_recv >= self.gateway.config.ping_interval:
            self.ping_sent_at = now
            self.pending_ping_id = self.send_ping()
            log_event("debug", "session_ping_sent", device_id=_fp(self.device_id))

    def _dispatch(self, events: list) -> None:
        for event in events:
            kind = event[0]
            if kind == "data":
                channel = self._streams.get(event[1])
                if channel is not None:
                    channel.incoming.put(event[2])
            elif kind == "ping":
                self.send_pong(event[1])
            elif kind == "pong":
                self.pending_ping_id = None
            elif kind == "open_ack":
                channel = self._streams.get(event[1])
                if channel is not None:
                    channel.ready.set()
            elif kind == "open":
                log_event("warn", "session_unexpected_open", device_id=_fp(self.device_id), stream_id=event[1])
            elif kind == "close":
                self.close_stream(event[1])
            elif kind == "command_result":
                self.gateway.on_command_result(self, event[1], event[2], event[3])
            elif kind == "command":
                log_event("warn", "session_unexpected_command", device_id=_fp(self.device_id))
            else:
                log_event("debug", "session_unknown_frame", device_id=_fp(self.device_id), type=event[1])

    def shutdown(self) -> None:
        self._alive.clear()
        with self._stream_lock:
            channels = list(self._streams.values())
            self._streams.clear()
        for channel in channels:
            channel.closed.set()
            channel.incoming.put(_CLOSE_SENTINEL)
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Gateway
# ---------------------------------------------------------------------------


class Gateway:
    def __init__(self, config: Config):
        self.config = config
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        self.registry = Registry(config.db_path)
        self.registry._open()
        self.hub_priv, self.hub_pub = self._ensure_keys()
        self.sessions: dict[str, DeviceSession] = {}
        self.ssh_listeners: dict[str, tuple[socket.socket, threading.Thread]] = {}
        self._sessions_lock = threading.Lock()
        self._ssh_lock = threading.Lock()
        self._in_flight: dict[str, str] = {}
        self._inflight_lock = threading.Lock()
        self._allowlist: set[str] | None = None
        self._shutdown = threading.Event()
        self._started_at = time.monotonic()
        self._server: socket.socket | None = None
        self._api_server: ThreadingHTTPServer | None = None
        self._load_allowlist()

    # --- ключи ---

    def _ensure_keys(self) -> tuple[bytes, bytes]:
        key_path = self.config.state_dir / "hub.key"
        pub_path = self.config.state_dir / "hub.pub"
        if key_path.is_file():
            priv = key_path.read_bytes()
            if len(priv) != 32:
                raise RuntimeError(f"hub.key повреждён: {key_path}")
            pub = ed25519_public(priv)
            if not pub_path.is_file():
                pub_path.write_bytes(pub)
                try:
                    os.chmod(pub_path, 0o644)
                except OSError:
                    pass
            return priv, pub
        priv, pub = ed25519_keypair()
        key_path.write_bytes(priv)
        pub_path.write_bytes(pub)
        try:
            os.chmod(key_path, 0o600)
            os.chmod(pub_path, 0o644)
        except OSError:
            pass
        log_event("info", "keys_generated", hub_pub=_fp_bytes(pub))
        return priv, pub

    # --- allowlist ---

    def _load_allowlist(self) -> None:
        path = self.config.allowlist_path
        if not path:
            self._allowlist = None
            return
        allow = Path(path)
        if not allow.is_file():
            self._allowlist = set()
            log_event("warn", "allowlist_missing", path=str(path))
            return
        self._allowlist = {
            line.strip() for line in allow.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }

    def is_allowed(self, device_id: str) -> bool:
        if self._allowlist is not None:
            return device_id in self._allowlist
        return self.config.auto_register

    # --- сессии ---

    def register_session(self, device_id: str, session: DeviceSession) -> None:
        with self._sessions_lock:
            previous = self.sessions.pop(device_id, None)
            self.sessions[device_id] = session
        if previous is not None:
            previous.shutdown()

    def on_session_closed(self, session: DeviceSession) -> None:
        with self._sessions_lock:
            if self.sessions.get(session.device_id) is session:
                self.sessions.pop(session.device_id, None)
                # Сбрасываем состояние ПОД той же блокировкой, что и проверка
                # «текущая ли это сессия»: иначе между проверкой и записью
                # connected:false новая сессия успевает зарегистрироваться, и
                # старая затирала бы её "connected: True" и in-flight команду.
                with self._inflight_lock:
                    self._in_flight.pop(session.device_id, None)
                self.registry.touch_seen(session.device_id, {"connected": False})
                log_event("info", "session_closed", device_id=_fp(session.device_id))
                return
        # Сессия уже заменена новой для того же device_id (reconnect).
        log_event("info", "session_closed_stale", device_id=_fp(session.device_id))

    # --- обработка соединений ---

    def handle_connection(self, sock: socket.socket, addr) -> None:
        try:
            sock.settimeout(self.config.connect_timeout)
            first_two = read_exact(sock, 2)
            if first_two == MAGIC:
                frame = read_frame(sock, first_two)
                self._handle_session(sock, frame)
            else:
                self._handle_registration(sock, first_two)
        except socket.timeout:
            log_event("debug", "connection_timeout")
        except (ConnectionError, OSError) as exc:
            log_event("debug", "connection_closed", reason=type(exc).__name__)
        except ValueError as exc:
            log_event("warn", "connection_rejected", reason=str(exc))
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _handle_registration(self, sock: socket.socket, first_two: bytes) -> None:
        dlen = int.from_bytes(first_two, "big")
        if dlen > MAX_DEVICE_ID:
            raise ValueError("device_id too long")
        # device_id(dlen) + device_pub(32) + nonce(16) + timestamp(8) + signature(64)
        rest = read_exact(sock, dlen + 32 + 16 + 8 + 64)
        request_bytes = first_two + rest
        try:
            request = gateway_verify_registration(request_bytes)
        except ValueError as exc:
            log_event("warn", "registration_signature_rejected", reason=str(exc))
            return
        device_id = request.device_id
        existing = self.registry.get_device(device_id)
        if existing and existing.get("device_pub") and existing["device_pub"] != _hex(request.device_pub):
            log_event("warn", "registration_pub_mismatch", device_id=_fp(device_id))
            return
        allowed = bool(existing["allowed"]) if existing else self.is_allowed(device_id)
        if not allowed:
            log_event("warn", "registration_denied", device_id=_fp(device_id))
            return
        self.registry.upsert_device(device_id, _hex(request.device_pub), allowed=1)
        self.ensure_ssh_listener(device_id)
        grant = gateway_accept_registration(self.hub_priv, request)
        sock.sendall(grant)
        log_event("info", "registration_ok", device_id=_fp(device_id))

    def _handle_session(self, sock: socket.socket, hello_frame: bytes) -> None:
        try:
            frame = decode_frame(hello_frame)
            hello = decode_device_hello(frame.payload)
        except ValueError as exc:
            log_event("warn", "hello_parse_rejected", reason=str(exc))
            return
        device_id = hello.device_id
        try:
            handshake = GatewayHandshake(self.hub_priv, self.registry.get_device_pub)
            session_id, ack_frame, keys = handshake.respond(hello_frame)
        except ValueError as exc:
            log_event("warn", "handshake_rejected", device_id=_fp(device_id), reason=str(exc))
            return
        sock.sendall(ack_frame)
        peer = Peer(Session(keys, "gateway"), "gateway", device_id, session_id)
        session = DeviceSession(self, device_id, session_id, sock, peer)
        self.register_session(device_id, session)
        self.registry.touch_seen(device_id, {"connected": True})
        self.ensure_ssh_listener(device_id)
        log_event("info", "session_established", device_id=_fp(device_id), session_id=session_id)
        session.run()
        self.on_session_closed(session)

    # --- SSH proxy ---

    def ensure_ssh_listener(self, device_id: str) -> None:
        with self._ssh_lock:
            if device_id in self.ssh_listeners:
                return
            port = self.registry.get_ssh_port(device_id)
            if not port:
                port = self.registry.next_ssh_port(self.config.ssh_proxy_base)
                self.registry.set_ssh_port(device_id, port)
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                server.bind((self.config.ssh_proxy_bind, port))
                server.listen(16)
            except OSError as exc:
                server.close()
                # Идемпотентность по device_id (t49/t51): порт уже назначен этому
                # устройству. При EADDRINUSE порт всё ещё занят (например, живой
                # слушатель этого же устройства от предыдущего процесса) — не
                # перебинживаем и НЕ сбрасываем ssh_proxy_port в 0 (сброс давал
                # «Bad port ''» на Hub). Повторный вызов/перезапуск переиспользует
                # назначенный порт, когда старый сокет освободится.
                if exc.errno == errno.EADDRINUSE:
                    log_event("info", "ssh_listener_reuse_existing", device_id=_fp(device_id), port=port)
                else:
                    log_event("warn", "ssh_listener_bind_failed", device_id=_fp(device_id), port=port, reason=str(exc))
                return
            thread = threading.Thread(target=self._ssh_accept_loop, args=(device_id, server), daemon=True, name=f"ssh-{device_id}")
            self.ssh_listeners[device_id] = (server, thread)
            thread.start()
            log_event("info", "ssh_listener_bound", device_id=_fp(device_id), port=port)

    def _ssh_accept_loop(self, device_id: str, server: socket.socket) -> None:
        while not self._shutdown.is_set():
            try:
                client, _ = server.accept()
            except OSError:
                break
            threading.Thread(target=self._ssh_client, args=(device_id, client), daemon=True, name=f"ssh-cli-{device_id}").start()
        try:
            server.close()
        except OSError:
            pass

    def _ssh_client(self, device_id: str, client: socket.socket) -> None:
        try:
            session = self.sessions.get(device_id)
            if session is None or not session._alive.is_set():
                log_event("warn", "ssh_proxy_device_offline", device_id=_fp(device_id))
                return
            stream_id, channel = session.open_stream("ssh")
            if not channel.ready.wait(self.config.stream_timeout):
                log_event("warn", "ssh_proxy_open_timeout", device_id=_fp(device_id))
                session.close_stream(stream_id)
                return

            def upstream() -> None:
                try:
                    while True:
                        data = client.recv(16384)
                        if not data:
                            break
                        session.send_data(stream_id, data)
                except (OSError, ConnectionError):
                    pass
                finally:
                    try:
                        session.send_close(stream_id)
                    except (OSError, ConnectionError):
                        pass

            def downstream() -> None:
                try:
                    while True:
                        item = channel.incoming.get()
                        if item is _CLOSE_SENTINEL:
                            break
                        client.sendall(item)
                except (OSError, ConnectionError):
                    pass
                finally:
                    try:
                        client.close()
                    except OSError:
                        pass

            up = threading.Thread(target=upstream, daemon=True)
            down = threading.Thread(target=downstream, daemon=True)
            up.start()
            down.start()
            up.join()
            down.join()
        finally:
            try:
                client.close()
            except OSError:
                pass

    # --- очередь команд ---

    def enqueue(self, device_id: str, command: str, params: bytes) -> str:
        command_id = self.registry.enqueue(device_id, command, params)
        log_event("info", "command_enqueued", device_id=_fp(device_id), command_id=command_id[:12] + "…")
        self.pump_commands(device_id)
        return command_id

    def pump_commands(self, device_id: str) -> None:
        session = self.sessions.get(device_id)
        if session is None or not session._alive.is_set():
            return
        with self._inflight_lock:
            if device_id in self._in_flight:
                return
        row = self.registry.next_pending(device_id)
        if not row:
            return
        with self._inflight_lock:
            if device_id in self._in_flight:
                return
            self._in_flight[device_id] = row["id"]
        self.registry.mark_delivered(row["id"])
        try:
            params = _from_hex(row["params"]) if row["params"] else b""
            session.send_command(bytes.fromhex(row["id"]), row["command"], params)
            log_event("info", "command_delivered", device_id=_fp(device_id), command_id=row["id"][:12] + "…")
        except (OSError, ConnectionError):
            with self._inflight_lock:
                self._in_flight.pop(device_id, None)
            self.registry.mark_unconfirmed(row["id"])

    def on_command_result(self, session: DeviceSession, command_id: bytes, status: int, result: bytes) -> None:
        cid = command_id.hex()
        text = result.decode("utf-8", "replace")
        with self._inflight_lock:
            in_flight = self._in_flight.get(session.device_id)
            if in_flight == cid:
                self._in_flight.pop(session.device_id, None)
        self.registry.mark_result(cid, status, text)
        log_event("info", "command_result", device_id=_fp(session.device_id), command_id=cid[:12] + "…", status=status)
        self.pump_commands(session.device_id)

    def _command_watchdog(self) -> None:
        while not self._shutdown.wait(5.0):
            now = _now_ts()
            for row in self.registry.list_commands(limit=1000):
                if row["status"] != "delivered":
                    continue
                if now - int(row["delivered_at"] or 0) >= self.config.command_timeout:
                    self.registry.mark_unconfirmed(row["id"])
                    with self._inflight_lock:
                        if self._in_flight.get(row["device_id"]) == row["id"]:
                            self._in_flight.pop(row["device_id"], None)
                    self.pump_commands(row["device_id"])

    # --- graceful shutdown ---

    def start(self) -> None:
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind((self.config.bind, self.config.port))
        self._server.listen(128)
        log_event("info", "gateway_listening", bind=self.config.bind, port=self.config.port)
        threading.Thread(target=self._command_watchdog, daemon=True, name="command-watchdog").start()
        for device in self.registry.list_devices():
            if device.get("ssh_proxy_port"):
                self.ensure_ssh_listener(device["device_id"])
        while not self._shutdown.is_set():
            try:
                conn, addr = self._server.accept()
            except OSError:
                break
            threading.Thread(target=self.handle_connection, args=(conn, addr), daemon=True).start()

    def shutdown(self) -> None:
        log_event("info", "gateway_shutdown_begin")
        self._shutdown.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
        for device_id, (server, _thread) in list(self.ssh_listeners.items()):
            try:
                server.close()
            except OSError:
                pass
        for session in list(self.sessions.values()):
            session.shutdown()
        if self._api_server is not None:
            try:
                self._api_server.shutdown()
            except Exception:
                pass
        self.registry.close()
        log_event("info", "gateway_shutdown_done")


def submit_command(gateway: "Gateway", device_id: str, command: str, params: bytes) -> tuple[int, dict]:
    """Общий путь постановки команды (единый для API и CLI).

    Проверяет device_id/command и передаёт в ``gateway.enqueue`` — тот самый
    путь, который кладёт команду в очередь и зовёт ``pump_commands`` к живой
    сессии. Возвращает ``(http_status, payload)``; CLI эмулирует тот же запрос
    через ``POST /api/devices/{id}/commands``, поэтому поведение идентично.
    """
    if not device_id:
        return 400, {"ok": False, "error": "device_id required"}
    if len(device_id) > MAX_DEVICE_ID:
        return 400, {"ok": False, "error": "device_id too long"}
    command = (command or "").strip()
    if not command:
        return 400, {"ok": False, "error": "command required"}
    if gateway.registry.get_device(device_id) is None:
        return 404, {"ok": False, "error": "unknown device"}
    command_id = gateway.enqueue(device_id, command, params)
    return 200, {"ok": True, "id": command_id}


# ---------------------------------------------------------------------------
# Операторский HTTP API (health/status + LuCI proxy + команды)
# ---------------------------------------------------------------------------


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _send_bytes(handler: BaseHTTPRequestHandler, status: int, body: bytes, content_type: str) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _decode_chunked(body: bytes) -> bytes:
    """Декодирует тело в кодировке chunked (RFC 7230 §4.1).

    uhttpd отдаёт CGI-ответы LuCI как `Transfer-Encoding: chunked` (без
    Content-Length). Без декодирования в теле остаются размеры чанков
    (например, `9C3`) — именно это ломало LuCI-фронтенд («No related RPC reply»,
    «0»). Функция устойчива к обрезанному телу.
    """
    out = bytearray()
    pos = 0
    n = len(body)
    while pos < n:
        line_end = body.find(b"\r\n", pos)
        if line_end == -1:
            break
        size_line = body[pos:line_end].split(b";", 1)[0].strip()
        try:
            size = int(size_line, 16)
        except ValueError:
            break
        pos = line_end + 2
        if size == 0:
            break
        end = pos + size
        if end > n:
            out += body[pos:]
            break
        out += body[pos:end]
        pos = end
        if body[pos:pos + 2] == b"\r\n":
            pos += 2
    return bytes(out)


class VeilAPIHandler(BaseHTTPRequestHandler):
    server_version = "OWRTVeilGateway/" + VERSION
    protocol_version = "HTTP/1.1"

    @property
    def gateway(self) -> Gateway:
        return self.server.gateway  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # журналируем сами, без дефолтного шума
        return

    def _client_is_loopback(self) -> bool:
        return str(self.client_address[0]) in {"127.0.0.1", "::1"}

    def _admin_ok(self) -> bool:
        if not self.gateway.config.api_token:
            return self._client_is_loopback()
        auth = self.headers.get("Authorization", "")
        expected = "Bearer " + self.gateway.config.api_token
        return auth == expected

    def _read_body(self, cap: int = MAX_HTTP_REQUEST_BODY) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > cap:
            raise ValueError("request body too large")
        return self.rfile.read(length) if length else b""

    def _route(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = parsed.query

        if path == "/health":
            self._handle_health()
            return
        if path == "/status":
            self._handle_status()
            return
        if path == "/api/devices" and method == "GET":
            self._handle_list_devices()
            return
        if path == "/api/enrollment" and method in {"GET", "POST"}:
            self._handle_enrollment(method)
            return
        if path == "/api/register" and method == "POST":
            self._handle_register_api()
            return
        if path.startswith("/api/devices/"):
            self._handle_device_api(method, path, query)
            return
        if path.startswith("/access/"):
            self._handle_luci_proxy(method, path, query)
            return
        if path.startswith("/tachyon/"):
            self._handle_tachyon_proxy(method, path, query)
            return
        if path.startswith("/ssclash/"):
            self._proxy_stream_http(method, path, query, "ssclash", "ssclash_proxy_error")
            return
        if path == "/":
            _send_json(self, 200, {"app": APP_NAME, "version": VERSION, "health": "/health", "status": "/status"})
            return
        _send_json(self, 404, {"ok": False, "error": "not found"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")

    def do_HEAD(self):
        self._route("HEAD")

    def do_PATCH(self):
        self._route("PATCH")

    def _handle_health(self) -> None:
        _send_json(self, 200, {
            "ok": True,
            "app": APP_NAME,
            "version": VERSION,
            "uptime": round(time.monotonic() - self.gateway._started_at, 1),
            "sessions": len(self.gateway.sessions),
            "devices": len(self.gateway.registry.list_devices()),
        })

    def _handle_status(self) -> None:
        devices = []
        sessions = self.gateway.sessions
        for device in self.gateway.registry.list_devices():
            device_id = device["device_id"]
            session = sessions.get(device_id)
            devices.append({
                "device_id": device_id,
                "registered": bool(device["device_pub"]),
                "allowed": bool(device["allowed"]),
                "online": session is not None,
                "last_seen": device["last_seen"],
                "last_heartbeat": int(session.last_heartbeat_at) if session is not None else (device["last_seen"] or 0),
                "ssh_proxy_port": device["ssh_proxy_port"] or None,
                "ssh_proxy_bind": self.gateway.config.ssh_proxy_bind if session else None,
            })
        _send_json(self, 200, {
            "ok": True,
            "hub_pub": _fp_bytes(self.gateway.hub_pub),
            "devices": devices,
        })

    def _handle_list_devices(self) -> None:
        devices = []
        for device in self.gateway.registry.list_devices():
            session = self.gateway.sessions.get(device["device_id"])
            devices.append({
                "device_id": device["device_id"],
                "device_pub": device["device_pub"],
                "allowed": bool(device["allowed"]),
                "online": device["device_id"] in self.gateway.sessions,
                "last_heartbeat": int(session.last_heartbeat_at) if session is not None else (device["last_seen"] or 0),
                "ssh_proxy_port": device["ssh_proxy_port"] or None,
            })
        _send_json(self, 200, {"ok": True, "devices": devices})

    def _handle_enrollment(self, method: str) -> None:
        try:
            body = self._read_body(cap=1024) if method == "POST" else b""
        except ValueError:
            _send_json(self, 400, {"error": "invalid enrollment body"})
            return
        if not self._admin_ok():
            _send_json(self, 401, {"error": "not authorized"})
            return
        if method == "POST":
            try:
                payload = json.loads(body)
                device_id = payload["device_id"]
                device_pub = payload["device_pub"]
                if not isinstance(device_id, str) or not 1 <= len(device_id.encode()) <= MAX_DEVICE_ID:
                    raise ValueError()
                if not isinstance(device_pub, str) or not re.fullmatch(r"[0-9a-f]{64}", device_pub):
                    raise ValueError()
            except (KeyError, ValueError, TypeError):
                _send_json(self, 400, {"error": "invalid device or key"})
                return
            if not self.gateway.registry.enroll_device(device_id, device_pub):
                _send_json(self, 409, {"error": "device already registered or disabled"})
                return
        _send_json(self, 200, {"hub_pub": _hex(self.gateway.hub_pub), "port": self.gateway.config.port})

    def _handle_register_api(self) -> None:
        if not self._admin_ok():
            _send_json(self, 401, {"ok": False, "error": "not authorized"})
            return
        try:
            body = self._read_body()
            data = json.loads(body.decode("utf-8") or "{}")
            device_id = str(data.get("device_id") or "").strip()
            device_pub = str(data.get("device_pub") or "").strip()
            if not device_id or len(device_id) > MAX_DEVICE_ID:
                raise ValueError("invalid device_id")
            pub_hex = ""
            if device_pub:
                pub = _from_hex(device_pub)
                if len(pub) != 32:
                    raise ValueError("device_pub must be 32 bytes hex")
                pub_hex = _hex(pub)
            self.gateway.registry.upsert_device(device_id, pub_hex, allowed=1)
            self.gateway.ensure_ssh_listener(device_id)
            _send_json(self, 200, {"ok": True, "device_id": device_id, "device_pub": pub_hex})
        except (ValueError, json.JSONDecodeError) as exc:
            _send_json(self, 400, {"ok": False, "error": str(exc)})

    def _handle_device_api(self, method: str, path: str, query: str) -> None:
        parts = path.split("/")
        # /api/devices/{device_id}[/commands]
        if len(parts) < 4 or not parts[3]:
            _send_json(self, 400, {"ok": False, "error": "device_id required"})
            return
        device_id = urllib.parse.unquote(parts[3])
        if len(parts) == 4 and method == "GET":
            device = self.gateway.registry.get_device(device_id)
            if not device:
                _send_json(self, 404, {"ok": False, "error": "unknown device"})
                return
            session = self.gateway.sessions.get(device_id)
            _send_json(self, 200, {
                "ok": True,
                "device_id": device_id,
                "device_pub": device["device_pub"],
                "online": session is not None,
                "last_heartbeat": int(session.last_heartbeat_at) if session is not None else (device["last_seen"] or 0),
                "ssh_proxy_port": device["ssh_proxy_port"] or None,
            })
            return
        if len(parts) == 5 and parts[4] == "commands" and method == "GET":
            rows = self.gateway.registry.list_commands(device_id)
            _send_json(self, 200, {"ok": True, "commands": rows})
            return
        if len(parts) == 5 and parts[4] == "commands" and method == "POST":
            if not self._admin_ok():
                _send_json(self, 401, {"ok": False, "error": "not authorized"})
                return
            try:
                data = json.loads(self._read_body().decode("utf-8") or "{}")
                command = str(data.get("command") or "")
                params = b""
                if data.get("params_b64"):
                    params = base64.b64decode(data["params_b64"])
                elif data.get("params"):
                    params = str(data["params"]).encode("utf-8")
            except (json.JSONDecodeError, binascii.Error) as exc:
                _send_json(self, 400, {"ok": False, "error": str(exc)})
                return
            status, payload = submit_command(self.gateway, device_id, command, params)
            _send_json(self, status, payload)
            return
        _send_json(self, 404, {"ok": False, "error": "not found"})

    # --- LuCI / Tachyon HTTP proxy ---

    def _handle_luci_proxy(self, method: str, path: str, query: str) -> None:
        self._proxy_stream_http(method, path, query, "luci", "luci_proxy_error")

    def _handle_tachyon_proxy(self, method: str, path: str, query: str) -> None:
        self._proxy_stream_http(method, path, query, "tachyon", "tachyon_proxy_error")

    def _proxy_stream_http(self, method: str, path: str, query: str, stream_kind: str, error_event: str) -> None:
        parts = path.split("/", 3)
        # /{access|tachyon}/{device_id}/{rest...}
        if len(parts) < 3 or not parts[2]:
            _send_json(self, 400, {"ok": False, "error": "device_id required"})
            return
        device_id = urllib.parse.unquote(parts[2])
        rest = "/" + parts[3] if len(parts) == 4 else "/"
        session = self.gateway.sessions.get(device_id)
        if session is None:
            _send_json(self, 502, {"ok": False, "error": "device offline"})
            return
        try:
            request_body = self._read_body()
            request = self._build_http_request(method, rest, query, request_body)
            # shortcut: one Tachyon stream per legacy agent, upgrade when agents support separate stream IDs.
            with session.tachyon_http_lock if stream_kind == "tachyon" else nullcontext():
                stream_id, channel = session.open_stream(stream_kind)
                if not channel.ready.wait(self.gateway.config.stream_timeout):
                    session.close_stream(stream_id)
                    _send_json(self, 504, {"ok": False, "error": "stream open timeout"})
                    return
                for offset in range(0, len(request), DATA_CHUNK):
                    session.send_data(stream_id, request[offset:offset + DATA_CHUNK])
                response_body = self._read_stream_until_close(channel)
            status, reason, headers, body = self._parse_http_response(response_body)
            self._send_proxied_response(status, body, headers)
        except (ValueError, OSError, RuntimeError) as exc:
            log_event("warn", error_event, device_id=_fp(device_id), reason=str(exc))
            _send_json(self, 502, {"ok": False, "error": str(exc)})

    def _build_http_request(self, method: str, path: str, query: str, body: bytes) -> bytes:
        target = path if not query else f"{path}?{query}"
        hop_by_hop = {"connection", "keep-alive", "transfer-encoding", "upgrade", "proxy-connection", "te"}
        lines = [f"{method} {target} HTTP/1.1"]
        copied = set()
        for key, value in self.headers.items():
            low = key.lower()
            if low in hop_by_hop:
                continue
            if low == "content-length":
                continue
            if low == "host" and self.headers.get("Host"):
                lines.append(f"Host: {self.headers.get('Host')}")
                copied.add("host")
                continue
            lines.append(f"{key}: {value}")
            copied.add(low)
        if "host" not in copied:
            lines.append("Host: 127.0.0.1")
        lines.append("Connection: close")
        lines.append(f"Content-Length: {len(body)}")
        head = "\r\n".join(lines) + "\r\n\r\n"
        return head.encode("utf-8") + body

    def _read_stream_until_close(self, channel: StreamChannel) -> bytes:
        buf = bytearray()
        while len(buf) < MAX_HTTP_RESPONSE_BODY:
            try:
                item = channel.incoming.get(timeout=self.gateway.config.stream_timeout)
            except Empty:
                break
            if item is _CLOSE_SENTINEL:
                break
            buf += item
        return bytes(buf)

    @staticmethod
    def _parse_http_response(raw: bytes) -> tuple[int, str, list[tuple[str, str]], bytes]:
        head, sep, body = raw.partition(b"\r\n\r\n")
        if not sep:
            return 502, "Bad Gateway", [], raw
        lines = head.split(b"\r\n")
        status_line = lines[0].decode("latin-1", "replace").split(" ", 2)
        try:
            status = int(status_line[1])
        except (IndexError, ValueError):
            status = 502
        reason = status_line[2] if len(status_line) > 2 else ""
        # Сохраняем заголовки в исходном виде и порядке (важно для нескольких
        # Set-Cookie) — их потом пересылает _send_proxied_response.
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if b":" in line:
                k, _, v = line.decode("latin-1", "replace").partition(":")
                headers.append((k.strip(), v.strip()))
        transfer_encoding = "".join(v for k, v in headers if k.lower() == "transfer-encoding").lower()
        if "chunked" in transfer_encoding:
            body = _decode_chunked(body)
            headers = [(k, v) for k, v in headers if k.lower() != "transfer-encoding"]
        return status, reason, headers, body

    _RESPONSE_HOP_BY_HOP = {
        "connection", "keep-alive", "transfer-encoding", "upgrade", "te",
        "proxy-authenticate", "proxy-authorization", "trailers", "proxy-connection",
    }

    def _send_proxied_response(self, status: int, body: bytes, headers: list[tuple[str, str]]) -> None:
        """Отправляет ответ оператору, сохраняя Set-Cookie/Location и прочие
        заголовки LuCI (кроме hop-by-hop); Content-Length пересчитывается."""
        self.send_response(status)
        has_content_type = False
        for name, value in headers:
            low = name.lower()
            if low in self._RESPONSE_HOP_BY_HOP or low == "content-length":
                continue
            if low == "content-type":
                has_content_type = True
            self.send_header(name, value)
        if not has_content_type:
            self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class VeilHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, gateway: Gateway):
        super().__init__(addr, handler)
        self.gateway = gateway


# ---------------------------------------------------------------------------
# backup / rollback
# ---------------------------------------------------------------------------


def safe_tar_member_name(name: str) -> bool:
    value = str(name or "").replace("\\", "/")
    if not value or value.startswith("/") or ":" in value:
        return False
    parts = value.split("/")
    return all(part and part not in {".", ".."} for part in parts)


def cmd_backup(config: Config, out_path: str) -> dict:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    out = Path(out_path) if out_path else config.state_dir / (
        "owrt-veil-backup-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S") + ".tar.gz"
    )
    out = out.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    # Копируем SQLite через backup API, чтобы архив был консистентным.
    tmp_db = out.parent / (out.stem + ".veil.db")
    try:
        src = sqlite3.connect(str(config.db_path))
        dst = sqlite3.connect(str(tmp_db))
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        db_bytes = tmp_db.read_bytes()
    finally:
        try:
            tmp_db.unlink()
        except OSError:
            pass

    files: list[str] = []
    with tempfile.TemporaryDirectory(prefix="owrt-veil-backup-") as tmp_name:
        tmp = Path(tmp_name)
        state = tmp / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "veil.db").write_bytes(db_bytes)
        files.append("state/veil.db")
        for name in ("hub.pub", "hub.key", "allowlist.txt"):
            src_file = config.state_dir / name
            if src_file.is_file():
                (state / name).write_bytes(src_file.read_bytes())
                files.append(f"state/{name}")
        env_path = Path("/etc/owrt-veil/gateway.env")
        if env_path.is_file():
            (tmp / "gateway.env").write_bytes(env_path.read_bytes())
            files.append("gateway.env")
        manifest = {
            "app": APP_NAME,
            "version": VERSION,
            "created_at": _iso(),
            "hostname": socket.gethostname(),
            "state_dir": str(config.state_dir),
            "db_path": str(config.db_path),
            "files": files,
            "note": "hub.key является секретом; хранить архив защищённо",
        }
        (tmp / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_archive = tmp / "archive.tar.gz"
        with tarfile.open(tmp_archive, "w:gz") as tar:
            tar.add(tmp / "manifest.json", arcname="manifest.json")
            tar.add(tmp / "gateway.env", arcname="gateway.env") if (tmp / "gateway.env").exists() else None
            for item in state.iterdir():
                if item.is_file():
                    tar.add(item, arcname=f"state/{item.name}")
        out.write_bytes(tmp_archive.read_bytes())
        try:
            os.chmod(out, 0o600)
        except OSError:
            pass
    return {"path": str(out), "files": files}


def cmd_rollback(config: Config, archive_path: str) -> dict:
    archive = Path(archive_path)
    if not archive.is_file():
        raise ValueError(f"archive not found: {archive}")
    restored: list[str] = []
    with tempfile.TemporaryDirectory(prefix="owrt-veil-rollback-") as tmp_name:
        tmp = Path(tmp_name)
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                if not safe_tar_member_name(member.name):
                    raise ValueError(f"unsafe archive member: {member.name}")
                if not (member.isfile() or member.isdir()):
                    raise ValueError(f"unsupported archive member: {member.name}")
            tar.extractall(tmp)
        manifest = json.loads((tmp / "manifest.json").read_text(encoding="utf-8"))
        state_src = tmp / "state"
        if not (state_src / "veil.db").exists():
            raise ValueError("archive has no state/veil.db")
        config.state_dir.mkdir(parents=True, exist_ok=True)
        # Перед заменой сохраняем текущие файлы.
        stamp = _now_ts()
        for name in ("veil.db", "hub.pub", "hub.key", "allowlist.txt"):
            src_file = state_src / name
            if not src_file.exists():
                continue
            target = config.state_dir / name
            if target.exists():
                before = target.with_name(f"{name}.before-rollback-{stamp}")
                before.write_bytes(target.read_bytes())
                try:
                    os.chmod(before, 0o600)
                except OSError:
                    pass
            target.write_bytes(src_file.read_bytes())
            if name in {"hub.key", "veil.db"}:
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
            restored.append(str(target))
        if (tmp / "gateway.env").exists():
            env_target = Path("/etc/owrt-veil/gateway.env")
            if env_target.exists():
                env_target.with_name(f"gateway.env.before-rollback-{stamp}").write_bytes(env_target.read_bytes())
            env_target.parent.mkdir(parents=True, exist_ok=True)
            env_target.write_bytes((tmp / "gateway.env").read_bytes())
            restored.append(str(env_target))
    return {"restored": restored, "manifest": manifest}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_serve(config: Config) -> None:
    gateway = Gateway(config)
    api_server = VeilHTTPServer((config.api_bind, config.api_port), VeilAPIHandler, gateway)
    gateway._api_server = api_server

    def _stop(signum, _frame):
        log_event("info", "signal_received", signal=signum)
        gateway.shutdown()

    def _reload(signum, _frame):
        log_event("info", "signal_reload")
        gateway._load_allowlist()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _reload)

    threading.Thread(target=api_server.serve_forever, daemon=True, name="api").start()
    log_event("info", "gateway_api_listening", bind=config.api_bind, port=config.api_port)
    try:
        gateway.start()
    finally:
        gateway.shutdown()


def _parse_params(args) -> bytes:
    if getattr(args, "params_b64", None):
        return base64.b64decode(args.params_b64)
    if getattr(args, "params_file", None):
        return Path(args.params_file).read_bytes()
    return str(getattr(args, "params", "") or "").encode("utf-8")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=APP_NAME)
    p.add_argument("--env-file", default="", help="path to KEY=VALUE env file")
    p.add_argument("--state-dir", default=os.environ.get("OWRT_VEIL_STATE_DIR", DEFAULT_STATE_DIR))
    sub = p.add_subparsers(dest="cmd")

    serve = sub.add_parser("serve", help="run gateway service")
    serve.set_defaults(func=lambda cfg, args: cmd_serve(cfg))

    keygen = sub.add_parser("keygen", help="generate hub keys (idempotent)")
    keygen.set_defaults(func=lambda cfg, args: _cmd_keygen(cfg))

    allow = sub.add_parser("allow", help="allow device_id to self-register")
    allow.add_argument("--device-id", required=True)
    allow.set_defaults(func=lambda cfg, args: _cmd_allow(cfg, args))

    reg = sub.add_parser("register", help="pre-register device with its Ed25519 public key")
    reg.add_argument("--device-id", required=True)
    reg.add_argument("--device-pub", default="", help="32-byte Ed25519 public key (hex)")
    reg.set_defaults(func=lambda cfg, args: _cmd_register(cfg, args))

    ls = sub.add_parser("list", help="list devices")
    ls.set_defaults(func=lambda cfg, args: _cmd_list(cfg))

    enq = sub.add_parser("enqueue", help="enqueue a command for a device")
    enq.add_argument("--device-id", required=True)
    enq.add_argument("--command", required=True)
    enq.add_argument("--params", default="")
    enq.add_argument("--params-b64", default="")
    enq.add_argument("--params-file", default="")
    enq.set_defaults(func=lambda cfg, args: _cmd_enqueue(cfg, args))

    cmds = sub.add_parser("commands", help="list command queue")
    cmds.add_argument("--device-id", default="")
    cmds.set_defaults(func=lambda cfg, args: _cmd_commands(cfg, args))

    backup = sub.add_parser("backup", help="create configuration backup")
    backup.add_argument("--out", default="", help="output .tar.gz path")
    backup.set_defaults(func=lambda cfg, args: _cmd_backup(cfg, args))

    rollback = sub.add_parser("rollback", help="restore configuration backup")
    rollback.add_argument("--file", required=True, help="backup .tar.gz path")
    rollback.set_defaults(func=lambda cfg, args: _cmd_rollback(cfg, args))

    return p


def _make_config(args) -> Config:
    if getattr(args, "state_dir", ""):
        os.environ["OWRT_VEIL_STATE_DIR"] = args.state_dir
    return Config.from_env()


def _cmd_keygen(config: Config) -> None:
    gateway = Gateway(config)
    print(json.dumps({"hub_pub": _hex(gateway.hub_pub), "hub_pub_fp": _fp_bytes(gateway.hub_pub)}))
    gateway.registry.close()


def _cmd_allow(config: Config, args) -> None:
    gateway = Gateway(config)
    gateway.registry.upsert_device(args.device_id, "", allowed=1)
    gateway.ensure_ssh_listener(args.device_id)
    print(json.dumps({"ok": True, "device_id": args.device_id, "allowed": True}))
    gateway.registry.close()


def _cmd_register(config: Config, args) -> None:
    gateway = Gateway(config)
    pub_hex = ""
    if args.device_pub:
        pub = _from_hex(args.device_pub)
        if len(pub) != 32:
            raise SystemExit("device-pub must be 32 bytes hex")
        pub_hex = _hex(pub)
    gateway.registry.upsert_device(args.device_id, pub_hex, allowed=1)
    gateway.ensure_ssh_listener(args.device_id)
    print(json.dumps({"ok": True, "device_id": args.device_id, "device_pub": pub_hex}))
    gateway.registry.close()


def _cmd_list(config: Config) -> None:
    gateway = Gateway(config)
    devices = []
    for device in gateway.registry.list_devices():
        devices.append({
            "device_id": device["device_id"],
            "device_pub": device["device_pub"],
            "allowed": bool(device["allowed"]),
            "ssh_proxy_port": device["ssh_proxy_port"] or None,
            "last_seen": device["last_seen"],
        })
    print(json.dumps({"devices": devices}, ensure_ascii=False, indent=2))
    gateway.registry.close()


def _api_request(config: Config, method: str, path: str, payload: dict | None = None) -> dict:
    """Запрос к работающему демону (loopback API) без создания второго Gateway.

    Сессии живут в процессе демона, поэтому CLI обязан пройти через HTTP API:
    это и есть общий путь к живой сессии (pump_commands внутри демона).
    """
    url = f"http://{config.api_bind}:{config.api_port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if config.api_token:
        req.add_header("Authorization", "Bearer " + config.api_token)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            body = resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read()
    except urllib.error.URLError as exc:
        raise SystemExit(f"gateway API unavailable at {config.api_bind}:{config.api_port}: {exc.reason}")
    try:
        parsed = json.loads(body.decode("utf-8")) if body else {}
    except json.JSONDecodeError:
        parsed = {"error": body.decode("utf-8", "replace")}
    return {"status": status, "body": parsed}


def api_submit_command(config: Config, device_id: str, command: str, params: bytes) -> dict:
    """Эмулирует ``POST /api/devices/{id}/commands`` (общий с API путь постановки)."""
    payload = {"command": command}
    if params:
        payload["params_b64"] = base64.b64encode(params).decode("ascii")
    path = "/api/devices/" + urllib.parse.quote(device_id, safe="") + "/commands"
    return _api_request(config, "POST", path, payload)


def _cmd_enqueue(config: Config, args) -> None:
    result = api_submit_command(config, args.device_id, args.command, _parse_params(args))
    body = result["body"]
    if result["status"] >= 400:
        print(json.dumps({"ok": False, "status": result["status"], "error": body.get("error", "request failed")}))
        raise SystemExit(1)
    print(json.dumps({"ok": True, "id": body.get("id")}))


def _cmd_commands(config: Config, args) -> None:
    gateway = Gateway(config)
    rows = gateway.registry.list_commands(args.device_id or None)
    print(json.dumps({"commands": rows}, ensure_ascii=False, indent=2))
    gateway.registry.close()


def _cmd_backup(config: Config, args) -> None:
    print(json.dumps(cmd_backup(config, args.out), ensure_ascii=False, indent=2))


def _cmd_rollback(config: Config, args) -> None:
    print(json.dumps(cmd_rollback(config, args.file), ensure_ascii=False, indent=2))


def main() -> None:
    args = parser().parse_args()
    if args.env_file:
        load_env_file(Path(args.env_file))
    if not getattr(args, "cmd", None):
        parser().print_help()
        raise SystemExit(1)
    config = _make_config(args)
    args.func(config, args)


if __name__ == "__main__":
    main()
