"""Read-only bridge diagnostics distinguish missing and mismatched journals."""
import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('bridge_diagnostic',Path(__file__).resolve().parents[1]/'scripts/bridge-update-diagnostics.py')
diagnostic=importlib.util.module_from_spec(spec);spec.loader.exec_module(diagnostic)


class RefreshBridgeDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.state={'id':'campaign','target_revision':'a'*64,'phase':'complete','hub_token':'SECRET_TOKEN'}
        self.record={'schema':1,'stage':'ready','job_id':'job','campaign':'campaign','target_revision':'a'*64,'password':'SECRET_PASSWORD'}
        self.base={'stage':'ready','job_id':'job'}

    def test_matching_completed_campaign_passes_all_exact_entry_gates(self):
        report=diagnostic.refresh_bridge_checks(self.state,self.record,self.base,'a'*64)
        self.assertEqual(report['failed_checks'],[])
        self.assertTrue(all(report['checks'].values()))
        self.assertNotIn('SECRET',str(report))

    def test_missing_base_and_changed_hub_are_classified_separately(self):
        report=diagnostic.refresh_bridge_checks(self.state,self.record,{},'b'*64)
        self.assertEqual(set(report['failed_checks']),{'base_bridge_ready','bridge_job_ids_match','bridge_revision_matches_installed'})
        self.assertNotIn('SECRET',str(report))

    def test_mismatched_campaign_and_revision_are_not_reported_as_password_errors(self):
        self.record.update(campaign='other',target_revision='b'*64)
        report=diagnostic.refresh_bridge_checks(self.state,self.record,self.base,'a'*64)
        self.assertEqual(set(report['failed_checks']),{'bridge_campaign_matches','bridge_revision_matches_state','bridge_revision_matches_installed'})
        self.assertNotIn('password',str(report))


if __name__=='__main__':unittest.main()
