"""Local v126 install/rollback keeps device data and signed-update trust."""
import hashlib
import json
from unittest import mock
from tests import test_local_port_check_install as base

spec=base.importlib.util.spec_from_file_location('local_v126_install',base.base.ROOT/'scripts/install-hub-v126.py')
install=base.importlib.util.module_from_spec(spec);spec.loader.exec_module(install)
hub=base.base.hub


class V126HubInstallTests(base.LocalSignedPortFixTests):
    def setUp(self):
        super().setUp()
        self.target=self.root/'owrt-remote-hub.py'
        self.target.write_bytes(base.base.SOURCE)
        self.directory=self.root/'panel-update';self.directory.mkdir()
        self.manager=hub.HubUpdateManager(self.target,self.directory)
        self.backups=self.root/'backups';self.backups.mkdir()
        for name,value in (('APP',self.target.parent),('STATE',self.root),('BACKUPS',self.backups)):
            patch=mock.patch.object(install,name,value);patch.start();self.addCleanup(patch.stop)

    def prepare_local(self,bundle):
        with mock.patch.object(hub,'HubUpdateManager',return_value=self.manager):
            return install.prepare(hub,bundle)

    def confirmed_install(self):
        manager,files,info=self.prepare_local(self.bundle())
        backup,plan=install.backup_files(hub,files,info,manager.remote_revision)
        with mock.patch.object(hub.subprocess,'run'),mock.patch.object(hub.time,'sleep'):
            job=manager.start(manager.remote_revision)
            plan['job']=job['id'];hub.hub_update_write(backup/'plan.json',json.dumps(plan).encode())
            self.assertEqual(hub.run_hub_update_worker(job['id'],self.directory,self.target),0)
        return backup,plan

    def test_confirmed_local_rollback_restores_code_and_keeps_trusted_floor(self):
        private=self.root/'hub.db';private.write_bytes(b'card names, keys and current TLS profiles')
        backup,plan=self.confirmed_install()
        trust=hub.hub_update_trust(self.directory)
        with mock.patch.object(hub.subprocess,'run'):
            install.rollback(hub,backup)
        self.assertEqual(self.target.read_bytes(),base.base.SOURCE)
        self.assertEqual(hub.hub_update_trust(self.directory),trust)
        self.assertEqual(private.read_bytes(),b'card names, keys and current TLS profiles')
        self.prepare_local(self.root/'bundle') # same reviewed update remains installable

    def test_local_rollback_rejects_later_code_edits(self):
        backup,_=self.confirmed_install()
        self.target.write_bytes(b'operator changed code')
        with mock.patch.object(hub.subprocess,'run') as run,self.assertRaisesRegex(ValueError,'changed after'):
            install.rollback(hub,backup)
        run.assert_not_called()

    def test_missing_cfg_client_after_failed_reload_does_not_block_tls_control_fix(self):
        row={'vless_port':8445,'transport_security':'tls','vless_uuid':'a','ssh_vless_uuid':'b'}
        install.require_tls_profiles([row],{'inbounds':[]})
        config={'inbounds':[{'port':8445,'protocol':'vless','settings':{'clients':[{'id':'a'}]},
            'streamSettings':{'security':'tls'}}]}
        install.require_tls_profiles([row],config)
        config['inbounds'][0]['streamSettings']['security']='none'
        with self.assertRaises(ValueError):install.require_tls_profiles([row],config)
        with self.assertRaises(ValueError):install.require_tls_profiles([{**row,'transport_security':'none'}],{'inbounds':[]})


class V125UpgradeCompatibilityTests(base.unittest.TestCase):
    def test_already_installed_v125_worker_accepts_v126_signed_components(self):
        from pathlib import Path
        import tempfile,os,sys
        if os.name=='nt':
            git_bin=Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin'
            patch=mock.patch.dict(os.environ,{'PATH':str(git_bin)+os.pathsep+os.environ['PATH']})
            patch.start();self.addCleanup(patch.stop)
        root=base.base.ROOT
        previous=root/'.local-hub/port-check-s1250016'
        bundle=root/'.local-hub/v126-local-s1260001/hub'
        if not previous.is_dir() or not bundle.is_dir():self.skipTest('local reviewed sources not available')
        with tempfile.TemporaryDirectory() as directory:
            state=Path(directory)/'state';state.mkdir()
            app=Path(directory)/'app';app.mkdir()
            for source in previous.iterdir():
                if source.is_file():(app/source.name).write_bytes(source.read_bytes())
            (app/'hub_release.py').write_bytes((root/'vps/hub_release.py').read_bytes())
            spec=base.importlib.util.spec_from_file_location('installed_v125_for_v126',app/'owrt-remote-hub.py')
            old=base.importlib.util.module_from_spec(spec);sys.modules[spec.name]=old
            with mock.patch.dict(os.environ,{'OWRT_REMOTE_STATE_DIR':str(state)}):spec.loader.exec_module(old)
            with mock.patch.object(install,'APP',app):manager,files,info=install.prepare(old,bundle)
            manager.directory.mkdir(parents=True,exist_ok=True)
            from contextlib import nullcontext
            from types import SimpleNamespace
            real_run=old.subprocess.run
            def run(args,*pos,**kwargs):
                if Path(args[0]).name in ('systemctl','systemd-run'):return SimpleNamespace(returncode=0,stdout=b'',stderr=b'')
                return real_run(args,*pos,**kwargs)
            with mock.patch.object(old,'hub_update_lock',side_effect=lambda *a,**k:nullcontext()), \
                 mock.patch.object(old,'hub_install_log_maintenance'),mock.patch.object(old,'hub_prune_log_maintenance_backups'), \
                 mock.patch.object(old,'hub_update_health',return_value=True),mock.patch.object(old.subprocess,'run',side_effect=run), \
                 mock.patch.object(old.time,'sleep'):
                job=manager.start(manager.remote_revision)
                result=old.run_hub_update_worker(job['id'],manager.directory,manager.target)
            self.assertEqual(result,0,old.hub_update_state(manager.directory))
            self.assertEqual(old.hub_update_trust(manager.directory)['sequence'],1260001)
            for name,data in files.items():self.assertEqual((app/name).read_bytes(),data)
