#!/usr/bin/env python3
"""Prevent publishing the manual-only security prototype as an automatic update."""
import argparse
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_FILES=('vps/hub_fleet_migration.py', 'tests/test_fleet_migration.py',
    'vps/hub_fleet_api.py','tests/test_fleet_api.py','vps/hub_fleet_driver.py','tests/test_fleet_driver.py',
    'vps/hub_fleet_bootstrap.py','tests/test_fleet_bootstrap.py',
    'vps/owrt-remote-fleet.service','tests/test_fleet_worker.py',
    'vps/hub_legacy_bridge.py','vps/hub_fleet_entry.py',
    'scripts/embed-security-bridge.py','tests/test_legacy_security_bridge.py',
    'tests/test_legacy_panel_update_flow.py','tests/test_hub_update.py',
    'tests/test_fleet_panel.mjs','tests/fleet_panel_fixture.py',
    'tests/test_migration_heartbeat.py','tests/test_fleet_end_to_end.py',
    'scripts/test-fleet-end-to-end-vm.py','scripts/run-fleet-ci.py',
    '.github/workflows/fleet-migration-check.yml')


def check(root=ROOT):
    tree = ast.parse((root / 'vps/owrt-remote-hub.py').read_bytes())
    recipe=(root/'package/luci-app-owrt-remote/Makefile').read_text()
    import re
    version=int(re.search(r'^PKG_VERSION:=(\d+)$',recipe,re.M)[1])
    if version>=126:
        release=int(re.search(r'^PKG_RELEASE:=(\d+)$',recipe,re.M)[1])
        sequence=(root/'vps/hub-release-sequence').read_text().strip()
        if not sequence.isdecimal() or int(sequence)<version*10000+release:
            raise ValueError('Signed Hub sequence must cover the package revision')
        source=(root/'vps/owrt-remote-hub.py').read_text(encoding='utf-8')
        if any(marker in source for marker in ('data-fleet-open','fleetDialog','def cmd_fleet_worker','self.fleet =')):
            raise ValueError('v126 must not ship the retired transition UI or coordinator')
        enabled=next((ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign)
            and any(isinstance(t,ast.Name) and t.id=='HUB_FLEET_MIGRATION_READY' for t in n.targets)),False)
        if enabled:raise ValueError('v126 must not enable the retired transition worker')
        if "DEFAULT_VLESS_PORT = int(os.environ.get(\"OWRT_REMOTE_VLESS_PORT\", \"8445\"))" not in source:
            raise ValueError('v126 requires the TLS endpoint default 8445')
        return
    revision = next((ast.literal_eval(node.value) for node in tree.body
                     if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                     and target.id == 'HUB_SECURITY_REVISION' for target in node.targets)), 0)
    if revision < 1:
        return
    policy = json.loads((root / 'vps/automatic-migration-policy.json').read_text(encoding='utf-8'))
    if policy.get('schema') != 1 or policy.get('automatic_fleet_migration_ready') is not True:
        raise ValueError('Публикация заблокирована: ' + str(policy.get('reason') or 'автоматическая миграция не готова'))
    for name in REQUIRED_FILES:
        if not (root / name).is_file():
            raise ValueError('Публикация заблокирована: отсутствует проверяемый механизм миграции: ' + name)
    enabled=next((ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node,ast.Assign) and any(isinstance(target,ast.Name)
                  and target.id=='HUB_FLEET_MIGRATION_READY' for target in node.targets)),False)
    if enabled is not True:
        raise ValueError('Публикация заблокирована: исполняемый Hub не разрешает автоматический переход')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        check()
    except (OSError, ValueError, SyntaxError) as error:
        raise SystemExit(str(error))
    print('AUTOMATIC_SECURITY_PUBLICATION_CHECK_OK')
