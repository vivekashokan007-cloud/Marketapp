import copy
import json
import tempfile
import unittest

import bnf_paper_entry_v1 as e

NOW = 1797556200000


def evidence():
    return {"required_margin_rupees": 9000, "includes_debit": False, "as_of_ms": NOW - 100,
            "source": "UPSTOX_POST_/v2/charges/margin_MULTI_LEG", "basis": "DEBIT_BASIS_UNVERIFIED_CONSERVATIVE",
            "initial_required_margin": 9000, "post_benefit_final_margin": 1500,
            "request_started_ms": NOW - 300, "response_received_ms": NOW - 100,
            "request_utf8_sha256": "a"*64, "response_utf8_sha256": "b"*64,
            "request": {"instruments": [
                {"instrument_key":"NSE_FO|123","quantity":30,"product":"D","transaction_type":"BUY", "secret":"ignore"},
                {"instrument_key":"NSE_FO|124","quantity":30,"product":"D","transaction_type":"SELL"}]},
            "reported_components":[{"response_index":0,"net_buy_premium":700,"private_extra":"ignore"}]}


class MarginComponentsTest(unittest.TestCase):
    def test_persistence_preserves_dates_and_totals_not_arbitrary_fields(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(1, json.loads(e.ingest_margin_evidence_json(root, json.dumps({"cid":evidence()}), NOW))["stored"])
            row = e.margin_evidence_for(root,{},NOW)["cid"]
            self.assertEqual(9000, row["required_margin_rupees"])
            self.assertEqual("BOTH_TOTALS_REPORTED",row["component_status"])
            self.assertEqual(1500,row["post_benefit_final_margin"])
            self.assertEqual(NOW-100,row["response_received_ms"])
            self.assertNotIn("secret",json.dumps(row))
            self.assertNotIn("private_extra",json.dumps(row))
            self.assertFalse(row["includes_debit"])
            # Reordered retrieval should not replace the newer quote.
            old = evidence()
            for k in ("as_of_ms","request_started_ms","response_received_ms"): old[k]-=200
            self.assertEqual(1,json.loads(e.ingest_margin_evidence_json(root,json.dumps({"cid":old}),NOW))["dropped"])
            self.assertEqual(NOW-100,e.margin_evidence_for(root,{},NOW)["cid"]["as_of_ms"])

    def test_invalid_component_evidence_refused(self):
        for change in [
            dict(required_margin_rupees=1500), dict(includes_debit=True),
            dict(response_received_ms=NOW+1), dict(request_started_ms=NOW),
            dict(response_utf8_sha256="bad"), dict(initial_required_margin=-1),
            dict(request={"instruments":[]})
        ]:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as root:
                out = json.loads(e.ingest_margin_evidence_json(root,json.dumps({"cid":dict(evidence(),**change)}),NOW))
                self.assertEqual((0,1),(out["stored"],out["dropped"]))

    def test_actual_broker_identity_matches_selection_admission_and_refresh_targets(self):
        import bnf_action_selector_v1 as selector
        import bnf_margin_identity_v1 as ident
        ev = evidence()
        legs = [{"state":{"instrument_key":"NSE_FO|123"},"side":"LONG"},
                {"state":{"instrument_key":"NSE_FO|124"},"side":"SHORT"}]
        cand = {"candidate_id":"cid", "legs":legs}
        self.assertTrue(ident.matches(ev,legs,30))
        self.assertEqual(9000,selector._margin(cand,{"cid":ev},NOW,30)[0]["required_margin_rupees"])
        for bad, unit in [(legs,60),(list(reversed(legs)),30),
                          ([legs[0],{"state":{"instrument_key":"NSE_FO|125"},"side":"SHORT"}],30),
                          ([{"state":{"instrument_key":"NSE_FO|123"},"side":"SHORT"},legs[1]],30)]:
            self.assertFalse(ident.matches(ev,bad,unit))
            self.assertEqual((None,"MARGIN_EVIDENCE_IDENTITY_MISMATCH"),
                selector._margin(dict(cand,legs=bad),{"cid":ev},NOW,unit))
        prior = {k:v for k,v in ev.items() if k not in ("basis","request")}
        self.assertEqual((None,"MARGIN_EVIDENCE_IDENTITY_MISMATCH"),
            selector._margin(cand,{"cid":prior},NOW,30))
        exact = [{"instrument_key":"NSE_FO|123","side":"LONG"},{"instrument_key":"NSE_FO|124","side":"SHORT"}]
        with tempfile.TemporaryDirectory() as root:
            e.ingest_margin_evidence_json(root,json.dumps({"cid":ev}),NOW)
            dec = {"entry_provenance":{"candidate_id":"cid"},"exit_contract":{"legs":exact,"units":30}}
            self.assertIsNotNone(e._fresh_margin(root,{},dec,NOW))
            dec["exit_contract"]["units"] = 60
            self.assertIsNone(e._fresh_margin(root,{},dec,NOW))
            rec = {"candidate_id":"cid","refusals":["MARGIN_EVIDENCE_IDENTITY_MISMATCH"],
                   "economics":{"units":60,"legs":exact}}
            self.assertEqual(60,e._margin_target_rows([rec])[0]["quantity"])
