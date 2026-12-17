import json
import os
import tempfile
import unittest
from datetime import datetime

import bnf_forward_study_v1 as study
import bnf_market_state_v1 as market
import bnf_poll_evidence_v1 as journal


class ForwardStudy(unittest.TestCase):
    def tick(self, clock):
        return market.ist_to_ms(datetime.fromisoformat('2026-12-15T'+clock+':30+05:30'))

    def captures(self, t, forward):
        expiry = study.EXPIRY
        members = ['NSE_EQ|TEST'+str(i) for i in range(14)]
        future = 'NSE_FO|58872'
        def cap(ep, body):
            return dict(endpoint=ep, capture_id=ep+str(t), receipt_ms=t-50,request_started_ms=t-75,body=body)
        master = cap('/instrument-master', dict(day='2026-12-15', members=[dict(instrument_key=k) for k in members],
             futures=[dict(instrument_type='FUT',instrument_key=future,expiry=expiry,underlying_symbol='BANKNIFTY')]))
        opts = [dict(instrument_key='NSE_FO|'+str(i),expiry=expiry,lot_size=30,strike_price=64000,
                     instrument_type=s,segment='NSE_FO',underlying_key=market.INDEX_KEY)
                for i,s in enumerate(study.SIDES,100)]
        data = {}
        for k in members+[future]+[o['instrument_key'] for o in opts]:
            mid = forward if k==future else 900
            data[k] = dict(instrument_token=k,timestamp=market.ms_to_ist(t-60).isoformat(),
                          depth=dict(buy=[dict(price=mid-1,quantity=60)],sell=[dict(price=mid+1,quantity=60)]))
        return [master,cap('/v2/option/contract',dict(data=opts)),cap('/v3/market-quote/quotes',dict(status='success',data=data))]

    def test_archive_entry_then_mark_and_keep_later_enter(self):
        records = []
        with tempfile.TemporaryDirectory() as d:
            for clock, f in [('09:15',64200),('09:50',63950),('10:05',64000),('11:05',64000)]:
                now=self.tick(clock)
                journal.record(d,'2026-12-15',now,{}, {}, {'action':'WAIT'},captures=self.captures(now,f),alternatives={'test':True})
                with open(os.path.join(d,'bnf_poll_evidence_v1','2026-12-15.json')) as stream:
                    records=json.load(stream)['records']
            entry=records[2]['forward_study']
            self.assertIn('prediction',entry,entry)
            self.assertEqual(set(entry['pair']),set(study.SIDES))
            mark=records[3]['forward_study']['marks']
            self.assertEqual(mark['entry_ms'],entry['at'])
            self.assertLess(mark['legs']['CE']['net'],0)
            journal.record(d,'2026-12-15',now+1,{}, {}, {'action':'ENTER','decision_id':'d2'},alternatives={'test':2})
            with open(os.path.join(d,'bnf_poll_evidence_v1','2026-12-15.json')) as stream:
                self.assertEqual(json.load(stream)['records'][-1]['alternatives'],{'test':2})

    def test_gaps_future_and_outside_frozen_sessions(self):
        now=self.tick('10:05')
        caps=self.captures(now,64000)
        self.assertEqual(study.sample(caps,[],now,605)['reason'],'MISSING_OPEN_OR_PRIOR')
        caps[-1]['receipt_ms']=now+1
        self.assertIn('QUOTE',study.sample(caps,[],now,605)['reason'])
        self.assertIsNone(study.slot(self.tick('10:10')))
        self.assertIsNone(study.slot(market.ist_to_ms(datetime.fromisoformat('2026-12-22T10:05:00+05:30'))))
