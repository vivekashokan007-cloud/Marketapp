"""Cooperative work budget for one poll.

A blocking Python call cannot be interrupted from outside (see PyTimeout.kt): after a Kotlin timeout the call keeps
running and holds the GIL. The only safe bound is for the computation to stop ITSELF. `work_budget(seconds)` sets a
monotonic deadline for the calling thread; hot loops call `check(stage)`, which raises BudgetExceeded once the deadline
has passed. The caller turns that into a stated, fail-closed WAIT (never a partial selection), so no Python work is
left running after the poll returns and the next poll can start cleanly. The budget is set BELOW the Kotlin timeout.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

_LOCAL = threading.local()


class BudgetExceeded(Exception):
    def __init__(self, stage, elapsed_s, budget_s):
        super().__init__("WORK_BUDGET_EXCEEDED:%s:%.1fs_of_%.1fs" % (stage, elapsed_s, budget_s))
        self.stage, self.elapsed_s, self.budget_s = stage, elapsed_s, budget_s


@contextmanager
def work_budget(seconds):
    prev = getattr(_LOCAL, "state", None)
    progress = {"horizons": [], "bootstraps_started": 0}
    _LOCAL.state = None if seconds is None else (time.monotonic(), float(seconds), progress)
    try:
        yield progress
    finally:
        _LOCAL.state = prev


def poll_progress():
    state = getattr(_LOCAL, "state", None)
    return state[2] if state is not None else None


def check(stage):
    st = getattr(_LOCAL, "state", None)
    if st is None:
        return
    elapsed = time.monotonic() - st[0]
    if elapsed > st[1]:
        raise BudgetExceeded(stage, elapsed, st[1])
