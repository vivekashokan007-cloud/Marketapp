#!/usr/bin/env python3
"""Prepare (never insert) independently verified monthly publication rows from linked original receipts.

Service-side review utility: use only already authorized original export. Verify ZIP/PDF
and re-extract the dated official PDF rather than trusting normalized phone percentages.
The existing structured production tables are NOT written by this module.
"""
from __future__ import annotations

import argparse
import base64
import binascii
from datetime import datetime
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlparse
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/src/main/python"))
import bnf_raw_training_panel_v1 as panel
import bnf_weight_freshness_v1 as freshness
from bnf_raw_panel_audit import rows

MAX_PDF = 2 * 1024 * 1024
MAX_ZIP = 4 * 1024 * 1024


def sha(data):
    return hashlib.sha256(data).hexdigest()


def official_zip(url):
    if not isinstance(url, str):
        return False
    u = urlparse(url)
    return (u.scheme == "https" and u.netloc == "www.niftyindices.com" and
            re.search(r"(?:Market_Capitalisation_and_Weightage|indices_data).*\.zip$", u.path, re.I) is not None
            and not u.query and not u.fragment)


def pdf_text(pdf):
    """No network or shell. Limit subprocess run and input bytes."""
    panel.require(len(pdf) <= MAX_PDF and pdf.startswith(b"%PDF-"), "PDF_INVALID")
    try:
        result = subprocess.run(["pdftotext", "-layout", "-", "-"], input=pdf,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True)
        panel.require(len(result.stdout) <= MAX_PDF, "PDF_TEXT_LIMIT")
        return result.stdout.decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise panel.Refused("PDF_EXTRACTION_FAILED") from None


def parse_pdf(text, members):
    panel.require(re.search(r"Constituents of NIFTY Bank\b", text, re.I), "PDF_INDEX_MISMATCH")
    dates = set(re.findall(r"\b([A-Za-z]+ \d{1,2}, \d{4})\b", text))
    panel.require(len(dates) == 1, "PDF_DATE_AMBIGUOUS")
    try:
        as_of = datetime.strptime(dates.pop(), "%B %d, %Y").date().isoformat()
    except ValueError:
        raise panel.Refused("PDF_DATE_INVALID") from None
    # The official table has an equity symbol and three numeric trailing columns
    # (close price, index mcap, weight). Require exact roster, not merely that the
    # expected names appear somewhere and sum approximately to 100.
    roster = re.findall(r"(?m)^[ \t]*([A-Z0-9&-]+)[ \t]{2,}[^\n]+?[ \t]+[0-9,.]+[ \t]+[0-9,.]+[ \t]+[0-9]+(?:\.[0-9]+)?[ \t]*$", text)
    panel.require(len(roster) == len(set(roster)) and set(roster) == set(members), "PDF_EXACT_ROSTER_MISMATCH")
    values = {}
    for symbol in members:
        matches = re.findall(r"(?m)^[ \t]*" + re.escape(symbol) + r"[ \t]+[^\n]*?[ \t]+(\d+(?:\.\d+)?)\s*$", text)
        panel.require(len(matches) == 1, "PDF_MEMBER_WEIGHT_MISSING_OR_AMBIGUOUS")
        weight = Decimal(matches[0])
        panel.require(0 < weight <= 100 and weight == weight.quantize(Decimal("0.0001")), "PDF_WEIGHT_INVALID")
        values[symbol] = weight
    total = sum(values.values())
    panel.require(abs(total - 100) <= Decimal("0.1"), "PDF_TOTAL_INVALID")
    return as_of, values, total


def prepare(publication, zip_row, membership, *, owner, cutoff):
    owner = panel.owner_id(owner)
    cutoff = panel.timestamp(cutoff)
    verified = []
    for row, endpoint in ((publication, "/reference"), (zip_row, "/reference"), (membership, "/instrument-master")):
        panel.require(row.get("source") == "market_radar" and row.get("endpoint") == endpoint, "REFERENCE_ENDPOINT_MISMATCH")
        verified.append(panel.verify_envelope(row, owner, cutoff))
    pub_day, _, pub_received, _, doc = verified[0]
    _, _, zip_received, _, envelope = verified[1]
    _, _, membership_received, _, master = verified[2]
    panel.require(doc.get("schema") == "bnf_monthly_weights_v1" and doc.get("status") == "VALIDATED", "PUBLICATION_NOT_VALIDATED")
    panel.require(doc.get("source_zip_capture_id") == zip_row["capture_id"]
                  and doc.get("membership_master_capture_id") == membership["capture_id"], "REFERENCE_POINTER_MISMATCH")
    panel.require(zip_received <= pub_received and membership_received <= pub_received,
                  "REFERENCE_CHRONOLOGY_MISMATCH")
    panel.require(master.get("day") == pub_day.isoformat(), "MEMBERSHIP_DAY_MISMATCH")
    url = doc.get("source_url")
    panel.require(official_zip(url) and envelope.get("source_url") == url, "OFFICIAL_ZIP_URL_INVALID")
    encoded = envelope.get("content_base64")
    panel.require(isinstance(encoded, str) and len(encoded) <= 4 * ((MAX_ZIP + 2) // 3), "ZIP_SIZE_INVALID")
    try:
        packed = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise panel.Refused("ZIP_BASE64_INVALID") from None
    panel.require(0 < len(packed) <= MAX_ZIP and len(packed) == envelope.get("source_bytes")
                  and sha(packed) == envelope.get("source_sha256"), "ZIP_HASH_OR_SIZE_MISMATCH")
    entry = doc.get("zip_entry")
    panel.require(isinstance(entry, str) and re.fullmatch(r"(?i)NIFTY[_ ]Bank[_ ][^/\\]*\.pdf", entry), "ZIP_PDF_PATH_INVALID")
    try:
        with zipfile.ZipFile(io.BytesIO(packed)) as z:
            matching = [i for i in z.infolist() if i.filename == entry]
            panel.require(len(matching) == 1 and 0 < matching[0].file_size <= MAX_PDF, "ZIP_PDF_MISSING_OR_OVERSIZE")
            with z.open(matching[0]) as f:
                pdf = f.read(MAX_PDF + 1)
    except panel.Refused:
        raise
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, NotImplementedError):
        raise panel.Refused("ZIP_INVALID") from None
    panel.require(0 < len(pdf) <= MAX_PDF and sha(pdf) == doc.get("source_pdf_sha256"), "PDF_HASH_MISMATCH")
    roster = master.get("members")
    panel.require(isinstance(roster, list) and 10 <= len(roster) <= 50, "MEMBERSHIP_INVALID")
    members, isins = {}, set()
    for m in roster:
        panel.require(isinstance(m, dict), "MEMBERSHIP_INVALID")
        symbol, isin, key = m.get("symbol"), m.get("isin"), m.get("instrument_key")
        panel.require(isinstance(symbol, str) and re.fullmatch(r"[A-Z0-9&-]+", symbol) and symbol not in members
                      and isinstance(isin, str) and re.fullmatch(r"IN[A-Z0-9]{10}", isin) and isin not in isins
                      and key == "NSE_EQ|" + isin, "MEMBERSHIP_IDENTITY_INVALID")
        members[symbol] = (isin, key)
        isins.add(isin)
    as_of, verified_values, total = parse_pdf(pdf_text(pdf), members)
    panel.require(as_of == doc.get("as_of_date") and as_of <= pub_day.isoformat(), "PUBLICATION_DATE_MISMATCH")
    reported = doc.get("members")
    panel.require(isinstance(reported, list) and len(reported) == len(members), "PUBLICATION_COUNT_MISMATCH")
    seen = set()
    for m in reported:
        panel.require(isinstance(m, dict) and isinstance(m.get("symbol"), str), "PUBLICATION_MEMBER_INVALID")
        symbol = m["symbol"]
        weight = m.get("weight_pct")
        panel.require(symbol not in seen and members.get(symbol) == (m.get("isin"), m.get("instrument_key"))
                      and panel.number(weight) and Decimal(str(weight)) == verified_values.get(symbol),
                      "PUBLICATION_MEMBER_WEIGHT_MISMATCH")
        seen.add(symbol)
    panel.require(panel.number(doc.get("total_weight_pct")) and
                  abs(Decimal(str(doc["total_weight_pct"])) - total) <= Decimal("0.0001"), "PUBLICATION_TOTAL_MISMATCH")
    membership_hash = sha(json.dumps(sorted((s, *v) for s,v in members.items()), separators=(",", ":")).encode())
    publication_id = "bnf_verified_" + sha((sha(pdf) + ":" + membership_hash + ":" + as_of).encode())
    # Do not backdate the structured DB first_seen_at. A future reviewed insert would let
    # the server generate it. The source availability clock is separately retained.
    head = dict(publication_id=publication_id, as_of_date=as_of, source_url=url, source_sha256=sha(pdf),
                source_pdf="\\x"+pdf.hex(), membership_sha256=membership_hash, expected_count=len(members),
                total_weight_pct=str(total), status="VALIDATED")
    detail = [dict(publication_id=publication_id, symbol=s, isin=members[s][0],
                   upstox_instrument_key=members[s][1], weight_pct=str(verified_values[s])) for s in sorted(members)]
    audit = dict(status="VERIFIED_STAGING_ONLY_NOT_INSERTED", as_of_date=as_of, member_count=len(detail),
                 total_weight_pct=str(total), source_pdf_sha256=head["source_sha256"], membership_sha256=membership_hash,
                 source_known_at=panel.utc_text(max(v[3] for v in verified)),
                 as_of_month_current=freshness.month_current(as_of, cutoff.astimezone(panel.cal.IST).date()))
    return head, detail, audit


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--owner", required=True)
    p.add_argument("--cutoff", required=True)
    p.add_argument("--authorized-export", required=True, type=Path,
                   help="NDJSON containing exactly the three linked original rows in any order")
    a = p.parse_args()
    try:
        items = list(__import__("itertools").islice(rows(a.authorized_export), 4))
        panel.require(len(items) == 3, "EXPECTED_THREE_REFERENCE_ROWS")
        owner = panel.owner_id(a.owner)
        cutoff = panel.timestamp(a.cutoff)
        panel.require(len({r.get("capture_id") for r in items}) == 3, "DUPLICATE_REFERENCE_ID")
        decoded = [(r,panel.verify_envelope(r,owner,cutoff)[4]) for r in items]
        pub = [r for r, d in decoded if d.get("schema") == "bnf_monthly_weights_v1"]
        panel.require(len(pub) == 1, "PUBLICATION_REFERENCE_MISSING")
        doc = next(d for r,d in decoded if r is pub[0])
        by_id = {r["capture_id"]: r for r in items}
        z, m = by_id.get(doc.get("source_zip_capture_id")), by_id.get(doc.get("membership_master_capture_id"))
        panel.require(z is not None and m is not None, "REFERENCE_POINTER_MISMATCH")
        _, _, audit = prepare(pub[0], z, m, owner=owner, cutoff=a.cutoff)
        print(json.dumps(audit,indent=2))
        return 0
    except panel.Refused as e:
        print(json.dumps({"status":"REFUSED","reason":str(e)}))
        return 2
    except OSError:
        print(json.dumps({"status":"REFUSED","reason":"INPUT_UNAVAILABLE"}))
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
