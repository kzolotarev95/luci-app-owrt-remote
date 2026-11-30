#!/usr/bin/env python3
"""Compatibility entrypoint: maintenance now ships as a separate signed file."""
import ast
import base64
import hashlib
import importlib.util
from pathlib import Path
import zlib
root = Path(__file__).resolve().parents[1]
ast.parse((root / 'vps/log-maintenance.py').read_bytes())
source = (root / 'vps/owrt-remote-hub.py').read_text(encoding='utf-8')
if 'HUB_LOG_MAINTENANCE_BUNDLE =' in source:
    # The historical ABI name is retained ONLY for the reviewed first-install
    # adapter. The retention policy itself must remain a separate signed file.
    values={node.targets[0].id:ast.literal_eval(node.value) for node in ast.parse(source).body
            if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
            and node.targets[0].id in {'HUB_LOG_MAINTENANCE_BUNDLE','HUB_LOG_MAINTENANCE_SHA256'}}
    data=zlib.decompress(base64.b64decode(values['HUB_LOG_MAINTENANCE_BUNDLE'],validate=True))
    if (data!=(root/'vps/hub_legacy_bridge.py').read_bytes().replace(b'\r\n',b'\n') or
            hashlib.sha256(data).hexdigest()!=values['HUB_LOG_MAINTENANCE_SHA256']):
        raise SystemExit('Unexpected embedded component; only the v125 compatibility adapter is allowed')
    spec=importlib.util.spec_from_file_location('bridge_generator',root/'scripts/embed-security-bridge.py')
    generator=importlib.util.module_from_spec(spec); spec.loader.exec_module(generator)
    expected,_=generator.generated()
    if expected.encode()!=data: raise SystemExit('Bridge helper pins need regeneration')
print('Separate log-maintenance.py: syntax OK; legacy adapter verified separately')
