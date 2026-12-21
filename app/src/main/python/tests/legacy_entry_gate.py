"""Tests of the LEGACY single-leg / expiry-fallback entry MECHANICS (state re-reads, fences, reconciliation, costs) need the gate that
production keeps closed (brain._legacy_entry_gate_open: the BNF authority owns entry). They open it for their own module through the
process-level opt-in BNF_ALLOW_LEGACY_ENTRY_MECHANICS=1 (inherited by the child processes some of them start) and restore it, so no other
test and no production path ever sees it open. The mechanics are kept because they also protect EXISTING single-leg positions' recovery
and because their records are historical evidence."""
import os

_prev = []
VAR = "BNF_ALLOW_LEGACY_ENTRY_MECHANICS"


def open_for_mechanics():
    _prev.append(os.environ.get(VAR))
    os.environ[VAR] = "1"


def restore():
    old = _prev.pop() if _prev else None
    if old is None:
        os.environ.pop(VAR, None)
    else:
        os.environ[VAR] = old
