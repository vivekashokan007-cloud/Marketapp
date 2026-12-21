"""NSE dated-master identity recovery: parsing, as-of rule, ambiguity, token reuse, dry-run-only guard. No network."""
import gzip
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.join(REPO, "app", "src", "main", "python"))
import bnf_contract_master_recovery as R   # noqa: E402
import bnf_artifact_job as job             # noqa: E402
from datetime import date                  # noqa: E402

HDR = ("FinInstrmId,UndrlygFinInstrmId,FinInstrmNm,TckrSymb,XpryDt,StrkPric,OptnTp,PrtdToTrad,MinLot,NewBrdLotQty,BidIntrvl,StartDt,EndDt,MtrtyDt,"
       "PdctStartDt,SrsId,AsstCd,UndrlygInstrmAsstClss,StockNm")
DEC29 = 1483021800           # 2026-12-29 (seconds since 1980-01-01)
SEP29 = 1475159400           # 2026-09-29


def row(token, exp, strike, typ, name="BANKNIFTY26DEC00000CE", nm="OPTIDX", sym="BANKNIFTY"):
    return "%d,26009,%s,%s,%d,%d,%s,0,30,30,5,1475280000,0,%d,,XX,,,%s" % (token, nm, sym, exp, strike * 100, typ, exp, name)


def master(*rows):
    return gzip.compress(("\n".join([HDR] + list(rows)) + "\n").encode())


class Parse(unittest.TestCase):
    def test_only_banknifty_option_rows_with_decoded_expiry_strike_and_lot(self):
        raw = master(row(35000, DEC29, 69400, "CE"), row(35001, DEC29, 69400, "PE"), row(40000, DEC29, -1, "XX", nm="FUTIDX"),
                     row(50000, DEC29, 26000, "CE", sym="NIFTY"))
        out = R.parse(raw)
        self.assertEqual([(r["token"], r["expiry"], r["strike"], r["type"], r["min_lot"], r["brd_lot"]) for r in out],
                         [(35000, "2026-12-29", 69400.0, "CE", 30, 30), (35001, "2026-12-29", 69400.0, "PE", 30, 30)])

    def test_a_missing_column_is_refused_not_guessed(self):
        bad = gzip.compress(b"A,B,C\n1,2,3\n")
        with self.assertRaisesRegex(ValueError, "MASTER_COLUMN_MISSING"):
            R.parse(bad)


class Resolver(unittest.TestCase):
    def make(self, files):
        def fetch(d):
            f = files.get(d.isoformat())
            return ("u", 200 if f is not None else 404, f or b"")
        return R.IdentityResolver(fetch_fn=fetch, parse_fn=R.parse)

    def test_token_comes_from_the_file_dated_that_session(self):
        r = self.make({"2026-10-05": master(row(35000, DEC29, 69400, "CE")), "2026-10-06": master(row(99999, DEC29, 69400, "CE"))})
        self.assertEqual(r.resolve("2026-10-05", "2026-12-29", 69400, "CE"), 35000)       # NOT the later file
        self.assertEqual(r.resolve("2026-10-06", "2026-12-29", 69400, "CE"), 99999)

    def test_a_contract_expiring_today_uses_the_previous_available_file_only(self):
        r = self.make({"2026-09-25": master(row(35000, SEP29, 72600, "CE")), "2026-09-29": master(row(35000, DEC29, 69400, "CE"))})
        self.assertEqual(r.resolve("2026-09-29", "2026-09-29", 72600, "CE"), 35000)       # via 2026-09-25 (26-28 have no files)
        self.assertEqual(r.resolve("2026-09-29", "2026-12-29", 69400, "CE"), 35000)       # the reused token, valid for the NEW contract that day

    def test_missing_file_ambiguity_and_unknown_contract_resolve_to_none_and_are_counted(self):
        r = self.make({"2026-10-05": master(row(1, DEC29, 69400, "CE"), row(2, DEC29, 69400, "CE"))})
        self.assertIsNone(r.resolve("2026-10-05", "2026-12-29", 69400, "CE"))             # two tokens for one key
        self.assertIsNone(r.resolve("2026-10-05", "2026-12-29", 12345, "CE"))
        self.assertIsNone(r.resolve("2026-10-07", "2026-12-29", 69400, "CE"))             # no file that day
        self.assertEqual((r.counts["ambiguous"], r.counts["no_contract"], r.counts["no_master_file"]), (1, 1, 1))


class Reuse(unittest.TestCase):
    def test_recovered_legs_with_a_token_seen_under_two_expiries_are_dropped_native_ones_never(self):
        a = {"expiry": "2026-09-29", "legs": [[72600.0, 1, 2, None, 35000, 1, 2, None, 35001]], "recovered": {(72600.0, "CE"), (72600.0, "PE")}}
        b = {"expiry": "2026-12-29", "legs": [[69400.0, 1, 2, None, 35000, 1, 2, None, 35001]], "recovered": set()}       # native keys, same tokens
        c = {"expiry": "2026-12-29", "legs": [[69600.0, 1, 2, None, 35002, 1, 2, None, 35003]], "recovered": {(69600.0, "CE")}}
        out = job.drop_reused_recovered([a, b, c])
        self.assertEqual(out["recovered_legs_dropped_for_token_reuse"], 2)
        self.assertEqual(a["legs"][0][4], None); self.assertEqual(a["legs"][0][8], None)
        self.assertEqual(b["legs"][0][4], 35000)                                         # native untouched
        self.assertEqual(c["legs"][0][4], 35002)                                         # not reused -> kept


class DryRunOnly(unittest.TestCase):
    def test_identity_recovery_with_publish_is_refused_before_anything_runs(self):
        import subprocess
        env = dict(os.environ, SUPABASE_SERVICE_ROLE_KEY="TEST_NOT_A_SECRET")
        p = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "bnf_artifact_job.py"), "--supabase-url", "http://127.0.0.1:9",
                            "--overnight-json", os.path.join(REPO, "research", "bnf_legacy_panel_20261205", "out_v2", "overnight_f1.json"),
                            "--session", "2099-01-05", "--publish", "--identity-recovery", "--now-ms", "1796540000000"],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("IDENTITY_RECOVERY_IS_DRY_RUN_ONLY", p.stderr)


if __name__ == "__main__":
    unittest.main()
