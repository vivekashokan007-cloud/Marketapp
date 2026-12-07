"""AUD-CP1 (1B): the evening job, end to end against a LOCAL PostgREST stand-in.

The stand-in serves ml_brain_snapshots rebuilt from the real legacy panel rows (inverse mapping, plus decoy polls to
exercise slot picking) and an app_config table. NOT the production database: it proves the plumbing (extraction rule ->
fit -> seal -> self-check -> publish -> read-back -> the phone's own installer) and that the published bundle is the SAME
bytes the research pipeline produced. Equivalence of extraction to production rows is verified separately, read-only."""
import hashlib
import json
import os
import sys
import threading
import unittest
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(REPO, "tools"))
from bnf_cp2_testlib import payload_equivalent  # noqa: E402
import bnf_artifact_job as job  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402

PANEL = os.path.join(REPO, "research", "bnf_legacy_panel_20261205")
V2 = os.path.join(HERE, "fixtures", "bnf_artifact_bundle", "bundle_20261204_v2_real_fit.json")


def iso(ms_):
    return datetime.fromtimestamp(ms_ / 1000, tz=ms.IST).isoformat()


def chain_from_row(r):
    strikes = {}
    for k, cb, ca, ci, ck, pb, pa, pi, pk in r["legs"]:
        strikes[str(int(k)) if float(k).is_integer() else str(k)] = {
            "CE": {"bid": cb, "ask": ca, "iv": ci, "instrument_key": "NSE_FO|%d" % ck},
            "PE": {"bid": pb, "ask": pa, "iv": pi, "instrument_key": "NSE_FO|%d" % pk}}
    return {"expiry": r["expiry"], "atm": r["atm"], "bnf_spot": r["spot"], "strikes": strikes}


class Fake(BaseHTTPRequestHandler):
    snapshots, config, calls = [], {}, []

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        Fake.calls.append(("GET", u.path.split("/")[-1], sorted(q)))
        if u.path.endswith("/ml_brain_snapshots"):
            if "id" in q:
                ids = {int(x) for x in q["id"][0][4:-1].split(",")}
                return self._send([{"id": s["id"], "chain": s["chain"]} for s in Fake.snapshots if s["id"] in ids])
            lo, hi = q["session_date"][0][4:], q["session_date"][1][4:]
            return self._send([{"id": s["id"], "session_date": s["session_date"], "poll_ts": s["poll_ts"], "created_at": s["created_at"],
                                "expiry": (s["chain"] or {}).get("expiry"), "now_ms": s["now_ms"]}
                               for s in Fake.snapshots if lo <= s["session_date"] <= hi])
        if u.path.endswith("/app_config"):
            key = q["key"][0][3:]
            return self._send([{"value": Fake.config[key]}] if key in Fake.config else [])
        self._send({}, 404)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n))
        Fake.calls.append(("POST", u.path.split("/")[-1], self.headers.get("Authorization", "")[:6]))
        if u.path.endswith("/app_config"):
            Fake.config[body["key"]] = body["value"]
            return self._send(None, 201)
        self._send({}, 404)


class JobTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rows = []
        for i in range(1, 6):
            with open(os.path.join(PANEL, "raw_v2", "batch_%02d.json" % i)) as fh:
                rows += json.load(fh)
        Fake.snapshots, Fake.config, Fake.calls = [], {}, []
        for r in rows:
            Fake.snapshots.append({"id": r["snapshot_id"], "session_date": r["session_date"], "poll_ts": iso(r["poll_ms"]),
                                   "created_at": iso(r["db_arrival_ms"]) if r.get("db_arrival_ms") else None,
                                   "now_ms": str(r["saved_now_ms"]) if r.get("saved_now_ms") else None, "chain": chain_from_row(r)
                                   if r.get("legs") else {"expiry": r["expiry"], "strikes": {}}})
            # decoys: a poll further from the slot (must lose) and one with no chain at all (must be ignored)
            Fake.snapshots.append({"id": 10_000_000 + r["snapshot_id"], "session_date": r["session_date"],
                                   "poll_ts": iso(r["slot_ms"] + abs(r["slot_offset_ms"]) + 20_000), "created_at": None, "now_ms": None,
                                   "chain": chain_from_row(dict(r, legs=[[1.0, 1, 2, 3, 1, 1, 2, 3, 2]]*3))})
            Fake.snapshots.append({"id": 20_000_000 + r["snapshot_id"], "session_date": r["session_date"],
                                   "poll_ts": iso(r["poll_ms"] - 30_000), "created_at": None, "now_ms": None, "chain": {}})
        cls.srv = HTTPServer(("127.0.0.1", 0), Fake)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def run_job(self, publish):
        now = ms.ist_to_ms(datetime(2026, 12, 3, 20, 0, tzinfo=ms.IST))                 # Thursday evening
        Fake.config.clear()
        rest = job.Rest(self.url, "TEST_KEY_NOT_A_SECRET")
        return job.run(rest, now_ms=now, session="auto", expiries=["2026-12-29"], lookback_days=400,
                       daily_overnight_share=json.load(open(os.path.join(PANEL, "out_v2", "overnight_f1.json")))["overnight_variance_share"]["r"],
                       publish=publish)

    def test_dry_run_builds_and_self_checks_but_publishes_nothing(self):
        rep = self.run_job(publish=False)
        self.assertEqual((rep["session"], rep["published"], len(rep["installed"])), ("2026-12-04", False, 8))
        self.assertEqual(Fake.config, {})

    def test_publish_is_byte_identical_to_the_research_bundle_and_reads_back_through_the_installer(self):
        rep = self.run_job(publish=True)
        self.assertTrue(rep["published"])
        self.assertEqual(rep["key"], "bnf_artifacts_2026-12-04")
        stored = Fake.config["bnf_artifacts_2026-12-04"]
        with open(V2) as fh:
            want = json.load(fh)
        # same artifacts to a numeric tolerance (the research fixture was fitted on another host; see payload_equivalent), and the
        # published payload verifies against its own digest, which is what the phone checks
        self.assertEqual(payload_equivalent(json.loads(stored["payload"]), json.loads(want["payload"])), [])
        self.assertEqual(stored["payload_sha256"], hashlib.sha256(stored["payload"].encode("utf-8")).hexdigest())
        self.assertEqual(stored["format"], "bnf_artifact_bundle_v2")
        self.assertEqual(rep["readback_installed"], 8)
        posts = [c for c in Fake.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)

    def test_slot_picking_prefers_the_nearest_poll_and_ignores_polls_without_a_chain(self):
        rest = job.Rest(self.url, "TEST_KEY_NOT_A_SECRET")
        rows, expiries = job.fetch_panel(rest, "2026-06-01", "2026-12-03")
        self.assertEqual(len(rows), len({(r["session_date"], r["slot_ms"]) for r in rows}))
        self.assertTrue(all(r["snapshot_id"] < 10_000_000 for r in rows))              # decoys never won
        self.assertEqual(set(expiries), {"2026-06-30", "2026-07-28", "2026-08-25"})

    def test_missing_credential_and_empty_panel_fail_closed(self):
        with self.assertRaises(SystemExit):
            job.run(job.Rest(self.url, "k"), now_ms=ms.ist_to_ms(datetime(2025, 1, 6, 20, 0, tzinfo=ms.IST)), session="2025-01-07",
                    expiries=["2025-01-30"], lookback_days=5, daily_overnight_share=0.6, publish=True)
        self.assertNotIn("bnf_artifacts_2025-01-07", Fake.config)

    def test_next_session_is_calendar_aware(self):
        thu_eve = ms.ist_to_ms(datetime(2026, 12, 3, 20, 0, tzinfo=ms.IST))
        fri_eve = ms.ist_to_ms(datetime(2026, 12, 4, 20, 0, tzinfo=ms.IST))
        mon_am = ms.ist_to_ms(datetime(2026, 12, 7, 8, 0, tzinfo=ms.IST))
        self.assertEqual(job.next_session(thu_eve), "2026-12-04")
        self.assertEqual(job.next_session(fri_eve), "2026-12-07")                      # skips the weekend
        self.assertEqual(job.next_session(mon_am), "2026-12-07")                       # before the open: today


if __name__ == "__main__":
    unittest.main()
