"""Synthetic forecast tests on retained broker fixture marks; no economic claim."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bnf_action_selector_v1 as selector
import bnf_decision_plan_v1 as plans
import bnf_experimental_paper_authority_v1 as policy
import bnf_paper_entry_v1 as entry
import bnf_projection_v1 as projection
import bnf_selector_policy_review_v1 as review
import bnf_scenario_engine_v1 as scenarios
import bnf_sync_outbox_v1 as outbox
import ev_v12_fees
from bnf_cp2_testlib import C, T0, SYNTHETIC_BUDGETS, grid_states, synthetic_artifact
from bnf_device_fixture import write_device_files
from test_bnf_paper_cycle_v1 import settings, SESSION, EXPIRY


def artifact(**kwargs):
    return synthetic_artifact(scenarios, [(.010, -.004)] * 48 + [(-.004, .002)] * 16,
                              sessions=8, **kwargs)


def row(name, kind, score, lcb, risk=-100., eligible=True):
    return dict(candidate_id=name, kind=kind, horizon='60m', eligible=eligible,
                lcb_rupees=lcb, var10_rupees=-20., worst_case_loss_rupees=risk, score=score)


class ExperimentalAuthority(unittest.TestCase):
    def test_v2_menu_long_first_then_all_protected_verticals_and_no_refused_row(self):
        rows = [row('incumbent', 'BULL_CALL', 100, 90),
                row('hedge', 'BULL_PUT', 90, 80),
                row('long-expensive', 'LONG_PE', 50, 10),
                row('long-best', 'LONG_CE', 1, 12),
                row('refused', 'LONG_CE', 1000, 1000, eligible=False)]
        incumbent = selector.rank_eligible(rows)[0]
        self.assertEqual(incumbent['candidate_id'], 'incumbent')
        active = policy.compare(rows, incumbent)
        self.assertEqual(active['incumbent']['candidate_id'], 'incumbent')
        # Longs always first, by structural score (12/100 beats 10/100).
        self.assertIs(policy.select(rows, active), rows[3])
        self.assertEqual(active, policy.compare(list(reversed(rows)), rows[0]))
        # The frozen research review is unchanged: credit verticals only.
        frozen = review.compare(rows, incumbent)
        self.assertEqual(frozen['challenger']['candidate_id'], 'long-best')
        self.assertEqual(review.compare(rows[:1], rows[0])['challenger'], None)
        # V2: a debit-only eligible menu now enters the debit vertical.
        self.assertIs(policy.select([rows[0]], policy.compare([rows[0]], rows[0])), rows[0])
        # Credit and debit verticals are ranked together by score: 90/100 > 80/100.
        self.assertIs(policy.select(rows[:2], policy.compare(rows[:2], rows[0])), rows[0])
        cheap_credit = row('hedge2', 'BEAR_CALL', 1, 95)
        self.assertIs(policy.select([rows[0], cheap_credit], policy.compare([rows[0], cheap_credit], rows[0])), cheap_credit)
        # Invalid structural risk and unknown kinds are excluded, never entered.
        menu = [row('invalid', 'LONG_CE', 1, 12, risk=0), row('other', 'IRON_FLY', 1, 50)]
        verdict = policy.compare(menu, None)
        self.assertIsNone(policy.select(menu, verdict))
        self.assertEqual((verdict['policy_excluded'], verdict['menu_excluded']), (2, 1))
        with self.assertRaisesRegex(ValueError, 'SELECTION_INCONSISTENT'):
            policy.select(rows + [dict(rows[3])], active)
        changed = [dict(r, eligible=False) if r is rows[3] else r for r in rows]
        with self.assertRaisesRegex(ValueError, 'SELECTION_INCONSISTENT'):
            policy.select(changed, active)
        tampered = dict(active, challenger=dict(active['challenger'], score=active['challenger']['score'] + 1e-9))
        with self.assertRaisesRegex(ValueError, 'SELECTION_INCONSISTENT'):
            policy.select(rows, tampered)

    def test_all_four_verticals_and_deterministic_ties(self):
        for kind in ("BULL_PUT", "BEAR_CALL", "BULL_CALL", "BEAR_PUT"):
            with self.subTest(kind=kind):
                candidate = row("vertical", kind, 1, 10)
                self.assertIs(policy.select([candidate], policy.compare([candidate], None)), candidate)
        a = row("a", "BEAR_PUT", 1, 10)
        b = dict(a, horizon="120m")
        c = row("z", "BULL_CALL", 100, 10)
        rows = [a, b, c, row("invalid", "LONG_CE", 1, float("nan"))]
        for ordering in (rows, list(reversed(rows))):
            chosen = policy.compare(ordering, None)
            self.assertEqual(chosen["eligible_review"], 3)
            self.assertEqual(chosen["policy_excluded"], 1)
            self.assertIs(policy.select(ordering, chosen), b)

    def project(self, arts=None, **kwargs):
        defaults = dict(cutoff_ms=T0, calendar=C, fee_fn=ev_v12_fees.one_side_fee,
                        budgets=SYNTHETIC_BUDGETS, open_worst_case_rupees=0.)
        defaults.update(kwargs)
        return projection.project(grid_states(), {EXPIRY: {'60m': artifact()}} if arts is None else arts,
                                  **defaults)

    def test_exact_same_rows_predictions_and_eligibility(self):
        baseline = self.project()
        active = self.project(paper_experimental=True)
        a, b = baseline['selection'], active['selection']
        self.assertEqual(a['candidates'], b['candidates'])
        self.assertEqual(a['policy_review'], b['policy_review'])
        self.assertEqual(baseline['premium_projections'], active['premium_projections'])
        self.assertEqual(a['n_eligible'], b['n_eligible'])
        self.assertNotIn('experimental_review', a)
        self.assertEqual(b['experimental_review'], policy.compare(b['candidates'], a['chosen']))
        self.assertEqual(b['chosen']['candidate_id'], b['experimental_review']['challenger']['candidate_id'])
        self.assertEqual(active['decision']['entry_provenance']['selector_version'], policy.VERSION)
        self.assertEqual(active['decision']['entry_provenance']['model_notes']['recommendation_policy'], policy.provenance())
        self.assertNotIn('recommendation_policy', baseline['decision']['entry_provenance']['model_notes'])

    def test_review_risk_refusal_never_falls_back_to_incumbent(self):
        # Explicitly inject unavailable structural scores, preserving the actual
        # evaluated candidate menu and the incumbent's positive eligibility.
        with patch.object(review, 'stable_score', return_value=None):
            switched = self.project(paper_experimental=True)['selection']
        self.assertGreater(switched['n_eligible'], 0)
        self.assertIsNotNone(switched['policy_review']['incumbent'])
        self.assertIsNone(switched['policy_review']['challenger'])
        self.assertIsNone(switched['experimental_review']['challenger'])
        self.assertEqual(switched['action'], 'WAIT')
        self.assertIsNone(switched['chosen'])
        self.assertGreater(switched['binding_refusal_counts'][policy.RISK_REFUSAL], 0)

    def test_projection_enters_eligible_debit_vertical_when_no_long_or_credit_scores(self):
        # Only debit verticals receive a valid structural score here; the frozen
        # credit-only review therefore has no pick, but V2 enters the debit row.
        real = review.stable_score
        debit = lambda r: real(r) if r.get('kind') in ('BULL_CALL', 'BEAR_PUT') else None
        cands = selector.candidate_structures(grid_states(), {EXPIRY: 64500}, dynamic=True)
        margin = {c['candidate_id']: {'required_margin_rupees': 90000.0, 'as_of_ms': T0 - 1000,
                                      'includes_debit': False, 'source': 'SYNTHETIC'}
                  for c in cands if any(l['side'] == 'SHORT' for l in c['legs'])}
        with patch.object(review, 'stable_score', side_effect=debit):
            out = self.project(paper_experimental=True, margin_evidence=margin)['selection']
        eligible_debit = [r for r in out['candidates'] if r['eligible'] and r['kind'] in ('BULL_CALL', 'BEAR_PUT')
                          and real(r) is not None]
        self.assertTrue(eligible_debit, 'fixture must contain an eligible debit vertical')
        self.assertIsNone(out['policy_review']['challenger'])
        self.assertEqual(out['action'], 'ENTER')
        self.assertIn(out['chosen']['kind'], ('BULL_CALL', 'BEAR_PUT'))
        best = max(eligible_debit, key=lambda r: (real(r), [-ord(c) for c in r['candidate_id']]))
        self.assertEqual(round(real(out['chosen']), 12), round(real(best), 12))

    def test_no_artifact_or_unset_risk_or_unauthorized_clock_never_enters(self):
        for arts, kwargs in (({}, {}), (None, {'budgets': selector.unset_budgets()}),
                             ({EXPIRY: {'60m': artifact(evidence_time_basis='POLL_SLOT')}}, {})):
            with self.subTest(kwargs=kwargs, arts=bool(arts)):
                result = self.project(arts, paper_experimental=True, **kwargs)
                self.assertEqual(result['decision']['action'], 'WAIT')
                self.assertIsNone(result['selection']['chosen'])
                self.assertIsNone(result['selection']['policy_review']['challenger'])
        with self.assertRaisesRegex(ValueError, 'MUTUALLY_EXCLUSIVE'):
            self.project(paper_experimental=True, memory={})

    def test_live_cycle_exact_shadow_evidence_no_second_decision_and_manual_tap(self):
        with tempfile.TemporaryDirectory() as root:
            write_device_files(root)
            entry.write_artifacts(root, SESSION, {EXPIRY: {'60m': artifact()}}, provenance='SYNTHETIC_TEST')
            cfg = settings(auto_admit_paper_entries=False)
            r = json.loads(entry.cycle_json(root, json.dumps(cfg), T0))
            comp = r['counts']['experimental_paper_comparison']
            self.assertEqual(comp['status'], 'SAME_EVALUATED_MENU')
            self.assertEqual(comp['incumbent']['action'], 'ENTER')
            self.assertEqual(comp['experimental']['action'], 'ENTER')
            self.assertNotEqual(comp['incumbent']['candidate']['candidate_id'],
                                comp['experimental']['candidate']['candidate_id'])
            self.assertEqual(comp['incumbent']['outcome'], 'NOT_EVALUATED')
            self.assertEqual(r['card']['recommendation_policy'], policy.provenance())
            self.assertEqual(r['card']['admission']['status'], 'NOT_REQUESTED')
            dec = entry.load_decision(root, r['decision_id'])
            self.assertEqual(dec['entry_provenance']['candidate_id'], comp['experimental']['candidate']['candidate_id'])
            self.assertEqual(comp['committed_recommendation']['decision_hash'], dec['decision_hash'])
            self.assertNotIn('experimental_paper_comparison', r['card'])
            self.assertEqual([x['key'] for x in outbox.pending(root)['rows']], ['decision__' + r['decision_id']])
            journal = json.loads((Path(root)/'bnf_poll_evidence_v1'/f'{SESSION}.json').read_text())
            self.assertEqual(journal['records'][0]['counts']['experimental_paper_comparison'], comp)
            self.assertEqual(journal['records'][0]['decision']['entry_provenance']['recommendation_policy'], policy.provenance())
            tap = json.loads(entry.admit_request_json(root, json.dumps(cfg), json.dumps(
                {'decision_id': r['decision_id'], 'legs_signature': r['card']['legs_signature']}), T0 + 1000))
            self.assertEqual(tap['request']['status'], 'ADMITTED')
            self.assertEqual([p['plan_id'] for p in plans.plan_overview(entry.store_dir(root))], [r['decision_id']])

    def test_debit_only_eligible_menu_reaches_single_manual_admission(self):
        # Synthetic settings restrict margin to the debit candidates, and the
        # synthetic risk budget excludes longs. No score or eligibility mock:
        # all candidates must pass the actual projection and admission gates.
        with tempfile.TemporaryDirectory() as root:
            write_device_files(root)
            entry.write_artifacts(root, SESSION, {EXPIRY: {"60m": artifact()}},
                                  provenance="SYNTHETIC_TEST")
            candidates = entry.poll(root, settings(), T0)["candidates"]
            margin = {c["candidate_id"]: {"required_margin_rupees": 40000.0,
                       "as_of_ms": T0, "includes_debit": False}
                      for c in candidates if c["kind"] in ("BULL_CALL", "BEAR_PUT")}
            budgets = dict(SYNTHETIC_BUDGETS, max_worst_case_loss_rupees=12000.,
                           settings_source="SYNTHETIC_TEST_SETTINGS")
            cfg = settings(auto_admit_paper_entries=False, margin_evidence=margin, budgets=budgets)
            r = json.loads(entry.cycle_json(root, json.dumps(cfg), T0))
            comp = r["counts"]["experimental_paper_comparison"]
            self.assertIsNone(comp["frozen_review_choice"])
            self.assertGreater(comp["active_eligible_count"], 0)
            self.assertEqual(comp["experimental"]["action"], "ENTER")
            self.assertEqual(comp["experimental"]["candidate"]["kind"], "BULL_CALL")
            self.assertEqual(r["card"]["admission"]["status"], "NOT_REQUESTED")
            req = json.dumps({"decision_id": r["decision_id"],
                              "legs_signature": r["card"]["legs_signature"]})
            tap = json.loads(entry.admit_request_json(root, json.dumps(cfg), req, T0 + 1000))
            self.assertEqual(tap["request"]["status"], "ADMITTED")
            entry.admit_request_json(root, json.dumps(cfg), req, T0 + 2000)
            self.assertEqual([p["plan_id"] for p in plans.plan_overview(entry.store_dir(root))],
                             [r["decision_id"]])
            self.assertEqual({x["key"] for x in outbox.pending(root)["rows"]},
                             {"decision__" + r["decision_id"], "admission__" + r["decision_id"]})

    def test_live_missing_inputs_do_not_become_a_proven_wait_or_fill(self):
        with tempfile.TemporaryDirectory() as root:
            r = entry.poll(root, settings(), T0)
            self.assertEqual(r['card']['action'], 'WAIT')
            self.assertEqual(r['card']['recommendation_policy'], policy.provenance())
            self.assertEqual(r['counts']['experimental_paper_comparison']['status'], 'NOT_EVALUATED')
            self.assertEqual(outbox.pending(root)['rows'], [])
