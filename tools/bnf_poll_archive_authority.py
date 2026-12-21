"""Offline verifier of an owner-exported CloudVault poll archive and Storage metadata.

The caller must independently obtain metadata from storage.objects and original
objects under the owner ACL. This is NOT an authenticator of an arbitrary JSON
export. No network or write capability. Availability is the latest server
created/updated time of every required object, never a supplied poll time.
"""
import gzip
import hashlib
import io
import zlib

import bnf_raw_training_panel_v1 as raw
import bnf_market_state_v1 as market

CHUNK = 1024 * 1024
MAX_MANIFEST = 8 * CHUNK
MAX_TOTAL = 128 * CHUNK
MAX_OBJECTS = 8192


def verify(evidence, *, owner, recorded, summary, cutoff):
    raw.require(isinstance(evidence, dict), 'OWNER_STORAGE_EXPORT_REQUIRED')
    objs = evidence.get('objects')
    raw.require(isinstance(objs, dict) and 0 < len(objs) <= MAX_OBJECTS, 'BOUNDED_STORAGE_OBJECTS_REQUIRED')
    total = 0
    clocks = {}
    def fetch(h, limit):
        nonlocal total
        raw.require(isinstance(h, str) and raw.SHA.fullmatch(h) and h in objs, 'STORAGE_OBJECT_MISSING')
        obj = objs[h]
        raw.require(isinstance(obj, dict), 'STORAGE_OBJECT_INVALID')
        m, data = obj.get('metadata'), obj.get('body')
        raw.require(isinstance(m, dict) and m.get('bucket_id') == 'mr-private-state'
                    and m.get('name') == owner+'/'+h and m.get('owner_id') == owner,
                    'STORAGE_OWNER_OR_PATH_MISMATCH')
        raw.require(isinstance(data, bytes) and 0 < len(data) <= limit and
                    hashlib.sha256(data).hexdigest() == h, 'STORAGE_OBJECT_CONTENT_MISMATCH')
        size = (m.get('metadata') or {}).get('size')
        raw.require(type(size) is int and size == len(data), 'STORAGE_OBJECT_SIZE_MISMATCH')
        created, updated = raw.timestamp(m.get('created_at')), raw.timestamp(m.get('updated_at'))
        raw.require(created <= updated <= cutoff, 'POLL_ARCHIVE_NOT_KNOWN')
        if h not in clocks:
            total += len(data)
            raw.require(total <= MAX_TOTAL, 'STORAGE_EXPORT_SIZE_LIMIT')
            clocks[h] = updated
        return data

    root = raw.json_object(fetch(evidence.get('root_sha256'), MAX_MANIFEST))
    entries = {}
    def add(doc):
        raw.require(isinstance(doc, dict), 'MANIFEST_ENTRIES_INVALID')
        for path, entry in doc.items():
            raw.require(isinstance(path, str) and path and len(path) <= 1024
                        and all(p not in ('', '.', '..') for p in path.split('/'))
                        and '\\' not in path and path not in entries, 'MANIFEST_PATH_INVALID_OR_DUPLICATE')
            entries[path] = entry
    if root.get('format') == 1:
        add(root.get('entries'))
    elif root.get('format') == 2:
        refs = root.get('shards')
        raw.require(isinstance(refs, list) and len(refs) <= 4096 and
                    all(isinstance(h, str) for h in refs) and len(set(refs)) == len(refs),
                    'MANIFEST_SHARDS_INVALID')
        for h in refs:
            add(raw.json_object(fetch(h, MAX_MANIFEST)).get('entries'))
        raw.require(type(root.get('entry_count')) is int and root['entry_count'] == len(entries),
                    'MANIFEST_ENTRY_COUNT_MISMATCH')
    else:
        raise raw.Refused('MANIFEST_FORMAT_UNSUPPORTED')

    def file_bytes(path):
        e = entries.get(path)
        raw.require(isinstance(e, dict), 'ARCHIVE_ENTRY_MISSING')
        size, chunks = e.get('size'), e.get('chunks')
        raw.require(type(size) is int and 0 < size <= CHUNK and isinstance(chunks, list) and
                    0 < len(chunks) <= 2, 'ARCHIVE_FILE_SIZE_INVALID')
        parts = []
        for c in chunks:
            raw.require(isinstance(c, dict) and type(c.get('size')) is int and
                        0 < c['size'] <= CHUNK, 'ARCHIVE_CHUNK_SIZE_INVALID')
            packed = fetch(c.get('hash'), CHUNK+4096)
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(packed)) as g:
                    unpacked = g.read(c['size']+1)
            except (ValueError, OSError, EOFError, zlib.error):
                raise raw.Refused('ARCHIVE_GZIP_INVALID') from None
            raw.require(len(unpacked) == c['size'], 'ARCHIVE_CHUNK_LENGTH_MISMATCH')
            parts.append(unpacked)
        data = b''.join(parts)
        raw.require(len(data) == size and hashlib.sha256(data).hexdigest() == e.get('sha256'),
                    'ARCHIVE_FILE_HASH_MISMATCH')
        return data

    now = recorded.get('origin_ms')
    raw.require(type(now) is int, 'POLL_CLOCK_INVALID')
    day = market.ms_to_ist(now).date().isoformat()
    relative = 'bnf_poll_evidence_v1/'+day+'.json'
    path = evidence.get('archive_path')
    raw.require(isinstance(path, str), 'ARCHIVE_PATH_INVALID')
    data = file_bytes(path)
    digest = hashlib.sha256(data).hexdigest()
    if path != 'files/'+relative:
        prefix = hashlib.sha256(relative.encode()).hexdigest()[:16]
        expected = 'files/cloud_history_outbox_v1/'+prefix+'_'+digest
        raw.require(path == expected+'.bin', 'POLL_ARCHIVE_PATH_MISMATCH')
        metadata = raw.json_object(file_bytes(expected+'.json'))
        raw.require(metadata.get('source_path') == relative and metadata.get('sha256') == digest
                    and metadata.get('bytes') == len(data), 'POLL_ARCHIVE_METADATA_MISMATCH')
    doc = raw.json_object(data)
    raw.require(doc.get('schema') == 'bnf_poll_evidence_v1' and doc.get('session') == day
                and isinstance(doc.get('records'), list), 'POLL_ARCHIVE_DOCUMENT_MISMATCH')
    polls = [p for p in doc['records'] if isinstance(p, dict) and p.get('as_of_ms') == now]
    raw.require(len(polls) == 1, 'POLL_ARCHIVE_ORIGIN_MISSING_OR_AMBIGUOUS')
    counts = polls[0].get('counts')
    raw.require(isinstance(counts, dict) and counts.get('late_session_research') == recorded
                and isinstance(counts.get('forecast_evidence'), dict)
                and counts['forecast_evidence'].get('late_research') == summary,
                'POLL_ARCHIVE_CONTENT_MISMATCH')
    return max(clocks.values())
