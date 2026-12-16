"""Audit CP3-B: date- and contract-aware session rules, enforced research-clock authorization, final-hour management and the
explicit expiry-day endpoints. Fixtures are the labelled SYNTHETIC / re-timed real Dec-4 captures used by the lifecycle tests."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bnf_cp2_testlib import T0, synthetic_artifact  # noqa: E402
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_expiry_v1 as expiry  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_calendar as cal  # noqa: E402
from test_bnf_paper_cycle_v1 import BULL, EXPIRY, SESSION, OVERNIGHT_SHARE, artifacts, settings  # noqa: E402

RESEARCH = "DEVICE_POLL_CLOCK_RESEARCH_PROXY"
STEP = 300_000


def research_artifacts():
    return {EXPIRY: {"60m": synthetic_artifact(se, BULL, horizon="60m", evidence_time_basis=RESEARCH),
                     **{h: synthetic_artifact(se, BULL, horizon=h, overnight_variance_share=OVERNIGHT_SHARE, evidence_time_basis=RESEARCH)
                        for h in ("sessions_1", "sessions_2")}}}


def at(day, h, m, s=0):
    return ms.ist_to_ms(datetime(2026, 12, day, h, m, s, tzinfo=ms.IST))


class SessionRules(unittest.TestCase):
    def test_close_depends_on_the_date_and_on_whether_the_contract_is_expiring(self):
        f = cal.derivative_close_s
        self.assertEqual(f("2026-12-04"), (15 * 3600 + 40 * 60, "R1_2026_08_03_TO_2026_12_04"))
        self.assertEqual(f("2026-12-04", "2026-12-04"), (15 * 3600 + 40 * 60, "R1_2026_08_03_TO_2026_12_04"))     # R1: the EXPIRING contract also runs to 15:40
        self.assertEqual(f("2026-07-31"), (15 * 3600 + 30 * 60, "R0_UNTIL_2026_07_31"))
        self.assertEqual(f("2026-12-07"), (15 * 3600 + 45 * 60, "R2_SEBI_2026_10_15_FROM_2026_12_07"))
        self.assertEqual(f("2026-12-29", "2026-12-29")[0], 15 * 3600 + 30 * 60)           # expiring contract, its own expiry day
        self.assertEqual(f("2026-12-29", "2027-01-26")[0], 15 * 3600 + 45 * 60)           # a LATER contract on that same day
        self.assertEqual(cal.expiring_contract_close("2026-12-29").strftime("%H:%M"), "15:30")
        self.assertEqual(expiry.expiry_close_ms("2026-12-29"), at(29, 15, 30))

    def test_variance_clock_is_unchanged_so_existing_artifacts_are_not_reinterpreted(self):
        c = cal.Calendar()
        self.assertEqual(c.version, "ev_v12_nse_cal_nf_weekly_tue_prev_session_v1:2026")
        t0 = datetime(2026, 12, 7, 15, 0, tzinfo=cal.IST)
        t1 = datetime(2026, 12, 7, 15, 44, tzinfo=cal.IST)          # inside the 15:45 execution window, outside the cash session
        self.assertEqual(c.trading_seconds(t0, t1), 30 * 60)         # variance accrues only to the 15:30 cash close
        self.assertEqual(cal.SESSION_SECONDS, 22500)


class ResearchClock(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cp3b_")
        write_device_files(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def cycle(self, now, arts, **over):
        entry.write_artifacts(self.root, SESSION, arts, provenance="SYNTHETIC_TEST_ARTIFACTS") if arts is not None else None
        return json.loads(entry.cycle_json(self.root, json.dumps(settings(**over)), now))

    def test_unauthorized_research_clock_forecast_cannot_drive_a_recommendation(self):
        r = self.cycle(T0, research_artifacts(), allow_research_clock_forecast_artifacts=False)
        card = r["card"]
        self.assertNotEqual(card["action"], "ENTER")
        refusals = json.dumps(card["horizon_refusals"])
        self.assertIn("FORECAST_ARTIFACT_RESEARCH_CLOCK_NOT_AUTHORIZED", refusals)
        self.assertEqual(card["forecast_clock_authorization"], "RESEARCH_CLOCK_FORECAST_NOT_AUTHORIZED")
        self.assertEqual(plans.plan_overview(entry.store_dir(self.root)) if os.path.isdir(entry.store_dir(self.root)) else [], [])

    def test_authorized_research_clock_forecast_is_used_and_labelled(self):
        r = self.cycle(T0, research_artifacts(), allow_research_clock_forecast_artifacts=True)
        self.assertEqual(r["card"]["action"], "ENTER")
        self.assertEqual(r["card"]["forecast_clock_authorization"],
                         "RESEARCH_CLOCK_FORECAST_PERMITTED_EXECUTION_STILL_REQUIRES_BROKER_SNAPSHOT_V3")

    def test_exits_keep_working_when_authorization_is_withdrawn_mid_position(self):
        r = self.cycle(T0, research_artifacts(), allow_research_clock_forecast_artifacts=True)
        self.assertEqual(r["card"]["action"], "ENTER")
        did = r["decision_id"]
        fill = plans._read(entry.store_dir(self.root))["plans"][0]["admission"]["fills"][0]
        now = T0 + 9 * STEP                                              # 14:50: inside the final hour
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, now, points_by_key={fill["instrument_key"]: 600.0}))
        out = self.cycle(now, None, allow_research_clock_forecast_artifacts=False)
        self.assertEqual(out["card"]["action"], "WAIT")
        a = out["actions"][0]
        self.assertEqual(a["trigger"], "EXIT_TARGET", a)
        self.assertEqual(a["continuation_unavailable"], "FORECAST_ARTIFACT_RESEARCH_CLOCK_NOT_AUTHORIZED")
        self.assertEqual(plans.plan_overview(entry.store_dir(self.root))[0]["status"], "CLOSED")


    def test_hard_exit_survives_failed_optional_clock_diagnostic(self):
        from unittest.mock import patch
        r = self.cycle(T0, research_artifacts(), allow_research_clock_forecast_artifacts=True)
        self.assertEqual(r["card"]["action"], "ENTER")
        fill = plans._read(entry.store_dir(self.root))["plans"][0]["admission"]["fills"][0]
        now = T0 + 9 * STEP
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, now,
                           points_by_key={fill["instrument_key"]: 600.0}))
        with patch.object(entry, "_continuation_artifact_choice", side_effect=ValueError("metadata invalid")):
            out = self.cycle(now, None, allow_research_clock_forecast_artifacts=False)
        a = out["actions"][0]
        self.assertEqual(a["trigger"], "EXIT_TARGET", a)
        self.assertEqual(a["continuation_unavailable"], "PROTECTION_DIAGNOSTIC_UNAVAILABLE")
        self.assertEqual(plans.plan_overview(entry.store_dir(self.root))[0]["status"], "CLOSED")


class FinalHour(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cp3b_fh_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        r = json.loads(entry.cycle_json(self.root, json.dumps(settings()), T0))
        self.did = r["decision_id"]
        self.fill = plans._read(entry.store_dir(self.root))["plans"][0]["admission"]["fills"][0]

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def cycle(self, now, **over):
        return json.loads(entry.cycle_json(self.root, json.dumps(settings(**over)), now))

    def test_open_position_is_reassessed_every_poll_through_the_final_hour_and_after_15_30(self):
        rows = []
        for k in (10, 12, 14, 18, 20):                                      # 14:55 ... 15:45-ish polls (non-expiring contract)
            now = T0 + k * STEP
            write_device_files(self.root, shifted_quote_records(fixture_records(), T0, now, points=0.0))
            out = self.cycle(now)
            rows.append(out["actions"][0] if out["actions"] else None)
        self.assertTrue(all(r is not None and r["action"] in ("HOLD", "EXIT", "EXIT_PENDING") for r in rows), rows)
        self.assertEqual(rows[0]["plan_id"], self.did)

    def test_manual_close_after_the_cash_close_is_honoured_for_a_non_expiring_contract(self):
        now = at(4, 15, 36)                                                # cash closed 15:30; this contract trades to 15:40
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, now, points=0.0))
        res = json.loads(entry.request_close_json(self.root, json.dumps(settings()), self.did, now))
        self.assertEqual(plans.plan_overview(entry.store_dir(self.root))[0]["status"], "CLOSED", res)

    def test_expiry_day_endpoints_name_what_is_unsupported_and_keep_market_exit_available(self):
        now = at(29, 14, 50)
        # re-time the capture to expiry day and read both endpoints for the open position
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, now, points=0.0))
        # position expiry is 2026-12-29, which is the expiry day of this test clock
        out = json.loads(entry.expiry_evaluation_json(self.root, json.dumps(settings()), self.did, now))
        self.assertTrue(out["market_exit"]["available"], out)
        self.assertIsNotNone(out["market_exit"]["net_rupees"])
        st = out["settlement"]
        self.assertFalse(st["available"])
        self.assertTrue(any(r.startswith("SETTLEMENT_HOLD_UNAVAILABLE") for r in st["unsupported_reasons"]))
        self.assertTrue(any(r.startswith("SETTLEMENT_FORECAST_UNAVAILABLE") for r in st["unsupported_reasons"]))
        self.assertEqual(st["recommended_action"], "MARKET_EXIT")
        late = json.loads(entry.expiry_evaluation_json(self.root, json.dumps(settings()), self.did, at(29, 15, 31)))
        self.assertFalse(late["market_exit"]["available"])
        self.assertEqual(late["market_exit"]["reason"], "EXPIRING_INDEX_CONTRACTS_CEASED_TRADING")


if __name__ == "__main__":
    unittest.main()
