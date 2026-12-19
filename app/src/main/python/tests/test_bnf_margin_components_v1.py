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
