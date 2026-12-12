import unittest
import brain

class ManualSingleLegFrictionTest(unittest.TestCase):
    def test_single_leg_live_valuation_preserves_exact_quantity(self):
        for strategy, option in [('LONG_CE', 'CE'), ('LONG_PE', 'PE')]:
            trade = {'id':'manual', 'strategy_type':strategy, 'buy_strike':64000,
                'buy_type':option, 'index_key':'BNF', 'paper':True, 'is_credit':False,
                'entry_premium':100, 'entry_date':'2026-12-11T04:00:00Z',
                'expiry':'2026-12-29', 'contract_lot_size':30, 'number_of_lots':2,
                'quantity_units':60, 'lot_size':60}
            result = brain.compute_position_live(trade,
                {'strikes':{'64000':{option:{'ltp':120}}}}, {}, {'bnfSpot':64000},
                15, {'today_ist':'2026-12-11'}, {})
            self.assertEqual(1200, result.get('current_pnl'), result)
            self.assertEqual(1, result['legs_required'])
            self.assertEqual(60, result['lot_size_resolved'])

    def test_exactly_one_buy_leg_for_manual_call_and_put(self):
        for strategy, option in [('LONG_CE', 'CE'), ('LONG_PE', 'PE')]:
            trade = {'strategy_type': strategy, 'buy_strike': 64000, 'buy_type': option,
                     'sell_strike': None, 'sell_type': None, 'entry_premium': 100,
                     'buy_ltp': 100, 'lot_size': 30, 'is_credit': False, 'index_key': 'BNF',
                     'entry_date': '2026-12-11T04:00:00Z', 'exit_date': '2026-12-11T06:00:00Z',
                     'close_leg_quotes': {'buy': {'ltp': 121, 'bid': 120, 'ask': 122}}}
            candidate = brain._trade_to_teacher_candidate(trade)
            self.assertEqual([('buy',64000,option)], brain._teacher_candidate_leg_specs(candidate))
            result = brain.compute_live_friction(trade)
            self.assertIsNotNone(result.get('friction_cost'), result)
            self.assertGreater(result['friction_cost'], 0)

if __name__ == '__main__':
    unittest.main()
