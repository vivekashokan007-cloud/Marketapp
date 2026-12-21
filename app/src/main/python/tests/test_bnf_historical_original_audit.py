import sys
from pathlib import Path
from unittest import TestCase
from test_bnf_raw_training_panel_v1 import OWNER, OTHER, row
sys.path.insert(0, str(Path(__file__).resolve().parents[5]/'tools'))
import bnf_historical_original_audit as audit

class HistoricalAudit(TestCase):
    def test_byte_integrity_independent_from_clock_authority(self):
        a=row(1)
        b=dict(row(2),first_seen_authority=audit.raw.SERVER_CLOCK_MARKER)
        c=dict(row(3),first_seen_at='2026-12-18T09:18:00+05:30')
        d=dict(row(4),original_sha256='0'*64)
        r=audit.audit([a,b,c,d],owner=OWNER,cutoff='2026-12-20T00:00:00Z')
        self.assertEqual(r['totals']['receipts'],4)
        self.assertEqual(r['totals']['byte_integrity_pass'],3)
        self.assertEqual(r['totals']['envelope_pass'],2)
        self.assertEqual(r['totals']['server_marked_envelope_pass'],1)
        self.assertNotIn(a['capture_id'],str(r))
        with self.assertRaisesRegex(audit.raw.Refused,'OWNER_MISMATCH'):
            audit.audit([dict(a,owner_id=OTHER)],owner=OWNER,cutoff='2026-12-20T00:00:00Z')
        with self.assertRaisesRegex(audit.raw.Refused,'DUPLICATE_OR_LIMIT'):
            audit.audit([a,a],owner=OWNER,cutoff='2026-12-20T00:00:00Z')
