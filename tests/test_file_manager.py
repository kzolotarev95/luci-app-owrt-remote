"""Real shell file operations plus Hub authentication/CSRF isolation."""
import base64
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from tests import hub_http_fixture as base

ROOT=base.ROOT
fm=base.hub.hub_file_manager_module()
GIT=Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin'
SH=str(GIT/'sh.exe') if os.name=='nt' else shutil.which('sh')


def remote_path(path):
    value=path.absolute().as_posix()
    return '/'+value[0].lower()+value[2:] if os.name=='nt' else value


@unittest.skipUnless(SH,'POSIX shell required')
class FileOperationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='owrt-files-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.env={**os.environ}
        if os.name=='nt':self.env['PATH']=str(GIT)+os.pathsep+self.env['PATH']

    def run_operation(self,action,path,**kwargs):
        script=fm.script_for(action,remote_path(path),**kwargs)
        result=subprocess.run([SH,'-s'],input=script,capture_output=True,timeout=20,env=self.env)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
        return fm.parse_output(action,result.stdout)

    def test_list_utf8_spaces_quotes_hidden_files_and_shell_metacharacters(self):
        for name in ['network','файл с пробелом.txt',"x'$(touch PWNED);.txt",'.hidden']:
            (self.root/name).write_text('config test\n',encoding='utf-8')
        (self.root/'folder').mkdir()
        result=self.run_operation('list',self.root)
        self.assertEqual({e['name'] for e in result['entries']},{'network','файл с пробелом.txt',"x'$(touch PWNED);.txt",'.hidden','folder'})
        self.assertEqual(result['entries'][0]['kind'],'directory')
        self.assertTrue(all(e['revision'].startswith('stat:') for e in result['entries']))
        self.assertIn('space',result)
        self.assertFalse((self.root/'PWNED').exists())

    def test_text_edit_compare_and_swap_download_and_atomic_no_clobber_upload(self):
        file=self.root/'network';file.write_bytes(b'config old\r\n')
        opened=self.run_operation('read',file)
        self.assertEqual(opened['newline'],'CRLF')
        original=file.stat().st_mode&0o777
        self.run_operation('write',file,data=b'config new\r\n',expected=opened['revision'])
        self.assertEqual(file.read_bytes(),b'config new\r\n')
        self.assertEqual(file.stat().st_mode&0o777,original)
        with self.assertRaises(fm.FileError) as error:
            self.run_operation('write',file,data=b'do not overwrite',expected=opened['revision'])
        self.assertEqual(error.exception.code,'changed')
        data=bytes(range(256))*30
        upload=self.root/'binary.bin'
        self.run_operation('upload',upload,data=data)
        self.assertEqual(self.run_operation('download',upload)['data'],data)
        with self.assertRaises(fm.FileError) as error:self.run_operation('upload',upload,data=b'other')
        self.assertEqual(error.exception.code,'exists')
        self.assertEqual(upload.read_bytes(),data)
        with self.assertRaises(fm.FileError) as error:self.run_operation('read',upload)
        self.assertEqual(error.exception.code,'binary')
        self.assertFalse(list(self.root.glob('.owrt-hub-file.*')))

    def test_empty_file_mkdir_and_recursive_delete_requires_confirmation(self):
        directory=self.root/'empty folder';self.run_operation('mkdir',directory)
        file=directory/'empty';self.run_operation('upload',file,data=b'')
        self.assertEqual(self.run_operation('download',file)['data'],b'')
        revision=self.run_operation('info',directory)['revision']
        with self.assertRaises(fm.FileError) as error:self.run_operation('delete',directory,expected=revision)
        self.assertEqual(error.exception.code,'recursive')
        self.assertTrue(file.exists())
        self.run_operation('delete',directory,expected=revision,recursive=True)
        self.assertFalse(directory.exists())

    def test_changed_delete_and_root_delete_are_rejected(self):
        file=self.root/'test';file.write_bytes(b'first')
        revision=self.run_operation('info',file)['revision'];file.write_bytes(b'changed and longer')
        with self.assertRaises(fm.FileError) as error:self.run_operation('delete',file,expected=revision)
        self.assertEqual(error.exception.code,'changed');self.assertTrue(file.exists())
        result=subprocess.run([SH,'-s'],input=fm.script_for('delete','/',expected='stat:1:2:3',recursive=True),env=self.env,capture_output=True,timeout=10)
        with self.assertRaises(fm.FileError) as error:fm.parse_output('delete',result.stdout)
        self.assertEqual(error.exception.code,'protected')

    def test_corrupted_upload_never_replaces_target_and_removes_temporary_file(self):
        target=self.root/'target'
        script=fm.script_for('upload',remote_path(target),data=b'safe').replace(b'c2FmZQ==',b'ZXZpbA==')
        result=subprocess.run([SH,'-s'],input=script,env=self.env,capture_output=True,timeout=10)
        with self.assertRaises(fm.FileError) as error:fm.parse_output('upload',result.stdout)
        self.assertEqual(error.exception.code,'payload')
        self.assertFalse(target.exists());self.assertFalse(list(self.root.glob('.owrt-hub-file.*')))

    def test_missing_tools_are_installed_once_with_apk_and_opkg_and_retry_is_read_only(self):
        import shlex
        for manager in ('apk','opkg'):
            with self.subTest(manager=manager):
                ready=self.root/(manager+'-ready');log=self.root/(manager+'-log')
                prologue=r'''
fm_test_ready=__READY__
fm_test_log=__LOG__
fm_test_manager=__MANAGER__
command() {
    if [ "$1" = -v ]; then
        case "$2" in
            stat|base64) [ -e "$fm_test_ready" ]; return $? ;;
            apk|opkg) [ "$2" = "$fm_test_manager" ]; return $? ;;
        esac
        __SHELL__ -c 'command -v "$1"' -- "$2"
    else return 1; fi
}
timeout() { shift; "$@"; }
apk() { printf '%s\n' "$*" >>"$fm_test_log"; [ "$1" != add ] || : >"$fm_test_ready"; }
opkg() { printf '%s\n' "$*" >>"$fm_test_log"; [ "$1" != install ] || : >"$fm_test_ready"; }
'''.replace('__READY__',shlex.quote(remote_path(ready))).replace('__LOG__',shlex.quote(remote_path(log))).replace('__MANAGER__',manager).replace('__SHELL__',shlex.quote(Path(SH).as_posix()))
                script=fm.script_for('info',remote_path(self.root),prepare=True)
                for _ in range(2):
                    result=subprocess.run([SH,'-s'],input=prologue.encode()+script,env=self.env,capture_output=True,timeout=15)
                    self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
                    self.assertEqual(fm.parse_output('info',result.stdout)['kind'],'directory')
                self.assertEqual(log.read_text().splitlines(),['update',('add' if manager=='apk' else 'install')+' coreutils-stat coreutils-base64'])

    def test_failed_dependency_install_is_classified_and_does_not_touch_target(self):
        import shlex
        target=self.root/'do-not-change';target.write_bytes(b'preserve')
        prologue=r'''
command() {
 if [ "$1" = -v ]; then
  case "$2" in stat) return 1;; apk) return 0;; esac
  __SHELL__ -c 'command -v "$1"' -- "$2"
 else return 1; fi
}
timeout() { shift; "$@"; }
apk() { [ "$1" != add ]; }
'''.replace('__SHELL__',shlex.quote(Path(SH).as_posix()))
        result=subprocess.run([SH,'-s'],input=prologue.encode()+fm.script_for('info',remote_path(target),prepare=True),env=self.env,capture_output=True,timeout=15)
        with self.assertRaises(fm.FileError) as error:fm.parse_output('info',result.stdout)
        self.assertEqual(error.exception.code,'dependency_install');self.assertEqual(target.read_bytes(),b'preserve')

    @unittest.skipIf(os.name=='nt','native Unix symlinks required')
    def test_symlink_read_resolves_target_and_delete_does_not_follow_it(self):
        target=self.root/'actual';target.mkdir();file=target/'config';file.write_bytes(b'text')
        link=self.root/'link';link.symlink_to(target,target_is_directory=True)
        self.assertEqual(self.run_operation('list',link)['path'],remote_path(target))
        info=self.run_operation('info',link)
        self.assertEqual(info['target_kind'],'directory')
        self.run_operation('delete',link,expected=info['revision'])
        self.assertTrue(file.exists());self.assertFalse(link.exists())


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.manager=fm.Manager(Path(self.temp.name)/'pins')
        self.row={'id':'one','vless_uuid':'private-one','ssh_entry_port':18022}
        self.handler=mock.Mock();self.handler.prepare_ssh_askpass.return_value=None

    def test_credential_cache_is_session_router_identity_bound_and_expires(self):
        with mock.patch.object(self.manager,'execute',return_value={}):
            self.manager.connect(self.handler,self.row,'session-a','private-password')
        self.assertEqual(self.manager.credentials('session-a',self.row),'private-password')
        for session,row in [('session-b',self.row),('session-a',{**self.row,'vless_uuid':'recreated'})]:
            with self.assertRaises(fm.FileError):self.manager.credentials(session,row)
        with mock.patch.object(fm.time,'monotonic',return_value=time.monotonic()+fm.TTL+1):
            with self.assertRaises(fm.FileError):self.manager.credentials('session-a',self.row)
        self.assertEqual(list(Path(self.temp.name).iterdir()),[])

    def test_transport_uses_pinned_key_and_loopback_only(self):
        target=Path(self.temp.name)/'known';target.write_text('test')
        output=b'OWRTFM1\nOK\nPATH\tLw==\nINFO\tdirectory\t0 0 755\t1:2:0:0:0:755:41ed\n'
        result=subprocess.CompletedProcess([],0,output,b'')
        with mock.patch.object(self.manager,'pin',return_value=('alias',target)),mock.patch.object(fm.subprocess,'run',return_value=result) as run:
            self.manager.execute(self.handler,self.row,'info','/')
        args=run.call_args.args[0]
        self.assertIn('StrictHostKeyChecking=yes',args)
        self.assertIn('UserKnownHostsFile='+str(target),args)
        self.assertIn('root@127.0.0.1',args)
        self.assertEqual(args[-1],'sh -s')
        self.assertIn('BatchMode=yes',args)
        self.assertNotIn('shell',run.call_args.kwargs)

    def test_remembered_password_survives_restart_and_is_account_and_device_bound(self):
        with mock.patch.object(self.manager,'execute',return_value={}):
            self.manager.connect(self.handler,self.row,'session-a','private-password','owner:one',True)
        encrypted=self.manager.password_path('owner:one',self.row).read_bytes()
        self.assertNotIn(b'private-password',encrypted)
        restarted=fm.Manager(self.manager.directory)
        with mock.patch.object(restarted,'execute',return_value={}) as execute:
            result=restarted.connect(self.handler,self.row,'session-b','','owner:one',use_saved=True)
        self.assertTrue(result['remembered']);self.assertEqual(execute.call_args.args[4],'private-password')
        self.assertIsNone(restarted.saved_password('account:other',self.row))
        self.assertIsNone(restarted.saved_password('owner:one',{**self.row,'vless_uuid':'new-device'}))
        restarted.forget_saved('owner:one',self.row)
        self.assertFalse(restarted.remembered('owner:one',self.row))
        with self.assertRaises(fm.FileError):restarted.credentials('session-b',self.row)

    def test_wrong_password_is_not_saved_and_unchecking_removes_existing_password(self):
        with mock.patch.object(self.manager,'execute',side_effect=fm.FileError(401,'ssh_auth','wrong')):
            with self.assertRaises(fm.FileError):self.manager.connect(self.handler,self.row,'s','wrong','owner:one',True)
        self.assertFalse(self.manager.directory.exists())
        with mock.patch.object(self.manager,'execute',return_value={}):
            self.manager.connect(self.handler,self.row,'s','correct','owner:one',True)
            self.manager.connect(self.handler,self.row,'s','','owner:one',False,True)
        self.assertFalse(self.manager.remembered('owner:one',self.row))
        self.assertEqual(self.manager.credentials('s',self.row),'correct')

    def test_encrypted_password_cannot_be_substituted_between_devices(self):
        self.manager.saved_password('owner:one',self.row,'private-password')
        other={**self.row,'vless_uuid':'another-device'}
        self.manager.password_path('owner:one',other).write_bytes(self.manager.password_path('owner:one',self.row).read_bytes())
        with self.assertRaises(fm.FileError) as error:self.manager.saved_password('owner:one',other)
        self.assertEqual(error.exception.code,'password_store')

    def test_failed_password_and_changed_host_key_are_classified_without_raw_stderr(self):
        for stderr,code in [(b'Permission denied private-secret','ssh_auth'),(b'Host key verification failed','host_key')]:
            with mock.patch.object(self.manager,'pin',return_value=('alias',Path('known'))),mock.patch.object(fm.subprocess,'run',return_value=subprocess.CompletedProcess([],255,b'',stderr)):
                with self.assertRaises(fm.FileError) as error:self.manager.execute(self.handler,self.row,'info','/')
            self.assertEqual(error.exception.code,code);self.assertNotIn('private-secret',str(error.exception))

    def test_invalid_paths_revisions_and_limits_fail_before_ssh(self):
        for path in ['relative','/tmp/\nline','/tmp/\x00bad']:
            with self.assertRaises(fm.FileError):fm.script_for('read',path)
        with self.assertRaises(fm.FileError):fm.script_for('write','/etc/test',expected='bad; rm -rf /')
        with self.assertRaises(fm.FileError):fm.script_for('write','/etc/test',data=b'x'*(fm.MAX_TEXT+1))

    def test_connection_prepares_dependencies_once_and_uses_a_bounded_timeout(self):
        with mock.patch.object(self.manager,'execute',return_value={}) as execute:
            self.manager.connect(self.handler,self.row,'session','password')
        self.assertTrue(execute.call_args.kwargs['prepare'])
        target=Path(self.temp.name)/'known';target.write_text('test')
        result=subprocess.CompletedProcess([],0,b'OWRTFM1\nOK\nPATH\tLw==\nINFO\tdirectory\t0 0 755\t1:2:0:0:0:755:41ed\n',b'')
        with mock.patch.object(self.manager,'pin',return_value=('alias',target)),mock.patch.object(fm.subprocess,'run',return_value=result) as run:
            self.manager.execute(self.handler,self.row,'info','/',prepare=True)
        self.assertEqual(run.call_args.kwargs['timeout'],125)
        self.assertIn(b'prepare=1',run.call_args.kwargs['input'])

    @unittest.skipUnless(SH,'POSIX shell required')
    def test_wrong_device_behind_tunnel_cannot_run_file_mutation(self):
        target=Path(self.temp.name)/'must-stay';target.write_bytes(b'unchanged')
        original_run=subprocess.run
        env={**os.environ}
        if os.name=='nt':env['PATH']=str(GIT)+os.pathsep+env['PATH']
        def local_transport(args,**kwargs):
            script=b"uci() { printf '%s\\n' other-device; }\n"+kwargs['input']
            return original_run([SH,'-s'],input=script,env=env,capture_output=True,timeout=10)
        with mock.patch.object(self.manager,'pin',return_value=('alias',Path('known'))),mock.patch.object(fm.subprocess,'run',side_effect=local_transport):
            with self.assertRaises(fm.FileError) as error:
                self.manager.execute(self.handler,self.row,'write',remote_path(target),data=b'changed',expected='missing')
        self.assertEqual(error.exception.code,'wrong_device');self.assertEqual(target.read_bytes(),b'unchanged')

    @unittest.skipUnless(SH,'POSIX shell required')
    def test_matching_device_guard_allows_real_shell_upload(self):
        target=Path(self.temp.name)/'uploaded-through-guard'
        original_run=subprocess.run
        env={**os.environ}
        if os.name=='nt':env['PATH']=str(GIT)+os.pathsep+env['PATH']
        def local_transport(args,**kwargs):
            prefix=b"uci() { case \"$3\" in *.router_id) printf one;; *.vless_uuid) printf private-one;; *) return 1;; esac; }\n"
            return original_run([SH,'-s'],input=prefix+kwargs['input'],env=env,capture_output=True,timeout=10)
        with mock.patch.object(self.manager,'pin',return_value=('alias',Path('known'))),mock.patch.object(fm.subprocess,'run',side_effect=local_transport):
            result=self.manager.execute(self.handler,self.row,'upload',remote_path(target),data=b'allowed upload',expected='missing')
        self.assertEqual(target.read_bytes(),b'allowed upload')
        self.assertEqual(result['revision'],'sha256:'+hashlib.sha256(b'allowed upload').hexdigest())

    def test_busy_device_releases_budget_without_starting_another_ssh(self):
        self.manager.active_routers.add(self.manager.identity(self.row))
        with mock.patch.object(self.manager,'pin') as pin,self.assertRaises(fm.FileError) as error:
            self.manager.execute(self.handler,self.row,'info','/')
        self.assertEqual(error.exception.status,423);pin.assert_not_called()
        self.assertTrue(self.manager.slots.acquire(blocking=False));self.manager.slots.release()


class HttpTests(base.HubHttpFixture):
    def setUp(self):
        super().setUp()
        self.csrf=self.app.file_manager.csrf('session-test')
        self.transport=mock.patch.object(self.app.file_manager,'execute',return_value={'path':'/','entries':[]})
        self.execute=self.transport.start();self.addCleanup(self.transport.stop)

    def action(self,action,payload=None,csrf=True,origin=None,router='main',raw=None,media='application/json'):
        headers={'Cookie':'owrt_remote_session=session-test','Content-Type':media}
        if csrf:headers['X-File-Manager-CSRF']=self.csrf
        if origin:headers['Origin']=origin
        body=raw if raw is not None else json.dumps(payload or {}).encode()
        request=urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}/api/file-manager/{router}/{action}',headers=headers,data=body)
        with urllib.request.urlopen(request,timeout=5) as response:return response.read(),response.headers

    def test_authenticated_page_and_picker_escape_names_and_hide_private_credentials(self):
        with self.app.conn() as conn:conn.execute('update routers set name=? where id=?',('</script><img src=x onerror=alert(1)>','main'))
        raw,_=self.request('/file-manager/main/')
        self.assertIn(b'fm-config',raw);self.assertNotIn(b'</script><img',raw)
        self.assertNotIn(b'vless_uuid',raw)
        rows=json.loads(self.request('/api/file-manager/routers')[0])['routers']
        self.assertEqual({r['id'] for r in rows},{'main','other'})
        with self.assertRaises(urllib.error.HTTPError) as error:self.request('/file-manager/main/',cookie=False)
        self.assertEqual(error.exception.code,401)

    def test_csrf_origin_and_deleted_router_stop_before_ssh(self):
        for kwargs in [{'csrf':False},{'origin':'https://evil.invalid'},{'router':'__vps__'}]:
            with self.assertRaises(urllib.error.HTTPError):self.action('connect',{},**kwargs)
        self.execute.assert_not_called()
        with self.app.conn() as conn:base.hub.delete_router(conn,'main')
        with self.assertRaises(urllib.error.HTTPError) as error:self.action('connect')
        self.assertEqual(error.exception.code,404);self.execute.assert_not_called()

    def test_model_photos_match_picker_and_selected_router_without_exposing_status(self):
        with self.app.conn() as conn:
            conn.execute('update routers set status_json=? where id=?',
                (json.dumps({'model':'Cudy WR3000','private':'must-not-be-exposed'}),'main'))
        routers=json.loads(self.request('/api/file-manager/routers')[0])['routers']
        device=next(row for row in routers if row['id']=='main')
        self.assertRegex(device['photo'],r'^/router-model-photos/cudy-wr3000\.[a-f0-9]+\.webp$')
        raw,_=self.request('/file-manager/main/')
        self.assertIn(device['photo'].encode(),raw)
        self.assertNotIn(b'must-not-be-exposed',raw)
        self.assertNotIn('status',device)
        self.assertEqual(next(row for row in routers if row['id']=='other')['photo'],'')
        self.execute.assert_not_called()

    def test_connect_read_write_and_disconnect_do_not_change_registry(self):
        with self.app.conn() as conn:before=[dict(r) for r in base.hub.list_router_rows(conn)]
        self.action('connect',{'password':'private'})
        self.action('list',{'path':'/etc/config'})
        self.action('write',{'path':'/etc/config/test','text':'hello','expected':'sha256:'+'a'*64})
        self.assertEqual(self.execute.call_args.kwargs['data'],b'hello')
        self.action('disconnect')
        with self.assertRaises(urllib.error.HTTPError) as error:self.action('list',{'path':'/'})
        self.assertEqual(error.exception.code,401)
        with self.app.conn() as conn:self.assertEqual(before,[dict(r) for r in base.hub.list_router_rows(conn)])

    def test_saved_password_auto_connects_but_never_enters_api_or_page_and_can_be_forgotten(self):
        result,_=self.action('connect',{'password':'secret-root-pass','remember':True})
        self.assertTrue(json.loads(result)['remembered']);self.assertNotIn(b'secret-root-pass',result)
        self.action('disconnect')
        raw,_=self.request('/file-manager/main/')
        self.assertIn(b'"remembered": true',raw);self.assertNotIn(b'secret-root-pass',raw)
        self.action('connect',{'use_saved':True})
        self.assertEqual(self.execute.call_args.args[4],'secret-root-pass')
        self.action('forget')
        self.action('connect',{'use_saved':True})
        self.assertEqual(self.execute.call_args.args[4],'')

    def test_other_account_cannot_use_or_forget_the_owners_saved_password(self):
        self.action('connect',{'password':'owner-private','remember':True})
        profile={'id':'different-account','username':'operator','is_owner':False,'router_ids':['main'],'router_flags':{'main':['B']}}
        with mock.patch.object(base.hub.Handler,'current_account_profile',return_value=profile):
            self.action('connect',{'use_saved':True})
            self.assertEqual(self.execute.call_args.args[4],'')
            self.action('forget')
        self.action('connect',{'use_saved':True})
        self.assertEqual(self.execute.call_args.args[4],'owner-private')

    def test_delete_confirmation_and_upload_limit(self):
        self.action('connect')
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.action('delete',{'path':'/tmp/test','expected':'stat:1:2:3','confirm_path':'/tmp/other'})
        self.assertEqual(error.exception.code,400)
        calls=self.execute.call_count
        client=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=5)
        client.request('POST','/api/file-manager/main/upload',headers={'Cookie':'owrt_remote_session=session-test','X-File-Manager-CSRF':self.csrf,'Content-Type':'application/octet-stream','Content-Length':str(fm.MAX_FILE+1)})
        response=client.getresponse();self.assertEqual(response.status,413);response.read();client.close()
        self.assertEqual(calls,self.execute.call_count)

    def test_web_only_account_cannot_access_files_or_picker_inventory(self):
        profile={'is_owner':False,'username':'reader','router_ids':['main'],'router_flags':{'main':['A']}}
        with mock.patch.object(base.hub.Handler,'current_account_profile',return_value=profile):
            data=json.loads(self.request('/api/file-manager/routers')[0]);self.assertEqual(data['routers'],[])
            with self.assertRaises(urllib.error.HTTPError) as error:self.action('connect')
            self.assertEqual(error.exception.code,403)
        self.execute.assert_not_called()

    def test_delegated_ssh_account_can_only_use_its_assigned_router(self):
        profile={'is_owner':False,'username':'operator','router_ids':['main'],'router_flags':{'main':['A','B']}}
        with mock.patch.object(base.hub.Handler,'current_account_profile',return_value=profile):
            self.assertEqual([r['id'] for r in json.loads(self.request('/api/file-manager/routers')[0])['routers']],['main'])
            self.action('connect')
            self.action('list',{'path':'/etc/config'})
            calls=self.execute.call_count
            with self.assertRaises(urllib.error.HTTPError) as error:self.action('connect',router='other')
            self.assertEqual(error.exception.code,403);self.assertEqual(calls,self.execute.call_count)


if __name__=='__main__':unittest.main()
