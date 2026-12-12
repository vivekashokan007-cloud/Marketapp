import json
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
                     'paper': True, 'entry_snapshot': {'manual_entry': True},
                     'entry_date': '2026-12-11T04:00:00Z', 'exit_date': '2026-12-11T06:00:00Z',
                     'close_leg_quotes': {'buy': {'ltp': 121, 'bid': 120, 'ask': 122}}}
            candidate = brain._trade_to_teacher_candidate(trade)
            self.assertEqual([('buy',64000,option)], brain._teacher_candidate_leg_specs(candidate))
            for units, expected_fee, expected_stt in [(30, 55.46, 5.40), (60, 63.73, 10.80)]:
                result = brain.compute_live_friction({**trade, 'lot_size': units})
                self.assertEqual(expected_fee, result.get('friction_cost'), result)
                self.assertEqual(expected_stt, result['breakdown']['stt'])
                self.assertEqual(40, result['breakdown']['brokerage'])
                encoded = json.dumps(trade['entry_snapshot'])
                serialized = brain.compute_live_friction({**trade, 'entry_snapshot': encoded, 'lot_size': units})
                self.assertEqual(result, serialized)

    def test_spread_charges_both_sell_legs_using_the_respective_trade_dates(self):
        trade = {'strategy_type': 'BEAR_CALL', 'buy_strike': 64000, 'buy_type': 'CE',
                 'sell_strike': 63500, 'sell_type': 'CE', 'entry_premium': 50,
                 'buy_ltp': 100, 'sell_ltp': 150, 'lot_size': 30, 'is_credit': True, 'index_key': 'BNF',
                 'paper': True, 'entry_snapshot': {'manual_entry': True},
                 'entry_date': '2026-03-31T04:00:00Z', 'exit_date': '2026-04-01T06:00:00Z',
                 'close_leg_quotes': {'buy': {'bid': 120, 'ask': 122}, 'sell': {'bid': 165, 'ask': 167}}}
        result = brain.compute_live_friction(trade)
        self.assertEqual(9.90, result['breakdown']['stt'])
        self.assertEqual(3600, result['breakdown']['long_exit_sell_premium'])

    def test_exact_manual_valuation_refuses_wrong_expiry_and_untagged_price_map(self):
        trade = {'id':'manual-jan', 'strategy_type':'LONG_CE', 'buy_strike':64000, 'buy_type':'CE',
                 'buy_instrument_key':'NSE_FO|JAN', 'index_key':'BNF', 'paper':True,
                 'is_credit':False, 'entry_premium':900, 'entry_date':'2026-12-11T04:00:00Z',
                 'expiry':'2027-01-26', 'contract_lot_size':30, 'number_of_lots':1,
                 'quantity_units':30, 'lot_size':30, 'entry_snapshot':{'manual_entry':True}}
        def value(leg):
            return brain.compute_position_live(trade, {'strikes':{'64000':{'CE':leg}}}, {},
                {'bnfSpot':64000}, 15, {'today_ist':'2026-12-11', 'bnfLtpMap':{'64000':{'CE':300}}}, {})
        dec = {'ltp':300, 'contract_expiry':'2026-12-29', 'underlying_key':'NSE_INDEX|Nifty Bank',
               'instrument_key':'NSE_FO|DEC'}
        self.assertEqual('unavailable', value(dec)['valuation_quality'])
        self.assertEqual('unavailable', value({**dec, 'contract_expiry':'2027-01-26'})['valuation_quality'])
        jan = {**dec, 'contract_expiry':'2027-01-26', 'instrument_key':'NSE_FO|JAN', 'ltp':910}
        self.assertEqual(300, value(jan)['current_pnl'])
        trade['entry_snapshot'] = json.dumps(trade['entry_snapshot'])
        trade['buy_strike'] = '64000'
        self.assertEqual(300, value(jan)['current_pnl'])
        self.assertEqual('unavailable', value({**jan, 'instrument_key':'NSE_FO|WRONG'})['valuation_quality'])
        trade['buy_strike'] = '64000.001'
        self.assertEqual('unavailable', value(jan)['valuation_quality'])

    def test_unbounded_call_profit_does_not_raise_in_book_signal(self):
        trade = {'max_profit':None, 'current_pnl':800, 'strategy_type':'LONG_CE'}
        brain.position_book_signal(trade, [], {}, {}, {})

    def test_owner_plan_suppresses_conflicting_pushes_but_preserves_the_advisory_verdict(self):
        trade = {'id': 'owner', 'paper': True, 'index_key': 'BNF', 'strategy_type': 'LONG_CE',
                 'sell_strike': None, 'buy_strike': '64000', 'buy_type': 'CE',
                 'current_pnl': 250, 'max_profit': None, 'max_loss': 3000,
                 'valuation_quality': 'full', 'forces': {'aligned': 1},
                 'entry_snapshot': json.dumps({'manual_entry': True, 'manual_paper_contract_version': 1,
                     'owner_exit_plan': {'stop_close_premium': 50, 'target_close_premium': 180}})}
        for action in ('BOOK', 'EXIT'):
            verdict = {'action': action, 'urgency': 'NOW'}
            result = {'positions': {'owner': {'verdict': verdict}}}
            alerts = brain.evaluate_alerts([trade], [], result, {'live': {}})
            self.assertFalse(any(a['key'].startswith(('POS_BOOK_', 'POS_VERDICT_')) for a in alerts))
            self.assertEqual(verdict, result['positions']['owner']['verdict'])
            legacy_alerts = brain.evaluate_alerts([{**trade, 'entry_snapshot': {}}], [], result, {'live': {}})
            self.assertTrue(any(a['key'] == f'POS_VERDICT_{action}_owner' for a in legacy_alerts))
        trade.update(valuation_quality='unavailable', current_pnl=None, legs_required=1, legs_quoted=0)
        alerts = brain.evaluate_alerts([trade], [], {}, {'live': {}})
        body = next(a['body'] for a in alerts if a['key'] == 'POS_DATA_QUALITY_owner')
        self.assertIn('64000 CE', body)
        self.assertNotIn('None', body)

if __name__ == '__main__':
    unittest.main()
