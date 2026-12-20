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
    def test_frozen_review_long_priority_structural_rank_and_no_refused_row(self):
        rows = [row('incumbent', 'BULL_CALL', 100, 90),
                row('hedge', 'BULL_PUT', 90, 80),
                row('long-expensive', 'LONG_PE', 50, 10),
                row('long-best', 'LONG_CE', 1, 12),
                row('refused', 'LONG_CE', 1000, 1000, eligible=False)]
        frozen = review.compare(rows, selector.rank_eligible(rows)[0])
        self.assertEqual(frozen['incumbent']['candidate_id'], 'incumbent')
        self.assertIs(policy.select(rows, frozen), rows[3])
        self.assertEqual(frozen, review.compare(list(reversed(rows)), rows[0]))
        for menu in ([rows[0]], [row('invalid', 'LONG_CE', 1, 12, risk=0)]):
            self.assertIsNone(policy.select(menu, review.compare(menu, menu[0])))
        self.assertIs(policy.select(rows[:2], review.compare(rows[:2], rows[0])), rows[1])
        with self.assertRaisesRegex(ValueError, 'SELECTION_INCONSISTENT'):
            policy.select(rows + [dict(rows[3])], frozen)
        changed = [dict(r, eligible=False) if r is rows[3] else r for r in rows]
        with self.assertRaisesRegex(ValueError, 'SELECTION_INCONSISTENT'):
            policy.select(changed, frozen)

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
        self.assertEqual(b['chosen']['candidate_id'], a['policy_review']['challenger']['candidate_id'])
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
        self.assertEqual(switched['action'], 'WAIT')
        self.assertIsNone(switched['chosen'])
        self.assertGreater(switched['binding_refusal_counts'][policy.RISK_REFUSAL], 0)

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

    def test_live_missing_inputs_do_not_become_a_proven_wait_or_fill(self):
        with tempfile.TemporaryDirectory() as root:
            r = entry.poll(root, settings(), T0)
            self.assertEqual(r['card']['action'], 'WAIT')
            self.assertEqual(r['card']['recommendation_policy'], policy.provenance())
            self.assertEqual(r['counts']['experimental_paper_comparison']['status'], 'NOT_EVALUATED')
            self.assertEqual(outbox.pending(root)['rows'], [])
