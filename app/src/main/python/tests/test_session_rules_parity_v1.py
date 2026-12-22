"""Cross-language parity (review 2026-12-07 item 1): Python asserts the same fixture Kotlin's SessionRulesParityTest asserts, across the
regime boundaries R0|R1 (2026-07-31|08-03), R1|R2 (2026-12-04|12-07) and R2|R2b (2027-02-07|08)."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import ev_v12_calendar as cal  # noqa: E402

FIXTURE = os.path.join(HERE, "..", "..", "..", "test", "resources", "session_rules", "parity_cases.json")


class Parity(unittest.TestCase):
    def test_every_fixture_case(self):
        with open(FIXTURE) as fh:
            doc = json.load(fh)
        self.assertGreaterEqual(len(doc["cases"]), 30)
        for c in doc["cases"]:
            if c["close_minute"] is None:
                with self.assertRaises(cal.CalendarUnavailable):
                    cal.derivative_close_s(c["date"], c["contract_expiry"])
                continue
            secs, rule = cal.derivative_close_s(c["date"], c["contract_expiry"])
            self.assertEqual(secs, c["close_minute"] * 60, c)
            self.assertTrue(rule.startswith(c["regime"]), (rule, c))

    def test_boundaries_flip_exactly_where_kotlin_flips(self):
        f = lambda d, e=None: cal.derivative_close_s(d, e)[0] // 60
        self.assertEqual((f("2026-07-31"), f("2026-08-03")), (930, 940))
        self.assertEqual((f("2026-12-04"), f("2026-12-07")), (940, 945))
        self.assertEqual((f("2026-12-04", "2026-12-04"), f("2026-12-07", "2026-12-07")), (940, 930))     # expiring: 15:40 then 15:30
        # SEBI 15 Oct 2026 para 4.2.4 + 6.1/6.2: only para 4.8 (cash order carry-forward) starts on 2027-02-08.
        self.assertEqual((f("2027-02-05"), f("2027-02-08")), (945, 945))
        self.assertEqual((f("2027-02-23", "2027-02-23"), f("2027-02-22", "2027-02-23")), (930, 945))
        with self.assertRaises(cal.CalendarUnavailable):
            f("2026-12-05")                                   # gap between regimes: still unknown, never a default


if __name__ == "__main__":
    unittest.main()
