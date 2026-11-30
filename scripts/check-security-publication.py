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
