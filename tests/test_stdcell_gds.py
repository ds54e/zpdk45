# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Stdlib writer: independent record decoding and geometry checks."""
from collections import Counter
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import random
import struct
import tempfile
import unittest

from generators.digital.stdcells import generate as cells
from generators.digital.stdcells import gds

ROOT = Path(__file__).resolve().parents[1]
NAMES = cells.NAMES+cells.C1_NAMES+cells.C2_NAMES+cells.C3_NAMES+cells.C4_NAMES+cells.C5_NAMES


def geometry(data):
    """Read the restricted BOUNDARY/TEXT subset independently of the writer."""
    pos = 0
    boxes, labels = [], []
    while pos < len(data):
        if len(data)-pos < 4:
            raise ValueError('Truncated GDS record')
        size, kind, datatype = struct.unpack_from('>HBB', data, pos)
        if size < 4 or size % 2 or pos+size > len(data):
            raise ValueError('Invalid GDS record')
        value = data[pos+4:pos+size]
        pos += size
        if kind in (8, 12):
            element = kind
        elif kind == 13:
            layer, = struct.unpack('>h', value)
        elif kind in (14, 22):
            purpose, = struct.unpack('>h', value)
        elif kind == 16:
            xy = struct.unpack('>'+'i'*(len(value)//4), value)
        elif kind == 25:
            text = value.rstrip(b'\0').decode('ascii')
        elif kind == 17:
            if element == 8:
                assert len(xy) == 10 and xy[:2] == xy[-2:]
                boxes.append((layer, purpose, xy[0], xy[1], xy[4], xy[5]))
            else:
                labels.append((layer, purpose, text, *xy))
    return Counter(boxes), Counter(labels)


class StdcellGDS(unittest.TestCase):
    def check_geometry(self, cell):
        boxes, labels = geometry(gds.encode(cell))
        self.assertEqual(boxes, Counter((r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2)
                                       for r in cell.rectangles+cell.pins))
        self.assertEqual(labels, Counter(cell.labels))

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
