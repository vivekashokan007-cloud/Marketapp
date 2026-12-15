"""Offline deterministic innovations for matched scenario experiments only.

This module is not imported by the Paper engine. Identities and replica ranks
must be fixed before comparing model arms; this does not choose or rank draws.
"""
import hashlib
import json
import math


def innovation(horizon, obs_key, replica_rank, batch, pair):
    if (not isinstance(horizon, str) or not horizon or not isinstance(obs_key, (tuple, list))
            or len(obs_key) != 4 or any(type(x) is not int or x < 0 for x in (replica_rank, batch, pair))):
        raise ValueError("invalid innovation identity")
    expiry, instrument, t0, t1 = obs_key
    if (not isinstance(expiry, str) or not expiry or not isinstance(instrument, str) or not instrument
            or type(t0) is not int or type(t1) is not int or t1 <= t0):
        raise ValueError("invalid observation identity")
    identity = ["innov_v1", horizon, [expiry, instrument, t0, t1], replica_rank, batch, pair]
    encoded = json.dumps(identity, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    digest = hashlib.sha256(encoded).digest()
    # Exactly representable midpoint fractions, strictly between zero and one.
    u1 = ((int.from_bytes(digest[:8], "big") >> 12) + 0.5) / (1 << 52)
    u2 = ((int.from_bytes(digest[8:16], "big") >> 12) + 0.5) / (1 << 52)
    return math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)
