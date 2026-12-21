"""Synthetic storage stress only. The compressed clock does not represent market observations or fills."""
from pathlib import Path
import sys, json, os, time
root=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(root/'app/src/main/python'),str(root/'app/src/main/python/tests')]
import test_bnf_decision_plan_v1 as fixture
import bnf_decision_plan_v1 as plans
fixture.Plan.setUpClass();case=fixture.Plan('test_missing_or_stale_quotes_give_exit_pending_then_single_close');case.setUp()
try:
    pid=case.admit()['plan_id']
    for i in range(1,376):
        now=fixture.T0+i*1000
        plans.monitor(case.d,pid,now_ms=now,leg_quotes=fixture.quotes_at(case.enter,now),fee_fn=fixture.FEE)
    now+=1000
    plans.close(case.d,pid,close_id='synthetic-stress',now_ms=now,leg_quotes=fixture.quotes_at(case.enter,now),fee_fn=fixture.FEE,trigger='EXIT_MANUAL')
    before=os.path.getsize(os.path.join(case.d,plans.DOC))
    plans.record_close_confirmation(case.d,pid,'CONFIRMED','synthetic-server',now+1000)
    after=os.path.getsize(os.path.join(case.d,plans.DOC))
    start=time.perf_counter();overview=plans.plan_overview(case.d);elapsed=time.perf_counter()-start
    complete=plans.get_plan(case.d,pid)
    assert sum(u['kind']=='MONITOR' for u in complete['updates'])==375
    print(json.dumps(dict(basis='SYNTHETIC_COMPRESSED_CLOCK_STORAGE_ONLY',monitor_records=375,main_bytes_before=before,main_bytes_after=after,archive_bytes=sum(p.stat().st_size for p in Path(case.d,'closed').glob('*.json')),overview_host_ms=round(elapsed*1000,3),full_history_verified=True)))
finally:case.tearDown()
