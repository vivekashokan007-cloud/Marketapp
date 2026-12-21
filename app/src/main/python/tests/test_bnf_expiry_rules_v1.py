"""Pins the expiry timing facts verified from SEBI circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026 (15 Oct 2026,
effective 7 Dec 2026): expiring index derivatives cease trading 15:30 IST on expiry day. Our unattended market-exit
deadline must therefore stay strictly before 15:30. Settlement-hold is NOT implemented (see docs)."""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402

EXPIRING_INDEX_CEASE_IST_MIN = 15 * 60 + 30


class ExpiryDeadline(unittest.TestCase):
    def test_market_exit_deadline_precedes_expiring_index_cessation(self):
        for expiry in ("2026-12-29", "2027-01-26"):
            dl = ms.ms_to_ist(plans.pre_expiry_deadline_ms(expiry))
            self.assertEqual(dl.strftime("%Y-%m-%d"), expiry)
            self.assertLess(dl.hour * 60 + dl.minute, EXPIRING_INDEX_CEASE_IST_MIN)
            self.assertEqual((dl.hour, dl.minute), (15, 15))

    def test_no_settlement_hold_path_exists(self):
        self.assertFalse(any("SETTLEMENT_HOLD" in n.upper() for n in dir(plans)))


if __name__ == "__main__":
    unittest.main()
