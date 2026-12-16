"""Supervise the existing research producer and durable publication worker.

Default --check is offline: verify sealed bundle and prewarm the actual model.
The private assembled bundle stays outside the public source repository.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def commands(bundle, state, url, publish=False):
    bundle, state = Path(bundle).resolve(), Path(state).resolve()
    producer = [sys.executable, str(bundle/'research/host_schedule_v13.py'),
                '--archive', str(state), '--supabase-url', url, '--serve', '--joint-shortlist']
    worker = [sys.executable, str(Path(__file__).with_name('bnf_research_publish_worker.py')),
              '--inbox', str(state/'packets'), '--state', str(state/'publisher'), '--serve']
    if publish:
        worker += ['--publish', '--supabase-url', url]
    # Producer ALWAYS archives in dry-run mode. Only the worker publishes.
    return producer, worker


def environment(bundle):
    bundle = Path(bundle).resolve()
    repo = Path(__file__).resolve().parents[1]
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', PYTHONDONTWRITEBYTECODE='1')
    env['PYTHONPATH'] = os.pathsep.join(map(str, [bundle/'research', repo/'app/src/main/python',
                                                repo/'app/src/main/python/tests', repo/'tools']))
    return env


def supervise(argvs, env):
    children = []
    def stop(_signum, _frame):
        raise KeyboardInterrupt
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        for argv in argvs:
            children.append(subprocess.Popen(argv, env=env))
        while True:
            if any(child.poll() is not None for child in children):
                raise RuntimeError('research child exited; supervisor restart required')
            time.sleep(1)
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        signal.signal(signal.SIGTERM, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle-root', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--supabase-url')
    parser.add_argument('--serve', action='store_true')
    parser.add_argument('--publish', action='store_true')
    args = parser.parse_args()
    if args.publish and not args.serve:
        parser.error('--publish requires --serve')
    if args.serve and (not args.supabase_url or not args.supabase_url.startswith('https://') or
                       not os.getenv('SUPABASE_SERVICE_ROLE_KEY')):
        parser.error('approved HTTPS endpoint and protected host credential required')
    args.state.mkdir(parents=True, exist_ok=True)
    env = environment(args.bundle_root)
    with (args.state/'host.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        began = time.monotonic()
        subprocess.run([sys.executable, str(args.bundle_root/'research/verify_v16_checkpoint.py')],
                       env=env, check=True, timeout=60)
        subprocess.run([sys.executable, '-c', 'from prewarmed_panel_v13 import Prewarmed; Prewarmed(); print("PREWARM_OK")'],
                       env=env, check=True, timeout=300)
        print(json.dumps(dict(status='OFFLINE_HOST_READY', preflight_seconds=time.monotonic()-began,
                              deployed=False, publication_requested=args.publish)), flush=True)
        if args.serve:
            supervise(commands(args.bundle_root,args.state,args.supabase_url,args.publish),env)


if __name__ == '__main__':
    main()
