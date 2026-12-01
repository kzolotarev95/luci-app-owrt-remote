"""Embed reviewed translations and UI assets without expanding the signed inventory."""
import argparse
import ast
import base64
import hashlib
import json
from pathlib import Path
import warnings
import zlib

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--check',action='store_true');args=parser.parse_args()
    assets={key:(ROOT/'vps'/name).read_text(encoding='utf-8').replace('\r\n','\n') for key,name in
            {'module':'hub_language.py','js':'hub-language.js','css':'hub-language.css'}.items()}
    assets['catalog']=json.loads((ROOT/'vps/hub-language.json').read_text(encoding='utf-8'))
    for key,value in assets['catalog'].items():
        if not key or not isinstance(value,list) or len(value)!=2 or not all(isinstance(v,str) and v for v in value):
            raise SystemExit('Invalid translation: '+key)
        for translated in value:
            if sorted(__import__('re').findall(r'\{[0-9]+\}',key)) != sorted(__import__('re').findall(r'\{[0-9]+\}',translated)):
                raise SystemExit('Translation placeholders differ: '+key)
    legacy_source=(ROOT/'vps/owrt-remote-hub.py').read_text(encoding='utf-8')
    for key,value in list(assets['catalog'].items()):
        try: alias=key.encode('utf-8').decode('cp1251')
        except UnicodeError: continue
        if alias!=key and alias in legacy_source: assets['catalog'].setdefault(alias,value)
    compile(assets['module'],'hub_language.py','exec')
    raw=json.dumps(assets,ensure_ascii=True,separators=(',',':')).encode()
    values={'HUB_LANGUAGE_SHA256':hashlib.sha256(raw).hexdigest(),'HUB_LANGUAGE_BUNDLE':base64.b64encode(zlib.compress(raw,9)).decode()}
    path=ROOT/'vps/owrt-remote-hub.py';source=path.read_text(encoding='utf-8')
    with warnings.catch_warnings():
        warnings.simplefilter('ignore',SyntaxWarning);tree=ast.parse(source)
    nodes=[n for n in tree.body if isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Name) and n.targets[0].id in values]
    if len(nodes)!=2:raise SystemExit('Missing language constants')
    lines=source.splitlines(keepends=True)
    for node in reversed(nodes):
        name=node.targets[0].id
        if args.check and ast.literal_eval(node.value)!=values[name]:raise SystemExit('Language bundle is stale; run scripts/embed-hub-language.py')
        lines[node.lineno-1:node.end_lineno]=[name+' = '+repr(values[name])+'\n']
    if not args.check:path.write_text(''.join(lines),encoding='utf-8',newline='\n')
    print('HUB_LANGUAGE_EMBEDDED_'+('CHECK_OK' if args.check else 'UPDATED')+'='+values['HUB_LANGUAGE_SHA256'])


if __name__=='__main__':main()
