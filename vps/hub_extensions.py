"""Optional administrator-installed hooks, outside the release directory.

Disabled unless the root-owned policy explicitly enables them. These are
trusted administrator code, not a sandbox for uploaded user plugins.
"""
import importlib.util
import json
from pathlib import Path
import stat


def trusted(path):
    info=path.lstat()
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode & 0o022:
        raise ValueError('Untrusted extension policy/module: '+str(path))


def call(event, context):
    if event not in ('before_update','after_update'):
        raise ValueError('Unknown extension hook')
    policy=Path('/etc/owrt-remote/extensions.json')
    if not policy.exists(): return
    trusted(policy)
    data=json.loads(policy.read_text(encoding='utf-8'))
    if data.get('enabled') is not True: return
    module_path=Path('/etc/owrt-remote/extensions.py')
    trusted(module_path)
    parent=module_path.parent.stat()
    if parent.st_uid!=0 or parent.st_mode & 0o022:
        raise ValueError('Untrusted extension directory')
    spec=importlib.util.spec_from_file_location('owrt_local_extensions',module_path)
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    callback=getattr(module,event,None)
    if callback: callback(dict(context))
