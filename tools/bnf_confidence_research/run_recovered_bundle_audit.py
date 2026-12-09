#!/usr/bin/env python3
"""Read-only wrapper around the existing identity-recovery job; outputs aggregate audit only."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)  # python -I does not add the script directory
sys.path.insert(0, os.path.join(ROOT, 'tools'))
sys.path.insert(0, os.path.join(ROOT, 'app', 'src', 'main', 'python'))
import bnf_artifact_job as job
from production_bundle_audit import audit_bundle

if '--publish' in sys.argv or '--ensure' in sys.argv or '--identity-recovery' not in sys.argv:
    raise SystemExit('REFUSED: identity-recovery dry run only')
original = job.producer.produce

def audited_produce(*args, **kwargs):
    bundle = original(*args, **kwargs)
    # Recreate a normal 09:45 scenario solely to validate the artifact-to-scenario mapping.
    # This does not assert the bundle existed or was available on any phone at that time.
    clock = job.producer.session_open_ms(kwargs['session']) + 30 * 60_000
    print('BNF_RESEARCH_AGGREGATE_AUDIT ' + json.dumps(audit_bundle(bundle, clock), sort_keys=True), flush=True)
    return bundle

job.producer.produce = audited_produce
job.main()
