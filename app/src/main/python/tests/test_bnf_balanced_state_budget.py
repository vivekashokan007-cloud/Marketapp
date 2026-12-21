"""Synthetic wide-universe regressions: no trading or market accuracy claims."""
from collections import Counter
import random
import unittest
from unittest.mock import patch
import bnf_paper_entry_v1 as entry

class BalancedStateBudget(unittest.TestCase):
    def market(self, expiries=4, pairs=45):
        master={}
        data={}
        for e in range(expiries):
            expiry=f"2026-{e+8:02d}-27"
            for cp in ("CE","PE"):
                for i in range(pairs):
                    key=f"NSE_FO|{100000+len(master)}"
                    master[key]=dict(expiry=expiry,option_type=cp,strike=62300+100*i,instrument_key=key)
                    data[key]=dict(instrument_token=key)
        return master,data

    def select(self,master,data,cap=120):
        with patch.object(entry.market,"option_master",return_value=master),patch.object(entry,"_spot_hint",return_value=64500),patch.object(entry,"MAX_STATES",cap):
            return entry._state_keys([dict(endpoint="/v3/market-quote/quotes",body={"data":data})],1,30)

    def test_wide_universe_round_robin_is_stable_and_balanced(self):
        master,data=self.market()
        chosen,_,quoted=self.select(master,data)
        self.assertEqual(quoted,360)
        self.assertEqual(len(chosen),120)
        groups=Counter((master[k]["expiry"],master[k]["option_type"]) for k in chosen)
        self.assertEqual(len(groups),8)
        self.assertEqual(set(groups.values()),{15})
        for g in groups:
            nearest=sorted((k for k in master if (master[k]["expiry"],master[k]["option_type"])==g),
                           key=lambda k:(abs(master[k]["strike"]-64500),master[k]["strike"],k))[:15]
            self.assertEqual([k for k in chosen if (master[k]["expiry"],master[k]["option_type"])==g],nearest)
        for seed in range(5):
            order=list(data);random.Random(seed).shuffle(order)
            self.assertEqual(self.select(master,{k:data[k] for k in order})[0],chosen)

    def test_no_partial_round_even_when_limit_not_divisible(self):
        master,data=self.market(expiries=2,pairs=5)
        chosen,_,quoted=self.select(master,data,cap=7)
        self.assertEqual(quoted,20)
        self.assertEqual(len(chosen),4)
        self.assertEqual(len({(master[k]["expiry"],master[k]["option_type"]) for k in chosen}),4)
        self.assertEqual(self.select(master,data,cap=3)[0],[])

    def test_sparse_real_side_is_not_fabricated_or_replaced(self):
        master,data=self.market(expiries=2,pairs=10)
        keys=[k for k in data if master[k]["expiry"]=="2026-08-27" and master[k]["option_type"]=="PE"]
        for k in keys[1:]:
            data.pop(k)
        chosen,_,quoted=self.select(master,data,cap=12)
        self.assertEqual(quoted,31)
        self.assertIn(keys[0],chosen)
        self.assertTrue(set(chosen).issubset(data))
        self.assertFalse(set(keys[1:]) & set(chosen))
        groups=Counter((master[k]["expiry"],master[k]["option_type"]) for k in chosen)
        self.assertEqual(groups["2026-08-27","PE"],1)
        self.assertEqual(set(v for k,v in groups.items() if k!=("2026-08-27","PE")),{3})
