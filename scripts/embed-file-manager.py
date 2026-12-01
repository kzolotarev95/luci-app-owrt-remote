#!/usr/bin/env python3
"""Bind the file-manager code and assets to the existing signed Hub source."""
import argparse
import ast
import base64
import hashlib
import json
from pathlib import Path
import warnings
import zlib

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    names={'module':'file_manager.py','css':'file-manager.css','js':'file-manager.js','remote':'file-manager-remote.sh'}
    assets={key:(ROOT/'vps'/name).read_text(encoding='utf-8').replace('\r\n','\n') for key,name in names.items()}
    compile(assets['module'],'file_manager.py','exec')
    raw=json.dumps(assets,ensure_ascii=True,separators=(',',':')).encode()
    values={'HUB_FILE_MANAGER_SHA256':hashlib.sha256(raw).hexdigest(),
            'HUB_FILE_MANAGER_BUNDLE':base64.b64encode(zlib.compress(raw,9)).decode()}
    path=ROOT/'vps/owrt-remote-hub.py';source=path.read_text(encoding='utf-8')
    with warnings.catch_warnings():
        warnings.simplefilter('ignore',SyntaxWarning);tree=ast.parse(source)
    nodes=[n for n in tree.body if isinstance(n,ast.Assign) and len(n.targets)==1
           and isinstance(n.targets[0],ast.Name) and n.targets[0].id in values]
    if len(nodes)!=2:raise SystemExit('Missing file manager bundle constants')
    lines=source.splitlines(keepends=True)
    for node in reversed(nodes):
        name=node.targets[0].id
        if args.check and ast.literal_eval(node.value)!=values[name]:
            raise SystemExit('File manager bundle is stale; run scripts/embed-file-manager.py')
        lines[node.lineno-1:node.end_lineno]=[name+' = '+repr(values[name])+'\n']
    if not args.check:path.write_text(''.join(lines),encoding='utf-8',newline='\n')
    print('FILE_MANAGER_EMBEDDED_'+('CHECK_OK' if args.check else 'UPDATED')+'='+values['HUB_FILE_MANAGER_SHA256'])


if __name__=='__main__':main()
