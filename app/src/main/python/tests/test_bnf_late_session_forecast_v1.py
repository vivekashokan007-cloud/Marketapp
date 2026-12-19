"""Synthetic synchronized seal engineering tests, not market skill evidence."""
import copy, math, unittest
from datetime import datetime
from pathlib import Path
import bnf_late_session_forecast_v1 as late
import bnf_market_state_v1 as market
import ev_v12_calendar as cal
import bnf_shadow_labels_v1 as labels
import bnf_sync_shadow_review_v2 as sync
import bnf_candidate_audit_v2 as audit
import test_bnf_sync_shadow_review_v2 as fixture
from test_bnf_sync_shadow_review_v2 import OWNER, EXP

def ms(day,hh,mm,ss=10):
    return market.ist_to_ms(datetime.fromisoformat(day).replace(hour=hh,minute=mm,second=ss,tzinfo=market.IST))

class LateResearch(unittest.TestCase):
    def setUp(self):
        self.fx=fixture.ConnectedShadow("test_end_to_end_from_disk_receipt_to_sealed_forecast_and_raw_evidence")
        self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.observe()
        self.template=labels.read_seal(next(Path(self.fx.root,audit.DIR).glob("*.json.gz")),OWNER)
        self.origin=self.at(ms("2026-12-18",15,30),1)

    def at(self, t, ident):
        d=copy.deepcopy(self.template)
        d.update(seal_sha256=f"{ident:064x}",issued_ms=t+200,cutoff_ms=t+200)
        d["capture"].update(request_started_ms=t-100,receipt_ms=t)
        d["surface"]["cutoff_ms"]=t
        return d

    def test_contract_close_and_horizon_boundaries(self):
        a=late.targets(ms("2026-12-18",15,30),EXP)
        self.assertIn("remaining_session",a["targets"])
        self.assertIn("next_open_30m",a["targets"])
        self.assertIn("sessions_1",a["targets"])
        self.assertNotIn("remaining_session",late.targets(ms("2026-12-18",15,40),EXP)["targets"])
        self.assertEqual(late.targets(ms("2026-12-18",15,45),EXP)["status"],"REFUSED")
        self.assertEqual(late.targets(ms("2026-12-29",15,30),EXP)["status"],"REFUSED")
        self.assertEqual(late.targets(ms("2026-12-18",15,30),"2027-01-25")["status"],"REFUSED")
        self.assertEqual(late.targets(ms("2026-12-18",15,29),EXP)["status"],"REFUSED")

    def test_late_baselines_in_shadow_do_not_enable_incumbent(self):
        a=labels._origin(self.origin)
        r=sync._shadow(a[2],a[0],a[1])
        self.assertEqual(r["status"],"LATE_RESEARCH_ONLY")
        self.assertEqual(r["fit_status"],"UNQUALIFIED")
        for h, v in r["targets"].items():
            self.assertEqual(v["repricing"]["status"],"RESEARCH_ONLY",h)
        import bnf_premium_forecaster_v1 as fc
        self.assertEqual(fc._entry_session_refusal(market.ms_to_ist(a[0]),cal.DEFAULT_CALENDAR,EXP),"ENTRY_AFTER_CASH_CLOSE_VARIANCE_CLOCK_UNSUPPORTED")

    def label(self, origin, horizon, index):
        a=labels._origin(origin)
        t=late.targets(a[0],EXP)["targets"][horizon]
        target=self.at(t+100,index)
        # Same synthetic surface; real model only trains on restored paired marks.
        return late.maturity(origin,[target],horizon,asof_ms=t+60_000),target

    def test_maturity_first_exact_target_and_clock(self):
        l,target=self.label(self.origin,"next_open_30m",2)
        self.assertEqual(l["status"],"MATURED_RESEARCH_ONLY")
        self.assertEqual(l["matched_pairs"],31)
        t=late.targets(labels._origin(self.origin)[0],EXP)["targets"]["next_open_30m"]
        self.assertEqual(late.maturity(self.origin,[target],"next_open_30m",asof_ms=t+59999)["status"],"TARGET_UNAVAILABLE_OR_NOT_MATURE")
        damaged=copy.deepcopy(target)
        damaged["surface"]["expiries"][EXP]["forward"]["instrument_key"]="NSE_FO|99999"
        later=self.at(t+900,3)
        self.assertEqual(late.maturity(self.origin,[later,damaged],"next_open_30m",asof_ms=t+60_000)["status"],"TARGET_FORWARD_INVALID")

    def test_prior_date_gate_joint_repricing_and_heldout_denominator(self):
        # Prior regime has sufficient historical session dates for synthetic labels;
        # the real Dec 7+ regime still has fewer than 15 eligible prior dates.
        self.origin=self.at(ms("2026-12-04",15,30),1)
        dates=[]; d=cal._d("2026-12-04")
        for i in range(18):
            d=cal.DEFAULT_CALENDAR.prev_session(d)
            dates.append(d.isoformat())
        rows=[]
        for i,day in enumerate(dates,100):
            o=self.at(ms(day,15,30),i)
            l,_=self.label(o,"remaining_session",i+1000)
            self.assertEqual(l["status"],"MATURED_RESEARCH_ONLY")
            # Small coherent *synthetic* empirical changes.
            l["return"]=(i%3-1)*1e-5
            l["log_w_change"]=(i%3-1)*.001
            rows.append(l)
        m=late.fit(self.origin,"remaining_session",rows[:14]+[rows[0]])
        self.assertEqual(m["status"],"INSUFFICIENT_PRIOR_DATES")
        self.assertEqual(m["training_dates"],14)
        m=late.fit(self.origin,"remaining_session",rows)
        self.assertEqual(m["status"],"FIT_RESEARCH_ONLY")
        self.assertEqual(m,late.fit(self.origin,"remaining_session",list(reversed(rows))))
        self.assertAlmostEqual(sum(x["weight"] for x in m["draws"]),1.)
        self.assertEqual(late.fit(self.origin,"remaining_session",rows+[dict(rows[0],log_w_change=.2)])["status"],"TRAINING_IDENTITY_CONFLICT")
        projection=late.project(self.origin,m)
        self.assertEqual(projection["status"],"RESEARCH_ONLY")
        actual,_=self.label(self.origin,"remaining_session",9999)
        b=late.baselines(labels._origin(self.origin)[2],labels._origin(self.origin)[0],labels._origin(self.origin)[1])
        sc=late.score(actual,projection,b["targets"]["remaining_session"]["repricing"])
        self.assertEqual(sc["expected_pairs"],31)
        self.assertGreater(sc["common_scored_pairs"],0)
        self.assertTrue(all(math.isfinite(x["median"]) and x["p10"]<=x["median"]<=x["p90"] for x in sc["rows"]))
        # Intraday coverage never makes overnight cohort eligible.
        self.assertEqual(late.fit(self.origin,"next_open_30m",rows)["training_dates"],0)
        current=self.at(ms("2026-12-18",15,30),999)
        self.assertEqual(late.fit(current,"remaining_session",rows)["training_dates"],0)

    def test_heldout_dte_review_requires_different_expiries_and_causal_dates(self):
        # Synthetic matured rows isolate cohort selection (not actual model skill).
        self.origin=self.at(ms("2026-12-04",15,30),1)
        base=late._base(self.origin)
        day=cal._d("2026-12-04")
        rows=[]
        from datetime import timedelta
        for i in range(18):
            day=cal.DEFAULT_CALENDAR.prev_session(day)
            # Two training expiry tokens per sample, both in the 16–31-day
            # band even though the held-out December contract is excluded.
            expiry=day+timedelta(days=24+(i%2))
            while not cal.DEFAULT_CALENDAR.is_session(expiry):
                expiry-=timedelta(days=1)
            t=ms(day.isoformat(),15,30)
            target=late.targets(t,expiry.isoformat())
            if expiry.isoformat()==EXP: continue
            rows.append(dict(status="MATURED_RESEARCH_ONLY",owner=OWNER,expiry=expiry.isoformat(),
                origin_sha256=f"{i+1000:064x}",forward_key=f"NSE_FO|{200+i%2}",origin_ms=t,
                known_ms=target["targets"]["remaining_session"]+late.TARGET_WINDOW_MS,day=day.isoformat(),
                band=target["band"],regime=target["regime"],horizon="remaining_session",return_=0.,
                log_w_change=0.,matched_pairs=31) | {"return":0.})
        m=late.fit(self.origin,"remaining_session",rows,heldout_dte_review=True)
        self.assertEqual(m["status"],"FIT_RESEARCH_ONLY")
        self.assertEqual(m["version"],late.DTE_REVIEW_VERSION)
        self.assertNotIn(EXP,m["training_expiries"])
        self.assertGreaterEqual(len(m["training_expiries"]),2)
        self.assertEqual(late.fit(self.origin,"remaining_session",[dict(x,forward_key=base[3]) for x in rows],
                                  heldout_dte_review=True)["training_dates"],0)
        self.assertEqual(late.fit(self.origin,"remaining_session",[dict(x,expiry=EXP) for x in rows],
                                  heldout_dte_review=True)["training_dates"],0)
        self.assertEqual(late.fit(self.origin,"remaining_session",rows[:14],heldout_dte_review=True)["status"],"INSUFFICIENT_PRIOR_DATES")

    def test_empirical_algorithm_reprices_all_three_slots_synthetic_r2_regime(self):
        # Exercise the empirical 15-date fit at every late band; actual R2 only
        # began Dec 7. This hypothetical extension of R2 is test-only. All
        # dates are verified 2026 sessions; no 2027 holidays are invented and
        # the fixture is not genuine market training/promotion evidence.
        from unittest.mock import patch
        real=cal.derivative_close_s
        def hypothetical(day, expiry=None):
            close,regime=real(day,expiry)
            if expiry is not None and cal._d(day)!=cal._d(expiry):
                return 15*3600+45*60,"SYNTHETIC_R2_ONLY"
            return close,regime
        with patch.object(cal,"derivative_close_s",side_effect=hypothetical):
            for minute in (30,35,40):
                origin=self.at(ms("2026-12-18",15,minute),10+minute)
                h="next_open_30m"
                days=[]; day=cal._d("2026-12-18")
                for _ in range(19):
                    day=cal.DEFAULT_CALENDAR.prev_session(day)
                    days.append(day.isoformat())
                obs=[]
                for i,day in enumerate(days[2:],100):
                    o=self.at(ms(day,15,minute),i+minute*100)
                    l,_=self.label(o,h,i+minute*100+10000)
                    self.assertEqual(l["status"],"MATURED_RESEARCH_ONLY")
                    l["return"]=(i%3-1)*1e-5;l["log_w_change"]=(i%3-1)*.001
                    obs.append(l)
                f=late.fit(origin,h,obs)
                self.assertEqual(f["status"],"FIT_RESEARCH_ONLY")
                self.assertGreaterEqual(f["training_dates"],15)
                p=late.project(origin,f)
                self.assertEqual(p["status"],"RESEARCH_ONLY")
                self.assertTrue(all(len(s["strikes"])>=3 and all(math.isfinite(x) for x in s["ce"]+s["pe"]) for s in p["scenarios"]))
                self.assertEqual(p["authority"],"RESEARCH_ONLY_NOT_ADMISSION")
