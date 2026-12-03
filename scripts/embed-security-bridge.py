#!/usr/bin/env python3
"""Bind the reviewed v125 adapter and immutable helper pins to the new core.

Only the compatibility adapter is encoded. Log retention is a separate signed
file. New signed updaters ignore the legacy ABI literals entirely.
"""
import argparse
import ast
import base64
import hashlib
import os
from pathlib import Path
import re
import zlib

ROOT=Path(__file__).resolve().parents[1]
HELPERS=('hub_release.py','hub_extensions.py','hub_fleet_entry.py','owrt-remote-run.sh','owrt-remote-fleet.service')
BEGIN='# BEGIN GENERATED V125 COMPATIBILITY ADAPTER'
END='# END GENERATED V125 COMPATIBILITY ADAPTER'


def generated():
    bridge=ROOT/'vps/hub_legacy_bridge.py'
    source=bridge.read_text(encoding='utf-8').replace('\r\n','\n')
    key=(ROOT/'vps/update-public-key.pem').read_text().replace('\r\n','\n')
    helpers={name:hashlib.sha256((ROOT/'vps'/name).read_bytes().replace(b'\r\n',b'\n')).hexdigest() for name in HELPERS}
    trust='# BEGIN GENERATED BRIDGE TRUST\nPUBLIC_KEY = '+repr(key)+'\nHELPERS = '+repr(helpers)+'\n# END GENERATED BRIDGE TRUST'
    source,count=re.subn(r'# BEGIN GENERATED BRIDGE TRUST\n.*?# END GENERATED BRIDGE TRUST',lambda _:trust,source,flags=re.S)
    if count!=1: raise ValueError('Bridge trust markers missing')
    data=source.encode(); ast.parse(data)
    if not 5000<=len(data)<=131072: raise ValueError('Legacy ABI adapter size exceeded')
    block=BEGIN+'\nHUB_LOG_MAINTENANCE_SHA256 = '+repr(hashlib.sha256(data).hexdigest())+'\n'
    block+='HUB_LOG_MAINTENANCE_BUNDLE = '+repr(base64.b64encode(zlib.compress(data,9)).decode())+'\n'+END
    return source,block


def main():
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    recipe=(ROOT/'package/luci-app-owrt-remote/Makefile').read_text()
    opt_in=os.environ.get('OWRT_LEGACY_BRIDGE','').strip().lower() in ('1','yes','true')
    transition=opt_in or re.search(r'^OWRT_LEGACY_BRIDGE\s*:?=\s*(1|yes|true)\s*$',recipe,re.M) is not None
    if not transition:
        core=ROOT/'vps/owrt-remote-hub.py';before=core.read_text(encoding='utf-8')
        after=re.sub(re.escape(BEGIN)+r'\n.*?'+re.escape(END)+r'\n*','',before,flags=re.S)
        if args.check and after!=before:raise SystemExit('Normal release must not embed the retired transition adapter')
        if not args.check:core.write_text(after,encoding='utf-8',newline='\n')
        print('Normal release: transition adapter absent; signed maintenance component retained')
        return
    source,block=generated()
    bridge=ROOT/'vps/hub_legacy_bridge.py'; core=ROOT/'vps/owrt-remote-hub.py'
    before=core.read_text(encoding='utf-8')
    if BEGIN in before:
        after,count=re.subn(re.escape(BEGIN)+r'\n.*?'+re.escape(END),lambda _:block,before,flags=re.S)
        if count!=1: raise ValueError('Ambiguous compatibility adapter block')
    else:
        marker='APP_NAME = "OWRT Hub"'
        if before.count(marker)!=1: raise ValueError('Core insertion marker missing')
        after=before.replace(marker,block+'\n\n'+marker)
    if args.check:
        if before!=after or bridge.read_text(encoding='utf-8')!=source:
            raise SystemExit('Compatibility adapter/pins need regeneration')
    else:
        bridge.write_text(source,encoding='utf-8',newline='\n'); core.write_text(after,encoding='utf-8',newline='\n')
    print('V125 compatibility adapter: OK; log policy remains a separate signed component')


if __name__=='__main__': main()
