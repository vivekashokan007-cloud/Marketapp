import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

import session_evidence_v1 as evidence


class BnfSessionLogExportTest(unittest.TestCase):
    def test_exports_only_selected_diagnostics_for_requested_session(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, 'forensics'))
            path = os.path.join(root, 'forensics', 'logbuffer.jsonl')
            ts = int(datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
            rows = [
                ('BnfPaperWiring', 'BNF_POLL_TIMING decision=bnfd1_a poll_ms=123'),
                ('BnfPaperWiring', 'BNF_POLL_ARTIFACT decision=bnfd1_a sha256=abc'),
                ('BnfPaperWiring', 'BNF_WAIT_REASON decision=bnfd1_a reason=NO_QUOTES'),
                ('BnfPaperWiring', 'BNF_HORIZON decision=bnfd1_a horizon=60m'),
                ('BnfPaperWiring', 'BNF_OWNER_GATE private data'),
                ('Other', 'BNF_POLL_TIMING secret'),
            ]
            with open(path, 'w', encoding='utf-8') as stream:
                for tag, msg in rows:
                    stream.write(json.dumps({'ts': ts, 'tag': tag, 'msg': msg, 'level': 'I'}) + '\n')
                stream.write(json.dumps({'ts': ts - 86400000, 'tag': 'BnfPaperWiring',
                                         'msg': 'BNF_POLL_TIMING old', 'level': 'I'}) + '\n')
            status, logs, info = evidence.read_logs(root, '2026-12-10')
            self.assertEqual(status, 'PRESENT')
            self.assertEqual([row['msg'] for row in logs], [row[1] for row in rows[:4]])
            self.assertEqual(info['matched_lines'], 4)


if __name__ == '__main__':
    unittest.main()
