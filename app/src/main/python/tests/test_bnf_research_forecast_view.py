import copy
import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
import bnf_market_state_v1 as ms
import bnf_paper_entry_v1 as entry
from bnf_research_forecast_view import validate,upcoming
from bnf_device_fixture import write_device_files
from bnf_cp2_testlib import T0
from test_bnf_paper_cycle_v1 import settings

def stamp(hour,minute):
    return ms.ist_to_ms(datetime(2026,12,4,hour,minute,tzinfo=ms.IST))

def fixture():
    p=Path(__file__).parent/'fixtures/bnf_artifact_bundle/bundle_20261204_v2_real_fit.json'
    bundle=json.loads(p.read_text())
    packet=dict(model="conditioned_expiry",session="2026-12-04",expiry="2026-12-29",
        origin_ms=bundle["produced_ms"]-1000,sealed_ms=bundle["produced_ms"],journal_sha256="a"*64,
        pairs=[[64000,"NSE_FO|1001","NSE_FO|1002"]],clocks=[[stamp(15,35),[[1,2,3,2,3,4]]]])
    return bundle,packet

def wrapped(bundle,packet):
    payload=json.loads(bundle["payload"])
    payload["research_forecast"]=packet
    raw=json.dumps(payload,separators=(",",":"))
    return dict(bundle,payload=raw,payload_sha256=hashlib.sha256(raw.encode()).hexdigest())

class ForecastReviewTest(unittest.TestCase):
    def test_real_normal_poll_displays_projection_and_preserves_action(self):
        b,p=fixture()
        with tempfile.TemporaryDirectory() as d0,tempfile.TemporaryDirectory() as d1:
            results=[]
            for d,bundle in ((d0,b),(d1,wrapped(b,p))):
                write_device_files(d)
                install=json.loads(entry.install_artifact_bundle_json(d,json.dumps(bundle),T0,b["session_date"]))
                self.assertTrue(install["installed"],install)
                results.append(json.loads(entry.cycle_json(d,json.dumps(settings()),T0)))
            old,new=results
            self.assertEqual(old["card"]["state"],new["card"]["state"])
            self.assertEqual(old["decision_id"],new["decision_id"])
            self.assertEqual(old["events"],new["events"])
            view=new["card"]["inputs"]["forecast_artifacts"]["bundles"][0]["research_forecast"]
            self.assertEqual(view["premium_quantiles"],[[1,2,3,2,3,4]])
            self.assertIsNone(upcoming(p,stamp(15,35)))
            self.assertIsNone(upcoming(p,T0+86400000))

    def test_v10_benchmark_is_a_dated_read_only_projection(self):
        b,p=fixture()
        p.update(model="v10_five_minute_control", origin_ms=stamp(15,25)-86400000, sealed_ms=stamp(15,40)-86400000)
        valid=validate(p,b["session_date"],b["produced_ms"])
        self.assertEqual(upcoming(valid,T0)["model"],"v10_five_minute_control")
        self.assertEqual(upcoming(valid,T0)["scope"],"RESEARCH_PROJECTION")
        self.assertIsNone(upcoming(valid,stamp(15,35)))
        with self.assertRaises(ValueError):
            validate(dict(p,sealed_ms=b["produced_ms"]),b["session_date"],b["produced_ms"])

    def test_bad_optional_projection_keeps_primary_bundle(self):
        b,p=fixture();p["clocks"][0][1][0][0]=9
        with tempfile.TemporaryDirectory() as d:
            r=json.loads(entry.install_artifact_bundle_json(d,json.dumps(wrapped(b,p)),T0,b["session_date"]))
            self.assertTrue(r["installed"])
            doc=json.loads(Path(entry.artifact_path(d,b["session_date"])).read_text())
            self.assertEqual(doc["meta"]["research_forecast_status"],"INVALID_OPTIONAL_PROJECTION")
            self.assertNotIn("research_forecast",doc["meta"])

    def test_identity_time_and_nonfinite_inputs(self):
        b,p=fixture()
        for change in ({"pairs":[[100,"NSE_FO|1","NSE_FO|1"]]}, {"clocks":[[stamp(15,40),[[1,2,3,2,3,4]]]]},
                       {"clocks":[[stamp(15,35),[[1,2,float("nan"),2,3,4]]]]}, {"sealed_ms":b["produced_ms"]+1}):
            with self.assertRaises(ValueError):
                validate(dict(p,**change),b["session_date"],b["produced_ms"])
