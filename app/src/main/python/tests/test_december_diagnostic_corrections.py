import json
import tempfile
import unittest

import bnf_action_selector_v1 as selector
import bnf_paper_entry_v1 as entry
import bnf_poll_evidence_v1 as evidence


def candidate(identifier, lcb, refusals, eligible=False, score=None):
    return {
        "candidate_id": identifier, "kind": "LONG_CE", "horizon": "60m",
        "lcb_rupees": lcb, "eligible": eligible, "score": score,
        "refusals": refusals, "policy_session_mean_rupees": -174.12,
        "se_session_rupees": 147.64, "t_crit": 1.721,
        "economics": {"legs": [{"instrument_key": "key"}], "units": 30},
    }


STATES = {
    ("2026-12-29", 63000, "CE"): {
        "instrument_key": "key", "quote": {"bid_qty": 30, "ask_qty": 30, "times": {}},
        "forward": {"forward": 63000}, "tau_entry_years": 0.02,
    }
}


class DiagnosticCorrectionTest(unittest.TestCase):
    def test_margin_queue_prioritizes_candidates_with_fewer_other_refusals(self):
        def row(identifier, mean, other):
            return {"candidate_id": identifier, "stats": {"mean": mean},
                    "refusals": ["MARGIN_EVIDENCE_MISSING"] + other,
                    "economics": {"units": 30, "legs": [{"instrument_key": identifier, "side": "SHORT"}]}}
        blocked = [row(str(i), 1000 + i, ["LCB_NOT_POSITIVE", "TARGET_STOP_UNSUPPORTED"]) for i in range(4)]
        ready = row("ready", 1, [])
        results = entry._margin_target_rows(blocked + [ready])
        self.assertEqual(results[0]["candidate_id"], "ready")
        self.assertEqual(len(results), entry.MARGIN_TARGETS_MAX)
        self.assertTrue(all(not any(k.startswith("_") for k in x) for x in results))
        # A later horizon for the same basket may be closer to eligible.
        closer = row("same", 1, [])
        closer["economics"]["units"] = 31
        self.assertEqual(entry._margin_target_rows([row("same", 1000, ["LCB_NOT_POSITIVE"]), closer])[0]["quantity"], 31)
    def test_supported_refused_plan_precedes_less_negative_unsupported_plan(self):
        rows = [candidate("invalid", -10, ["TARGET_STOP_UNSUPPORTED", "LCB_NOT_POSITIVE"]),
                candidate("supported", -428, ["LCB_NOT_POSITIVE"])]
        result = evidence.alternatives(rows, STATES)["LONG_CE"]
        self.assertEqual(result["candidate_id"], "supported")
        self.assertEqual(result["policy_session_mean_rupees"], -174.12)
        self.assertEqual(result["se_session_rupees"], 147.64)

    def test_eligible_and_book_quality_keep_precedence(self):
        eligible = candidate("eligible", -900, [], eligible=True, score=2)
        supported = candidate("supported", -20, ["LCB_NOT_POSITIVE"])
        self.assertEqual(evidence.alternatives([supported, eligible], STATES)["LONG_CE"]["candidate_id"], "eligible")
        bad_book = candidate("bad", -10, ["FILL_EVIDENCE_MISSING:key:STALE"])
        unsupported = candidate("unsupported", -20, ["TARGET_STOP_UNSUPPORTED"])
        self.assertEqual(evidence.alternatives([bad_book, unsupported], STATES)["LONG_CE"]["candidate_id"], "unsupported")

    def test_stale_or_future_margin_becomes_refresh_target(self):
        legs = [{"state": {"instrument_key": "a"}, "side": "LONG"},
                {"state": {"instrument_key": "b"}, "side": "SHORT"}]
        structure = {"candidate_id": "spread", "legs": legs}
        row = {"candidate_id": "spread", "stats": {"mean": 20},
               "economics": {"units": 30, "legs": [{"instrument_key": "a", "side": "LONG"},
                                                       {"instrument_key": "b", "side": "SHORT"}]}}
        now = 1000000
        for timestamp in (now - 360000, now + 1):
            margin = {"spread": {"required_margin_rupees": 100, "includes_debit": True, "as_of_ms": timestamp}}
            _, reason = selector._margin(structure, margin, now)
            row["refusals"] = [reason, "LCB_NOT_POSITIVE"]
            self.assertEqual(reason, "MARGIN_EVIDENCE_STALE_OR_NONCAUSAL")
            self.assertEqual(entry._margin_target_rows([row])[0]["candidate_id"], "spread")
        fresh = {"spread": {"required_margin_rupees": 100, "includes_debit": True, "as_of_ms": now}}
        _, reason = selector._margin(structure, fresh, now)
        row["refusals"] = [reason] if reason else []
        self.assertEqual(entry._margin_target_rows([row]), [])
        row["refusals"] = ["MARGIN_EVIDENCE_MISSING"]
        self.assertEqual(len(entry._margin_target_rows([row])), 1)

    def test_refreshed_margin_is_saved_and_reused(self):
        legs = [{"state": {"instrument_key": "a"}, "side": "LONG"},
                {"state": {"instrument_key": "b"}, "side": "SHORT"}]
        structure = {"candidate_id": "spread", "legs": legs}
        now = 1000000
        with tempfile.TemporaryDirectory() as directory:
            stale = {"spread": {"required_margin_rupees": 1500, "includes_debit": True,
                                "as_of_ms": now - 360000}}
            entry.ingest_margin_evidence_json(directory, json.dumps(stale), now)
            saved = entry.margin_evidence_for(directory, {}, now)
            _, reason = selector._margin(structure, saved, now)
            self.assertEqual(reason, "MARGIN_EVIDENCE_STALE_OR_NONCAUSAL")
            fresh = {"spread": {"required_margin_rupees": 1600, "includes_debit": True,
                                "as_of_ms": now}}
            receipt = json.loads(entry.ingest_margin_evidence_json(directory, json.dumps(fresh), now))
            self.assertEqual(receipt["stored"], 1)
            saved = entry.margin_evidence_for(directory, {}, now)
            value, reason = selector._margin(structure, saved, now)
            self.assertIsNone(reason)
            self.assertEqual(value["required_margin_rupees"], 1600)


if __name__ == "__main__":
    unittest.main()
