import unittest
from datetime import date, datetime
import bnf_weight_freshness_v1 as f
import bnf_market_state_v1 as m


class WeightFreshnessTest(unittest.TestCase):
    def test_month_rollover(self):
        self.assertTrue(f.month_current("2026-11-30", date(2026,12,18)))
        self.assertTrue(f.month_current("2026-12-31", date(2027,1,4)))
        self.assertFalse(f.month_current("2026-10-30", date(2026,12,18)))
        self.assertFalse(f.month_current("2026-12-31", date(2026,12,18)))
        self.assertFalse(f.month_current("bogus", date(2026,12,18)))

    def test_local_provenance_and_causal_clock(self):
        now = m.ist_to_ms(datetime(2026,12,18,9,15,tzinfo=m.IST))
        base = dict(schema="bnf_monthly_weights_v1", status="VALIDATED", as_of_date="2026-11-30",
                    source_pdf_sha256="a"*64, receipt_ms=now-1000)
        self.assertEqual("CURRENT_LOCAL_VALIDATED", f.local_status(base,now))
        for change, expected in [
            (dict(as_of_date="2026-10-30"), "STALE_MONTHLY_PUBLICATION"),
            (dict(as_of_date="2026-12-31"), "WEIGHTS_UNAVAILABLE"),
            (dict(receipt_ms=now+1), "PUBLICATION_RECEIPT_UNVERIFIED"),
            (dict(receipt_ms=0), "PUBLICATION_RECEIPT_UNVERIFIED"),
            (dict(source_pdf_sha256="not a hash"), "PUBLICATION_RECEIPT_UNVERIFIED"),
        ]:
            self.assertEqual(expected, f.local_status(dict(base,**change),now))
