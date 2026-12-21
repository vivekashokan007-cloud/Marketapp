"""Decode SELECT results (base64 of mr_market_source_captures.original_body) into raw/<capture_id>.json,
verifying original_sha256 (sha256 of the ORIGINAL uncompressed body). Appends raw/MANIFEST.jsonl."""
import base64, gzip, hashlib, json, re, sys, os
for f in sys.argv[1:]:
    s = open(f).read()
    m = re.search(r'Full text: (\S+\.txt)', s)
    if m: s = open(m.group(1)).read()
    o = json.loads(s[s.index('{"result"'):s.rindex('}') + 1])['result']
    rows = json.loads(o[o.index('[{'):o.rindex('}]') + 2])
    for r in rows:
        b = base64.b64decode(r.pop('b64'))
        raw = gzip.decompress(b) if r['body_encoding'] == 'gzip' else b
        h = hashlib.sha256(raw).hexdigest()
        assert h == r['original_sha256'] and len(raw) == r['original_bytes'], ('SHA MISMATCH', r['capture_id'])
        open(f"raw/{r['capture_id']}.json", 'wb').write(raw)
        r['verified'] = True
        open('raw/MANIFEST.jsonl', 'a').write(json.dumps(r, sort_keys=True) + '\n')
        print('ok', r['capture_id'], r['endpoint'], r['original_bytes'])
