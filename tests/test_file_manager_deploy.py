"""Review the exact frozen local bundle through the installed file manager worker."""
from contextlib import nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
PREVIOUS=ROOT/'.local-hub/hub-language-s1260013'
CANDIDATE=ROOT/'.local-hub/hub-language-s1260014'


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    return module


class PasswordDependencyTests(unittest.TestCase):
    def test_uses_the_hub_runtime_and_installs_only_if_needed(self):
        installer=load('password_dependency_installer',ROOT/'scripts/install-hub-v126.py')
        with tempfile.TemporaryDirectory() as directory:
            app=Path(directory);runtime=app/'venv/bin/python';runtime.parent.mkdir(parents=True);runtime.touch()
            ok=SimpleNamespace(returncode=0)
            with mock.patch.object(installer,'APP',app),mock.patch.object(installer.subprocess,'run',return_value=ok) as run:
                installer.ensure_password_storage_dependency()
                self.assertEqual(run.call_count,1);self.assertEqual(run.call_args.args[0][0],str(runtime))
            with mock.patch.object(installer,'APP',app),mock.patch.object(installer.subprocess,'run',side_effect=[SimpleNamespace(returncode=1),ok,ok]) as run:
                installer.ensure_password_storage_dependency()
                self.assertEqual(run.call_args_list[1].args[0],[str(runtime),'-m','pip','install','cryptography'])
            with mock.patch.object(installer,'APP',app),mock.patch.object(installer.subprocess,'run',side_effect=[SimpleNamespace(returncode=1),SimpleNamespace(returncode=1)]):
                with self.assertRaises(ValueError):installer.ensure_password_storage_dependency()


@unittest.skipUnless(PREVIOUS.is_dir() and CANDIDATE.is_dir(),'frozen local bundles required')
class FileManagerUpgradeTests(unittest.TestCase):
    def test_signed_upgrade_works_with_old_updater_and_needs_no_extra_server_files(self):
        with tempfile.TemporaryDirectory(prefix='file-manager-upgrade-') as directory:
            root=Path(directory);app=root/'app';app.mkdir();state=root/'state';state.mkdir()
            for file in PREVIOUS.iterdir():
                if file.is_file():(app/file.name).write_bytes(file.read_bytes())
            (app/'hub_release.py').write_bytes((ROOT/'vps/hub_release.py').read_bytes())
            env={'OWRT_REMOTE_STATE_DIR':str(state)}
            if os.name=='nt':env['PATH']=str(Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin')+os.pathsep+os.environ['PATH']
            with mock.patch.dict(os.environ,env):
                old=load('installed_v126_r1_for_files',app/'owrt-remote-hub.py')
                installer=load('file_manager_local_installer',ROOT/'scripts/install-hub-v126.py')
                prior=json.loads((PREVIOUS/'hub-release.json').read_bytes())
                update=state/'panel-update';update.mkdir()
                old.hub_update_write(update/'trusted-release.json',json.dumps({'sequence':prior['sequence'],
                    'manifest_sha256':hashlib.sha256((PREVIOUS/'hub-release.json').read_bytes()).hexdigest()}).encode())
                private=state/'hub.db';private.write_bytes(b'preserved device credentials, names and groups')
                with mock.patch.object(installer,'APP',app):manager,files,info=installer.prepare(old,CANDIDATE)
                self.assertEqual(manager.remote_release,old.hub_update_release((CANDIDATE/'owrt-remote-hub.py').read_bytes()))
                real_run=subprocess.run
                def run(args,*pos,**kwargs):
                    if Path(args[0]).name in {'systemctl','systemd-run'}:return SimpleNamespace(returncode=0,stdout=b'',stderr=b'')
                    return real_run(args,*pos,**kwargs)
                with mock.patch.object(old,'hub_update_lock',side_effect=lambda *a,**k:nullcontext()),mock.patch.object(old,'hub_install_log_maintenance'),mock.patch.object(old,'hub_prune_log_maintenance_backups'),mock.patch.object(old,'hub_update_health',return_value=True),mock.patch.object(old.subprocess,'run',side_effect=run),mock.patch.object(old.time,'sleep'):
                    job=manager.start(manager.remote_revision)
                    self.assertEqual(old.run_hub_update_worker(job['id'],manager.directory,manager.target),0,old.hub_update_state(update))
                self.assertEqual(old.hub_update_trust(update)['sequence'],json.loads((CANDIDATE/'hub-release.json').read_bytes())['sequence'])
                self.assertEqual(private.read_bytes(),b'preserved device credentials, names and groups')
                for name,data in files.items():self.assertEqual((app/name).read_bytes(),data)
                installed=load('installed_v126_file_manager',app/'owrt-remote-hub.py')
                runtime=installed.App(state/'hub.db','session','agent','https://hub.example')
                self.assertTrue(callable(runtime.file_manager.execute))
                self.assertIn('fm-codearea',installed.hub_file_manager_module().ASSETS['css'])
                self.assertFalse((app/'file_manager.py').exists())
                self.assertTrue(callable(installed.hub_language_module().inject))
                self.assertIn('Interface language',str(installed.hub_language_module().ASSETS['catalog']))
                self.assertFalse((app/'hub_language.py').exists())
                csv = installed.signed_component('hub_import')
                self.assertTrue(callable(csv.export_routers))
                self.assertTrue(callable(csv.assign_entry_ports))


if __name__=='__main__':unittest.main()
