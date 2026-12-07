"""Checkpoint N3: the expiry path through the app's own lifecycle entry point (cycle_json).

Real Dec-4 broker captures re-timed to expiry day by the fixture helper; forecast artifacts, rate and limits are labelled
SYNTHETIC. The official settlement VALUE is a labelled test input: its real source is not yet verified (see
bnf_expiry_v1.RULES), so the production rules refuse a voluntary hold and the tests that exercise the hold path swap in a
fully-verified registry whose cost items are LABELLED SYNTHETIC. Production never loads that registry."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bnf_cp2_testlib import T0  # noqa: E402
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_expiry_v1 as expiry  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from test_bnf_paper_cycle_v1 import EXPIRY, SESSION, artifacts, settings  # noqa: E402

PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def at(h, m, s=0):
    return ms.ist_to_ms(datetime(2026, 12, 29, h, m, s, tzinfo=ms.IST))


DEADLINE, CLOSE, LATE = at(15, 15), at(15, 30), at(16, 10)


def verified_synthetic_rules():
    reg = {k: dict(v, status="VERIFIED", value=v.get("value") if v.get("value") is not None else "LABELLED_SYNTHETIC_TEST_ITEM")
           for k, v in expiry.RULES.items()}
    return expiry.Rules(reg, label="LABELLED_SYNTHETIC_ALL_VERIFIED_TEST_ONLY")


class Expiry(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="expiry_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        r = json.loads(entry.cycle_json(self.root, json.dumps(settings()), T0))
        self.did = r["decision_id"]
        self.assertEqual(self.overview()[0]["plan_id"], self.did)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def overview(self):
        return plans.plan_overview(entry.store_dir(self.root))

    def cycle(self, now, **over):
        return json.loads(entry.cycle_json(self.root, json.dumps(settings(**over)), now))

    def quotes_at(self, now, points=0.0, **kw):
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, now, points=points, **kw))

    def no_quotes(self):
        shutil.rmtree(os.path.join(self.root, "bnf_raw_capture_v1"))

    def ingest(self, value, published_ms, now, src="OWNER_ENTERED_FROM_NSE_PUBLICATION"):
        return json.loads(entry.ingest_settlement_value_json(
            self.root, json.dumps({"expiry": EXPIRY, "value": value, "published_ms": published_ms, "source": src,
                                   "source_ref": "LABELLED_TEST_NSE_PUBLICATION"}), now))

    # ------------------------------------------------------------------------------------------ production rules
    def test_rules_registry_names_exactly_what_is_unverified(self):
        un = expiry.PRODUCTION_RULES.unverified()
        self.assertEqual(un, ["assigned_short_leg_charges", "exercise_brokerage",
                              "exercise_exchange_transaction_charges_stamp_gst", "official_final_settlement_value_source",
                              "upstox_expiry_rms_treatment"])
        self.assertFalse(expiry.PRODUCTION_RULES.hold_available())
        self.assertEqual(expiry.RULES["expiring_index_trading_cessation"]["status"], "VERIFIED")
        self.assertEqual(expiry.RULES["stt_on_exercised_long_options"]["value"], 0.0015)

    def test_at_the_deadline_production_rules_market_exit_and_say_why(self):
        self.quotes_at(DEADLINE, points=40.0)
        r = self.cycle(DEADLINE)
        a = r["actions"][0]
        d = a["expiry_decision"]
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertTrue(d["reasons"][0].startswith("SETTLEMENT_HOLD_UNAVAILABLE:"))
        self.assertTrue(d["reasons"][1].startswith("SETTLEMENT_FORECAST_UNAVAILABLE:"))   # named: no horizon covers the window
        self.assertIn("official_final_settlement_value_source", d["unverified_items"])
        self.assertIsNone(d["hold_net_rupees"])                               # cannot be priced without verified costs
        self.assertIsNone(d["hold_gross_estimate_rupees"])                    # no midpoint estimate is made any more
        self.assertEqual(a["close"]["status"], "CLOSED")                      # closed at the executable price
        self.assertEqual(self.overview()[0]["status"], "CLOSED")

    # ------------------------------------------------------------------------------- no exit possible -> settlement
    def test_unexited_position_settles_on_official_value_booked_exactly_once(self):
        self.no_quotes()                                                      # nothing executable at the deadline
        r1 = self.cycle(DEADLINE)
        self.assertEqual(self.overview()[0]["status"], "EXIT_PENDING")
        r2 = self.cycle(CLOSE + 1000)                                         # contract ceased trading at 15:30
        self.assertIn("settlement_pending:" + self.did, r2["events"])
        self.assertEqual(self.overview()[0]["status"], "SETTLEMENT_PENDING")
        self.assertEqual(r2["card"]["state"], "SETTLEMENT")
        self.assertEqual(r2["actions"][0]["reason"], "AWAITING_OFFICIAL_SETTLEMENT_VALUE")
        # delayed publication: several polls with no value change nothing and book nothing
        for k in range(1, 4):
            rr = self.cycle(CLOSE + 1000 + k * 300_000)
            self.assertEqual(rr["actions"][0]["action"], "SETTLEMENT_PENDING")
        self.assertEqual([x["key"] for x in outbox.pending(self.root)["rows"]].count("close__" + self.did), 0)
        # rejected inputs
        self.assertFalse(self.ingest(64500.0, CLOSE - 60_000, LATE)["stored"])          # published before 15:30
        self.assertFalse(self.ingest(64500.0, LATE + 99_000, LATE)["stored"])           # from the future
        self.assertFalse(self.ingest(64500.0, LATE, LATE, src="A_BLOG")["stored"])      # unknown source
        self.assertFalse(self.ingest(-1.0, LATE, LATE)["stored"])
        self.assertTrue(self.ingest(64500.0, CLOSE + 600_000, LATE)["stored"])          # the labelled official value
        r3 = self.cycle(LATE + 1000)
        a = r3["actions"][0]
        self.assertEqual(a["action"], "SETTLED")
        self.assertEqual(a["close"]["settlement_value"], 64500.0)
        ec = plans._ec(plans.get_plan(entry.store_dir(self.root), self.did))
        lg = ec["legs"][0]
        intrinsic = max(64500.0 - lg["strike"], 0.0) if lg["option_type"] == "CE" else max(lg["strike"] - 64500.0, 0.0)
        stt = -(-0.0015 * intrinsic * ec["units"] // 1)                                  # ceil to the rupee
        want = ec["units"] * (intrinsic - lg["entry_px"]) - ec["entry_fee_rupees"] - stt
        self.assertAlmostEqual(a["close"]["net_rupees"], want, places=6)
        self.assertTrue(a["close"]["costs_basis"].startswith("INCOMPLETE_UNVERIFIED:"))   # never silently complete
        self.assertIn("exercise_brokerage", a["close"]["costs_basis"])
        self.assertEqual(self.overview()[0]["status"], "CLOSED")
        closes = [x["key"] for x in outbox.pending(self.root)["rows"]].count("close__" + self.did)
        self.assertEqual(closes, 1)
        # exactly once: replay, a further poll, a restart (fresh process) and a DIFFERENT later value change nothing
        self.cycle(LATE + 2000)
        code = ("import sys,json; sys.path.insert(0,%r); import bnf_paper_entry_v1 as e; print(e.cycle_json(%r,%r,%d))"
                % (PY, self.root, json.dumps(settings()), LATE + 303_000))
        out = json.loads(subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out["actions"], [])
        self.assertEqual(self.ingest(64999.0, CLOSE + 900_000, LATE + 400_000)["status"], "DISCREPANCY_RECORDED_ORIGINAL_KEPT")
        self.cycle(LATE + 500_000)
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), self.did)["close"]["settlement_value"], 64500.0)
        self.assertEqual([x["key"] for x in outbox.pending(self.root)["rows"]].count("close__" + self.did), 1)

    def test_out_of_the_money_expiry_books_the_full_premium_loss(self):
        self.no_quotes()
        self.cycle(DEADLINE)
        self.cycle(CLOSE + 1000)
        ec = plans._ec(plans.get_plan(entry.store_dir(self.root), self.did))
        lg = ec["legs"][0]
        far = lg["strike"] - 5000.0 if lg["option_type"] == "CE" else lg["strike"] + 5000.0
        self.assertTrue(self.ingest(far, CLOSE + 600_000, LATE)["stored"])
        a = self.cycle(LATE + 1000)["actions"][0]
        self.assertAlmostEqual(a["close"]["net_rupees"], -ec["units"] * lg["entry_px"] - ec["entry_fee_rupees"], places=6)

    # --------------------------------------------------------------- the hold path (verified registry is TEST-ONLY)
    def test_decision_without_a_settlement_distribution_never_uses_the_mid(self):
        self.quotes_at(DEADLINE, points=40.0)
        plan = plans.get_plan(entry.store_dir(self.root), self.did)
        cap = entry.device.read_records(self.root, DEADLINE)
        keys = [l["instrument_key"] for l in plans._ec(plan)["legs"]]
        q = plans._exec_quotes_from_captures(entry._quotes_source(cap), keys, DEADLINE, entry.ev_v12_calendar.DEFAULT_CALENDAR)
        for rules in (None, verified_synthetic_rules()):
            d = expiry.decide(plan, q, DEADLINE, fee_fn=entry.ev_v12_fees.one_side_fee, rules=rules)
            self.assertEqual(d["action"], "MARKET_EXIT")
            self.assertIsNone(d["hold_net_rupees"])
            self.assertIsNotNone(d["close_now_net_rupees"])
        late = expiry.decide(plan, q, CLOSE + 1, fee_fn=entry.ev_v12_fees.one_side_fee, rules=verified_synthetic_rules())
        self.assertEqual(late["action"], "TOO_LATE_NO_EXIT_POSSIBLE")           # nothing after 15:30 is ever read as a decision input

    def test_hold_decision_then_official_settlement_complete_costs(self):
        self.quotes_at(DEADLINE, points=40.0)
        original = expiry.PRODUCTION_RULES
        expiry.PRODUCTION_RULES = verified_synthetic_rules()
        orig_costs = entry._settlement_costs
        entry._settlement_costs = lambda ec, iv: expiry.settlement_costs(ec, iv, expiry.PRODUCTION_RULES)
        orig_builder = expiry.settlement_scenarios_from_horizon
        ec0 = plans._ec(plans.get_plan(entry.store_dir(self.root), self.did))
        lg0 = ec0["legs"][0]
        # LABELLED SYNTHETIC settlement distribution (production cannot build one): far in the money for the held leg, so holding
        # beats closing even after the intrinsic-value STT; four independent sessions.
        itm = (lg0["strike"] + 2000.0) if lg0["option_type"] == "CE" else (lg0["strike"] - 2000.0)
        dist = {"method": "SYNTHETIC_TEST_DISTRIBUTION", "method_exact": True, "as_of_ms": DEADLINE, "provenance": {"label": "SYNTHETIC"},
                "scenarios": [{"sid": "T%d" % i, "session": "S%d" % (i % 4), "value": itm + (i % 3)} for i in range(12)]}
        expiry.settlement_scenarios_from_horizon = lambda *a, **k: (dist, None)
        try:
            r = self.cycle(DEADLINE)
            a = r["actions"][0]
            self.assertEqual(a["expiry_decision"]["action"], "HOLD_TO_SETTLEMENT", a["expiry_decision"])
            self.assertEqual(self.overview()[0]["status"], "SETTLEMENT_PENDING")
            self.assertIn("settlement_hold:" + self.did, r["events"])
            self.assertEqual(self.overview()[0]["settlement"]["mode"], "HOLD_BY_DECISION")
            self.assertEqual(r["card"]["state"], "SETTLEMENT")
            self.assertTrue(self.ingest(64400.0, CLOSE + 300_000, LATE)["stored"])
            b = self.cycle(LATE + 1000)["actions"][0]
            self.assertEqual(b["close"]["costs_basis"], "COMPLETE")
            self.assertEqual(b["close"]["trigger"], "SETTLEMENT")
        finally:
            expiry.PRODUCTION_RULES = original
            expiry.settlement_scenarios_from_horizon = orig_builder
            entry._settlement_costs = orig_costs

    def test_pending_settlement_still_counts_against_open_limits(self):
        self.no_quotes()
        self.cycle(DEADLINE)
        self.cycle(CLOSE + 1000)
        self.assertAlmostEqual(plans.open_worst_case_rupees(entry.store_dir(self.root)),
                               -plans._ec(plans.get_plan(entry.store_dir(self.root), self.did))["worst_case_loss_rupees"])


if __name__ == "__main__":
    unittest.main()
