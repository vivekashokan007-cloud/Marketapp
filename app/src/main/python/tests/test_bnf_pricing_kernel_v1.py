"""Exercise the compiled C rows directly when the review runner supplies the library."""
import math
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import bnf_pricing_kernel as kernel
import bnf_premium_forecaster_v1 as forecast
import ev_v12_fees as fees


@unittest.skipUnless(kernel.STATUS == "READY", "host has no checked native kernel")
class NativePricing(unittest.TestCase):
    def test_grid_uses_canonical_floor_and_black76_for_both_option_types(self):
        rng = random.Random(20261211)
        ticks = 1500
        paths = [(rng.uniform(-1, 1), rng.uniform(-1, 1)) for _ in range(ticks)]
        taus = kernel.doubles(rng.uniform(1.e-6, 1.0) for _ in paths)
        dfs = kernel.doubles(rng.uniform(.8, 1.) for _ in paths)
        for option in ("PE", "CE"):
            values, floored = kernel.grid(kernel.pack_path(paths), taus, dfs, 63600., 64000., .17, .01, option == "CE")
            expected = [forecast.black76(63600. * math.exp(change), 64000., tau, max(.01, .17 + div), option, df)
                        for (change, div), tau, df in zip(paths, taus, dfs)]
            self.assertEqual([x.hex() for x in values], [x.hex() for x in expected])
            self.assertEqual(floored, sum(.17 + div < .01 for _, div in paths))

    def test_dated_exit_fees_and_net_are_exact_for_each_leg_order(self):
        dates = ["2026-02-27", "2026-03-02", "2026-04-02"] * 4
        values = [0., -0., .125, .126, .124, 1.5, 9.25, 1000.1, 777.05, 88.512, 108.13, 0.]
        for sides in ([True], [False], [True, False], [False, True], [False, False], [True, True]):
            rows = [(kernel.doubles(values if j == 0 else reversed(values)), long, .125, 4.1)
                    for j, long in enumerate(sides)]
            units, entry_fee = 30, 47.911
            dated = kernel.pack_rates([(0, False, 0., date) for date in dates], len(rows))
            observed_fees = kernel.doubles([0.] * len(dates))
            pnl, max_sell, max_buy = kernel.net(rows, units, entry_fee, dated, observed_fees)
            sells, buys = [], []
            for i, day in enumerate(dates):
                sell = buy = cash = 0.
                for model, long, haircut, entry in rows:
                    if long:
                        px = max(0., model[i] - haircut)
                        sell += px
                        cash += px - entry
                    else:
                        px = model[i] + haircut
                        buy += px
                        cash += entry - px
                fee = fees.one_side_fee(sell, buy, len(rows), units, day) if sell + buy > 0. else 0.
                self.assertEqual(observed_fees[i].hex(), fee.hex())
                self.assertEqual(pnl[i].hex(), (units * cash - entry_fee - fee).hex())
                sells.append(sell)
                buys.append(buy)
            self.assertEqual((max_sell, max_buy), (max(sells), max(buys)))

    def test_invalid_inputs_refuse_native_result_and_bad_lengths_cannot_enter_c(self):
        one = kernel.doubles([1.])
        self.assertIsNone(kernel.grid(kernel.doubles([1000., 0.]), one, one, 63000., 63500., .17, .01, True))
        with self.assertRaises(ValueError):
            kernel.grid(one, one, one, 63000., 63500., .17, .01, True)
        with self.assertRaises(ValueError):
            kernel.net([(one, True, 0., 0.)], 30, 1., one)
        rates = kernel.pack_rates([(0, False, 0., "2026-12-11")], 1)
        self.assertIsNone(kernel.net([(kernel.doubles([math.inf]), False, 0., 0.)], 30, 1., rates))
