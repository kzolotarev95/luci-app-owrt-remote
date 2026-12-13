"""Read-only compatibility guard for the already installed v125 updater.

v126 has no migration coordinator. Incomplete old transactions must be
recovered using their original version before replacing their recovery code.
"""
import json
from pathlib import Path


class FleetMigrationCoordinator:
    def __init__(self, directory, **_):
        self.directory = Path(directory)

    def block_unsafe_update(self):
        path = self.directory / 'state.json'
        if path.is_symlink():
            raise ValueError('Unsafe previous transaction journal')
        if path.exists():
            state = json.loads(path.read_bytes())
            if state.get('phase') not in {'idle', 'complete'}:
                raise ValueError('Незавершённая операция предыдущей версии; сначала восстановите её рабочий профиль.')
        marker = self.directory / 'delete-router.active'
        if marker.is_symlink() or marker.exists():
            raise ValueError('Удаление карточки предыдущей версии не завершено.')
