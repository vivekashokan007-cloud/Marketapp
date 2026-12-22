"""2027 rollover: what is ready, what still fails closed, and that only the official holiday entry is missing.

The holiday list below is SYNTHETIC (test only). It is never a source for production dates: the NSE 2027 F&O circular was
not published when this was written (2026-12-22). Lot size 30 for the 2027-01-25 and 2027-02-23 BNF monthlies was
read from the broker's contract listing on that date.
"""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bnf_premium_forecaster_v1 as forecast  # noqa: E402
import ev_v12_calendar as cal  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

SYNTHETIC = cal.Calendar(cal.NSE_HOLIDAYS_2026 + ("2027-01-26",), (2026, 2027))
JANUARY, FEBRUARY = "2027-01-25", "2027-02-23"


def horizons(day, expiry, calendar):
    return forecast.projection_horizons(int(cal.ist_dt(day, 10, 0).timestamp() * 1000), expiry, calendar)


class Rollover2027(unittest.TestCase):
    def test_production_still_refuses_until_the_official_list_is_registered(self):
        if 2027 in cal.COVERED_YEARS:
            entry = cal.HOLIDAY_AUTHORITIES[2027]
            self.assertRegex(entry["circular"], r"^NSE/FAOP/\d+$")
            self.assertRegex(entry["pdf_sha256"] or "", r"^[0-9a-f]{64}$")
            self.assertIn("2027-01-26", entry["holidays"])       # agrees with the listed 2027-01-25 expiry
            return
        for h in horizons(date(2026, 12, 30), JANUARY, cal.DEFAULT_CALENDAR).values():
            self.assertEqual(h["status"], "REFUSED")
            self.assertIn("CALENDAR_YEAR_NOT_COVERED", h["reason"])

    def test_january_expiry_needs_only_the_holiday_list(self):
        for day in (date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 4), date(2027, 1, 22)):
            result = horizons(day, JANUARY, SYNTHETIC)
            self.assertTrue(result)
            self.assertEqual({h["status"] for h in result.values()}, {"OK"}, day)
            fees.rates_for(day)
        fees.rates_for(JANUARY)

    def test_february_expiry_also_needs_only_the_holiday_list(self):
        # SEBI 15 Oct 2026 para 4.2.4: 15:45, and 15:30 for the expiring contract, with no change on 2027-02-08.
        for day in (date(2026, 12, 30), date(2027, 1, 27), date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 22)):
            result = horizons(day, FEBRUARY, SYNTHETIC)
            self.assertTrue(result)
            self.assertEqual({h["status"] for h in result.values()}, {"OK"}, day)
        fees.rates_for(FEBRUARY)


if __name__ == "__main__":
    unittest.main()
