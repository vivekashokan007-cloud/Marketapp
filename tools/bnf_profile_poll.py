# Usage: cd app/src/main/python/tests && python3 -I ../../../../../tools/bnf_profile_poll.py <strikes_each_side>   (measures one poll on the real captures + real v2 bundle)
import sys, json, tempfile, time, resource, platform, os
sys.path.insert(0,'.'); sys.path.insert(0,'..')
import bnf_paper_entry_v1 as entry
from bnf_device_fixture import write_device_files
from bnf_cp2_testlib import T0
import test_bnf_paper_cycle_v1 as t
side=int(sys.argv[1])
root=tempfile.mkdtemp(); write_device_files(root)
entry.install_artifact_bundle_json(root, open('fixtures/bnf_artifact_bundle/bundle_20261204_v2_real_fit.json').read(), T0)
t1=time.monotonic(); r=entry.poll(root,t.settings(strikes_each_side=side),T0); dt=time.monotonic()-t1
print(json.dumps({"strikes_each_side":side,"states":r["counts"]["states_built"],"candidates":r["counts"]["candidates"],
 "projections":len(r["premium_projections"]),"seconds":round(dt,2),"peak_rss_mb":round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,1),
 "grid_hits":r["counts"]["pricing_cache"]["grid_hits"],"grid_miss":r["counts"]["pricing_cache"]["grid_miss"],"action":r["card"]["action"]}))
