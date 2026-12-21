import json
import hashlib
import os
import tempfile
import unittest
from unittest import mock

import bnf_poll_evidence_v1 as poll_evidence
import session_evidence_v1 as session_evidence


class PollEvidenceTest(unittest.TestCase):
    def test_retry_and_export_preserve_decision_and_artifact(self):
        with tempfile.TemporaryDirectory() as root:
            day = '2026-12-10'
            os.makedirs(os.path.join(root, 'index_authority_v1'))
            with open(os.path.join(root, 'index_authority_v1', day + '.json'), 'w') as f:
                json.dump({'history': {}, 'dropped': {}}, f)
            card = {'decision_id': 'bnfd1_test', 'state': 'WAIT', 'why': ['NO_QUOTES'],
                    'inputs': {'forecast_artifacts': {'status': 'OK', 'bundles': [
                        {'session_date': day, 'payload_sha256': 'abc'}]}}}
            poll_evidence.record(root, day, 100, card, {'elapsed_ms': 123}, {'action': 'WAIT'})
            poll_evidence.record(root, day, 100, card, {'elapsed_ms': 123})
            poll_evidence.record(root, day, 200, card, {'elapsed_ms': 456})
            bundle, _ = session_evidence.build(root, day, require_exact=True)
            part = bundle['parts']['bnf_poll_evidence']
            self.assertEqual(len(part['records']), 2)
            self.assertEqual(part['records'][0]['why'], ['NO_QUOTES'])
            self.assertEqual(part['records'][0]['decision']['action'], 'WAIT')
            self.assertEqual(part['records'][0]['artifacts'][0]['payload_sha256'], 'abc')
            self.assertEqual(bundle['manifest']['parts']['bnf_poll_evidence']['status'], 'PRESENT')

    def test_bounded_storage_preserves_records_when_full(self):
        with tempfile.TemporaryDirectory() as root:
            old_limit = poll_evidence.MAX_BYTES
            poll_evidence.MAX_BYTES = 900
            try:
                path = os.path.join(root, 'bnf_poll_evidence_v1', '2026-12-10.json')
                poll_evidence.record(root, '2026-12-10', 0,
                                     {'decision_id': '0', 'state': 'WAIT', 'why': ['x' * 100]}, {})
                with open(path, 'rb') as f:
                    before = f.read()
                poll_evidence.MAX_BYTES = len(before)
                with self.assertRaises(OSError):
                    poll_evidence.record(root, '2026-12-10', 1, {'decision_id': '1', 'state': 'WAIT'}, {})
                with open(path, 'rb') as f:
                    self.assertEqual(f.read(), before)
                with open(path, encoding='utf-8') as f:
                    doc = json.load(f)
                self.assertLessEqual(os.path.getsize(path), 900)
                self.assertEqual(doc['omitted'], 0)
                self.assertEqual(doc['records'][-1]['decision_id'], '0')
            finally:
                poll_evidence.MAX_BYTES = old_limit

    def test_session_without_legacy_authority_still_exports(self):
        with tempfile.TemporaryDirectory() as root:
            poll_evidence.record(root, '2026-12-10', 100, {'decision_id': 'd', 'state': 'WAIT'}, {})
            bundle, _ = session_evidence.build(root, '2026-12-10', require_exact=True)
            self.assertEqual(bundle['manifest']['status'], 'OK')
            self.assertEqual(bundle['parts']['bnf_poll_evidence']['records'][0]['decision_id'], 'd')

    def test_corrupt_evidence_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as root:
            directory = os.path.join(root, 'bnf_poll_evidence_v1')
            os.mkdir(directory)
            path = os.path.join(directory, '2026-12-10.json')
            with open(path, 'w', encoding='utf-8') as f:
                f.write('{broken')
            with self.assertRaises(ValueError):
                poll_evidence.record(root, '2026-12-10', 100, {'decision_id': 'd'}, {})
            with open(path, encoding='utf-8') as f:
                self.assertEqual(f.read(), '{broken')

    def test_total_capacity_preserves_existing_sessions(self):
        with tempfile.TemporaryDirectory() as root:
            poll_evidence.record(root, '2026-12-10', 100, {'decision_id': 'd'}, {})
            path = os.path.join(root, 'bnf_poll_evidence_v1', '2026-12-10.json')
            with open(path, 'rb') as f:
                before = f.read()
            old_limit = poll_evidence.MAX_TOTAL_BYTES
            poll_evidence.MAX_TOTAL_BYTES = len(before)
            try:
                with self.assertRaises(OSError):
                    poll_evidence.record(root, '2026-12-11', 200, {'decision_id': 'e'}, {})
                with open(path, 'rb') as f:
                    self.assertEqual(f.read(), before)
            finally:
                poll_evidence.MAX_TOTAL_BYTES = old_limit

    def test_interrupted_replace_preserves_existing_data_and_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as root:
            day = '2026-12-10'
            poll_evidence.record(root, day, 100, {'decision_id': 'first'}, {})
            path = os.path.join(root, 'bnf_poll_evidence_v1', day + '.json')
            with open(path, 'rb') as f:
                before = f.read()
            with mock.patch.object(poll_evidence.os, 'replace', side_effect=OSError('interrupted')):
                with self.assertRaises(OSError):
                    poll_evidence.record(root, day, 200, {'decision_id': 'second'}, {})
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), before)
            poll_evidence.record(root, day, 200, {'decision_id': 'second'}, {})
            with open(path, encoding='utf-8') as f:
                self.assertEqual([r['decision_id'] for r in json.load(f)['records']], ['first', 'second'])

    def test_release_requires_sealed_day_and_unchanged_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            day = '2026-12-10'
            poll_evidence.record(root, day, 100, {'decision_id': 'd'}, {})
            path = os.path.join(root, 'bnf_poll_evidence_v1', day + '.json')
            with open(path, 'rb') as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            with self.assertRaises(ValueError):
                poll_evidence.release_verified(root, day, day, digest, 9999999999999)
            self.assertEqual(poll_evidence.release_verified(root, day, '2026-12-11', 'a' * 64, 9999999999999), 'CHANGED')
            poll_evidence.record(root, day, 200, {'decision_id': 'later'}, {})
            self.assertEqual(poll_evidence.release_verified(root, day, '2026-12-11', digest, 9999999999999), 'CHANGED')
            with open(path, 'rb') as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            self.assertEqual(poll_evidence.release_verified(root, day, '2026-12-11', digest, 0), 'PROOF_EXPIRED')
            self.assertEqual(poll_evidence.release_verified(root, day, '2026-12-11', digest, 9999999999999), 'RELEASED')
            self.assertEqual(poll_evidence.release_verified(root, day, '2026-12-11', digest, 9999999999999), 'ALREADY_RELEASED')

    def test_archived_session_is_exported_and_conflicts_are_reported(self):
        with tempfile.TemporaryDirectory() as root:
            day = '2026-12-10'
            old = {'schema': 'bnf_poll_evidence_v1', 'session': day, 'omitted': 0,
                   'records': [{'as_of_ms': 100, 'decision_id': 'a'}]}
            new = {'schema': 'bnf_poll_evidence_v1', 'session': day, 'omitted': 0,
                   'records': old['records'] + [{'as_of_ms': 200, 'decision_id': 'b'}]}
            bundle, _ = session_evidence.build(root, day, require_exact=True, archive_snapshots=[old, new])
            self.assertEqual(bundle['manifest']['status'], 'OK')
            self.assertEqual([x['decision_id'] for x in bundle['parts']['bnf_poll_evidence']['records']], ['a', 'b'])
            bad = {'schema': 'bnf_poll_evidence_v1', 'session': day, 'omitted': 0,
                   'records': [{'as_of_ms': 100, 'decision_id': 'different'}]}
            bundle, _ = session_evidence.build(root, day, require_exact=True, archive_snapshots=[old, bad])
            self.assertEqual(bundle['manifest']['parts']['bnf_poll_evidence']['status'], 'ARCHIVE_CONFLICT')
            self.assertIsNone(bundle['parts']['bnf_poll_evidence'])

    def test_snapshot_release_and_export(self):
        with tempfile.TemporaryDirectory() as root:
            day = '2026-12-10'
            poll_evidence.record(root, day, 100, {'decision_id': 'a', 'state': 'WAIT'}, {'elapsed_ms': 42}, {'action': 'WAIT'})
            path = os.path.join(root, 'bnf_poll_evidence_v1', day + '.json')
            with open(path, 'rb') as f:
                archived_bytes = f.read()
            digest = hashlib.sha256(archived_bytes).hexdigest()
            self.assertEqual(poll_evidence.release_verified(root, day, '2026-12-11', digest, 9999999999999), 'RELEASED')
            bundle, _ = session_evidence.build(root, day, require_exact=True,
                                               archive_snapshots=[json.loads(archived_bytes)])
            result = bundle['parts']['bnf_poll_evidence']['records'][0]
            self.assertEqual(result['decision_id'], 'a')
            self.assertEqual(result['counts']['elapsed_ms'], 42)
            self.assertEqual(result['decision']['action'], 'WAIT')
