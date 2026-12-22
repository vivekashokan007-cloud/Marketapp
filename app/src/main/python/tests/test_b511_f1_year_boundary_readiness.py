"""b511 F1 — 2027 readiness WITHOUT 2027 data.

Pins the current fail-closed behaviour at the year boundary and characterises what a genuine
data-only extension must and must not change. Every 2027 calendar used below is SYNTHETIC
(test-only, labelled) and exists only to exercise mechanics; it is not a holiday source.
"""
import os
import sys
import unittest
from datetime import date
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import ev_v12_calendar as CAL  # noqa: E402
import ev_v12_fees as FEES  # noqa: E402
import ev_v12_calibration as CB  # noqa: E402
import contract_lot_table as CLT  # noqa: E402
import paper_buying_research as X1  # noqa: E402

X1_DIGEST = "10a6b086f1ceefbccd6d6f8a87dacda5eca29818b1c2a999c649bbdb6dad0daa"
FEE_V = "ev_v12_fee_teacher_v2_dated_20261013"
CAL_RULE = "ev_v12_nse_cal_nf_weekly_tue_prev_session_v1"
# SYNTHETIC test-only holidays (NOT NSE data): force a cross-year expiry adjustment.
SYNTHETIC_2027 = ("2027-01-01", "2027-01-04", "2027-01-05")


def synthetic_extended():
    return CAL.Calendar(holidays=CAL.NSE_HOLIDAYS_2026 + SYNTHETIC_2027, covered_years=(2026, 2027))


class FrozenIdentities(unittest.TestCase):
    def test_frozen_strings(self):
        self.assertEqual(X1.DIGEST, X1_DIGEST)
        self.assertEqual(FEES.FEE_CONTRACT_VERSION, FEE_V)
        self.assertEqual(CAL.CALENDAR_RULE_VERSION, CAL_RULE)
        self.assertEqual(CAL.COVERED_YEARS, (2026,))
        self.assertEqual(CAL.DEFAULT_CALENDAR.version, CAL_RULE + ":2026")

    def test_protocol_digest_does_not_bind_covered_years(self):
        # A data-only extension changes cal.version; the frozen X1 protocol must not depend on it.
        import json
        blob = json.dumps(X1.PROTOCOL, sort_keys=True)
        self.assertNotIn(CAL.DEFAULT_CALENDAR.version, blob)
        self.assertNotIn(":2026", blob)


class FailClosedToday(unittest.TestCase):
    def test_calendar_refuses_2027(self):
        cal = CAL.DEFAULT_CALENDAR
        for fn in (lambda: cal.is_session("2027-01-04"), lambda: cal.next_session("2026-12-31"),
                   lambda: cal.prev_session("2027-01-04"), lambda: cal.nf_front_expiry("2026-12-30")):
            with self.assertRaises(CAL.CalendarUnavailable):
                fn()
        self.assertTrue(cal.is_session("2026-12-31"))

    def test_fees_cover_reviewed_rollover_window_then_refuse(self):
        december = FEES.rates_for("2026-12-31")
        for day in ("2027-01-01", "2027-01-25", "2027-02-23", "2027-02-28"):
            january = FEES.rates_for(day)
            self.assertEqual({k: v for k, v in january.items() if k != "rate_date"},
                             {k: v for k, v in december.items() if k != "rate_date"})
        with self.assertRaises(FEES.FeeUnavailable) as e:
            FEES.rates_for("2027-03-01")
        self.assertEqual(str(e.exception), "FEE_DATE_OUTSIDE_RATE_TABLE")

    def test_dte_coverage_marks_cross_year_interval_incomplete(self):
        cov = CLT.calendar_coverage_for_interval("2026-12-29", "2027-01-05", holidays=CAL.NSE_HOLIDAYS_2026)
        self.assertFalse(cov["coverage_ok"])
        self.assertEqual(cov["missing_years"], ["2027"])
        self.assertEqual(cov["dte_basis"], "nse_trading_calendar_incomplete")

    def test_kotlin_rule_b_calendar_is_2026_only_and_matches_python(self):
        kt = os.path.join(HERE, "..", "..", "java", "com", "marketradar", "app", "RuleBExitPolicy.kt")
        with open(kt, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('NseHolidayAuthority.isSession(d) ?: throw CalendarUnavailable("CALENDAR_YEAR_NOT_COVERED")', text)
        with open(os.path.join(os.path.dirname(kt), "NseHolidayAuthority.kt"), encoding="utf-8") as fh:
            generated = fh.read()
        for h in CAL.NSE_HOLIDAYS_2026:
            self.assertIn('"%s"' % h, generated)


class ExtensionMechanics(unittest.TestCase):
    """Uses SYNTHETIC holidays only to prove the rule handles a year boundary."""

    def test_cross_year_sessions_and_expiry_adjustment(self):
        cal = synthetic_extended()
        self.assertEqual(cal.version, CAL_RULE + ":2026,2027")
        self.assertEqual(cal.next_session("2026-12-31"), date(2027, 1, 6))
        self.assertEqual(cal.prev_session("2027-01-06"), date(2026, 12, 31))
        # Tue 2027-01-05 holiday -> previous session crosses into 2026.
        self.assertEqual(cal.nf_expiry_for_week("2027-01-04"), date(2026, 12, 31))
        self.assertEqual(cal.nf_front_expiry("2026-12-30"), date(2026, 12, 31))
        # Trading clock spans the boundary: Thu 31 Dec 15:00 -> Wed 6 Jan 09:45 = 30 + 30 min.
        s = cal.trading_seconds(CAL.ist_dt(date(2026, 12, 31), 15, 0), CAL.ist_dt(date(2027, 1, 6), 9, 45))
        self.assertEqual(s, 3600.0)
        # The rule string is unchanged: an extension is data-only.
        self.assertTrue(cal.version.startswith(CAL.CALENDAR_RULE_VERSION + ":"))

    def test_x1_journal_survives_covered_year_extension_without_reset(self):
        state = X1.new_state(1792900000000, "2.6.80")
        self.assertEqual(state["block"]["calendar_version_at_start"], CAL_RULE + ":2026")
        with mock.patch.object(X1, "DEFAULT_CALENDAR", synthetic_extended()):
            X1._check_state(state)   # continuity binds the RULE string, not the covered-year list
        bad = dict(state, block=dict(state["block"], calendar_rule_version="other_rule_v2"))
        with self.assertRaises(X1._Stop):
            X1._check_state(bad)

    def test_calibration_exact_calendar_version_starves_after_extension(self):
        """Characterises the compatibility gap the F1 design must close (not fixed here)."""
        import test_ev_v12_calibration as T
        cal = CAL.DEFAULT_CALENDAR
        obs = T.full()["observations"]
        at = CAL.ist_dt(date(2026, 9, 10), 9, 0)
        latest = CB.expected_latest_finalized_expiry(cal, at)
        sub = [o for o in obs if o["expiry"] <= latest.isoformat()]
        pub, _ = CB.build_publication(sub, R=T.full()["R_train"], R_source="t",
                                      available_at=at.isoformat(), retrospective_seed=True, cal=cal)
        self.assertEqual(CB.validate_publication(pub, now_dt=at, cal=cal)[1], "OK")
        self.assertEqual(CB.validate_publication(pub, now_dt=at, cal=synthetic_extended())[1],
                         "NO_CALIBRATION_CALENDAR_MISMATCH")

    def test_observation_identity_binds_calendar_version(self):
        # Re-keying old observations under a new calendar identity would duplicate them;
        # the design keeps historical identities immutable and dedupes on the pre-extension key.
        o = {"tau": 0.5, "calendar_version": CAL_RULE + ":2026"}
        self.assertNotEqual(CB.observation_identity(o),
                            CB.observation_identity(dict(o, calendar_version=CAL_RULE + ":2026,2027")))


class LotAuthority(unittest.TestCase):
    def test_lot_authority_is_open_ended_and_fails_closed_without_table(self):
        win = CLT.supported_project_data_window()
        self.assertIsNone(win.get("end"))          # current circulars carry no end date
        self.assertTrue(win.get("fail_closed_outside"))
        saved = dict(CLT._TABLE_CACHE) if isinstance(CLT._TABLE_CACHE, dict) else CLT._TABLE_CACHE
        try:
            CLT._TABLE_CACHE = dict(CLT._EMBEDDED_TABLE)
            r = CLT.resolve_contract_lot("NIFTY", "2027-01-05", expiry="2027-01-05")
            self.assertIsNone(r.get("lot_size"))
        finally:
            CLT._TABLE_CACHE = saved


if __name__ == "__main__":
    unittest.main()
