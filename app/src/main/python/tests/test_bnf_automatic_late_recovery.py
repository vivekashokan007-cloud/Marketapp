"""Exact automatic late receipt replay, synthetic original bytes and clocks only."""
import copy
import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import UUID

from test_bnf_late_slot_review_v1 import fixture, ts, EXP, RATE
from test_bnf_raw_training_panel_v1 import OWNER, row, body
import bnf_device_captures_v1 as device
import bnf_paper_entry_v1 as entry
import bnf_late_slot_review_v1 as review
import bnf_shadow_labels_v1 as labels
import bnf_raw_training_panel_v1 as raw
sys.path.insert(0,str(Path(__file__).resolve().parents[5]/'tools'))
import bnf_automatic_late_recovery as recovery
import bnf_late_session_review as late_audit


def inputs():
    now=ts('2026-12-18',930)
    with tempfile.TemporaryDirectory() as root:
        receipt=fixture(root,now)
        late=entry._decision_captures(device.read_records(root,now),receipt,now)['late_input']
    originals=[]
    for i, rec in enumerate(late['refs']+[late['listing'],late['context']]+list(late['batches'].values()),1):
        m=rec['meta']
        cid=f'1790000000000_{UUID(int=i)}'
        r=body(dict(row(i),capture_id=cid,endpoint=m['endpoint'],request_started_at=m['request_started_at'],
                    response_received_at=m['response_received_at'],first_seen_at='2026-12-18T15:31:00+05:30',
                    first_seen_authority=raw.SERVER_CLOCK_MARKER,notes={'url':m['url']}),rec['body'])
        m.update(capture_id=cid,original_sha256=r['original_sha256'])
        originals.append(r)
    result=review.evaluate(late,dict(rate=RATE,rate_provenance='SYNTHETIC_DATED',rate_known_ms=now-60000),now)
    return result,review.summary(result),originals


def proof(record, summary, *, sharded=False, rolled=False):
    objects={}
    def store(data, clock='2026-12-18T15:31:20+05:30'):
        h=hashlib.sha256(data).hexdigest()
        objects[h]=dict(body=data,metadata=dict(bucket_id='mr-private-state', name=OWNER+'/'+h, owner_id=OWNER,
            metadata={'size':len(data)},created_at=clock,updated_at=clock))
        return h
    def encoded(obj):
        return json.dumps(obj,sort_keys=True).encode()
    def entry(data):
        return dict(chunks=[dict(hash=store(gzip.compress(data,mtime=0)),size=len(data))],
                    size=len(data),sha256=hashlib.sha256(data).hexdigest())
    payload=encoded(dict(schema='bnf_poll_evidence_v1',session='2026-12-18',records=[
        dict(as_of_ms=record['origin_ms'],counts=dict(late_session_research=record,forecast_evidence=dict(late_research=summary)))]))
    relative='bnf_poll_evidence_v1/2026-12-18.json'
    path='files/'+relative
    entries={}
    if rolled:
        h=hashlib.sha256(payload).hexdigest()
        prefix=hashlib.sha256(relative.encode()).hexdigest()[:16]
        base='files/cloud_history_outbox_v1/'+prefix+'_'+h
        path=base+'.bin'
        entries[base+'.json']=entry(encoded(dict(source_path=relative,sha256=h,bytes=len(payload))))
    entries[path]=entry(payload)
    root=dict(format=2,entry_count=len(entries),shards=[store(encoded(dict(entries=entries)))]) if sharded else dict(format=1,entries=entries)
    return dict(root_sha256=store(encoded(root)),archive_path=path,objects=objects)


class AutomaticLate(unittest.TestCase):
    def test_reconstruct_exact_receipt_with_later_known_clock(self):
        r,s,o=inputs()
        derived=recovery.reconstruct(r,s,o,owner=OWNER,archive_evidence=proof(r,s),asof='2026-12-18T16:00:00+05:30')
        self.assertEqual(len(derived),1)
        d=derived[0]
        self.assertEqual(d['schema'],labels.DERIVED_LATE_SCHEMA)
        self.assertEqual(d['original_poll_sha256'],s['research_sha256'])
        self.assertEqual(d['surface']['expiries'][EXP]['origin_selected_strikes'],r['expiries'][EXP]['selected_strikes'])
        self.assertGreater(d['issued_ms'],r['completed_ms'])
        self.assertIsNotNone(labels._origin(d))
        result=late_audit.audit_records(derived,OWNER,d['issued_ms'])
        self.assertEqual(result['promotion'],'NOT_AUTHORIZED')
        self.assertGreater(result['origin_target_cohorts'],0)
        with self.assertRaisesRegex(ValueError,'DUPLICATE_ORIGIN_RECEIPT_CLOCK'):
            late_audit.audit_records([d,dict(d,seal_sha256='f'*64)],OWNER,d['issued_ms'])

    def test_untrusted_or_missing_original_and_changed_projections_refuse(self):
        r,s,o=inputs()
        def execute(originals=o,record=r,summary=s):
            return recovery.reconstruct(record,summary,originals,owner=OWNER,archive_evidence=proof(record,summary),asof='2026-12-18T16:00:00+05:30')
        with self.assertRaisesRegex(raw.Refused,'RECEIPTS_INCOMPLETE'):execute(o[:-1])
        with self.assertRaisesRegex(raw.Refused,'SERVER_CLOCK_UNVERIFIED'):execute([dict(o[0],first_seen_authority=None)]+o[1:])
        changed=copy.deepcopy(r)
        v=next(iter(changed['expiries'][EXP]['targets'].values()))
        v['rows'][0][2]+=1
        with self.assertRaisesRegex(raw.Refused,'SUMMARY_MISMATCH'):execute(record=changed)
        with self.assertRaisesRegex(raw.Refused,'SURFACE_REPLAY_MISMATCH'):execute(record=changed,summary=review.summary(changed))

    def test_archival_proof_rejects_forged_or_missing_bytes_and_checks_latest_clock(self):
        r,s,o=inputs()
        def execute(e):
            return recovery.reconstruct(r,s,o,owner=OWNER,archive_evidence=e,asof='2026-12-18T16:00:00+05:30')
        p=proof(r,s,sharded=True,rolled=True)
        self.assertEqual(len(execute(p)),1)
        q=copy.deepcopy(p)
        q['objects'][q['root_sha256']]['metadata']['updated_at']='2026-12-18T15:45:00+05:30'
        self.assertGreater(execute(q)[0]['issued_ms'],execute(p)[0]['issued_ms'])
        q=copy.deepcopy(p); q['objects'][q['root_sha256']]['metadata']['updated_at']='2026-12-18T16:01:00+05:30'
        with self.assertRaisesRegex(raw.Refused,'ARCHIVE_NOT_KNOWN'):execute(q)
        q=copy.deepcopy(p); q['objects'][q['root_sha256']]['body']+=b'!'
        with self.assertRaisesRegex(raw.Refused,'CONTENT_MISMATCH'):execute(q)
        q=copy.deepcopy(p); q['objects'][q['root_sha256']]['metadata']['owner_id']='other'
        with self.assertRaisesRegex(raw.Refused,'OWNER_OR_PATH_MISMATCH'):execute(q)
        q=copy.deepcopy(p); del q['objects'][next(h for h in q['objects'] if h!=q['root_sha256'])]
        with self.assertRaisesRegex(raw.Refused,'OBJECT_MISSING'):execute(q)
        with self.assertRaisesRegex(raw.Refused,'OWNER_STORAGE_EXPORT_REQUIRED'):execute('2026-12-18T15:31:20+05:30')
        changed=copy.deepcopy(r); changed['expiries'][EXP]['selected_strikes']=[]
        with self.assertRaisesRegex(raw.Refused,'POLL_ARCHIVE_CONTENT_MISMATCH'):
            recovery.reconstruct(changed,review.summary(changed),o,owner=OWNER,archive_evidence=p,asof='2026-12-18T16:00:00+05:30')
