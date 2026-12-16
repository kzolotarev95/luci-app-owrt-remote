"""OWRT Veil — бинарный кадровый формат.

Формат кадра (все целые числа little-endian):

    offset  size  поле
    0       2     magic     = b"VE" (0x56 0x45)
    2       1     version   = 0x01
    3       1     type      (см. константы ниже)
    4       2     stream_id (uint16; 0 = управляющий канал)
    6       8     seq       (uint64; счётчик пакетов направления)
    14      2     length    (uint16; длина payload ниже)
    16      12    nonce     (AEAD nonce)
    28      len   payload   (для HELLO/HELLO_ACK — открытый подписанный текст,
                            для остальных — ciphertext||tag)

Первые 16 байт (magic..length) — это AAD при AEAD-шифровании: подмена
type/stream_id/seq/length обнаруживается проверкой тега.

Максимальный размер payload — 65535 байт. Для DATA-потоков приложение режет
полезную нагрузку на кадры.
"""
from __future__ import annotations

from dataclasses import dataclass

MAGIC = b"VE"
VERSION = 1

PREFIX_LEN = 16      # magic..length — AAD
NONCE_LEN = 12
HEADER_LEN = PREFIX_LEN + NONCE_LEN  # 28
MAX_PAYLOAD = 65535

# Типы кадров.
HELLO = 0x01          # незашифрованное приветствие устройства (подпись Ed25519)
HELLO_ACK = 0x02      # незашифрованный ответ шлюза (подпись Ed25519)
OPEN = 0x03           # запрос открытия потока
OPEN_ACK = 0x04       # подтверждение открытия потока
DATA = 0x05           # данные потока
PING = 0x06           # keepalive-запрос
PONG = 0x07           # keepalive-ответ
CLOSE = 0x08          # закрытие потока / сессии
COMMAND = 0x09        # бинарная команда (например, restart-xray)
COMMAND_RESULT = 0x0A  # результат команды

_FRAME_TYPE_NAMES = {
    HELLO: "HELLO",
    HELLO_ACK: "HELLO_ACK",
    OPEN: "OPEN",
    OPEN_ACK: "OPEN_ACK",
    DATA: "DATA",
    PING: "PING",
    PONG: "PONG",
    CLOSE: "CLOSE",
    COMMAND: "COMMAND",
    COMMAND_RESULT: "COMMAND_RESULT",
}

# Кадры, которые не шифруются AEAD (идут до установки ключей).
UNENCRYPTED_TYPES = {HELLO, HELLO_ACK}

CONTROL_STREAM = 0
MAX_STREAM_ID = 0xFFFF


def frame_type_name(ftype: int) -> str:
    return _FRAME_TYPE_NAMES.get(ftype, f"UNKNOWN({ftype})")


@dataclass
class Frame:
    type: int
    stream_id: int
    seq: int
    nonce: bytes
    payload: bytes


def _u16(value: int) -> bytes:
    if not 0 <= value <= 0xFFFF:
        raise ValueError("value out of uint16 range")
    return value.to_bytes(2, "little")


def _u64(value: int) -> bytes:
    if not 0 <= value <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("value out of uint64 range")
    return value.to_bytes(8, "little")


def encode_header(ftype: int, stream_id: int, seq: int, length: int) -> bytes:
    """Возвращает 16-байтный префикс кадра (magic..length)."""
    if not 0 <= ftype <= 0xFF:
        raise ValueError("invalid frame type")
    if not 0 <= stream_id <= MAX_STREAM_ID:
        raise ValueError("invalid stream id")
    if not 0 <= length <= MAX_PAYLOAD:
        raise ValueError("payload too large")
    return (
        MAGIC
        + bytes([VERSION, ftype])
        + _u16(stream_id)
        + _u64(seq)
        + _u16(length)
    )


def encode_frame(ftype: int, stream_id: int, seq: int, nonce: bytes, payload: bytes) -> bytes:
    """Собирает полный кадр. `payload` для шифрованных кадров — ciphertext."""
    if len(nonce) != NONCE_LEN:
        raise ValueError("nonce must be 12 bytes")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload too large")
    return encode_header(ftype, stream_id, seq, len(payload)) + nonce + payload


def decode_frame(data: bytes) -> Frame:
    """Разбирает кадр. `frame_aad(data)` даёт AAD для расшифровки."""
    if len(data) < HEADER_LEN:
        raise ValueError("short frame")
    if data[0:2] != MAGIC:
        raise ValueError("bad frame magic")
    if data[2] != VERSION:
        raise ValueError(f"unsupported frame version {data[2]}")
    ftype = data[3]
    stream_id = int.from_bytes(data[4:6], "little")
    seq = int.from_bytes(data[6:14], "little")
    length = int.from_bytes(data[14:16], "little")
    if len(data) != HEADER_LEN + length:
        raise ValueError("frame length mismatch")
    nonce = data[PREFIX_LEN:HEADER_LEN]
    payload = data[HEADER_LEN:]
    return Frame(type=ftype, stream_id=stream_id, seq=seq, nonce=nonce, payload=payload)


def frame_aad(data: bytes) -> bytes:
    """Возвращает AAD кадра — 16-байтный префикс (magic..length)."""
    if len(data) < PREFIX_LEN:
        raise ValueError("short frame")
    return data[:PREFIX_LEN]
