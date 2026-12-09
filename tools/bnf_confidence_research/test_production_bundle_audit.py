import hashlib
import json
import os
from pathlib import Path
import unittest
from datetime import datetime
import bnf_market_state_v1 as market
from production_bundle_audit import audit_bundle

ROOT = Path(os.environ.get('BNF_REPO_ROOT', Path(__file__).resolve().parents[2]))

class BundleAuditTest(unittest.TestCase):
    def test_fixture_and_hash_tamper(self):
        p = ROOT / 'app/src/main/python/tests/fixtures/bnf_artifact_bundle/bundle_20261204_real_fit.json'
        raw = json.loads(p.read_text())
        payload = json.dumps({'artifacts': raw['artifacts']}, sort_keys=True, separators=(',', ':'))
        b = {'payload': payload, 'payload_sha256': hashlib.sha256(payload.encode()).hexdigest()}
        now = market.ist_to_ms(datetime(2026, 12, 4, 9, 45, tzinfo=market.IST))
        result = audit_bundle(b, now)['horizons']['2026-12-29']
        self.assertEqual(len(result), 8)
        self.assertTrue(all(v['status'] == 'OK' for v in result.values()))
        self.assertTrue(all(v['overlap_pair_counts']['cross_expiry_overlapping_pairs'] == 0 for v in result.values()))
        b['payload_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'BUNDLE_PAYLOAD_HASH_MISMATCH'):
            audit_bundle(b, now)
