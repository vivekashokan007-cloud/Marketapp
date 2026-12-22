import random, unittest
import analyze as A, common as C


class T(unittest.TestCase):
    def test_signal_ignores_the_future(self):
        rng = random.Random(1); mk = lambda: [(100, 100 + rng.random(), 99, 100)] * 25
        days = {"%04d" % i: mk() for i in range(300)}; vix = {d: [(12, 12, 12, 12)] * 25 for d in days}
        a = C.buckets(days, vix); cut = dict(list(days.items())[:280])
        b = C.buckets(cut, vix); self.assertEqual({d: a[d] for d in b}, b); self.assertEqual(len(b), 30)
        d = "0279"; days[d] = days[d][:4] + [(100, 900, 1, 100)] * 21      # after 10:15 must not matter
        self.assertEqual(C.buckets(days, vix)[d], a[d])

    def test_expiry(self):
        es = ["2024-10-09", "2024-10-16", "2024-10-30", "2024-11-06", "2024-11-27"]
        self.assertEqual(C.pick_expiry("NF", "2024-10-09", es), "2024-10-16")
        self.assertEqual(C.pick_expiry("BNF", "2024-10-01", es), "2024-10-30")
        self.assertEqual(C.pick_expiry("BNF", "2024-10-30", es), "2024-11-27")
        self.assertIsNone(C.pick_expiry("BNF", "2024-11-27", es))

    def test_strikes(self):
        s = C.strikes("BNF", 58000, 12)          # 0.8 daily sigma = 350.8
        self.assertEqual([s[k][0] for k in ("SC", "LC", "SP", "LP")], [58400, 58900, 57600, 57100])

    def test_pnl_by_hand(self):
        i = {"SC": 100, "LC": 40, "SP": 90, "LP": 35}; o = {"SC": 70, "LC": 25, "SP": 80, "LP": 30}
        q = A.price_trade("NF", "2026-10-01", 65, A.IC, i, o, 200, "zero")
        self.assertAlmostEqual(q["credit"], 115); self.assertAlmostEqual(q["pnl"], (115 - 95) * 65)
        n = A.price_trade("NF", "2026-10-01", 65, A.IC, i, o, 200, "median")
        slip = (.125 + .05 + .1 + .05) + (.1 + .05 + .1 + .05)
        self.assertAlmostEqual(n["pnl"], (20 - slip) * 65 - n["fees"]); self.assertGreater(n["fees"], 8 * 20 * 1.18)

    def test_loss_is_bounded(self):
        i = {"SC": 100, "LC": 40, "SP": 90, "LP": 35}; o = {"SC": 500, "LC": 300, "SP": 0, "LP": 0}
        self.assertAlmostEqual(A.price_trade("NF", "2026-10-01", 65, A.IC, i, o, 200, "zero")["pnl"], -85 * 65)

    def test_fill_needs_every_leg(self):
        b = {"AC": {"10:16": [5, 0], "10:17": [6, 9]}, "AP": {"10:16": [7, 9], "10:17": [8, 9]}}
        self.assertEqual(A.fill(b, A.STR, "10:16", "10:30"), ({"AC": 6, "AP": 8}, "10:17"))
        self.assertEqual(A.fill({"AC": b["AC"], "AP": {}}, A.STR, "10:16", "10:30"), (None, None))

    def test_verdict_finds_planted_edge_and_rejects_noise(self):
        def rows(edge):
            rng = random.Random(3); out = []
            for i in range(500):
                b = rng.choice(["quiet", "mid", "wide"]); d = C.dt.date(2024, 10, 1) + C.dt.timedelta(days=i)
                out.append({"day": d.isoformat(), "bucket": b, "x": rng.gauss(edge if b == "quiet" else 0, .1)})
            return A.boot(out, "x", .975, 1000)
        self.assertEqual(A.verdict(rows(.05), 0), "SUPPORTED"); self.assertEqual(A.verdict(rows(0), 0), "NOT_SUPPORTED")
        self.assertEqual(A.verdict(rows(-.05), 0), "REJECTED"); self.assertEqual(A.verdict(rows(.05), .2), "INSUFFICIENT_COVERAGE")


if __name__ == "__main__":
    unittest.main()
