"""Read-only upgrade guard for state left by a previous Fleet installation."""
import json

import pytest

from tests.test_fleet_migration import migration


@pytest.mark.parametrize('phase', [None, 'idle', 'complete'])
def test_allows_update_with_no_transaction_or_a_finished_transaction(tmp_path, phase):
    if phase is not None:
        (tmp_path / 'state.json').write_text(json.dumps({'phase': phase}))
    migration.FleetMigrationCoordinator(tmp_path).block_unsafe_update()


@pytest.mark.parametrize('phase', ['preparing', 'committing', 'rolling_back'])
def test_blocks_update_during_a_previous_transaction(tmp_path, phase):
    journal = tmp_path / 'state.json'
    contents = json.dumps({'phase': phase}).encode()
    journal.write_bytes(contents)
    with pytest.raises(ValueError):
        migration.FleetMigrationCoordinator(tmp_path).block_unsafe_update()
    assert journal.read_bytes() == contents


def test_blocks_router_deletion_even_without_a_transaction_journal(tmp_path):
    marker = tmp_path / 'delete-router.active'
    marker.touch()
    with pytest.raises(ValueError):
        migration.FleetMigrationCoordinator(tmp_path).block_unsafe_update()
    assert marker.is_file()
