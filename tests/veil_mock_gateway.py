"""Local mock Veil gateway for emulation tests.

Implements the gateway (VPS) side of the OWRT Veil protocol using the
reference ``veil`` module, so the device daemon under test can be exercised
end-to-end without a real VPS. Accepts sequential connections (reconnect),
performs the session handshake, and exposes helpers to send commands and
stream data while recording received events for assertions.
"""
from __future__ import annotations

import socket
import struct
import threading
import time

from veil import (
    CLOSE,
    COMMAND,
    COMMAND_RESULT,
    CONTROL_STREAM,
    DATA,
    OPEN,
    PING,
    PONG,
    GatewayHandshake,
    Session,
    decode_command,
    decode_command_result,
    encode_command,
)


class MockGateway:
    def __init__(self, gateway_priv, device_pubs, host="127.0.0.1", port=0):
        self.gateway_priv = gateway_priv
        self.device_pubs = dict(device_pubs)
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((host, port))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        self.conn = None
        self.session = None
        self.session_id = b""
        self.events = []
        self.lock = threading.Lock()
        self.cond = threading.Condition()
        self.stop = threading.Event()
        self.connect_count = 0
        self.thread = None
        self._cursor = 0

    # --- lifecycle ---

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def shutdown(self):
        self.stop.set()
        try:
            if self.conn:
                self.conn.shutdown(socket.SHUT_RDWR)
                self.conn.close()
        except OSError:
            pass
        try:
            self.srv.close()
        except OSError:
            pass

    def drop_connection(self):
        with self.lock:
            if self.conn:
                try:
                    self.conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self.conn.close()
                except OSError:
                    pass

    # --- server loop ---

    def _run(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except OSError:
                break
            with self.lock:
                self.conn = conn
                self.session = None
            self._serve(conn)
            with self.lock:
                self.conn = None
                self.session = None

    def _serve(self, conn):
        conn.settimeout(1.0)
        try:
            hello = self._recv_frame(conn)
            hs = GatewayHandshake(self.gateway_priv, self.device_pubs.get)
            session_id, ack_frame, keys = hs.respond(hello)
            conn.sendall(ack_frame)
            with self.lock:
                self.session = Session(keys, role="gateway")
                self.session_id = session_id
                self.connect_count += 1
            self._record("connected", self.connect_count)
            buf = bytearray()
            while not self.stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 28:
                    length = struct.unpack_from("<H", buf, 14)[0]
                    total = 28 + length
                    if len(buf) < total:
                        break
                    frame_bytes = bytes(buf[:total])
                    del buf[:total]
                    self._dispatch(frame_bytes)
        except Exception as exc:  # noqa: BLE001
            self._record("error", type(exc).__name__, str(exc))
        finally:
            try:
                conn.close()
            except OSError:
                pass

    # --- framing ---

    @staticmethod
    def _recv_frame(conn):
        buf = bytearray()
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                raise ConnectionError("closed during handshake")
            buf += chunk
            while len(buf) >= 28:
                length = struct.unpack_from("<H", buf, 14)[0]
                total = 28 + length
                if len(buf) < total:
                    break
                return bytes(buf[:total])

    # --- dispatch ---

    def _dispatch(self, frame_bytes):
        with self.lock:
            session = self.session
        if session is None:
            return
        try:
            frame = session.open(frame_bytes)
        except Exception as exc:  # noqa: BLE001
            self._record("error", type(exc).__name__, str(exc))
            return
        ft = frame.type
        if ft == PING:
            pid = int.from_bytes(frame.payload[:4], "big")
            self._send(session.seal(PONG, CONTROL_STREAM, frame.payload[:4]))
            self._record("ping_received", pid)
        elif ft == PONG:
            self._record("pong_received", int.from_bytes(frame.payload[:4], "big"))
        elif ft == DATA:
            self._record("data", frame.stream_id, frame.payload)
        elif ft == COMMAND_RESULT:
            result = decode_command_result(frame.payload)
            self._record("command_result", result.command_id, result.status, result.result)
        elif ft == COMMAND:
            command = decode_command(frame.payload)
            self._record("command", command.command_id, command.command, command.params)
        elif ft == OPEN:
            self._record("open", frame.stream_id)
        elif ft == CLOSE:
            self._record("close", frame.stream_id)

    # --- send helpers ---

    def _send(self, frame):
        with self.lock:
            if self.conn:
                try:
                    self.conn.sendall(frame)
                except OSError:
                    pass

    def _session(self):
        with self.lock:
            return self.session

    def send_ping(self, ping_id=1):
        session = self._session()
        if session:
            self._send(session.seal(PING, CONTROL_STREAM, struct.pack(">I", ping_id)))

    def send_command(self, command_id, command, params=b""):
        session = self._session()
        if session:
            self._send(session.seal(COMMAND, CONTROL_STREAM, encode_command(command_id, command, params)))

    def send_open(self, stream_id):
        session = self._session()
        if session:
            self._send(session.seal(OPEN, stream_id, b""))

    def send_data(self, stream_id, payload):
        session = self._session()
        if session:
            self._send(session.seal(DATA, stream_id, payload))

    def send_close(self, stream_id):
        session = self._session()
        if session:
            self._send(session.seal(CLOSE, stream_id, b""))

    # --- assertions ---

    def _record(self, *args):
        with self.cond:
            self.events.append(args)
            self.cond.notify_all()

    def wait_event(self, kind, timeout=8.0):
        deadline = time.time() + timeout
        with self.cond:
            while True:
                for index in range(self._cursor, len(self.events)):
                    if self.events[index][0] == kind:
                        event = self.events[index]
                        self._cursor = index + 1
                        return event
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError(
                        f"event {kind!r} not seen; events={self.events[self._cursor:]}"
                    )
                self.cond.wait(remaining)

    def wait_connect_count(self, count, timeout=10.0):
        deadline = time.time() + timeout
        with self.cond:
            while self.connect_count < count:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError(
                        f"connect_count {count} not reached; got {self.connect_count}"
                    )
                self.cond.wait(remaining)
            return self.connect_count

    def drain(self, kind):
        with self.cond:
            return [e for e in self.events if e[0] == kind]
