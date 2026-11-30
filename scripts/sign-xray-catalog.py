#!/usr/bin/env python3
"""Sign a reviewed tag/asset/SHA256 allowlist; does not download or publish."""
import argparse
from pathlib import Path
import re
from cryptography.hazmat.primitives import serialization

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--key', required=True, type=Path)
parser.add_argument('--catalog', required=True, type=Path)
args = parser.parse_args()
data = args.catalog.read_bytes().replace(b'\r\n', b'\n')
seen = set()
for line in data.decode('ascii').splitlines():
    if not re.fullmatch(r'v?[0-9.]+ [A-Za-z0-9_.+-]+\.(?:ipk|apk) [a-f0-9]{64}', line):
        raise SystemExit('Invalid Xray catalog entry')
    pair = tuple(line.split()[:2])
    if pair in seen:
        raise SystemExit('Duplicate Xray catalog entry')
    seen.add(pair)
if not seen:
    raise SystemExit('Empty catalog cannot be signed')
key = serialization.load_pem_private_key(args.key.read_bytes(), None)
args.catalog.write_bytes(data)
args.catalog.with_suffix(args.catalog.suffix+'.sig').write_bytes(key.sign(data))
args.catalog.with_name('xray-update-public-key.pem').write_bytes(key.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
print('Signed reviewed Xray catalog:', len(seen), 'assets')
