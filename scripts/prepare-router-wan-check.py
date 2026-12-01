"""Create a signed local patch; no network, package release or deployment."""
import argparse
import hashlib
from pathlib import Path
from cryptography.hazmat.primitives import serialization

ROOT=Path(__file__).resolve().parents[1]
FILES=('usr/lib/owrt-remote/wan.sh','usr/sbin/owrt-remote','www/cgi-bin/owrt-remote',
       'usr/share/owrt-remote/panel-version','router-wan-check-patch.sh')


def prepare(output,key):
    private=serialization.load_pem_private_key(key.read_bytes(),password=None)
    public=private.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
    if public!=(ROOT/'files/etc/owrt-remote/panel-update-public-key.pem').read_bytes().replace(b'\r\n',b'\n'):
        raise ValueError('Signing key differs from installed router trust')
    output.mkdir(parents=True,exist_ok=False)
    lines=['OWRT_WAN_CHECK_PATCH 1250012']
    for name in FILES:
        data=(b'125 12\n' if name.endswith('panel-version') else
            (ROOT/('scripts/'+name if name=='router-wan-check-patch.sh' else 'files/'+name)).read_bytes().replace(b'\r\n',b'\n'))
        path=output/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
        lines.append(hashlib.sha256(data).hexdigest()+'  '+name)
    manifest=('\n'.join(lines)+'\n').encode()
    (output/'manifest').write_bytes(manifest);(output/'manifest.sig').write_bytes(private.sign(manifest))
    print('LOCAL_SIGNED_ROUTER_WAN_CHECK_PATCH_READY')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();prepare(args.output,args.key)
