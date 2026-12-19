import unittest
from datetime import date
import bnf_selector_policy_review_v1 as s
import bnf_forecast_coverage_v1 as c
import bnf_premium_forecaster_v1 as f
import ev_v12_calendar as cal

def row(kind,lcb,var,worst,eligible=True):
    return {"candidate_id":kind,"kind":kind,"horizon":"60m","eligible":eligible,"score":lcb/abs(var) if var else 0,
            "lcb_rupees":lcb,"var10_rupees":var,"worst_case_loss_rupees":worst}

class ConsolidatedBrainTest(unittest.TestCase):
    def test_versioned_challenger_does_not_mutate_or_bypass_existing_gate(self):
        tiny=row("LONG_CE",10,-.02,-1000)
        large=row("LONG_PE",4000,-5000,-5000)
        credit=row("BEAR_CALL",9000,-2000,-10000)
        debit=row("BULL_CALL",50000,-1,-1000)
        excluded=row("LONG_CE",10000,-1,-1000,False)
        got=s.compare([tiny,large,credit,debit,excluded],debit)
        self.assertEqual("LONG_PE",got["challenger"]["kind"])
        self.assertEqual("BULL_CALL",got["incumbent"]["kind"])
        self.assertEqual("BEAR_CALL",s.compare([credit,debit],debit)["challenger"]["kind"])
        self.assertEqual(500,tiny["score"])
        self.assertEqual("RESEARCH_ONLY_NOT_ADMISSION",got["authority"])
        values=[s.stable_score(row("LONG_CE",10,var,-1000)) for var in [-.02,-.0001,0,.0001,.02]]
        self.assertEqual([.01]*5,values)
        self.assertIsNone(s.compare([debit,excluded],debit)["challenger"])
    def test_correlated_repricings_counted_separately(self):
        a={"expiry":"2026-12-29","horizon":"60m","scenario_set_id":"set1",
           "forecast_exit_legs":[{"instrument_key":"NSE_FO|1"},{"instrument_key":"NSE_FO|2"}]}
        b=dict(a,forecast_exit_legs=[{"instrument_key":"NSE_FO|2"},{"instrument_key":"NSE_FO|3"}])
        got=c.summarize([a,b],{"horizon_refusals":{a["expiry"]:{"next_session":{"reason":"UNAVAILABLE"}}}})
        self.assertEqual((2,1,1,3),tuple(got[k] for k in ("candidate_horizon_repricings","distinct_scenario_sets","distinct_expiry_horizons","distinct_contracts")))
        self.assertEqual("UNAVAILABLE",got["refused_expiry_horizons"][a["expiry"]]["next_session"])
    def test_expiry_refused_before_pricing_kept_in_report(self):
        states={"2027-01-25":{"master_contracts":4,"selected":4,"built":0,"refusals":{"CALENDAR_UNAVAILABLE:CALENDAR_YEAR_NOT_COVERED":4}}}
        got=c.summarize([],{},states)
        self.assertEqual(got["expiry_state_coverage"],states)
        self.assertEqual(got["candidate_horizon_repricings"],0)
        self.assertEqual(got["refused_expiry_horizons"],{})
    def test_unknown_year_is_typed_refusal_and_fixture_rollover_is_distinct(self):
        self.assertEqual("ENTRY_CALENDAR_YEAR_NOT_COVERED",f._entry_session_refusal(cal.ist_dt(date(2027,1,4),10,0),cal.DEFAULT_CALENDAR,"2027-01-25"))
        fixture=cal.Calendar(cal.NSE_HOLIDAYS_2026+("2027-01-04",),(2026,2027))
        self.assertEqual("ENTRY_NOT_A_SESSION_DAY",f._entry_session_refusal(cal.ist_dt(date(2027,1,4),10,0),fixture,"2027-01-25"))
        self.assertIsNone(f._entry_session_refusal(cal.ist_dt(date(2027,1,5),10,0),fixture,"2027-01-25"))
