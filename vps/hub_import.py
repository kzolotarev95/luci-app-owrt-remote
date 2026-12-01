"""Strict CSV import; passwords and executable commands are never accepted."""
import csv
import io
import re
import socket

FIELDS = ('id', 'name', 'role', 'vps_host', 'admin_host', 'admin_port', 'ssh_host', 'ssh_port')


def parse_routers(source):
    if not isinstance(source, str) or len(source.encode('utf-8')) > 262144:
        raise ValueError('CSV превышает 256 КиБ')
    reader = csv.DictReader(io.StringIO(source.lstrip('\ufeff')))
    allowed = set(FIELDS)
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


def export_routers(rows):
    """Export public card settings in the same format accepted by the importer."""
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\r\n')
    writer.writerow(FIELDS)
    defaults = {'role': 'node', 'admin_host': '127.0.0.1', 'admin_port': 80,
                'ssh_host': '127.0.0.1', 'ssh_port': 22}
    for item in rows:
        row = dict(item)
        if row.get('deleted_at'):
            continue
        row['name'] = row.get('custom_name') or row.get('name') or row['id']
        cells = []
        for key in FIELDS:
            value = str(row.get(key) or defaults.get(key, ''))
            # Quoting alone does not stop spreadsheet applications evaluating formulas.
            if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')):
                value = "'" + value
            cells.append(value)
        writer.writerow(cells)
    return ('\ufeff' + stream.getvalue()).encode('utf-8')


def port_available(port):
    with socket.socket() as probe:
        try:
            probe.bind(('127.0.0.1', port))
        except OSError:
            return False
    return True


def assign_entry_ports(rows, used_ports, available=None):
    """Plan all HTTP/SSH pairs before inserting any card in the transaction."""
    available = available or port_available
    used = set(used_ports)
    planned = []
    port = 18080
    for row in rows:
        while port + 1000 <= 65535:
            if port not in used and port + 1000 not in used and available(port) and available(port + 1000):
                break
            port += 10
        else:
            raise ValueError('Недостаточно свободных портов для импорта роутеров.')
        planned.append({**row, 'entry_port': port, 'ssh_entry_port': port + 1000})
        used.update((port, port + 1000))
        port += 10
    return planned
