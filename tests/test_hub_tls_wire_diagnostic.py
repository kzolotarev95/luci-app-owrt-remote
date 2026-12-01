import importlib.util
from pathlib import Path
import socket
import ssl
import struct
import unittest

spec = importlib.util.spec_from_file_location('tls_wire', Path(__file__).resolve().parents[1] /
                                            'scripts/diagnose-hub-tls-wire.py')
wire = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wire)


def client_hello():
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = ssl.create_default_context().wrap_bio(incoming, outgoing, server_hostname='private.example')
    try:
        client.do_handshake()
    except ssl.SSLWantReadError:
        pass
    return outgoing.read()


class WireDiagnosticTests(unittest.TestCase):
    def test_real_client_hello_reordered_and_retransmitted(self):
        hello = client_hello()
        stream = wire.Stream()
        stream.add(4000, 2, b'\x02\x04\x04\xb0', b'')
        stream.add(4041, 16, b'', hello[40:])
        self.assertEqual(stream.summary()['contiguous_bytes'], 0)
        stream.add(4001, 16, b'', hello[:40])
        stream.add(4001, 16, b'', hello[:40])
        result = stream.summary()
        self.assertTrue(result['first_record_complete'])
        self.assertEqual(result['syn_mss'], 1200)
        self.assertEqual(result['handshake_type'], 1)
        self.assertEqual(result['unique_bytes'], len(hello))
        self.assertNotIn('private.example', str(result))

    def test_partial_hello_is_distinct_from_complete_tls_record(self):
        hello = client_hello()
        stream = wire.Stream()
        stream.add(100, 2, b'', b'')
        stream.add(101, 16, b'', hello[:80])
        result = stream.summary()
        self.assertFalse(result['first_record_complete'])
        self.assertEqual(result['contiguous_bytes'], 80)
        self.assertGreater(result['first_record_bytes'], 80)

    def test_sequence_wraparound(self):
        hello = client_hello()
        stream = wire.Stream()
        stream.add(0xfffffff0, 2, b'', b'')
        stream.add(0xfffffff1, 16, b'', hello[:30])
        stream.add(15, 16, b'', hello[30:])
        self.assertTrue(stream.summary()['first_record_complete'])

    def test_plaintext_never_appears_in_classified_output(self):
        stream = wire.Stream()
        stream.add(1, 16, b'', b'private-token-and-uuid')
        result = stream.summary()
        self.assertFalse(result['tls_record_header'])
        self.assertNotIn('private-token', str(result))

    def test_ipv4_payload_is_bounded_by_ip_and_tcp_headers(self):
        payload = client_hello()
        tcp = struct.pack('!HHIIBBHHH', 45678, 8444, 1234, 0, 5 << 4, 16, 4096, 0, 0) + payload
        ip = bytearray(20)
        ip[0], ip[9] = 0x45, 6
        ip[2:4] = (20 + len(tcp)).to_bytes(2, 'big')
        ip[12:16] = socket.inet_aton('8.8.8.8')
        ip[16:20] = socket.inet_aton(wire.VPS)
        frame = b'\0' * 12 + b'\x08\0' + ip + tcp
        packet = wire.tcp_packet(frame)
        self.assertEqual(packet[:5], ('8.8.8.8', wire.VPS, 45678, 8444, 1234))
        self.assertEqual(packet[-1], payload)
        self.assertIsNone(wire.tcp_packet(frame[:-1]))
        ip[6:8] = (0x2000).to_bytes(2, 'big')
        self.assertIsNone(wire.tcp_packet(b'\0' * 12 + b'\x08\0' + ip + tcp))


if __name__ == '__main__':
    unittest.main()
