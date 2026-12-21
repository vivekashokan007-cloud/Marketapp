"""Compact a path to the samples that can affect any first-passage policy.

A point inside the running range cannot be the first to cross any fixed
level. This remains true after applying the same floating-point shift to
every point. Keep the terminal sample even if inside the range. Repeating
the previous retained value reconstructs a policy-equivalent tick array.
The original paths in research evidence are independent of this encoding.
"""
import base64
import binascii
import math
import struct
import zlib

_COUNT = struct.Struct(">I")
_POINT = struct.Struct(">Id")
# Limit decompression independently of the compressed input and the JSON cap.
_MAX_RAW_BYTES = 4 * 1024 * 1024
_MAX_ARRAY_VALUES = 500_000


def pack(paths, scenario_ids, n_ticks):
    if not scenario_ids or n_ticks < 1 or n_ticks * len(scenario_ids) > _MAX_ARRAY_VALUES:
        raise ValueError("invalid compact path dimensions")
    data = bytearray()
    for sid in scenario_ids:
        path = paths[sid]
        if len(path) != n_ticks or not path:
            raise ValueError("invalid path lengths")
        if any(not math.isfinite(value) for value in path):
            raise ValueError("nonfinite path value")
        low = high = path[0]
        points = [(0, low)]
        for i, v in enumerate(path[1:], 1):
            if i == n_ticks - 1 or v < low or v > high:
                points.append((i, v))
                low, high = min(low, v), max(high, v)
        data.extend(_COUNT.pack(len(points)))
        for i, v in points:
            data.extend(_POINT.pack(i, v))
    if len(data) > _MAX_RAW_BYTES:
        raise ValueError("compact path capacity exceeded")
    return base64.b64encode(zlib.compress(data, level=6)).decode("ascii")


def unpack(encoded, scenario_ids, n_ticks):
    if (not isinstance(encoded, str) or len(encoded) > 200_000 or not scenario_ids
            or not n_ticks or n_ticks * len(scenario_ids) > _MAX_ARRAY_VALUES):
        raise ValueError("invalid compact path dimensions")
    try:
        reader = zlib.decompressobj()
        data = reader.decompress(base64.b64decode(encoded, validate=True), _MAX_RAW_BYTES + 1)
        if len(data) > _MAX_RAW_BYTES or not reader.eof or reader.unused_data:
            raise ValueError("invalid compressed path")
        pos, paths = 0, {}
        for sid in scenario_ids:
            (count,) = _COUNT.unpack_from(data, pos)
            pos += _COUNT.size
            if not 1 <= count <= n_ticks:
                raise ValueError("invalid path point count")
            path, first, last = [], 0, 0.0
            for j in range(count):
                i, value = _POINT.unpack_from(data, pos)
                pos += _POINT.size
                if (not math.isfinite(value) or (j == 0 and i != 0)
                        or (j > 0 and i < first) or i >= n_ticks):
                    raise ValueError("invalid path point")
                path.extend([last] * (i - first))
                path.append(value)
                first, last = i + 1, value
            if first != n_ticks:
                raise ValueError("missing terminal point")
            paths[sid] = path
        if pos != len(data):
            raise ValueError("trailing path data")
        return paths
    except (binascii.Error, zlib.error, struct.error) as exc:
        raise ValueError("invalid compact path data") from exc
