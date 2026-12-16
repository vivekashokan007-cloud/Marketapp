"""Deterministic BNF Paper lifecycle cases for the 2026-12-06 dynamic-hold completion.

Covers the six named scenarios (HOLD beyond outlook, stop, target, profitable thesis-break
exit, gap, pending two-leg exit) plus the machine-readable thesis / executable prices and the
§2.2 regime-break branch added on top of the earlier 2-tick negative-edge rule.

All inputs are SYNTHETIC and labelled; nothing is admitted to a real account and nothing is
written outside a temp dir. Continuation statistics injected without `exit_fills_hash` are
trusted by monitor() (the snapshot-consistency guard only applies when that hash is present),
which is the same injection the sibling decision-plan suite uses.
"""

from test_bnf_decision_plan_v1 import synthetic_monitor
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import C, SYNTHETIC_BUDGETS, T0, fc, grid_states, synthetic_artifact  # noqa: E402
from test_bnf_decision_plan_v1 import quotes_at, shifted  # noqa: E402  (reuse the fixture quote helpers)
import bnf_action_selector_v1 as sel  # noqa: E402
import bnf_decision_plan_v1 as dp  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

DEC = "2026-12-29"
H60 = dict(fc.supported_horizons(T0, DEC, C)["60m"], name="60m")
BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12
FEE = fees.one_side_fee
CAD = se.MONITOR_CADENCE_MS


def _cont(mean, *, lcb=None, var10=-50.0, pw=None, forward=None):
    """An incremental continuation summary as continuation_forecast would return it, minus the
    snapshot hash so monitor trusts it (the pattern the existing suite uses for trigger tests)."""
    return {"basis": dp.CONTINUATION_BASIS, "mean": mean, "p10_var10": var10,
            "lcb_rupees": lcb, "var10_rupees": var10, "prob_target_first": pw, "forward": forward}


class PaperLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        states = grid_states()
        ss = se.scenario_set(synthetic_artifact(se, BULL), cutoff_ms=T0, horizon=H60)
        cls.sel_long = sel.select(states, {DEC: 64500}, {"60m": ss}, fee_fn=FEE,
                                  budgets=SYNTHETIC_BUDGETS, calendar=C)
        # Steer a hedged vertical to be chosen: tight worst-case budget rules the naked long out,
        # verified synthetic margin lets the spread through. Labelled synthetic, not owner settings.
        cands = sel.candidate_structures(states, {DEC: 64500})
        margin = {c["candidate_id"]: {"required_margin_rupees": 40000.0, "as_of_ms": T0,
                                      "includes_debit": False}
                  for c in cands if any(l["side"] == "SHORT" for l in c["legs"])}
        budgets = {"max_per_trade_capital_rupees": 5e6, "max_loss_budget_rupees": 1e6,
                   "max_worst_case_loss_rupees": 12000.0, "portfolio_max_loss_rupees": 1e6,
                   "settings_source": "SYNTHETIC_TEST_SETTINGS"}
        cls.sel_vert = sel.select(states, {DEC: 64500}, {"60m": ss}, fee_fn=FEE, budgets=budgets,
                                  margin_evidence=margin, calendar=C)
        assert cls.sel_long["action"] == "ENTER" and cls.sel_long["chosen"]["kind"] == "LONG_CE"
        assert cls.sel_vert["action"] == "ENTER" and cls.sel_vert["chosen"]["kind"] == "BULL_CALL"

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="paper_life_")
        self.d = os.path.join(self.root, dp.STATE_DIR_NAME)
        self.long = dp.build_decision(self.sel_long, cutoff_ms=T0, session_date="2026-12-04")
        self.vert = dp.build_decision(self.sel_vert, cutoff_ms=T0, session_date="2026-12-04")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _admit(self, dec):
        return dp.admit(self.d, dec, now_ms=T0 + 1000, admission_quotes=quotes_at(dec, T0),
                        fee_fn=FEE, external_open_risk_rupees=0.0)["plan_id"]

    def test_vertical_admission_bounds_original_paths_with_narrower_fresh_books(self):
        dec = self.vert
        now = T0 + 1000
        fills, why = dp._fills(dec['exit_contract'], quotes_at(dec, T0), now, dp.ENTRY_ORDER_SIDE)
        self.assertIsNone(why)
        original, _ = dp.admission_economics(dec, fills, now_ms=now, fee_fn=FEE, open_worst_case_rupees=0.)
        narrow = {k: dict(f) for k, f in fills.items()}
        for fill in narrow.values():
            # Keep the actual paid/received price, narrow only the opposite side.
            if fill['order_side'] == 'BUY':
                fill['bid'] = fill['ask'] - (fill['ask']-fill['bid'])/10
            else:
                fill['ask'] = fill['bid'] + (fill['ask']-fill['bid'])/10
        eco, _ = dp.admission_economics(dec, narrow, now_ms=now, fee_fn=FEE, open_worst_case_rupees=0.)
        self.assertEqual(eco['worst_case_loss_rupees'], original['worst_case_loss_rupees'])
        eb = dec['entry_provenance']['economics_basis']
        self.assertLessEqual(eco['worst_case_loss_rupees'], min(min(p) for p in eb['scenario_tick_pnl_by_sid'].values()) + 1e-8)
        buy = next(f for f in narrow.values() if f['order_side'] == 'BUY')
        sell = next(f for f in narrow.values() if f['order_side'] == 'SELL')
        sell.update(fill_px=buy['fill_px']+1., bid=buy['fill_px']+1., ask=buy['fill_px']+2.)
        _, reasons = dp.admission_economics(dec, narrow, now_ms=now, fee_fn=FEE, open_worst_case_rupees=0.)
        self.assertIn('ADMISSION_VERTICAL_PRICE_OUTSIDE_STRUCTURE', reasons)

    # -- thesis + executable prices -------------------------------------------------------------
    def test_decision_carries_machine_readable_thesis_and_executable_prices(self):
        ec = self.long["exit_contract"]
        th = ec["thesis"]
        for k in ("direction_sign", "expected_forward_move_pts", "expected_iv_change_volpts",
                  "initial_outlook_ms", "initial_lcb_rupees", "initial_prob_profit",
                  "initial_prob_target_first", "initial_ev_rupees", "entry_forward", "entry_atm_iv"):
            self.assertIn(k, th)
        self.assertEqual(th["direction_sign"], 1)                      # LONG_CE is long the market
        self.assertNotEqual(ec["initial_outlook_ms"], ec["deadline_ms"])   # outlook != hard deadline
        for px in (ec["stop_px"], ec["target_px"]):
            self.assertIn("net_exit_premium_points", px)
            self.assertIn("BINDING_CHECK_IS_RUPEES", px["basis"])
        self.assertEqual(self.long["trade_card"]["stop_px"], ec["stop_px"])

    # -- HOLD beyond the initial outlook (outlook is not a forced exit) --------------------------
    def test_hold_beyond_initial_outlook(self):
        pid = self._admit(self.long)
        outlook = self.long["exit_contract"]["initial_outlook_ms"]
        past = outlook + 60000
        self.assertLess(past, self.long["exit_contract"]["deadline_ms"])
        r = synthetic_monitor(self.d, pid, now_ms=past, leg_quotes=quotes_at(self.long, past), fee_fn=FEE)
        self.assertEqual(r["action"], "HOLD")

    # -- binding stop and target ----------------------------------------------------------------
    def test_exit_target(self):
        pid = self._admit(self.long)
        r = synthetic_monitor(self.d, pid, now_ms=T0 + CAD, leg_quotes=shifted(quotes_at(self.long, T0 + CAD), 400.0), fee_fn=FEE)
        self.assertEqual((r["action"], r["trigger"]), ("EXIT", "EXIT_TARGET"))

    def test_exit_stop_down_gap_fills_worse_than_L0(self):
        pid = self._admit(self.long)
        ec = self.long["exit_contract"]
        r = synthetic_monitor(self.d, pid, now_ms=T0 + CAD, leg_quotes=shifted(quotes_at(self.long, T0 + CAD), -300.0), fee_fn=FEE)
        self.assertEqual((r["action"], r["trigger"]), ("EXIT", "EXIT_STOP"))
        # A gap through the stop fills at the gapped quote, strictly worse than the planned stop L0.
        self.assertLess(r["close_now"]["net_rupees"], ec["planned_stop_rupees"])

    # -- profitable thesis break: confirmed negative continuation edge over two fresh ticks ------
    def test_profitable_thesis_invalidation_two_ticks(self):
        pid = self._admit(self.long)
        ec = self.long["exit_contract"]
        lq1 = shifted(quotes_at(self.long, T0 + CAD), 40.0)            # close-now positive but below target
        hold = synthetic_monitor(self.d, pid, now_ms=T0 + CAD, leg_quotes=lq1, fee_fn=FEE,
                          remaining_stats=_cont(-100000.0))            # no forward -> no 1-tick gap exit
        self.assertEqual(hold["action"], "HOLD")
        self.assertGreater(hold["close_now"]["net_rupees"], 0.0)
        self.assertLess(hold["close_now"]["net_rupees"], ec["planned_target_rupees"])
        lq2 = shifted(quotes_at(self.long, T0 + 2 * CAD), 40.0)
        ex = synthetic_monitor(self.d, pid, now_ms=T0 + 2 * CAD, leg_quotes=lq2, fee_fn=FEE,
                        remaining_stats=_cont(-100000.0))
        self.assertEqual((ex["action"], ex["trigger"]), ("EXIT", "EXIT_THESIS_INVALIDATED"))
        self.assertGreater(ex["close_now"]["net_rupees"], 0.0)         # exited while still in profit

    # -- regime-break branch: incremental LCB<0 and VaR10 beyond the remaining risk limit --------
    def test_regime_break_invalidation_two_ticks(self):
        pid = self._admit(self.long)
        limit = self.long["exit_contract"]["remaining_risk_limit_rupees"]
        self.assertIsNotNone(limit)
        stats = _cont(0.0, lcb=-1.0, var10=-(limit + 5000.0))          # mean 0 isolates the regime branch
        self.assertEqual(synthetic_monitor(self.d, pid, now_ms=T0 + CAD, leg_quotes=quotes_at(self.long, T0 + CAD),
                                    fee_fn=FEE, remaining_stats=stats)["action"], "HOLD")
        ex = synthetic_monitor(self.d, pid, now_ms=T0 + 2 * CAD, leg_quotes=quotes_at(self.long, T0 + 2 * CAD),
                        fee_fn=FEE, remaining_stats=stats)
        self.assertEqual((ex["action"], ex["trigger"]), ("EXIT", "EXIT_THESIS_INVALIDATED"))

    # -- gap / flash: a single fresh tick exits when loss > 2x spread and forward crosses thesis --
    def test_gap_flash_single_tick_invalidation(self):
        pid = self._admit(self.long)
        f0 = self.long["exit_contract"]["thesis"]["entry_forward"]
        stats = _cont(-100000.0, forward=f0 - 500.0)                   # LONG_CE: a fall is adverse
        ex = synthetic_monitor(self.d, pid, now_ms=T0 + CAD, leg_quotes=quotes_at(self.long, T0 + CAD), fee_fn=FEE, remaining_stats=stats)
        self.assertEqual((ex["action"], ex["trigger"]), ("EXIT", "EXIT_THESIS_INVALIDATED"))

    def test_gap_flash_does_not_fire_when_forward_supports_thesis(self):
        pid = self._admit(self.long)
        f0 = self.long["exit_contract"]["thesis"]["entry_forward"]
        # Large negative mean but forward moved WITH the thesis: no 1-tick gap, needs confirmation.
        r = synthetic_monitor(self.d, pid, now_ms=T0 + CAD, leg_quotes=quotes_at(self.long, T0 + CAD), fee_fn=FEE,
                       remaining_stats=_cont(-100000.0, forward=f0 + 500.0))
        self.assertEqual(r["action"], "HOLD")

    # -- two-leg spread integrity: one missing leg -> EXIT_PENDING, never a partial close --------
    def test_two_leg_spread_pending_then_single_close(self):
        pid = self._admit(self.vert)
        ec = self.vert["exit_contract"]
        self.assertEqual(len(ec["legs"]), 2)
        now = T0 + CAD
        full = quotes_at(self.vert, now)
        one_leg = {k: v for k, v in full.items() if k == ec["legs"][0]["instrument_key"]}
        r = synthetic_monitor(self.d, pid, now_ms=now, leg_quotes=one_leg, fee_fn=FEE,
                       remaining_stats=_cont(-100000.0))
        # No fills on an incomplete book: closing is impossible, so no leg is closed.
        self.assertIn(r["action"], ("HOLD", "EXIT_PENDING"))
        self.assertNotEqual(r["action"], "EXIT")                        # never a one-leg EXIT
        # A deadline trigger with one leg missing must be EXIT_PENDING, not a partial close.
        T1 = ec["deadline_ms"]
        pend = synthetic_monitor(self.d, pid, now_ms=T1, leg_quotes=one_leg, fee_fn=FEE)
        self.assertEqual((pend["action"], pend["plan_status"]), ("EXIT_PENDING", "EXIT_PENDING"))
        done = dp.close(self.d, pid, close_id="z", now_ms=T1 + 2, leg_quotes=quotes_at(self.vert, T1),
                        fee_fn=FEE, trigger="EXIT_DEADLINE")
        self.assertEqual(done["status"], "CLOSED")
        self.assertEqual(len(done["close"]["exit_prices"]), 2)          # both legs filled together


class NativeBridges(unittest.TestCase):
    """The JSON bridges the Android coordinator calls: admit an ENTER and run the paired close,
    both only on fresh exact-contract V3 broker captures (never on the research-clock forecast)."""

    @classmethod
    def setUpClass(cls):
        states = grid_states()
        ss = se.scenario_set(synthetic_artifact(se, BULL), cutoff_ms=T0, horizon=H60)
        cls.sel = sel.select(states, {DEC: 64500}, {"60m": ss}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        import json
        from bnf_cp2_testlib import FIX
        cls.raw = json.load(open(os.path.join(FIX, "captures_20261204.json")))

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="paper_bridge_")
        self.d = os.path.join(self.root, dp.STATE_DIR_NAME)
        self.dec = dp.build_decision(self.sel, cutoff_ms=T0, session_date="2026-12-04")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_admit_target_close_round_trip_on_live_v3_captures(self):
        import json
        now = T0 + 1000
        ares = json.loads(dp.admit_json(
            self.d, json.dumps({"decision": self.dec, "captures": self.raw,
                                "external_open_risk_rupees": 0.0}), now))
        self.assertEqual(ares["status"], "ADMITTED")
        targets = json.loads(dp.quote_targets_json(self.d))
        self.assertEqual(targets["plans"][0]["instrument_keys"],
                         [self.dec["exit_contract"]["legs"][0]["instrument_key"]])
        cres = json.loads(dp.close_json(self.d, json.dumps(
            {"plan_id": ares["plan_id"], "close_id": "c1", "trigger": "EXIT_TARGET", "captures": self.raw}), now))
        self.assertEqual(cres["status"], "CLOSED")
        again = json.loads(dp.close_json(self.d, json.dumps(
            {"plan_id": ares["plan_id"], "close_id": "c2", "trigger": "EXIT_TARGET", "captures": self.raw}), now))
        self.assertEqual(again["status"], "ALREADY_CLOSED")      # close-at-most-once across the bridge

    def test_close_without_quotes_is_pending_never_fabricated(self):
        import json
        now = T0 + 1000
        ares = json.loads(dp.admit_json(
            self.d, json.dumps({"decision": self.dec, "captures": self.raw,
                                "external_open_risk_rupees": 0.0}), now))
        pend = json.loads(dp.close_json(self.d, json.dumps(
            {"plan_id": ares["plan_id"], "close_id": "x", "trigger": "EXIT_STOP", "captures": []}), now))
        self.assertEqual(pend["status"], "EXIT_PENDING")         # no fresh V3 -> never a fabricated fill

    def test_admit_refuses_real_enabled_is_structurally_impossible(self):
        # admit_json hard-codes real_enabled=False; Real cannot be enabled through this bridge.
        import inspect
        self.assertIn("real_enabled=False", inspect.getsource(dp.admit_json))


if __name__ == "__main__":
    unittest.main()
