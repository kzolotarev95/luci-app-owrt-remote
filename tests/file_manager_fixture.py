"""Isolated browser server backed by a disposable directory, never real routers."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from tests import hub_http_fixture as base


class LocalFiles:
    def __init__(self, root):
        self.root=Path(root).resolve();self.lock=threading.Lock()
        for name in ('etc/config','tmp','root','usr','var'):(self.root/name).mkdir(parents=True,exist_ok=True)
        self.config="config interface 'lan'\n    option proto 'static'\n    option ipaddr '192.168.2.1'\n"
        for name in ('network','firewall','dhcp','system','wireless'):(self.root/'etc/config'/name).write_text(self.config,encoding='utf-8')
        (self.root/'etc/config'/'unsafe-name.txt').write_text('safe',encoding='utf-8')
        self.fm=base.hub.hub_file_manager_module()

    def entry(self,file):
        st=file.stat()
        name='unsafe<img onerror=alert(1)>.txt' if file.name=='unsafe-name.txt' else file.name
        return {'name':name,'path':'/'+file.relative_to(self.root).as_posix(),'kind':'directory' if file.is_dir() else 'file',
                'size':st.st_size,'modified':int(st.st_mtime),'mode':'755' if file.is_dir() else '644',
                'revision':'stat:'+str(st.st_ino)+':'+str(st.st_size)+':'+str(st.st_mtime_ns)}

    def execute(self,handler,row,action,path,password='',**kwargs):
        if password!='fixture-pass':raise self.fm.FileError(401,'ssh_auth','Нужен SSH-пароль root или доступ по ключу Hub.')
        with self.lock:
            path=self.fm.path_value(path);file=self.root/path.lstrip('/')
            if self.root not in file.resolve().parents and file.resolve()!=self.root:raise ValueError('outside fixture')
            if action in ('write','upload'):
                expected=kwargs['expected']
                if expected=='missing' and file.exists():raise self.fm.FileError(409,'exists','Файл с таким именем уже существует.')
                if expected.startswith('sha256:') and hashlib.sha256(file.read_bytes()).hexdigest()!=expected[7:]:raise self.fm.FileError(409,'changed','Файл изменился после открытия.')
                file.write_bytes(kwargs['data'])
                return {'path':path,'revision':'sha256:'+hashlib.sha256(kwargs['data']).hexdigest(),'size':len(kwargs['data'])}
            if action=='mkdir':file.mkdir();return {'path':path}
            if not file.exists():raise self.fm.FileError(404,'missing','Файл или папка не найдены.')
            if action=='list':return {'path':path,'entries':sorted([self.entry(f) for f in file.iterdir()],key=lambda r:(r['kind']!='directory',r['name'])),
                'space':{'total':59663974,'used':45613056,'free':14050918},'truncated':False}
            if action=='info':return {'path':path,**self.entry(file)}
            if action=='delete':
                if file.is_dir():shutil.rmtree(file)
                else:file.unlink()
                return {'path':path}
            if action in ('read','download'):
                data=file.read_bytes()
                if action=='download':return {'path':path,'data':data}
                try:text=data.decode('utf-8')
                except UnicodeError:raise self.fm.FileError(415,'binary','Файл не является текстом UTF-8.')
                return {'path':path,'text':text,'revision':'sha256:'+hashlib.sha256(data).hexdigest(),'newline':'LF','size':len(data)}
            raise ValueError(action)


def main():
    case=base.HubHttpFixture();case.setUp()
    files=tempfile.TemporaryDirectory(prefix='fm-browser-files-')
    local=LocalFiles(files.name)
    case.app.file_manager.execute=local.execute
    with case.app.conn() as conn:
        conn.execute("update routers set name='Aivis 2 Main',last_seen=? where id='main'",(int(time.time()),))
        conn.execute("update routers set status_json=? where id='main'",(json.dumps({'model':'Cudy WR3000'}),))
        conn.execute("update routers set name='Elenka' where id='other'")
    port=case.server.server_port
    print(json.dumps({'url':f'http://127.0.0.1:{port}','cookie':'session-test'}),flush=True)
    try:
        for line in sys.stdin:
            if line.strip()=='stop':break
    finally:case.doCleanups();files.cleanup()


if __name__=='__main__':main()
