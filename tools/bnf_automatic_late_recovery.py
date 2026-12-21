"""Reconstruct the exact automatic late-poll surface for offline fitting.

Inputs must come from an independently owner-verified immutable poll archive
and owner-authorized original Supabase rows. Re-run the very same origin
surface and baseline code; reject if the original receipt no longer matches.
The derived in-memory observation carries the actual independent availability
of ALL inputs, including poll archive readback. It is never a new historical
seal, published artifact, or installed forecast. Absence of trusted clocks,
original bytes or recorded summary is an explicit refusal.
"""
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app/src/main/python'))
import bnf_raw_training_panel_v1 as raw
import bnf_late_slot_review_v1 as review
import bnf_sync_shadow_review_v2 as sync
import bnf_late_session_forecast_v1 as late
import bnf_shadow_labels_v1 as labels
from bnf_verified_publisher_input import known_ms
import bnf_poll_archive_authority as archive


def reconstruct(recorded, summary, originals, *, owner, archive_evidence, asof):
    owner=raw.owner_id(owner)
    cutoff=raw.timestamp(asof)
    raw.require(review.summary(recorded)==summary, 'ORIGINAL_POLL_SUMMARY_MISMATCH')
    archive_known=archive.verify(archive_evidence,owner=owner,recorded=recorded,summary=summary,cutoff=cutoff)
    now, completed = recorded['origin_ms'], recorded['completed_ms']
    raw.require(type(now) is int and type(completed) is int and 0<now<=completed<=known_ms(archive_known),
                'ARCHIVE_COMPLETION_CLOCK_INVALID')
    # Derive availability and reconstruct from the exact four source receipts
    # for each expiry. Do not select a newer or similar-looking quote.
    wanted={}
    for exp,e in recorded['expiries'].items():
        if e.get('status')!='BASELINE_GENERATED':
            continue
        for idfield, hashfield in [('reference_id','reference_sha256'),('listing_id','listing_sha256'),
                                   ('context_id','context_sha256'),('capture_id','capture_sha256')]:
            cid,digest=e[idfield],e[hashfield]
            raw.require(wanted.setdefault(cid,digest)==digest,'CAPTURE_IDENTITY_CONFLICT')
    if not wanted:
        return []
    stored={}
    availability=known_ms(archive_known)
    for i,row in enumerate(originals,1):
        raw.require(i<=raw.MAX_RECEIPTS and isinstance(row,dict) and row.get('owner_id')==owner,
                    'BOUNDED_OWNER_ORIGINALS_REQUIRED')
        cid=row.get('capture_id')
        if cid not in wanted:
            continue
        raw.require(cid not in stored, 'DUPLICATE_ORIGINAL_ID')
        raw.require(row.get('first_seen_authority')==raw.SERVER_CLOCK_MARKER,'SERVER_CLOCK_UNVERIFIED')
        _,start,receipt,seen,body=raw.verify_envelope(row,owner,cutoff)
        raw.require(row['original_sha256']==wanted[cid],'ORIGINAL_HASH_MISMATCH')
        notes=row.get('notes') or {}
        url=notes.get('url')
        raw.require(isinstance(url,str) and bool(url),'ORIGINAL_REQUEST_URL_UNAVAILABLE')
        stored[cid]={'meta':dict(capture_id=cid, endpoint=row['endpoint'], url=url,
                         request_started_at=raw.utc_text(start), response_received_at=raw.utc_text(receipt),
                         original_sha256=row['original_sha256']), 'body':body}
        availability=max(availability,known_ms(seen))
    raw.require(set(stored)==set(wanted),'ORIGINAL_RECEIPTS_INCOMPLETE')
    observations=[]
    # Re-run the exact bounded original plans once with the same recorded
    # context, rate and expiry batches. Only compare successful expiry surfaces;
    # absent/refused expiry receipts cannot become observations.
    successes={exp:e for exp,e in recorded['expiries'].items() if e.get('status')=='BASELINE_GENERATED'}
    first=next(iter(successes.values()))
    basis=(first['reference_id'],first['listing_id'],first['context_id'],first['rate'],first['rate_provenance'],first['rate_known_ms'])
    raw.require(all((e['reference_id'],e['listing_id'],e['context_id'],e['rate'],e['rate_provenance'],e['rate_known_ms'])==basis for e in successes.values()),
                'ORIGINAL_BATCH_BASIS_CONFLICT')
    ref,listing,context,rate,prov,known=basis
    surfaces={}
    reconstructed=review.evaluate(dict(refs=[stored[ref]],listing=stored[listing],context=stored[context],
        batches={exp:stored[e['capture_id']] for exp,e in successes.items()}),
        dict(rate=rate,rate_provenance=prov,rate_known_ms=known),now,surface_sink=surfaces)
    raw.require(reconstructed is not None,'REPLAY_SLOT_UNAVAILABLE')
    rebuilt=review.finalize(reconstructed,completed)
    for exp,e in successes.items():
        raw.require(rebuilt['expiries'].get(exp)==e and exp in surfaces,'AUTOMATIC_SURFACE_REPLAY_MISMATCH')
        surface=surfaces[exp]
        # Compatibility shape for the existing in-memory empirical fitter.
        # The unique ID binds the retained original poll digest and expiry;
        # no fake filename or historical issuance receipt is generated.
        identity=review._sha({'poll_sha256':summary['research_sha256'],'expiry':exp,'owner':owner})
        doc=dict(schema=labels.DERIVED_LATE_SCHEMA,authority=sync.AUTHORITY,owner_id=owner,expiry=exp,
                 capture=dict(status='HTTP_RESPONSE',http_status=200,receipt_ms=e['origin_ms'],
                              request_started_ms=late._ms(raw.timestamp(stored[e['capture_id']]['meta']['request_started_at']))),
                 issued_ms=availability,cutoff_ms=availability,surface=surface,seal_sha256=identity,
                 evidence_source='DERIVED_AUTOMATIC_LATE_ORIGINALS_NOT_SHADOW_SEAL',
                 original_poll_sha256=summary['research_sha256'],original_completed_ms=completed)
        raw.require(late._base(doc) is not None,'RECONSTRUCTED_SURFACE_INVALID')
        observations.append(doc)
    return observations
