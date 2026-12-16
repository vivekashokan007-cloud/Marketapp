"""Durable research publication worker. A separately approved producer supplies packets.

No model fitting, broker call, APK activation or migration is performed here.
Retry the exact packet after an ambiguous network failure. A receipt is committed
only after publisher readback; permanent/expired errors remain visible.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
from datetime import datetime, timezone, timedelta

from bnf_research_publisher import publish, Rest


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.receipt-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def drain(rest, inbox, state, now_ms, *, enabled=False):
    """Caller holds the worker lock. Producer installs files by atomic rename.

    Publisher archives and validates before any write. Failed files remain in the
    inbox. Only live readback receipts suppress later attempts; dry runs do not.
    """
    inbox, state = Path(inbox), Path(state)
    outcomes = []
    session = datetime.fromtimestamp(now_ms / 1000, timezone(timedelta(hours=5, minutes=30))).date().isoformat()
    # Accept both an atomic producer spool and the existing host's dated archive.
    # Earlier session archives are retained without repeatedly querying the backend.
    paths = list(inbox.glob('*.json')) + list((inbox / session).glob('*.json'))
    for path in sorted(paths):
        packet = None
        try:
            if path.is_symlink() or path.stat().st_size > 1048576:
                raise ValueError('invalid spool file')
            packet = json.loads(path.read_text())
            # Validate before using the supplied digest as a local path.
            from bnf_rolling_projection_v1 import validate
            validate(packet, packet['session'], now_ms)
            receipt = state / 'receipts' / (packet['sha256'] + '.json')
            if enabled and receipt.exists():
                prior = json.loads(receipt.read_text())
                if (prior.get('sha256') == packet['sha256'] and
                        prior.get('status') in ('VERIFIED_READBACK', 'SUPERSEDED')):
                    outcomes.append(dict(status='ALREADY_ACKNOWLEDGED', sha256=packet['sha256']))
                    continue
                raise ValueError('receipt conflict')
            result = publish(rest, packet, state / 'archive', now_ms, enabled=enabled)
            if enabled:
                atomic_json(receipt, dict(result, verified_ms=now_ms))
            outcomes.append(result)
        except Exception as error:
            # No credentials or server response bodies in logs.
            outcomes.append(dict(status='UNACKNOWLEDGED', file=path.name,
                                 error_type=type(error).__name__))
    atomic_json(state / 'last_run.json', dict(at_ms=now_ms, publish=enabled, outcomes=outcomes))
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inbox', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--supabase-url')
    parser.add_argument('--key-env', default='SUPABASE_SERVICE_ROLE_KEY')
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--serve', action='store_true')
    args = parser.parse_args()
    if args.publish and (not args.supabase_url or not args.supabase_url.startswith('https://') or not os.getenv(args.key_env)):
        parser.error('HTTPS and approved host credentials required')
    args.state.mkdir(parents=True, exist_ok=True)
    args.inbox.mkdir(parents=True, exist_ok=True)
    with (args.state / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rest = Rest(args.supabase_url, os.environ[args.key_env]) if args.publish else None
        while True:
            print(json.dumps(drain(rest, args.inbox, args.state, time.time_ns() // 1000000,
                                   enabled=args.publish)), flush=True)
            if not args.serve:
                return
            time.sleep(15)


if __name__ == '__main__':
    main()
