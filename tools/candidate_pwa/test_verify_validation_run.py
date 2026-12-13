import copy
import unittest
from verify_validation_run import validate
class ValidationRun(unittest.TestCase):
    def setUp(self):
        self.run=dict(id=123,head_sha='a'*40,status='completed',conclusion='success',head_repository=dict(full_name='owner/repo'),path='.github/workflows/six-batch-validation.yml')
    def check(self,run):return validate(run,native_sha='a'*40,run_id=123,repository='owner/repo')
    def test_exact_success_is_accepted(self):self.assertEqual(self.check(self.run)['validation_run_id'],123)
    def test_failed_cancelled_pending_wrong_source_fork_and_wrong_workflow_are_rejected(self):
        for change in [dict(conclusion='failure'),dict(conclusion='cancelled'),dict(status='in_progress'),dict(head_sha='b'*40),dict(id=124),dict(head_repository=dict(full_name='other/repo')),dict(path='.github/workflows/unrelated.yml')]:
            with self.subTest(change=change),self.assertRaises(ValueError):self.check(dict(self.run,**change))
