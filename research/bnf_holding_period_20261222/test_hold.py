import collections, datetime as dt, random, unittest
import hold as H

K = {"SC": 58400, "LC": 58900, "SP": 57600, "LP": 57100, "ATM": 58000}


class T(unittest.TestCase):
    def test_legs(self):
        self.assertEqual(H.legs_for("credit", True, K), [(-1, 57600, "PE"), (1, 57100, "PE")])
        self.assertEqual(H.legs_for("debit", False, K), [(1, 58000, "PE"), (-1, 57500, "PE")])
        self.assertEqual(len(H.legs_for("condor", True, K)), 4)

    def test_pnl_by_hand(self):
        c = H.legs_for("credit", True, K); a, risk, _ = H.pnl(c, [600, 400], [500, 350], 30, "2026-10-01", "2026-10-07", "zero")
        self.assertAlmostEqual(a, 50 * 30); self.assertAlmostEqual(risk, 300 * 30)
        d = H.legs_for("debit", True, K); a, risk, _ = H.pnl(d, [900, 650], [1100, 750], 30, "2026-10-01", "2026-10-07", "zero")
        self.assertAlmostEqual(a, 100 * 30); self.assertAlmostEqual(risk, 250 * 30)
        net, _, fees = H.pnl(c, [600, 400], [500, 350], 30, "2026-10-01", "2026-10-07", "median")
        self.assertAlmostEqual(net, (50 - .875 - .875 - .875 - .575) * 30 - fees); self.assertGreater(fees, 4 * 20 * 1.18)

    def test_clamp(self):
        c, d = H.legs_for("credit", True, K), H.legs_for("debit", True, K)
        self.assertEqual(H.clamp(c, [700, 100]), ([600, 100], True)); self.assertEqual(H.clamp(d, [90, 100]), ([100, 100], True))
        self.assertEqual(H.clamp(d, [700, 300]), ([700, 300], False))

    def test_plan_is_causal_and_holds_never_cross_expiry(self):
        rng = random.Random(1); ds = []; x = dt.date(2024, 8, 1)
        while len(ds) < 90:
            ds.append(x.isoformat()) if x.weekday() < 5 else None; x += dt.timedelta(days=1)
        px = lambda: (lambda c: [(c, c, c, c)] * 25)(58000 + rng.gauss(0, 500))
        days = collections.OrderedDict((d, px()) for d in ds); vix = {d: [(12,) * 4] * 25 for d in ds}
        con = {e: collections.defaultdict(lambda: ["k", 15]) for e in ("2024-10-30", "2024-11-27", "2024-12-24")}
        p = H.plan(days, vix, con); self.assertTrue(p)
        for r in p:
            self.assertLess(r["exits"][5], r["expiry"]); self.assertEqual(ds.index(r["exits"][3]) - ds.index(r["day"]), 3)
        d = p[10]["day"]; days2 = collections.OrderedDict(days)
        for z in ds[ds.index(d) + 1:]:
            days2[z] = [(1, 1, 1, 1)] * 25
        days2[d] = days[d][:4] + [(1, 1, 1, 1)] * 21
        q = next(r for r in H.plan(days2, vix, con) if r["day"] == d); self.assertEqual(q["legs"], p[10]["legs"])

    def test_inference_finds_planted_edge_only(self):
        def rows(edge):
            rng = random.Random(5); out = []
            for m in range(27):
                sh = rng.gauss(0, .03)
                for i in range(20):
                    for s, h in H.CELLS:
                        r = sh + rng.gauss(edge if (s, h) == ("credit", 3) else 0, .3)
                        out.append(dict(structure=s, hold=h, expiry="%02d" % m, median_R=r, p75_R=r, zero_R=r, median_rs=r, zero_rs=r, fees=0, risk=1))
            return H.infer(out, 1000)[0]
        a = rows(.12); self.assertEqual(a["credit", 3]["verdict"], "SUPPORTED")
        self.assertEqual({o["verdict"] for c, o in a.items() if c != ("credit", 3)}, {"NOT_PROVEN"})
        self.assertEqual({o["verdict"] for o in rows(0).values()}, {"NOT_PROVEN"})


if __name__ == "__main__":
    unittest.main()
