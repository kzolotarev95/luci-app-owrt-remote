"""The 8443 -> 8445 UFW regression, without changing the host firewall."""
import argparse
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from tests.hub_http_fixture import hub, ROOT


def config(*ports):
    return {'inbounds': [{'tag': 'owrt-remote-vless' if i == 0 else 'owrt-remote-vless-port-'+str(port),
                         'protocol': 'vless', 'port': port} for i,port in enumerate(ports)]}


class ReverseFirewallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root/'etc/ufw').mkdir(parents=True)
        (self.root/'root').mkdir()
        (self.root/'etc/ufw/ufw.conf').write_text('ENABLED=yes\n')
        self.rules = self.root/'etc/ufw/user.rules'
        self.rules.write_text('-A ufw-user-input -p tcp --dport 8443 -j ACCEPT\n')

    def test_listener_port_is_missing_despite_valid_loopback_tls(self):
        audit = hub.reverse_firewall_audit(config(8445), self.root)
        self.assertEqual(audit['missing'], [8445])
        self.assertTrue(audit['active'])
        self.assertEqual(hub.reverse_firewall_audit(config(8443),self.root)['missing'], [])

    def test_scoped_allow_ranges_and_comments_are_preserved(self):
        self.rules.write_text('-A ufw-user-input -s 100.64.0.0/10 -p tcp --dport 8445 -j ACCEPT\n'
                              '-A ufw-user-input -p tcp -m multiport --dports 9000:9010,9443 -j ACCEPT # Hub\n')
        self.assertEqual(hub.reverse_firewall_audit(config(8445,9005,9443),self.root)['missing'], [])

    def test_inactive_firewall_does_not_get_enabled(self):
        (self.root/'etc/ufw/ufw.conf').write_text('ENABLED=no\n')
        audit = hub.reverse_firewall_audit(config(8445),self.root)
        self.assertFalse(audit['active']);self.assertEqual(audit['missing'],[])

    def test_established_only_udp_and_explicit_deny_do_not_authorize_new_tcp(self):
        self.rules.write_text('-A ufw-user-input -p udp --dport 8445 -j ACCEPT\n'
                              '-A ufw-user-input -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT\n')
        self.assertEqual(hub.reverse_firewall_audit(config(8445),self.root)['missing'],[8445])
        self.rules.write_text('-A ufw-user-input -p tcp --dport 8445 -j DROP\n')
        self.assertEqual(hub.reverse_firewall_audit(config(8445),self.root)['blocked'],[8445])

    def test_only_hub_listeners_are_opened_and_failure_keeps_old_xray_cfg(self):
        current = config(8445)
        current['inbounds'] += [{'tag':'entry-main','protocol':'tunnel','port':18080},
                                {'tag':'3xui','protocol':'vless','port':4443}]
        self.assertEqual(hub.reverse_listener_ports(current),[8445])
        with mock.patch.object(hub,'reverse_firewall_audit',return_value=hub.reverse_firewall_audit(current,self.root)):
            with self.assertRaisesRegex(ValueError,'8445/tcp'):hub.check_reverse_firewall(current)
            target=self.root/'config.json'; target.write_text(json.dumps(current))
            with mock.patch.dict(hub.os.environ,{'OWRT_REMOTE_XRAY_CONFIG':str(target)}), mock.patch.object(hub,'check_vps_xray_ports'), mock.patch.object(hub.subprocess,'run') as run:
                with self.assertRaises(ValueError):hub.restart_vps_xray()
                run.assert_not_called()

    def cli(self, apply=False, rollback=None, fail_port=None):
        actual_path = Path
        def path(value):
            value = str(value)
            return self.root/value.lstrip('/') if value.startswith(('/etc/ufw','/root')) else actual_path(value)
        cfg=self.root/'config.json';cfg.write_text(json.dumps(config(8445)))
        args=argparse.Namespace(apply=apply,rollback=rollback,config=cfg)
        audit=hub.reverse_firewall_audit
        calls=[]
        def run(command,**kwargs):
            calls.append(command)
            port=int(command[command.index('allow')+1].split('/')[0])
            if fail_port == port:raise OSError('fixture failure')
            line=f'-A ufw-user-input -p tcp --dport {port} -j ACCEPT\n'
            self.rules.write_text(self.rules.read_text().replace(line,'') if 'delete' in command else self.rules.read_text()+line)
        with mock.patch.object(hub,'Path',side_effect=path), mock.patch.object(hub.os,'geteuid',create=True,return_value=0), mock.patch.object(hub,'reverse_firewall_audit',side_effect=lambda c,**kw:audit(c,self.root,**kw)), mock.patch.object(hub.subprocess,'run',side_effect=run):
            hub.cmd_reverse_firewall(args)
        return calls

    def test_explicit_repair_is_minimal_idempotent_and_can_be_rolled_back(self):
        before=self.rules.read_bytes()
        calls=self.cli(apply=True)
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0],['ufw','allow','8445/tcp','comment','OWRT Hub reverse TLS'])
        self.assertEqual(self.cli(apply=True),[])
        backup=next((self.root/'root').glob('*.json'))
        calls=self.cli(rollback=str(backup))
        self.assertIn('delete',calls[0]);self.assertEqual(self.rules.read_bytes(),before)

    def test_explicit_deny_never_gets_overridden(self):
        self.rules.write_text('-A ufw-user-input -p tcp --dport 8445 -j DROP\n')
        with self.assertRaisesRegex(ValueError,'запрет'):self.cli(apply=True)

    def test_installer_prepares_inactive_ufw_without_enabling_it(self):
        conf=self.root/'etc/ufw/ufw.conf';conf.write_text('ENABLED=no\n')
        self.assertEqual(len(self.cli(apply=True)),1)
        self.assertEqual(conf.read_text(),'ENABLED=no\n')

    def test_rollback_refuses_later_firewall_edits(self):
        self.cli(apply=True)
        backup=next((self.root/'root').glob('*.json'))
        self.rules.write_text(self.rules.read_text()+'# later manual edit\n')
        with self.assertRaisesRegex(ValueError,'изменены'):self.cli(rollback=str(backup))

    def test_fresh_installer_uses_config_derived_ports_and_checks_errors(self):
        source=(ROOT/'vps/install-vps.sh').read_text(encoding='utf-8')
        block=source.split('open_firewall() {',1)[1].split('\n}',1)[0]
        self.assertIn('reverse-firewall --apply || die',block)
        self.assertNotIn('ufw allow 8443',block)
        self.assertNotIn('ufw allow 8445',block)

    def test_installer_provisions_reverse_firewall_even_with_reality_sni(self):
        # A mixed TLS+Reality Hub still needs its public TLS port opened in UFW.
        # The Reality listener is loopback and the audit already skips it, so
        # the installer must not skip reverse-firewall when Reality SNI is set.
        source=(ROOT/'vps/install-vps.sh').read_text(encoding='utf-8')
        block=source.split('open_firewall() {',1)[1].split('\n}',1)[0]
        self.assertIn('reverse-firewall --apply || die',block)
        self.assertNotIn('if [ -z "${OWRT_REMOTE_REALITY_SNI',block)
