# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Standard-library GDSII serializer for flat standard-cell rectangles and labels.

Timestamps are disabled for reproducible output. Layer
order follows first insertion, boxes precede labels, and box vertices follow
clockwise order. This is deliberately not a general layout writer.
"""
from pathlib import Path
import struct

from generators.pcells.tapvia import Inputs, ROOT


def _record(kind, datatype=0, data=b''):
    return struct.pack('>HBB', len(data)+4, kind, datatype)+data


def _short(kind, *values):
    return _record(kind, 2, struct.pack('>'+'h'*len(values), *values))


def _string(kind, value):
    data = value.encode('ascii')
    return _record(kind, 6, data+b'\0'*(len(data) % 2))


def _real(value):
    """Positive GDS base-16 real, matching the binary64 dbu conversion."""
    if not 0 < value < float('inf'):
        raise ValueError('Invalid GDS unit')
    exponent = 64
    while value >= 1:
        value /= 16
        exponent += 1
    while value < 1/16:
        value *= 16
        exponent -= 1
    if not 0 <= exponent <= 127:
        raise ValueError('GDS unit exponent out of range')
    return bytes([exponent])+int(value*2**56).to_bytes(7, 'big')


def _xy(*values):
    return _record(16, 3, struct.pack('>'+'i'*len(values), *values))


def encode(cell, *, root=ROOT):
    """Serialize the Cell's integer dbu geometry without a native dependency."""
    dbu = Inputs(root).dbu_nm
    stamp = (0,)*12
    data = (_short(0, 600)+_short(1, *stamp)+_string(2, 'zpdk45_std')
            +_record(3, 5, _real(float(dbu/1000))+_real(float(dbu/10**9)))
            +_short(5, *stamp)+_string(6, cell.name))
    layers = {}
    for r in cell.rectangles+cell.pins:
        if r.x1 >= r.x2 or r.y1 >= r.y2:
            raise ValueError('Invalid GDS rectangle')
        layers.setdefault((r.layer, r.datatype), []).append(
            _record(8)+_short(13, r.layer)+_short(14, r.datatype)
            +_xy(r.x1, r.y1, r.x1, r.y2, r.x2, r.y2, r.x2, r.y1, r.x1, r.y1)+_record(17))
    for layer, datatype, text, x, y in cell.labels:
        layers.setdefault((layer, datatype), []).append(
            _record(12)+_short(13, layer)+_short(22, datatype)
            +_xy(x, y)+_string(25, text)+_record(17))
    ordered = [record for records in layers.values() for record in records]
    return data+b''.join(ordered)+_record(7)+_record(4)


def write_gds(cell, path, root=ROOT):
    data = encode(cell, root=root)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
