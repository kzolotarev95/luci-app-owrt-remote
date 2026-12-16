"""Local language resources for Hub pages, embedded in the signed core."""
import json
import re

ASSETS = globals().get('ASSETS', {})
PREFIX = '/hub-language/assets/'


def inject(path, body, content_type):
    if 'text/html' not in (content_type or '').lower(): return body
    path = str(path or '').split('?', 1)[0]
    if path.startswith(('/access/', '/tachyon/', '/veil-tachyon/', '/api/', '/cgi-bin/')): return body
    try: text = body.decode('utf-8')
    except (AttributeError, UnicodeDecodeError): return body
    if 'data-hub-language-assets' in text or not re.search(r'<html\b', text, re.I): return body
    marker = '<link data-hub-language-assets rel="stylesheet" href="'+PREFIX+'ui.css"><script src="'+PREFIX+'ui.js"></script>'
    head = re.search(r'<head\b[^>]*>', text, re.I) or re.search(r'<html\b[^>]*>', text, re.I)
    return (text[:head.end()] + marker + text[head.end():]).encode('utf-8')


def dispatch(handler):
    path = handler.parsed().path
    if not path.startswith(PREFIX): return False
    name = path[len(PREFIX):]
    if name not in {'ui.js', 'ui.css'}:
        handler.send_text(404, 'Not found');return True
    value = ASSETS['js'] if name == 'ui.js' else ASSETS['css']
    if name == 'ui.js': value = value.replace('__HUB_LANGUAGE_CATALOG__', json.dumps(ASSETS['catalog'], ensure_ascii=True, separators=(',',':')))
    handler.send_bytes(200, value.encode('utf-8'), 'text/javascript; charset=utf-8' if name == 'ui.js' else 'text/css; charset=utf-8', [('X-Content-Type-Options','nosniff')])
    return True
