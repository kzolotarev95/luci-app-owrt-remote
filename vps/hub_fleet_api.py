"""Private profile builder for the v125 compatibility adapter.

The owner HTTP controls and agent receipt endpoints were retired with the v126
fleet coordinator. Only the canonical profile bytes passed from the adapter to
the migration coordinator remain; no fleet-management API is restored here.
"""
import json
import re
import urllib.parse
import uuid


def profile(row,node,derive_token,public_url):
    """Canonical private bytes for pinned SSH transfer; never an API reply."""
    url=urllib.parse.urlsplit(public_url)
    if (url.scheme!='https' or not url.hostname or url.username or url.password or
            url.path not in ('','/') or url.query or url.fragment):
        raise ValueError('Для перехода нужен настроенный HTTPS origin Hub.')
    host=url.hostname.encode('idna').decode('ascii')
    # Match the device protocol's origin grammar; IPv6 origins need an
    # explicitly tested protocol extension, not an implicit string rewrite.
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9.-]*',host):
        raise ValueError('Для перехода укажите DNS-имя HTTPS Hub.')
    origin='https://'+host+(':'+str(url.port) if url.port and url.port!=443 else '')
    for key in ('uuid','ssh_uuid'):
        if str(uuid.UUID(node[key]))!=node[key]: raise ValueError('Неверная идентичность профиля.')
    address=str(row.get('vps_host') or host)
    if not re.fullmatch(r'(?:[A-Za-z0-9][A-Za-z0-9.:-]{0,252}|\[[a-fA-F0-9:]+\])',address):
        raise ValueError('Неверный адрес VPS в карточке.')
    port=row.get('vless_port',8443)
    if type(port) is not int or not 1<=port<=65535: raise ValueError('Неверный порт VPS.')
    future=dict(row,vless_uuid=node['uuid'])
    data={'schema':1,'operation':node['op'],'router_id':row['id'],'hub_url':origin,
          'hub_token':derive_token(future),'vps_host':address,'vps_port':port,
          'vless_uuid':node['uuid'],'ssh_vless_uuid':node['ssh_uuid'],'tls_server_name':host}
    return (json.dumps(data,sort_keys=True,separators=(',',':'))+'\n').encode()
