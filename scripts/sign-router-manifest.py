#!/usr/bin/env python3
"""Sign the reviewed router inventory with the separate project release key."""
import argparse
from pathlib import Path
from cryptography.hazmat.primitives import serialization

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--key',required=True,type=Path)
args=parser.parse_args()
root=Path(__file__).resolve().parents[1]
key=serialization.load_pem_private_key(args.key.read_bytes(),None)
data=(root/'router-update.manifest').read_bytes().replace(b'\r\n',b'\n')
(root/'router-update.manifest.sig').write_bytes(key.sign(data))
public=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
(root/'files/etc/owrt-remote/panel-update-public-key.pem').write_bytes(public)
print('Router update inventory signed')
