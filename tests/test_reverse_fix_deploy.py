from unittest import mock
from tests import test_file_manager_deploy as base


class ReverseFixSignedUpgradeTests(base.FileManagerUpgradeTests):
    def setUp(self):
        patch=mock.patch.multiple(base,PREVIOUS=base.ROOT/'.local-hub/hub-language-s1260014',
                                 CANDIDATE=base.ROOT/'.local-hub/reverse-tunnel-s1260016')
        patch.start();self.addCleanup(patch.stop)
