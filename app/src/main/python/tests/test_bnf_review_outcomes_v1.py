"""Handoff 2026-12-07 (evening evaluation): a CHOSEN, actually CLOSED BNF Paper position reaches the evening review exactly once,
with its recorded fees and net P&L; an unchosen candidate is never realized P&L; an open position stays open (visible, unresolved)
and is evaluated in the session it closes; manual/pre-existing trades are kept and never double counted.

The source is the BNF plan store (the position's only durable record), read by brain.daily_review_run through
bnf_paper_entry_v1.review_outcomes -- NOT prefs.closed_trades, which the PWA never writes for a BNF plan. Real Dec-4 captures; the
clock and the forecast are SYNTHETIC."""
import json
import os
import sys
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, OFF, T0, settings  # noqa: E402
import brain  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
from ev_v12_calendar import IST  # noqa: E402


def at(h, m, s=0, day=(2026, 12, 29)):
    return ms.ist_to_ms(datetime(*day, h, m, s, tzinfo=IST))


DAY1, DAY2, DAY3 = (2026, 12, 4), (2026, 12, 7), (2026, 12, 8)


class Review(Base):
    def open_and_close(self, close_at=None, day=DAY1):
        s = settings()
        r = self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        self.assertEqual(did, r["decision_id"])
        when = close_at if close_at is not None else T0 + 300_000
        self.synth(T0, when - 1000)
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, when))
        self.assertEqual(res["request"]["status"], "CLOSED")
        return s, did

    def rows(self, session):
        return entry.review_outcomes(self.root, session)

    def report(self, session, manual=None):
        state = os.path.join(self.root, "index_authority_v1")
        reports = os.path.join(self.root, "self_study_v1")
        out = json.loads(brain.daily_review_run(state, reports, session, "[]", json.dumps(manual) if manual is not None else None, None, 30,
                                                None, "prefs.closed_trades", "READ" if manual is not None else "MISSING"))
        doc = None
        p = os.path.join(reports, session + ".json")
        if os.path.exists(p):
            with open(p) as fh:
                doc = json.load(fh)
            doc = doc.get("latest", doc)                                                           # the store keeps latest + revisions
        return out, doc

    # ---- the chain: decision -> admission -> plan -> close -> review row -----------------------------------------------------------
    def test_a_chosen_closed_position_is_one_resolved_row_with_recorded_fees_and_net(self):
        s, did = self.open_and_close()
        rows, status = self.rows("2026-12-04")
        self.assertEqual(status, "READ")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        plan = plans.get_plan(entry.store_dir(self.root), did)
        close = plan["close"]
        self.assertEqual((row["id"], row["entry_decision_id"], row["status"], row["index_key"]), (did, did, "CLOSED", "BNF"))
        self.assertEqual(row["net_pnl"], close["net_rupees"])
        self.assertAlmostEqual(row["fees"], plan["admission"]["exit_contract"]["entry_fee_rupees"] + close["exit_fee_rupees"])
        self.assertEqual(row["exit_reason"], "EXIT_MANUAL")
        self.assertFalse(row["cross_day_exit"])
        out, doc = self.report("2026-12-04")
        self.assertEqual(out["status"], "WRITTEN", out)
        grp = doc["by_index"]["BNF"]["paper_outcome_groups"]["ACTUAL_PAPER|bnf_paper_entry_v1"]["groups"]
        (name, summ), = grp.items()
        self.assertTrue(name.startswith("BNF_PAPER:"))
        self.assertEqual((summ["entries"], summ["resolved"], summ["unresolved"]), (1, 1, 0))
        self.assertEqual(summ["net_pnl_after_costs"], round(close["net_rupees"], 2))
        self.assertEqual(doc["inputs"]["bnf_plan_store_status"], "READ")
        self.assertEqual(doc["inputs"]["authority_history_status"], "UNAVAILABLE_BNF_ONLY")      # said, not hidden

    def test_an_unchosen_recommendation_is_never_realized_pnl(self):
        s = settings(**OFF)
        r = self.cycle(T0, s=s)
        self.assertEqual(r["card"]["action"], "ENTER")                                           # recommended ...
        self.assertEqual(self.overview(), [])                                                    # ... but not admitted
        rows, status = self.rows("2026-12-04")
        self.assertEqual(rows, [])
        self.assertIn(status, ("NO_STORE", "READ_EMPTY"))
        out, doc = self.report("2026-12-04")
        self.assertEqual(out["status"], "AUTHORITY_HISTORY_UNAVAILABLE")                          # no position, no authority history: no report

    def test_rerun_duplicate_close_and_restart_cannot_change_or_double_count(self):
        s, did = self.open_and_close()
        first = self.rows("2026-12-04")
        for k in range(3):                                                                         # duplicate close callbacks
            again = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + 400_000 + k))
            self.assertTrue(again["request"]["replayed"])
        self.cycle(T0 + 900_000, s=s)                                                              # later polls / 'restart'
        self.assertEqual(self.rows("2026-12-04"), first)
        o1, d1 = self.report("2026-12-04")
        o2, d2 = self.report("2026-12-04")
        self.assertEqual((o1["status"], o2["status"]), ("WRITTEN", "ALREADY_COMPLETE"))
        self.assertEqual(d1["by_index"]["BNF"]["paper_outcomes"], d2["by_index"]["BNF"]["paper_outcomes"])

    def test_open_position_stays_open_and_counts_once_in_the_session_it_closes(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        rows, _ = self.rows("2026-12-04")
        self.assertEqual([(r["status"], r["net_pnl"]) for r in rows], [("OPEN", None)])            # visible, unresolved
        t_close = at(10, 0, 0, DAY2)
        self.synth(T0, t_close - 1000)
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, t_close))
        self.assertEqual(res["request"]["status"], "CLOSED")
        d1, _ = self.rows("2026-12-04")                                                            # rerunning the OLD session: as it stood then
        self.assertEqual([r["status"] for r in d1], ["OPEN"])
        d2, _ = self.rows("2026-12-07")
        self.assertEqual([(r["status"], r["cross_day_exit"]) for r in d2], [("CLOSED", True)])
        self.assertIsNotNone(d2[0]["net_pnl"])
        self.assertEqual(self.rows("2026-12-08")[0], [])                                           # nothing after the close
        total_resolved = sum(1 for d in ("2026-12-04", "2026-12-07", "2026-12-08") for r in self.rows(d)[0] if r["status"] == "CLOSED")
        self.assertEqual(total_resolved, 1)                                                        # exactly once across sessions
        o, doc = self.report("2026-12-04")                                                         # the report of the open day says unresolved
        summ = list(doc["by_index"]["BNF"]["paper_outcome_groups"]["ACTUAL_PAPER|bnf_paper_entry_v1"]["groups"].values())[0]
        self.assertEqual((summ["resolved"], summ["unresolved"], summ["net_status"]), (0, 1, "NO_RESOLVED"))

    # ---- manual / pre-existing trades and double counting -------------------------------------------------------------------------
    def test_manual_rows_are_kept_and_a_second_copy_of_the_bnf_position_is_dropped_and_said(self):
        s, did = self.open_and_close()
        manual = [{"id": did, "index_key": "BNF", "net_pnl": 99999.0, "status": "CLOSED", "exit_ts": "2026-12-04T14:20:00+0530"},   # a copy
                  {"id": "legacy-7", "index_key": "BNF", "net_pnl": -250.0, "fees": 40.0, "status": "CLOSED",
                   "exit_ts": "2026-12-04T13:00:00+0530", "strategy_type": "BULL_PUT"},
                  {"id": "nf-1", "index_key": "NF", "net_pnl": 10.0, "status": "CLOSED", "exit_ts": "2026-12-04T11:00:00+0530"}]
        out, doc = self.report("2026-12-04", manual=manual)
        self.assertEqual(out["status"], "WRITTEN", out)
        self.assertEqual(doc["inputs"]["bnf_manual_duplicates_dropped"], [did])
        bnf = doc["by_index"]["BNF"]["paper_outcomes"]
        self.assertEqual(len(bnf["bnf_paper_entry_v1"]["resolved"]), 1)
        self.assertEqual(bnf["bnf_paper_entry_v1"]["resolved"][0]["recorded_net_pnl"], plans.get_plan(entry.store_dir(self.root), did)["close"]["net_rupees"])
        self.assertEqual([r["id"] for r in bnf["manual_or_legacy"]["resolved"]], ["legacy-7"])       # the pre-existing trade is intact
        self.assertEqual(len(doc["by_index"]["NF"]["paper_outcomes"]["manual_or_legacy"]["resolved"]), 1)

    # ---- unavailable / unverified data is said, not filled -------------------------------------------------------------------------
    def test_unverified_settlement_costs_make_the_net_unknown_not_invented(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        store = entry.store_dir(self.root)
        self.synth(T0, at(15, 29, 59))
        self.cycle(at(15, 30, 1), s=s)                                                              # ceased -> SETTLEMENT_PENDING
        pend, _ = self.rows("2026-12-29")
        self.assertEqual([(r["status"], r["net_pnl"]) for r in pend], [("SETTLEMENT_PENDING", None)])
        cease = ms.ist_to_ms(ms.expiry_close("2026-12-29"))
        plans.settle(store, did, official={"value": 64500.0, "published_ms": at(15, 45), "source": "SYNTHETIC", "source_ref": "t"},
                     now_ms=at(16, 0), cost_fn=lambda ec, iv: {"total_rupees": 12.0, "unverified": ["EXCHANGE_CHARGES"], "complete": False},
                     expiry_close_ms=cease)
        self.confirm_closes()                                       # the (online) server confirmed the booked settlement
        rows, _ = self.rows("2026-12-29")
        self.assertEqual(rows[0]["status"], "CLOSED")
        self.assertIsNone(rows[0]["fees"])
        self.assertEqual(rows[0]["net_basis"], "NET_WITH_UNVERIFIED_SETTLEMENT_COSTS")
        out, doc = self.report("2026-12-29")
        summ = list(doc["by_index"]["BNF"]["paper_outcome_groups"]["ACTUAL_PAPER|bnf_paper_entry_v1"]["groups"].values())[0]
        self.assertEqual(summ["net_status"], "UNKNOWN")                                              # never a positive claim from unpriced costs
        self.assertIsNone(summ["net_pnl_after_costs"])

    def test_unreadable_store_is_reported_not_treated_as_no_positions(self):
        self.open_and_close()
        names = os.listdir(entry.store_dir(self.root))
        target = next(os.path.join(entry.store_dir(self.root), n) for n in names if n.endswith(".json"))
        with open(target, "w") as f:
            f.write("{not json")
        rows, status = self.rows("2026-12-04")
        self.assertEqual(rows, [])
        self.assertTrue(status.startswith("UNREADABLE:"), status)

    def test_evening_review_is_due_only_after_the_dated_last_slot(self):
        import daily_review_ledger_v1 as ledger
        self.assertEqual(ledger.due_hm("2026-12-04"), (15, 40))
        self.assertEqual(ledger.due_hm("2026-12-07"), (15, 45))
        self.assertEqual(ledger.due_hm("2026-12-29"), (15, 45))


class OwnerPerTradeCap(Base):
    """The owner REMOVED the per-trade capital cap (2026-12-07): no recommendation, admission, default or restored legacy setting may
    restrict a single trade except AVAILABLE capital and the owner's remaining risk limits."""

    def test_a_trade_above_25000_passes_selection_and_admission_when_capital_and_risk_limits_allow(self):
        r = self.cycle(T0, s=settings())
        plan = self.overview()
        self.assertEqual(len(plan), 1)
        self.assertEqual(r["card"]["action"], "ENTER")
        adm = plans.get_plan(entry.store_dir(self.root), plan[0]["plan_id"])["admission"]
        self.assertGreater(adm["economics"]["affordability_capital_rupees"], 25000.0)             # the ₹36,040 LONG_CE is admitted

    def test_a_saved_legacy_25000_cap_never_reinstates_the_restriction(self):
        from bnf_cp2_testlib import SYNTHETIC_BUDGETS
        s = settings(budgets=dict(SYNTHETIC_BUDGETS, max_per_trade_capital_rupees=25000.0))        # an older stored / restored setting
        r = self.cycle(T0, s=s)
        self.assertEqual(len(self.overview()), 1)
        self.assertEqual(r["card"]["capital"]["status"], "OK")
        bud = plans.get_plan(entry.store_dir(self.root), self.overview()[0]["plan_id"])["decision"]["entry_provenance"]["budgets"]
        self.assertNotIn("max_per_trade_capital_rupees", bud)                                       # not even recorded as a limit

    def test_clean_install_without_the_cap_is_not_blocked_by_its_absence(self):
        from bnf_cp2_testlib import SYNTHETIC_BUDGETS
        b = {k: v for k, v in SYNTHETIC_BUDGETS.items() if k != "max_per_trade_capital_rupees"}
        r = self.cycle(T0, s=settings(budgets=b))
        self.assertEqual(len(self.overview()), 1)

    def test_available_capital_is_still_the_only_per_trade_limit_at_selection_and_admission(self):
        s = settings(paper_account={"balance_rupees": 20000.0, "source": "SYNTHETIC"})              # only ₹20,000 free: the ₹36,040 trade cannot be afforded
        r = self.cycle(T0, s=s)
        self.assertEqual(self.overview(), [])
        self.assertNotEqual(r["card"]["action"], "ENTER")

    def test_clean_install_has_no_default_risk_limits_and_the_card_names_them(self):
        s = settings()
        s.pop("budgets", None)                                               # a clean install / cleared app data: no stored limits at all
        r = self.cycle(T0, s=s)
        self.assertEqual(self.overview(), [])
        self.assertNotEqual(r["card"]["action"], "ENTER")
        self.assertIn("loss_limits", {m["input"] for m in (r["card"].get("missing_inputs") or [])} | set(json.dumps(r["card"]).split('"')))

    def test_admission_honours_a_risk_limit_the_owner_lowered_after_the_recommendation(self):
        from bnf_cp2_testlib import SYNTHETIC_BUDGETS
        s = settings(auto_admit_paper_entries=False)
        r = self.cycle(T0, s=s)
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        lowered = dict(s, budgets=dict(SYNTHETIC_BUDGETS, max_worst_case_loss_rupees=1000.0, settings_source="OWNER_ENTERED_TEST"))
        ent = self.admit(did, sig, lowered, T0 + 1000)
        self.assertEqual(ent["status"], "REFUSED")
        self.assertIn("ADMISSION_ECONOMICS_REFUSED", ent["reason"])
        self.assertEqual(self.overview(), [])

    def test_effective_budgets_tighten_only_and_drop_removed_and_derived_keys(self):
        import bnf_decision_plan_v1 as p
        eff, tightened = p.effective_budgets({"max_loss_budget_rupees": 20000.0, "max_per_trade_capital_rupees": 25000.0, "available_capital_rupees": 1.0},
                                             {"max_loss_budget_rupees": 900000.0})
        self.assertEqual((eff.get("max_loss_budget_rupees"), tightened), (20000.0, []))
        self.assertNotIn("max_per_trade_capital_rupees", eff); self.assertNotIn("available_capital_rupees", eff)
        eff, tightened = p.effective_budgets({"max_loss_budget_rupees": 20000.0}, {"max_loss_budget_rupees": 5000.0, "max_worst_case_loss_rupees": "bad"})
        self.assertEqual((eff["max_loss_budget_rupees"], tightened), (5000.0, ["max_loss_budget_rupees"]))


if __name__ == "__main__":
    unittest.main()
