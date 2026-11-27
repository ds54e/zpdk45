# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Stdlib writer: independent record decoding, scale and geometry checks."""
from collections import Counter
from dataclasses import replace
from fractions import Fraction
import json
import math
from pathlib import Path
import random
import struct
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.stdcells import generate as cells
from generators.digital.stdcells import gds

ROOT = Path(__file__).resolve().parents[1]
DBU_NM = Fraction(str(json.loads((ROOT/'tech/layers.json').read_text())['database_unit_nm']['value']))
NAMES = cells.NAMES+cells.C1_NAMES+cells.C2_NAMES+cells.C3_NAMES+cells.C4_NAMES+cells.C5_NAMES


def records(data):
    pos = 0
    while pos < len(data):
        if len(data)-pos < 4:
            raise ValueError('Truncated GDS record')
        size, kind, datatype = struct.unpack_from('>HBB', data, pos)
        if size < 4 or size % 2 or pos+size > len(data):
            if kind == 3:
                raise ValueError('Invalid GDS UNITS record length')
            raise ValueError('Invalid GDS record')
        yield pos, kind, datatype, data[pos+4:pos+size]
        pos += size


def real8(value):
    exponent = (value[0] & 0x7f) - 64
    mantissa = int.from_bytes(value[1:], 'big')
    if mantissa < 1 << 52:
        raise ValueError('GDS UNITS real8 must have a normalized nonzero mantissa')
    if value[0] & 0x80:
        mantissa = -mantissa
    # Apply the hexadecimal exponent to the 56-bit fraction at binary64 precision.
    return math.ldexp(mantissa, 4 * exponent - 56)


def library_units(data):
    units = None
    seen_structure = False
    for _, kind, datatype, value in records(data):
        if kind == 5:
            seen_structure = True
        if kind != 3:
            continue
        if seen_structure:
            raise ValueError('GDS UNITS record must precede the first structure')
        if units is not None:
            raise ValueError('Duplicate GDS UNITS record')
        if datatype != 5 or len(value) != 16:
            raise ValueError('GDS UNITS record must contain two real8 values')
        units = real8(value[:8]), real8(value[8:])
    if units is None:
        raise ValueError('Missing GDS UNITS record')
    return units


def geometry(data):
    """Read the restricted BOUNDARY/TEXT subset independently of the writer."""
    boxes, labels = [], []
    for _, kind, _, value in records(data):
        if kind in (8, 12):
            element = kind
            xy = b''
        elif kind == 13:
            layer, = struct.unpack('>h', value)
        elif kind in (14, 22):
            purpose, = struct.unpack('>h', value)
        elif kind == 16:
            xy = value
        elif kind == 25:
            text = value.rstrip(b'\0').decode('ascii')
        elif kind == 17:
            if element == 8:
                if len(xy) != 5 * 8:
                    raise ValueError('Invalid GDS rectangle: expected five XY points')
                points = tuple(struct.iter_unpack('>ii', xy))
                if points[0] != points[-1]:
                    raise ValueError('Invalid GDS rectangle: boundary must close')
                if any(x1 != x2 and y1 != y2
                       for (x1, y1), (x2, y2) in zip(points, points[1:])):
                    raise ValueError('Invalid GDS rectangle: edges must be axis-aligned')
                corners = set(points[:-1])
                xs = {x for x, _ in corners}
                ys = {y for _, y in corners}
                if len(corners) != 4 or len(xs) != 2 or len(ys) != 2:
                    raise ValueError('Invalid GDS rectangle: expected four distinct box corners')
                boxes.append((layer, purpose, min(xs), min(ys), max(xs), max(ys)))
            else:
                coordinates = struct.unpack('>'+'i'*(len(xy)//4), xy)
                labels.append((layer, purpose, text, *coordinates))
    return Counter(boxes), Counter(labels)


class StdcellGDS(unittest.TestCase):
    def check_geometry(self, cell):
        data = gds.encode(cell)
        user_units, metres = library_units(data)
        self.assertEqual(user_units, float(DBU_NM / 1000), 'GDS UNITS value in µm')
        self.assertEqual(metres, float(DBU_NM / 10**9), 'GDS UNITS value in metres')
        boxes, labels = geometry(data)
        self.assertEqual(boxes, Counter((r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2)
                                       for r in cell.rectangles+cell.pins))
        self.assertEqual(labels, Counter(cell.labels))

    def test_rejects_changed_or_malformed_units(self):
        cell = cells.build('INV_X1')
        self.check_geometry(cell)
        data = gds.encode(cell)
        clean_geometry = geometry(data)
        start, payload = next((pos, value) for pos, kind, _, value in records(data) if kind == 3)
        end = start + 4 + len(payload)
        prefix, units, suffix = data[:start], data[start:end], data[end:]
        structure, stamp = next((pos, value) for pos, kind, _, value in records(data) if kind == 5)
        structure_end = structure + 4 + len(stamp)
        controls = [
            ('missing', prefix + suffix, ValueError),
            ('duplicate', prefix + units + units + suffix, ValueError),
            ('after BGNSTR', prefix + data[end:structure_end] + units + data[structure_end:], ValueError),
            ('wrong datatype', prefix + units[:3] + b'\x00' + payload + suffix, ValueError),
            ('only one real8', prefix + struct.pack('>HBB', 12, 3, 5) + payload[:8] + suffix, ValueError),
            ('zero mantissa', prefix + units[:5] + bytes(7) + payload[8:] + suffix, ValueError),
        ]
        for label, offset in (('user units exponent', 4), ('metres exponent', 12)):
            changed = bytearray(units)
            changed[offset] += 1
            controls.append((label, prefix + bytes(changed) + suffix, AssertionError))
        for label, changed, error in controls:
            with self.subTest(control=label):
                self.assertEqual(geometry(changed), clean_geometry)
                with patch.object(gds, 'encode', return_value=changed):
                    with self.assertRaisesRegex(error, 'GDS UNITS'):
                        self.check_geometry(cell)

    def test_rejects_sloping_rectangle_edges(self):
        cell = cells.build('INV_X1')
        self.check_geometry(cell)
        data = gds.encode(cell)
        stream = records(data)
        next(record for record in stream if record[1] == 8)  # BOUNDARY
        xy_start = next(pos for pos, kind, _, _ in stream if kind == 16)
        for vertex, shift in ((2, 1), (4, -1)):
            with self.subTest(vertex=vertex):
                changed = bytearray(data)
                # Skip the record header and preceding pairs of 32-bit coordinates.
                offset = xy_start + 4 + (vertex - 1) * 8
                x, = struct.unpack_from('>i', data, offset)
                struct.pack_into('>i', changed, offset, x + shift)
                with patch.object(gds, 'encode', return_value=bytes(changed)):
                    with self.assertRaisesRegex(ValueError, 'GDS rectangle'):
                        self.check_geometry(cell)

    def test_defaults_and_moved_rectangle(self):
        for name in NAMES:
            with self.subTest(cell=name):
                cell = cells.build(name)
                data = gds.encode(cell)
                self.check_geometry(cell)
                r = cell.rectangles[0]
                moved = replace(cell, rectangles=(replace(r, x1=r.x1+5, x2=r.x2+5),)+cell.rectangles[1:])
                self.assertNotEqual(data, gds.encode(moved))
                self.check_geometry(moved)

    def test_ranges_and_fail_closed(self):
        rng = random.Random(175)
        # Declared W envelope: corners, every axis grid point and joint samples.
        points = {(a,b) for a in (115,250) for b in (115,250)}
        points |= {(w,200) for w in (v/2 for v in range(230,501,5))} | {(200,w) for w in (v/2 for v in range(230,501,5))}
        points |= {(rng.randrange(46,101)*2.5,rng.randrange(46,101)*2.5) for _ in range(8)}
        for name in NAMES:
            for wn, wp in sorted(points):
                with self.subTest(cell=name, Wn=wn, Wp=wp):
                    self.check_geometry(cells.build(name, Wn=wn, Wp=wp))
            for bad in ({'Wn':110}, {'Wp':255}, {'L':45}, {'pitch':195}):
                with self.assertRaises(ValueError):
                    gds.encode(cells.build(name, **bad))

    def test_write_and_reject_malformed_geometry(self):
        cell = cells.build('INV_X1')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'nested/cell.gds'
            gds.write_gds(cell, path)
            self.assertEqual(path.read_bytes(), gds.encode(cell))
        r = cell.rectangles[0]
        with self.assertRaisesRegex(ValueError, 'rectangle'):
            gds.encode(replace(cell, rectangles=(replace(r,x2=r.x1),)))
        with self.assertRaisesRegex(ValueError, 'record'):
            geometry(gds.encode(cell)[:-1])


class C6StdcellGDS(unittest.TestCase):
    check_geometry = StdcellGDS.check_geometry

    def test_c6_geometry_over_template_envelope(self):
        rng=random.Random(210)
        points={(a,b) for a in (115,250) for b in (115,250)}
        points|={(w,200) for w in (v/2 for v in range(230,501,5))}
        points|={(200,w) for w in (v/2 for v in range(230,501,5))}
        points|={(rng.randrange(46,101)*2.5,rng.randrange(46,101)*2.5) for _ in range(32)}
        for name in cells.C6_NAMES:
            for wn,wp in sorted(points-{(200,200)}):
                cell=cells.build(name,Wn=wn,Wp=wp)
                self.check_geometry(cell)
                self.assertEqual(gds.encode(cell),gds.encode(cells.build(name,Wn=wn,Wp=wp)))

    def test_c6_defaults_and_fail_closed(self):
        for name in cells.C6_NAMES:
            self.check_geometry(cells.build(name))
            self.assertEqual(gds.encode(cells.build(name)),gds.encode(cells.build(name)))
            for bad in ({'Wn':110},{'Wp':255},{'L':45},{'pitch':195}):
                with self.assertRaises(ValueError):gds.encode(cells.build(name,**bad))
            cell=cells.build(name);r=cell.rectangles[0]
            with self.assertRaisesRegex(ValueError,'rectangle'):
                gds.encode(replace(cell,rectangles=(replace(r,x2=r.x1),)))
