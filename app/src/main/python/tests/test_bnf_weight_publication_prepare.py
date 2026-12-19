import base64
import csv
from datetime import datetime
import io
import json
from pathlib import Path
import sys
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[5]
sys.path.insert(0,str(ROOT / "tools"))
import bnf_weight_publication_prepare as w
from test_bnf_raw_training_panel_v1 import row, body, OWNER

FIXTURE = ROOT / "app/src/test/resources/bnf_reference"


def source_rows():
    # Actual archived official October PDF fixture; synthetic owner, ZIP/envelope, receipts.
    pdf = (FIXTURE / "official_oct2026.pdf").read_bytes()
    with (FIXTURE / "members.csv").open() as f:
        members = [dict(symbol=r["Symbol"],isin=r["ISIN Code"],instrument_key="NSE_EQ|"+r["ISIN Code"])
                   for r in csv.DictReader(f)]
    name = "NIFTY_Bank_Oct2026.pdf"
    pack = io.BytesIO()
    with zipfile.ZipFile(pack,"w") as z: z.writestr(name,pdf)
    zipped = pack.getvalue()
    url = "https://www.niftyindices.com/reports/Market_Capitalisation_and_Weightage_Oct2026.zip"
    def ref(i,endpoint,doc):
        return body(dict(row(i, day="2026-11-27"),source="market_radar",endpoint=endpoint),doc)
    m = ref(1,"/instrument-master",dict(day="2026-11-27",members=members))
    z = ref(2,"/reference",dict(source_url=url,source_bytes=len(zipped),source_sha256=w.sha(zipped),
                               content_base64=base64.b64encode(zipped).decode()))
    date, weights, total = w.parse_pdf(w.pdf_text(pdf),[m["symbol"] for m in members])
    doc = dict(schema="bnf_monthly_weights_v1",status="VALIDATED", source_zip_capture_id=z["capture_id"],
               membership_master_capture_id=m["capture_id"],source_url=url,zip_entry=name,source_pdf_sha256=w.sha(pdf),
               as_of_date=date,total_weight_pct=float(total),members=[dict(m,weight_pct=float(weights[m["symbol"]])) for m in members])
    return ref(3,"/reference",doc),z,m,doc


class WeightPublicationPrepareTest(unittest.TestCase):
    def test_reparse_pdf_and_prepare_exact_structured_rows(self):
        p,z,m,_ = source_rows()
        h, members, audit = w.prepare(p,z,m,owner=OWNER,cutoff="2026-11-27T12:00:00Z")
        self.assertEqual("2026-10-30",h["as_of_date"])
        self.assertEqual(14,len(members))
        self.assertEqual("100.00",h["total_weight_pct"])
        self.assertEqual("18.18",next(r for r in members if r["symbol"]=="HDFCBANK")["weight_pct"])
        self.assertNotIn("first_seen_at",h)
        self.assertEqual("VERIFIED_STAGING_ONLY_NOT_INSERTED",audit["status"])
        self.assertTrue(audit["as_of_month_current"])

    def test_extra_pdf_row_cannot_hide_in_weight_rounding_tolerance(self):
        text=w.pdf_text((FIXTURE/"official_oct2026.pdf").read_bytes())
        with (FIXTURE/"members.csv").open() as f:
            members=[r["Symbol"] for r in csv.DictReader(f)]
        with self.assertRaisesRegex(w.panel.Refused,"PDF_EXACT_ROSTER_MISMATCH"):
            w.parse_pdf(text+"\n EXTRA    Extra Bank    Financial Services    10.00    50    0.01\n",members)

    def test_transplanted_hash_wrong_member_late_receipt_or_wrong_source_refused(self):
        import copy
        p,z,m,doc=source_rows()
        variants = [
            (dict(doc,source_pdf_sha256="0"*64),"PDF_HASH_MISMATCH"),
            (dict(doc,source_zip_capture_id=m["capture_id"]),"REFERENCE_POINTER_MISMATCH"),
            (dict(doc,as_of_date="2026-11-26"),"PUBLICATION_DATE_MISMATCH"),
            (dict(doc,source_url="https://example.com/indices_data.zip"),"OFFICIAL_ZIP_URL_INVALID")
        ]
        changed=copy.deepcopy(doc); changed["members"][0]["weight_pct"]+=1
        variants.append((changed,"PUBLICATION_MEMBER_WEIGHT_MISMATCH"))
        for changed,reason in variants:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(w.panel.Refused,reason):
                    w.prepare(body(p,changed),z,m,owner=OWNER,cutoff="2026-11-27T12:00:00Z")
        with self.assertRaisesRegex(w.panel.Refused,"NOT_KNOWN_AT_CUTOFF"):
            w.prepare(p,z,m,owner=OWNER,cutoff="2026-11-27T09:20:19+05:30")
