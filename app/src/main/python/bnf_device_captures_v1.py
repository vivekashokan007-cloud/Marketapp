"""Read the app's on-device raw Upstox captures into the records the BNF lifecycle consumes.

The Android poll already records every eligible Upstox response with BnfRawCapture.record(): a small
`<id>.json` metadata file and a gzipped `<id>.body.gz` beside it, under `filesDir/bnf_raw_capture_v1/`.
The lifecycle (`bnf_market_state_v1.normalize_capture`) wants the `mr_market_source_captures` row shape:
{capture_id, endpoint, request_started_at, response_received_at, original_sha256, url, contract_expiry}
plus the decoded body. This module is that adapter and nothing else: it neither fetches, writes nor infers.

Fail-closed by construction. A file with a non-200 status, an error, a missing body, a body whose SHA-256
does not match the recorded hash, or unparseable JSON is SKIPPED AND COUNTED -- it is never repaired and
never turned into a quote. The caller sees the skip counts, so "no fresh V3 quote" is a stated reason.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import stat
import threading

import bnf_owner_scope_v1 as owner_scope
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

DIRECTORY = "bnf_raw_capture_v1"
SCHEMA = "bnf_raw_capture_v1"
QUOTE_ENDPOINT = "/v3/market-quote/quotes"
# Daily reference endpoints are captured rarely; keep only the newest few. Quotes are bounded by age instead.
REFERENCE_KEEP = {"/instrument-master": 1, "/v2/option/contract": 4, "/v2/option/chain": 6}
QUOTE_WINDOW_MS_DEFAULT = 10 * 60 * 1000
# Upstox max-pain is read DIRECTLY (owner 2026-12-07, bnf_market_state_v1.max_pain_direct). The poll requests it once per listed expiry, so the
# newest USABLE capture is kept PER REQUESTED EXPIRY (one slot per expiry: the newest capture is usually another expiry's). Until 2026-12-08 this
# endpoint was missing from USED_ENDPOINTS, so every max-pain capture was silently ignored and the context always read MAX_PAIN_NOT_CAPTURED.
MAX_PAIN_ENDPOINT = "/v2/market/max-pain"
MAX_PAIN_KEEP_PER_EXPIRY = 1
MAX_PAIN_WINDOW_MS = 3 * 3600 * 1000           # older than this can never be "the current observation" (max_pain_direct allows two buckets)
USED_ENDPOINTS = set(REFERENCE_KEEP) | {QUOTE_ENDPOINT, MAX_PAIN_ENDPOINT}
_ENDPOINT_NAMES = {ep: ep for ep in USED_ENDPOINTS}


def endpoint_of(url):
    """'https://api.upstox.com/v3/market-quote/quotes?x' -> '/v3/market-quote/quotes'; the app's own
    marketradar://capture/instrument-master -> '/instrument-master'. Other capture kinds return None."""
    parts = urlsplit(url)
    if parts.scheme == "marketradar":
        name = parts.path.strip("/") or parts.netloc
        tail = name.split("/")[-1]
        return "/instrument-master" if tail == "instrument-master" else None
    if parts.netloc != "api.upstox.com":
        return None
    return parts.path


def _db_ts(ms):
    """epoch ms -> the Supabase timestamptz text parse_db_ts_ms reads, e.g. '2026-12-04 08:35:09.344+00'."""
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + ("%03d" % (dt.microsecond // 1000)) + "+00"


def _iso_date(text):
    """'2026-12-29' or '29-12-2026' -> '2026-12-29'; anything else -> None (never guessed)."""
    t = str(text or "").strip()
    try:
        if len(t) == 10 and t[4] == "-" and t[7] == "-":
            return datetime.strptime(t, "%Y-%m-%d").date().isoformat()
        if len(t) == 10 and t[2] == "-" and t[5] == "-":
            return datetime.strptime(t, "%d-%m-%Y").date().isoformat()
    except ValueError:
        return None
    return None


def _contract_expiry(url):
    q = parse_qs(urlsplit(url).query)
    vals = q.get("expiry_date")
    if not vals and endpoint_of(url) == MAX_PAIN_ENDPOINT:
        vals = q.get("expiry")                      # the max-pain request names its expiry `expiry`, not `expiry_date`
    return vals[0] if vals else None


def _request_date(url):
    q = parse_qs(urlsplit(url).query)
    return _iso_date(q["date"][0]) if q.get("date") else None


def _max_pain_usable(body):
    """Structural check only (the value/underlying/expiry/bucket checks stay in max_pain_direct): a dict with a `data` dict that lists buckets."""
    data = body.get("data") if isinstance(body, dict) else None
    return isinstance(data, dict) and isinstance(data.get("insights"), list) and len(data["insights"]) > 0

# A disposable process-local index of *classifications*, not quotes or trusted evidence.
# Every potentially selected file is re-opened and its body hash checked on every read.
# Inventory/stat remains necessary: capture writers and receipt retention may run concurrently.
INDEX_LIMIT = 50_000
_index_lock = threading.Lock()
_index_scope = None
_index_entries = {}


def _stamp(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def file_stamp(path):
    try:
        return _stamp(os.stat(path, follow_symlinks=False))
    except OSError:
        return None


def _scope_key(files_dir, root):
    if os.path.lexists(os.path.join(files_dir, owner_scope.JOURNAL)):
        return None
    binding = owner_scope._read(files_dir)
    owner = binding.get("owner_id")
    path = os.path.join(files_dir, owner_scope.BINDING)
    if os.path.lexists(path) and not owner_scope._valid(owner):
        return None
    try:
        st = os.stat(root)
        return (os.path.realpath(root), st.st_dev, st.st_ino, owner, file_stamp(path))
    except OSError:
        return None


def _summary(meta):
    if not isinstance(meta, dict) or meta.get("schema") != SCHEMA:
        return ("METADATA_SCHEMA_UNKNOWN", None, None, None)
    url, done, began = (meta.get(k) for k in ("url", "request_completed_ms", "request_started_ms"))
    if not isinstance(url, str) or not isinstance(done, int) or not isinstance(began, int):
        return ("METADATA_INCOMPLETE", None, None, None)
    try:
        endpoint = endpoint_of(url)
        # Limit retained string sizes for entries from unsupported URLs.
        if endpoint not in USED_ENDPOINTS and not (endpoint or "").startswith("/v2/market/timings/"):
            return (None, None, done, None)
        endpoint = _ENDPOINT_NAMES.get(endpoint, endpoint)
        mp_key = _iso_date(_contract_expiry(url)) if endpoint == MAX_PAIN_ENDPOINT else None
        return (None, endpoint, done, mp_key)
    except ValueError:
        return ("METADATA_INCOMPLETE", None, None, None)


def _selection(summary, now_ms, quote_window_ms, endpoints, reference_seen):
    """Return considered increment, diagnostic, and whether full receipt verification is needed."""
    why, endpoint, done, mp_key = summary
    if why:
        return 0, why, False
    if endpoint is None or (endpoints is not None and endpoint not in endpoints):
        return 0, None, False
    if done > now_ms:
        return 1, "CAPTURE_AFTER_CUTOFF", False
    if endpoint == QUOTE_ENDPOINT and now_ms - done > quote_window_ms:
        return 1, None, False
    if endpoint in REFERENCE_KEEP and reference_seen.get(endpoint, 0) >= REFERENCE_KEEP[endpoint]:
        return 1, None, False
    if endpoint == MAX_PAIN_ENDPOINT:
        if now_ms - done > MAX_PAIN_WINDOW_MS:
            return 1, None, False
        if mp_key is None:
            return 1, "MAX_PAIN_EXPIRY_UNREADABLE", False
        if reference_seen.get((endpoint, mp_key), 0) >= MAX_PAIN_KEEP_PER_EXPIRY:
            return 1, None, False
    return 1, None, True


def read_records(files_dir, now_ms, *, quote_window_ms=QUOTE_WINDOW_MS_DEFAULT, capture_ids=None, endpoints=None,
                 checkpoint=None, max_body_bytes=None, use_index=True):
    """Newest-first causal scan. Classification cache is never an authority for body/price data.

    Targeted reads bypass all directory enumeration and cache work. A cancelled scan contributes
    no records to its caller; a verified partial classification cache can speed the next attempt.
    """
    global _index_scope, _index_entries
    root = os.path.join(files_dir, DIRECTORY)
    skipped, kept = {}, []
    considered = 0
    telemetry = {"metadata_opens": 0, "classification_hits": 0, "inventory": 0}

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    def check(stage):
        if checkpoint is not None:
            checkpoint(stage)

    if not os.path.isdir(root):
        return {"records": [], "skipped": {"CAPTURE_DIRECTORY_MISSING": 1}, "considered": 0,
                "metadata_index": telemetry}
    key = _scope_key(files_dir, root) if use_index and capture_ids is None else None
    prior = {}
    if key is not None:
        with _index_lock:
            if key != _index_scope:
                _index_scope, _index_entries = key, {}
            prior = _index_entries
    if capture_ids is None:
        entries = []
        with os.scandir(root) as it:
            for ent in it:
                check("capture_inventory")
                if ent.name.endswith(".json"):
                    entries.append(ent.name)
        entries.sort(reverse=True)
        check("capture_inventory")
    else:
        entries = sorted({i + ".json" for i in capture_ids
                          if isinstance(i, str) and i and os.path.basename(i) == i}, reverse=True)
    telemetry["inventory"] = len(entries)
    fresh = {}
    reference_seen = {}
    finished = False
    try:
        for name in entries:
            check("capture_metadata")
            capture_id = name[:-5]
            path = os.path.join(root, name)
            fingerprint = None
            if key is not None:
                try:
                    st = os.stat(path, follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        fingerprint = _stamp(st)
                except OSError:
                    pass
            cached = prior.get(name) if fingerprint is not None else None
            summary = cached[1] if cached is not None and cached[0] == fingerprint else None
            meta = None
            if summary is not None:
                delta, why, eligible = _selection(summary, now_ms, quote_window_ms, endpoints, reference_seen)
                if not eligible:
                    telemetry["classification_hits"] += 1
                    if len(fresh) < INDEX_LIMIT:
                        fresh[name] = cached
                    considered += delta
                    if why:
                        skip(why)
                    continue
            # Even a warm potentially selected receipt is read back from the actual metadata file.
            try:
                telemetry["metadata_opens"] += 1
                with open(path, "r", encoding="utf-8") as fh:
                    before = _stamp(os.fstat(fh.fileno())) if fingerprint is not None else None
                    meta = json.load(fh)
                    after = _stamp(os.fstat(fh.fileno())) if before is not None else None
            except (OSError, ValueError):
                skip("METADATA_UNREADABLE")
                continue
            summary = _summary(meta)
            if (fingerprint is not None and fingerprint == before == after == file_stamp(path)
                    and len(fresh) < INDEX_LIMIT and len(summary[1] or "") <= 128):
                fresh[name] = (fingerprint, summary)
            delta, why, eligible = _selection(summary, now_ms, quote_window_ms, endpoints, reference_seen)
            considered += delta
            if why:
                skip(why)
            if not eligible:
                continue
            _, endpoint, done, mp_key = summary
            url, began = meta["url"], meta["request_started_ms"]
            if meta.get("http_status") != 200 or meta.get("error") is not None:
                skip("HTTP_ERROR_OR_CAPTURE_ERROR")
                continue
            body_file = meta.get("body_file")
            if not body_file or os.path.basename(body_file) != body_file:
                skip("BODY_FILE_MISSING")
                continue
            try:
                with gzip.open(os.path.join(root, body_file), "rb") as fh:
                    if max_body_bytes is None:
                        if checkpoint is None:
                            raw = fh.read()
                        else:
                            chunks = []
                            while True:
                                check("capture_body_read")
                                chunk = fh.read(256 * 1024)
                                if not chunk:
                                    break
                                chunks.append(chunk)
                            raw = b"".join(chunks)
                    else:
                        raw = fh.read(max_body_bytes+1)
                        if len(raw)>max_body_bytes:
                            skip("BODY_EXCEEDS_REVIEW_CAP")
                            continue
            except (OSError, EOFError):
                skip("BODY_UNREADABLE")
                continue
            if checkpoint is not None: checkpoint("capture_hash_and_decode")
            if hashlib.sha256(raw).hexdigest() != meta.get("body_sha256"):
                skip("BODY_HASH_MISMATCH")
                continue
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                skip("BODY_NOT_JSON")
                continue
            if checkpoint is not None: checkpoint("capture_decoded")
            if endpoint == MAX_PAIN_ENDPOINT:
                if not _max_pain_usable(body):
                    skip("MAX_PAIN_BODY_UNUSABLE")         # does NOT consume the expiry's slot: an older usable capture may still serve it
                    continue
                reference_seen[(endpoint, mp_key)] = reference_seen.get((endpoint, mp_key), 0) + 1
            if endpoint in REFERENCE_KEEP:
                reference_seen[endpoint] = reference_seen.get(endpoint, 0) + 1
            kept.append({"meta": {"capture_id": capture_id, "endpoint": endpoint,
                                  "request_started_at": _db_ts(began), "response_received_at": _db_ts(done),
                                  "original_sha256": meta["body_sha256"], "url": url,
                                  "contract_expiry": (_iso_date(_contract_expiry(url)) if endpoint == MAX_PAIN_ENDPOINT else _contract_expiry(url)),
                                  "request_date": _request_date(url) if endpoint == MAX_PAIN_ENDPOINT else None},
                         "body": body})
        finished = True
    finally:
        if key is not None and _scope_key(files_dir, root) == key:
            if not finished:
                # A timed-out cold scan must be able to make progress next time. Old
                # classifications are only reused when the next inventory stamp matches.
                for name, value in prior.items():
                    if len(fresh) >= INDEX_LIMIT:
                        break
                    fresh.setdefault(name, value)
            with _index_lock:
                if _index_scope == key:
                    _index_entries = fresh
    telemetry["retained"] = len(fresh)
    return {"records": kept, "skipped": skipped, "considered": considered, "metadata_index": telemetry}
