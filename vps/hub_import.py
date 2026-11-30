"""Strict CSV import; passwords and executable commands are never accepted."""
import csv
import io
import re


def parse_routers(source):
    if not isinstance(source, str) or len(source.encode('utf-8')) > 262144:
        raise ValueError('CSV превышает 256 КиБ')
    reader = csv.DictReader(io.StringIO(source.lstrip('\ufeff')))
    allowed = {'id', 'name', 'role', 'vps_host', 'admin_host', 'admin_port', 'ssh_host', 'ssh_port'}
    if not reader.fieldnames or 'id' not in reader.fieldnames or not set(reader.fieldnames) <= allowed:
        raise ValueError('Заголовок CSV: id,name,role,vps_host,admin_host,admin_port,ssh_host,ssh_port')
    if len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError('Повторяющиеся столбцы CSV')
    rows, seen = [], set()
    for line, row in enumerate(reader, 2):
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f'Неверное число полей, строка {line}')
        row = {key: value.strip() for key, value in row.items()}
        ident = row['id']
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}', ident) or ident in seen:
            raise ValueError(f'Неверный или повторяющийся id, строка {line}')
        seen.add(ident)
        if row.get('role', 'node') not in ('main', 'node'):
            raise ValueError(f'Неверная роль, строка {line}')
        for key in ('admin_port', 'ssh_port'):
            if row.get(key):
                if not row[key].isdigit() or not 1 <= int(row[key]) <= 65535:
                    raise ValueError(f'Неверный {key}, строка {line}')
                row[key] = int(row[key])
        for key in ('vps_host', 'admin_host', 'ssh_host'):
            if row.get(key) and (len(row[key]) > 253 or not re.fullmatch(r'[a-zA-Z0-9.:_-]+', row[key])):
                raise ValueError(f'Неверный {key}, строка {line}')
        if len(row.get('name', '')) > 120:
            raise ValueError(f'Слишком длинное имя, строка {line}')
        rows.append({key: value for key, value in row.items() if value != ''})
        if len(rows) > 1000:
            raise ValueError('Максимум 1000 роутеров за импорт')
    if not rows:
        raise ValueError('CSV пуст')
    return rows
