"""OWRT Veil — защищённый канал сессии.

Поверх SessionKeys реализует:
- шифрование/расшифровку кадров AEAD (ChaCha20-Poly1305) с заголовком в AAD;
- счётчик пакетов и replay-защиту (скользящее окно);
- детерминированный nonce от seq (направление + счётчик);
- multiplexing потоков (stream_id) поверх Peer;
- ping/pong и бинарные команды (COMMAND/COMMAND_RESULT) с идемпотентностью.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from .crypto import TAG_LEN, SessionKeys, aead_decrypt, aead_encrypt
from .frames import (
    CLOSE,
    COMMAND,
    COMMAND_RESULT,
    CONTROL_STREAM,
    DATA,
    OPEN,
    OPEN_ACK,
    PING,
    PONG,
    UNENCRYPTED_TYPES,
    Frame,
    decode_frame,
    encode_frame,
    encode_header,
    frame_aad,
)


class ReplayError(ValueError):
    """Повторный или слишком старый пакет."""


class StreamClosed(Exception):
    """Поток закрыт."""


def make_nonce(base_nonce: bytes, seq: int) -> bytes:
    """Детерминированный 12-байтный nonce: base_nonce XOR (0^4 || seq_be64)."""
    if len(base_nonce) != 12:
        raise ValueError("base nonce must be 12 bytes")
    seq_bytes = seq.to_bytes(8, "big")
    pad = b"\x00" * 4 + seq_bytes
    return bytes(a ^ b for a, b in zip(base_nonce, pad))


class AntiReplay:
    """Скользящее окно против повторов (аналог IPsec)."""

    def __init__(self, window_size: int = 64):
        self.window_size = max(1, int(window_size))
        self.highest = 0
        self.bitmap = 0

    def check_and_advance(self, seq: int) -> bool:
        if seq <= 0:
            return False  # seq 0 зарезервирован для HELLO/HELLO_ACK
        if seq > self.highest:
            shift = seq - self.highest
            if shift >= self.window_size:
                self.bitmap = 1
            else:
                self.bitmap = (self.bitmap << shift) | 1
            self.highest = seq
            return True
        diff = self.highest - seq
        if diff >= self.window_size:
            return False  # слишком старый
        bit = 1 << diff
        if self.bitmap & bit:
            return False  # повтор
        self.bitmap |= bit
        return True


class Session:
    """Безопасный канал одной сессии: seal/open кадров с AEAD + replay."""

    def __init__(self, keys: SessionKeys, role: str, replay_window: int = 64):
        if role not in ("device", "gateway"):
            raise ValueError("role must be 'device' or 'gateway'")
        self.role = role
        self.keys = keys
        if role == "device":
            self._send_key = keys.key_d2g
            self._recv_key = keys.key_g2d
            self._send_nonce_base = keys.nonce_d2g
            self._recv_nonce_base = keys.nonce_g2d
        else:
            self._send_key = keys.key_g2d
            self._recv_key = keys.key_d2g
            self._send_nonce_base = keys.nonce_g2d
            self._recv_nonce_base = keys.nonce_d2g
        self._send_seq = 0
        self._recv_replay = AntiReplay(replay_window)

    def next_seq(self) -> int:
        self._send_seq += 1
        return self._send_seq

    def seal(self, ftype: int, stream_id: int, payload: bytes) -> bytes:
        """Шифрует и упаковывает кадр (ftype != HELLO/HELLO_ACK)."""
        if ftype in UNENCRYPTED_TYPES:
            raise ValueError("unencrypted frame cannot be sealed")
        seq = self.next_seq()
        nonce = make_nonce(self._send_nonce_base, seq)
        header = encode_header(ftype, stream_id, seq, len(payload) + TAG_LEN)
        ciphertext = aead_encrypt(self._send_key, nonce, payload, aad=header)
        return header + nonce + ciphertext

    def open(self, frame_bytes: bytes) -> Frame:
        """Расшифровывает кадр с replay-проверкой; возвращает Frame с plaintext."""
        frame = decode_frame(frame_bytes)
        if frame.type in UNENCRYPTED_TYPES:
            raise ValueError("unencrypted frame passed to open()")
        if not self._recv_replay.check_and_advance(frame.seq):
            raise ReplayError(f"replay or stale packet seq={frame.seq}")
        nonce = make_nonce(self._recv_nonce_base, frame.seq)
        plaintext = aead_decrypt(self._recv_key, nonce, frame.payload, aad=frame_aad(frame_bytes))
        frame.payload = plaintext
        return frame


# ---------------------------------------------------------------------------
# Кодирование полезных нагрузок управления
# ---------------------------------------------------------------------------


def _u8(value: int) -> bytes:
    return value.to_bytes(1, "big")


def _u32(value: int) -> bytes:
    return value.to_bytes(4, "big")


def _blob(value: bytes) -> bytes:
    if len(value) > 0xFFFF:
        raise ValueError("blob too large")
    return len(value).to_bytes(2, "big") + value


def _read_blob(data: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 2 > len(data):
        raise ValueError("truncated blob")
    length = int.from_bytes(data[offset : offset + 2], "big")
    offset += 2
    if offset + length > len(data):
        raise ValueError("truncated blob body")
    return data[offset : offset + length], offset + length


@dataclass
class Command:
    command_id: bytes
    command: str
    params: bytes


def encode_command(command_id: bytes, command: str, params: bytes = b"") -> bytes:
    if len(command_id) != 16:
        raise ValueError("command_id must be 16 bytes")
    return command_id + _blob(command.encode("utf-8")) + _blob(params)


def decode_command(data: bytes) -> Command:
    if len(data) < 16:
        raise ValueError("short command")
    command_id = data[:16]
    command_bytes, offset = _read_blob(data, 16)
    params, offset = _read_blob(data, offset)
    if offset != len(data):
        raise ValueError("trailing bytes in command")
    return Command(command_id=command_id, command=command_bytes.decode("utf-8"), params=params)


@dataclass
class CommandResult:
    command_id: bytes
    status: int  # 0 = ok, 1 = error
    result: bytes


def encode_command_result(command_id: bytes, status: int, result: bytes = b"") -> bytes:
    if len(command_id) != 16:
        raise ValueError("command_id must be 16 bytes")
    if status not in (0, 1):
        raise ValueError("status must be 0 or 1")
    return command_id + _u8(status) + _blob(result)


def decode_command_result(data: bytes) -> CommandResult:
    if len(data) < 17:
        raise ValueError("short command result")
    command_id = data[:16]
    status = data[16]
    result, offset = _read_blob(data, 17)
    if offset != len(data):
        raise ValueError("trailing bytes in command result")
    return CommandResult(command_id=command_id, status=status, result=result)


# ---------------------------------------------------------------------------
# Peer — ролевой слой: multiplexing, ping/pong, команды
# ---------------------------------------------------------------------------


class Peer:
    """Надстройка над Session: потоки, ping/pong, команды с идемпотентностью."""

    def __init__(self, session: Session, role: str, device_id: str = "", session_id: bytes = b""):
        self.session = session
        self.role = role
        self.device_id = device_id
        self.session_id = session_id
        self.open_streams: set[int] = set()
        self._ping_seq = 0
        self._executed_commands: dict[bytes, bytes] = {}
        # stream_id -> callable(payload) | None
        self.stream_handlers: dict[int, object] = {}

    # --- отправка ---

    def seal(self, ftype: int, stream_id: int, payload: bytes) -> bytes:
        return self.session.seal(ftype, stream_id, payload)

    def send_open(self, stream_id: int) -> bytes:
        self.open_streams.add(stream_id)
        return self.seal(OPEN, stream_id, b"")

    def send_open_ack(self, stream_id: int) -> bytes:
        self.open_streams.add(stream_id)
        return self.seal(OPEN_ACK, stream_id, b"")

    def send_close(self, stream_id: int) -> bytes:
        self.open_streams.discard(stream_id)
        return self.seal(CLOSE, stream_id, b"")

    def send_data(self, stream_id: int, payload: bytes) -> bytes:
        if stream_id == CONTROL_STREAM:
            raise ValueError("data must use a non-zero stream id")
        return self.seal(DATA, stream_id, payload)

    def send_ping(self, ping_id: int | None = None) -> tuple[int, bytes]:
        if ping_id is None:
            self._ping_seq += 1
            ping_id = self._ping_seq
        return ping_id, self.seal(PING, CONTROL_STREAM, _u32(ping_id))

    def send_pong(self, ping_id: int) -> bytes:
        return self.seal(PONG, CONTROL_STREAM, _u32(ping_id))

    def send_command(self, command_id: bytes, command: str, params: bytes = b"") -> bytes:
        return self.seal(COMMAND, CONTROL_STREAM, encode_command(command_id, command, params))

    def send_command_result(self, command_id: bytes, status: int, result: bytes = b"") -> bytes:
        return self.seal(COMMAND_RESULT, CONTROL_STREAM, encode_command_result(command_id, status, result))

    # --- приём ---

    def feed(self, frame_bytes: bytes):
        """Расшифровывает кадр и возвращает список событий (тип, ...)."""
        frame = self.session.open(frame_bytes)
        events = []
        if frame.type == DATA:
            handler = self.stream_handlers.get(frame.stream_id)
            if handler is not None:
                handler(frame.payload)  # type: ignore[operator]
            events.append(("data", frame.stream_id, frame.payload))
        elif frame.type == PING:
            events.append(("ping", int.from_bytes(frame.payload, "big")))
        elif frame.type == PONG:
            events.append(("pong", int.from_bytes(frame.payload, "big")))
        elif frame.type == OPEN:
            self.open_streams.add(frame.stream_id)
            events.append(("open", frame.stream_id))
        elif frame.type == OPEN_ACK:
            self.open_streams.add(frame.stream_id)
            events.append(("open_ack", frame.stream_id))
        elif frame.type == CLOSE:
            self.open_streams.discard(frame.stream_id)
            events.append(("close", frame.stream_id))
        elif frame.type == COMMAND:
            command = decode_command(frame.payload)
            events.append(("command", command.command_id, command.command, command.params))
        elif frame.type == COMMAND_RESULT:
            result = decode_command_result(frame.payload)
            events.append(("command_result", result.command_id, result.status, result.result))
        else:
            events.append(("unknown", frame.type, frame.payload))
        return events

    def execute_command(self, command_id: bytes, handler):
        """Выполняет команду один раз (идемпотентность) и возвращает статус/результат."""
        if command_id in self._executed_commands:
            return 1, self._executed_commands[command_id]  # дубликат
        status, result = handler(command_id)
        self._executed_commands[command_id] = result
        return status, result
