"""Verify the bounded capture sample: gunzip each sample body and check original sha256 + byte length against SAMPLE_MANIFEST.jsonl."""
import gzip, hashlib, json, os
H = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'sample')
n = 0
for l in open(os.path.join(H, 'SAMPLE_MANIFEST.jsonl')):
    r = json.loads(l); g = open(os.path.join(H, 'raw', r['capture_id'] + '.json.gz'), 'rb').read()
    assert hashlib.sha256(g).hexdigest() == r['sample_gz_sha256'], r['capture_id']
    raw = gzip.decompress(g)
    assert hashlib.sha256(raw).hexdigest() == r['original_sha256'] and len(raw) == r['original_bytes'], r['capture_id']
    n += 1
print('verified', n, 'sample captures')
