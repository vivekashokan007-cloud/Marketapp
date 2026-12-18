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

def read_records(files_dir, now_ms, *, quote_window_ms=QUOTE_WINDOW_MS_DEFAULT, capture_ids=None, endpoints=None,
                 checkpoint=None, max_body_bytes=None):
    """Newest-first scan of the capture directory. Returns ({'records': [{meta, body}], 'skipped': {reason: n},
    'considered': n}). Only captures completed at or before now_ms are returned (causal)."""
    root = os.path.join(files_dir, DIRECTORY)
    skipped, kept = {}, []
    considered = 0

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    if not os.path.isdir(root):
        return {"records": [], "skipped": {"CAPTURE_DIRECTORY_MISSING": 1}, "considered": 0}
    # Targeted monitor opens only the exact receipt(s) handed back by the quote request.
    # A missing ID is not permission to fall back to any previous full-market book.
    if capture_ids is None:
        names = sorted((n for n in os.listdir(root) if n.endswith(".json")), reverse=True)
    else:
        names = sorted({i + ".json" for i in capture_ids
                        if isinstance(i, str) and i and os.path.basename(i) == i}, reverse=True)
    reference_seen = {}
    for name in names:
        if checkpoint is not None: checkpoint("capture_metadata")
        capture_id = name[:-5]
        try:
            with open(os.path.join(root, name), "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            skip("METADATA_UNREADABLE")
            continue
        if not isinstance(meta, dict) or meta.get("schema") != SCHEMA:
            skip("METADATA_SCHEMA_UNKNOWN")
            continue
        url = meta.get("url")
        done = meta.get("request_completed_ms")
        began = meta.get("request_started_ms")
        if not isinstance(url, str) or not isinstance(done, int) or not isinstance(began, int):
            skip("METADATA_INCOMPLETE")
            continue
        endpoint = endpoint_of(url)
        if endpoints is not None and endpoint not in endpoints:
            continue
        if endpoint not in USED_ENDPOINTS and not (endpoint or "").startswith("/v2/market/timings/"):
            continue                                   # a capture kind the lifecycle does not read; not an error
        considered += 1
        if done > now_ms:
            skip("CAPTURE_AFTER_CUTOFF")
            continue
        if endpoint == QUOTE_ENDPOINT:
            if now_ms - done > quote_window_ms:
                continue                               # stale quotes are out of window, not "bad"; admission re-checks age
        elif endpoint in REFERENCE_KEEP:
            if reference_seen.get(endpoint, 0) >= REFERENCE_KEEP[endpoint]:
                continue
        elif endpoint == MAX_PAIN_ENDPOINT:
            if now_ms - done > MAX_PAIN_WINDOW_MS:
                continue                               # out of window (bounded work), not "bad"
            mp_key = _iso_date(_contract_expiry(url))
            if mp_key is None:
                skip("MAX_PAIN_EXPIRY_UNREADABLE")
                continue
            if reference_seen.get((endpoint, mp_key), 0) >= MAX_PAIN_KEEP_PER_EXPIRY:
                continue                               # an older capture for an expiry that already has its newest usable one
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
                    raw = fh.read()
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
    return {"records": kept, "skipped": skipped, "considered": considered}
