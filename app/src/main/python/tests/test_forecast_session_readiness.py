import importlib.util
from pathlib import Path
import unittest
p=Path(__file__).resolve().parents[5]/'tools/forecast_readiness.py'
spec=importlib.util.spec_from_file_location('forecast_readiness',p)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
class SessionReadiness(unittest.TestCase):
    def test_monday_has_reviewed_calendar_fees_and_a_separate_rollover_warning(self):
        result=module.session_calendar_fees('2026-12-14')
        self.assertTrue(result['ready'])
        self.assertFalse(result['continuity_30_days']['ready'])
        self.assertEqual(result['continuity_30_days']['publication_date'],'2026-12-29')
    def test_unknown_2027_and_weekends_remain_refused(self):
        self.assertFalse(module.session_calendar_fees('2027-01-04')['ready'])
        self.assertFalse(module.session_calendar_fees('2026-12-13')['ready'])
