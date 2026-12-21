import copy
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import bnf_market_state_v1 as market
import bnf_paper_entry_v1 as entry
import bnf_rolling_projection_v1 as projection
from bnf_cp2_testlib import T0
from bnf_device_fixture import write_device_files
from test_bnf_paper_cycle_v1 import settings


def stamp(day, hour, minute):
    return market.ist_to_ms(datetime(2026, 12, day, hour, minute, tzinfo=market.IST))


def packet(issued=T0 - 1000, origin=T0 - 2000):
    body = dict(issue_basis="CURRENT_ISSUANCE", format=projection.FORMAT, scope="RESEARCH_ONLY", session="2026-12-04", expiry="2026-12-29",
                origin_ms=origin, input_cutoff_ms=origin, issued_ms=issued,
                input_sha256="a" * 64, model_sha256="b" * 64,
                pairs=[[64000, "NSE_FO|1001", "NSE_FO|1002"]],
                clocks=[[stamp(4, 14, 15), [[1, 2, 3, 2, 3, 4]]],
                        [stamp(7, 9, 20), [[2, 3, 4, 1, 2, 3]]]])
    return dict(body, sha256=projection.digest(body))


def reseal(value):
    value["sha256"] = projection.digest({key: item for key, item in value.items() if key != "sha256"})
    return value


class RollingProjectionTest(unittest.TestCase):
    def test_refresh_restart_idempotence_and_no_backdating(self):
        with tempfile.TemporaryDirectory() as folder:
            first = packet()
            self.assertEqual("INSTALLED", projection.install(folder, json.dumps(first), T0, first["session"])["status"])
            duplicate = projection.install(folder, json.dumps(first), T0 + 60000, first["session"])
            self.assertEqual("ALREADY_INSTALLED", duplicate["status"])
            self.assertEqual(T0, duplicate["installed_ms"])
            second = packet(T0 + 300000, T0 + 299000)
            result = projection.install(folder, json.dumps(second), T0 + 301000, second["session"])
            self.assertEqual("INSTALLED", result["status"])
            self.assertEqual("NOT_YET_INSTALLED", projection.view(folder, second["session"], T0)["status"])
            view = projection.view(folder, second["session"], T0 + 302000)
            self.assertEqual(second["sha256"], view["sha256"])
            self.assertEqual(2, view["remaining_clocks"])
            self.assertEqual("REFRESH_DUE", projection.view(folder, second["session"], T0 + 601000)["status"])
            self.assertEqual("SESSION_ENDED", projection.view(folder, second["session"], stamp(7, 9, 15))["status"])

    def test_old_stored_replay_cannot_display_or_block_a_current_issue(self):
        with tempfile.TemporaryDirectory() as folder:
            current = packet()
            later_replay = packet(T0+1000,T0)
            later_replay["issue_basis"] = "HISTORICAL_ASOF_REPLAY"
            reseal(later_replay)
            path = Path(folder, projection.CACHE, current["session"]+".json")
            path.parent.mkdir()
            path.write_text(json.dumps({"packet":later_replay, "installed_ms":T0+1000}))
            self.assertEqual(projection.view(folder,current["session"],T0+2000)["status"],"INVALID_CACHE")
            self.assertEqual(projection.install(folder,json.dumps(current),T0+2000,current["session"])["status"],"INSTALLED")

    def test_out_of_order_conflict_and_corrupted_cache_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            current = packet(T0 + 300000, T0 + 299000)
            projection.install(folder, json.dumps(current), T0 + 301000, current["session"])
            older = packet()
            self.assertEqual("OLDER_PROJECTION", projection.install(folder, json.dumps(older), T0 + 302000, older["session"])["reason"])
            conflict = copy.deepcopy(current)
            conflict["clocks"][0][1][0][1] = 2.5
            reseal(conflict)
            self.assertEqual("CONFLICTING_ISSUE", projection.install(folder, json.dumps(conflict), T0 + 302000, conflict["session"])["reason"])
            path = Path(folder, projection.CACHE, current["session"] + ".json")
            path.write_text('{"packet": {}}')
            self.assertEqual("INSTALLED", projection.install(folder, json.dumps(current), T0 + 303000, current["session"])["status"])

    def test_concurrent_refresh_keeps_newest_origin(self):
        with tempfile.TemporaryDirectory() as folder:
            packets = [packet(T0 + 100 * index, T0 + 100 * index - 1) for index in range(12)]
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda value: projection.install(folder, json.dumps(value), T0 + 2000, value["session"]), packets))
            self.assertTrue(any(value["status"] == "INSTALLED" for value in results))
            self.assertEqual(packets[-1]["sha256"], projection.view(folder, "2026-12-04", T0 + 2000)["sha256"])

    def test_bad_quotes_session_and_future_data_are_refused(self):
        variants = []
        for change in ({"input_cutoff_ms": T0 + 1}, {"scope": "PAPER_AUTHORITY"},
                       {"pairs": [[64000, "NSE_FO|1001", "NSE_FO|1001"]]},
                       {"clocks": [[stamp(5, 9, 20), [[1, 2, 3, 2, 3, 4]]]]},
                       {"clocks": [[stamp(4, 15, 45), [[1, 2, 3, 2, 3, 4]]]]},
                       {"clocks": [[stamp(4, 14, 15), [[3, 2, 1, 2, 3, 4]]]]}):
            variants.append(reseal(dict(packet(), **change)))
        invalid_digest = packet()
        invalid_digest["sha256"] = "0" * 64
        variants.append(invalid_digest)
        with tempfile.TemporaryDirectory() as folder:
            for value in variants:
                self.assertEqual("REFUSED", projection.install(folder, json.dumps(value), T0, "2026-12-04")["status"])
            self.assertEqual("REFUSED", projection.install(folder, json.dumps(packet()), T0, "2026-12-07")["status"])

    def test_normal_paper_cycle_consumes_refresh_without_changing_decision(self):
        fixture = Path(__file__).parent / "fixtures/bnf_artifact_bundle/bundle_20261204_v2_real_fit.json"
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as research:
            results = []
            for folder in (control, research):
                write_device_files(folder)
                entry.install_artifact_bundle_json(folder, fixture.read_text(), T0, "2026-12-04")
                if folder == research:
                    result = json.loads(entry.install_research_projection_json(folder, json.dumps(packet()), T0, "2026-12-04"))
                    self.assertEqual("INSTALLED", result["status"])
                results.append(json.loads(entry.cycle_json(folder, json.dumps(settings()), T0)))
            for key in ("decision_id", "events"):
                self.assertEqual(results[0][key], results[1][key])
            self.assertEqual(results[0]["card"]["state"], results[1]["card"]["state"])
            view = results[1]["card"]["inputs"]["forecast_artifacts"]["research_projection"]
            self.assertEqual("AVAILABLE", view["status"])
            self.assertEqual(packet()["sha256"], view["sha256"])
