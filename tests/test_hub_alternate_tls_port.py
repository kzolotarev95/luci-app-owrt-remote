import importlib.util
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import time
import unittest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import datetime as dt

spec = importlib.util.spec_from_file_location('alternate_tls', Path(__file__).resolve().parents[1] /
                                            'scripts/probe-hub-alternate-tls-port.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class AlternateTlsPortTests(unittest.TestCase):
    def test_raw_relay_keeps_real_tls_verification_and_closes_at_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            key = ec.generate_private_key(ec.SECP256R1())
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'hub.test')])
            now = dt.datetime.now(dt.timezone.utc)
            cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                    .public_key(key.public_key()).serial_number(x509.random_serial_number())
                    .not_valid_before(now - dt.timedelta(minutes=1)).not_valid_after(now + dt.timedelta(hours=1))
                    .add_extension(x509.SubjectAlternativeName([x509.DNSName('hub.test')]), False)
                    .sign(key, hashes.SHA256()))
            cert_file, key_file = directory / 'cert.pem', directory / 'key.pem'
            cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                 serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(cert_file, key_file)
            server = socket.socket()
            server.bind(('127.0.0.1', 0))
            server.listen()
            server.settimeout(5)
            errors = []
            content = b'private-payload' * 10000

            def backend():
                try:
                    client, _ = server.accept()
                    with client, server_context.wrap_socket(client, server_side=True) as tls:
                        result = bytearray()
                        while len(result) < len(content):
                            result.extend(tls.recv(16384))
                        self.assertEqual(bytes(result), content)
                        tls.sendall(bytes(result))
                except Exception as error:
                    errors.append(error)
                finally:
                    server.close()

            backend_thread = threading.Thread(target=backend, daemon=True)
            backend_thread.start()
            listener = socket.socket()
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            address = listener.getsockname()
            ready = threading.Event()
            metrics = []
            worker = threading.Thread(target=probe.relay, kwargs={'listener': listener,
                'duration': 2, 'backend': server.getsockname(), 'ready': ready.set,
                'report': lambda value: metrics.append({k: dict(v) for k, v in value.items()})}, daemon=True)
            worker.start()
            self.assertTrue(ready.wait(2))
            context = ssl.create_default_context(cafile=str(cert_file))
            with socket.create_connection(address, timeout=3) as raw:
                with context.wrap_socket(raw, server_hostname='hub.test') as tls:
                    self.assertEqual(tls.getpeercert(binary_form=True), cert.public_bytes(serialization.Encoding.DER))
                    tls.sendall(content)
                    result = bytearray()
                    while len(result) < len(content):
                        result.extend(tls.recv(16384))
                    self.assertEqual(bytes(result), content)
            worker.join(4)
            backend_thread.join(2)
            self.assertFalse(worker.is_alive())
            self.assertFalse(backend_thread.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(metrics[-1])
            tally = next(iter(metrics[-1].values()))
            self.assertEqual(tally['accepted'], 1)
            self.assertGreater(tally['client_bytes'], len(content))
            self.assertGreater(tally['server_bytes'], len(content))
            with self.assertRaises(OSError):
                socket.create_connection(address, timeout=.2)


if __name__ == '__main__':
    unittest.main()
