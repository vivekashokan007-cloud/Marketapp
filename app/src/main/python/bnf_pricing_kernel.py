"""Optional strict-binary64 batch arithmetic for the BNF poll, one scenario per call.

The APK packages the C library for its supported ABIs. A normal desktop checkout
uses the scalar implementation unless a matching library is on its loader path.
"""
from array import array
from itertools import chain

import bnf_premium_forecaster_v1 as forecast
import ev_v12_fees as fees


def doubles(seq):
    return array("d", seq)


def _buffer(a, size):
    # Validate every buffer before passing its address to C. All are held by
    # the caller for the entire call even when ctypes releases the GIL.
    if not isinstance(a, array) or a.typecode != "d" or a.itemsize != 8 or len(a) != size:
        raise ValueError("invalid native pricing buffer")
    return a.buffer_info()[0]


def pack_path(path):
    return doubles(chain.from_iterable(path))


def pack_rates(tick_meta, n_legs):
    by_date = {}
    packed = array("d")
    for _, _, _, day in tick_meta:
        if day not in by_date:
            r = fees.rates_for(day)
            by_date[day] = (n_legs * r["brokerage_per_order"], r["exchange_rate"], r["ipft_rate"],
                            r["gst_rate"], r["stt_rate"], r["stamp_duty_buy_rate"], r["sebi_rate"])
        packed.extend(by_date[day])
    return packed


def grid(path, taus, dfs, forward, strike, iv, floor_iv, is_call):
    n = len(taus)
    out = array("d", [0.0]) * n
    floors = _lib.mr_bnf_grid(n, _buffer(path, 2*n), _buffer(taus, n), _buffer(dfs, n),
                              forward, strike, iv, floor_iv, is_call, _buffer(out, n))
    return None if floors < 0 else (out, floors)


def net(rows, units, entry_fee, rates, exit_fees=None):
    if len(rows) not in (1, 2):
        raise ValueError("invalid native leg count")
    n = len(rows[0][0])
    row0, long0, hc0, entry0 = rows[0]
    row1, long1, hc1, entry1 = rows[1] if len(rows) == 2 else (None, False, 0.0, 0.0)
    out = array("d", [0.0]) * n
    maxima = array("d", [0.0, 0.0])
    rc = _lib.mr_bnf_net(n, _buffer(row0, n), long0, hc0, entry0,
                         _buffer(row1, n) if row1 is not None else None, long1, hc1, entry1,
                         units, entry_fee, _buffer(rates, n*7), _buffer(out, n), _buffer(maxima, 2),
                         _buffer(exit_fees, n) if exit_fees is not None else None)
    return None if rc else (out.tolist(), maxima[0], maxima[1])


def _self_check():
    # Compare the very library loaded here against this interpreter's libm,
    # floats and dated fee authority before enabling it in this process.
    import math
    path = doubles([-.05, -.5, .022, .03, .008, .001])
    taus, dfs = doubles([.008, .12, .32]), doubles([1., .98, .97])
    both = []
    for call in (True, False):
        actual = grid(path, taus, dfs, 63000., 63500., .17, .01, call)
        if actual is None or actual[1] != 1:
            return False
        for i, price in enumerate(actual[0]):
            ref = forecast.black76(63000. * math.exp(path[i*2]), 63500., taus[i],
                                   max(.01, .17 + path[i*2+1]), "CE" if call else "PE", dfs[i])
            if price.hex() != ref.hex():
                return False
        both.append(actual[0])
    days = ("2026-02-27", "2026-03-02", "2026-04-02")
    rates = pack_rates([(0, False, 0., d) for d in days], 2)
    observed = doubles([0., 0., 0.])
    actual = net([(both[0], True, 1.5, 180.), (both[1], False, .25, 140.)], 30, 48., rates, observed)
    if actual is None:
        return False
    for i, value in enumerate(actual[0]):
        sell = max(0., both[0][i] - 1.5)
        buy = both[1][i] + .25
        fee = fees.one_side_fee(sell, buy, 2, 30, days[i])
        ref = 30 * ((0.0 + (sell - 180.)) + (140. - buy)) - 48. - fee
        if fee.hex() != observed[i].hex() or ref.hex() != value.hex():
            return False
    return True


def _load():
    import ctypes as ct
    global _lib
    try:
        _lib = ct.CDLL("libmr_bnf_pricing.so")
    except OSError:
        # Some APK/split layouts expose libraries only through the Android
        # application class loader. Its path also selects the process ABI.
        import sys
        if not hasattr(sys, "getandroidapilevel"):
            raise
        try:
            from java import cast, jclass
            platform = cast("com.chaquo.python.android.AndroidPlatform", jclass("com.chaquo.python.Python").getPlatform())
            loader = cast("dalvik.system.BaseDexClassLoader", platform.getApplication().getClassLoader())
            path = loader.findLibrary("mr_bnf_pricing")
        except Exception as exc:
            raise OSError("Android pricing library lookup failed") from exc
        if not path:
            raise
        _lib = ct.CDLL(str(path))
    ptr, real, flag, count = ct.c_void_p, ct.c_double, ct.c_int, ct.c_size_t
    _lib.mr_bnf_grid.argtypes = [count, ptr, ptr, ptr, real, real, real, real, flag, ptr]
    _lib.mr_bnf_grid.restype = flag
    _lib.mr_bnf_net.argtypes = [count, ptr, flag, real, real, ptr, flag, real, real, real, real, ptr, ptr, ptr, ptr]
    _lib.mr_bnf_net.restype = flag
    return "READY" if _self_check() else "SELF_CHECK_FAILED"


try:
    STATUS = _load()
except OSError:
    STATUS = "LIBRARY_UNAVAILABLE"
except (ImportError, AttributeError, ValueError, ArithmeticError):
    STATUS = "UNSUPPORTED_RUNTIME"
