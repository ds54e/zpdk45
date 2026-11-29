# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that GDS import hides an unclosed oxide boundary in the nominal IO coupon."""
import gzip
from pathlib import Path
from struct import iter_unpack, pack, unpack_from
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.release import kit_version


COUPON = 'nominal-io'
REFUSAL = 'PRJ.THKOX.7'


def write_nominal(layout, doc):
    from checks.drc.thkox import exact_array
    from tests.test_thkox_drc import nominal

    shapes, marker = nominal()
    clean = [(COUPON, shapes, set())]
    exact_array(clean, layout, doc)
    return clean, marker


def oxide_purpose(doc):
    oxide = next(layer for layer in doc['layers.json']['layers'] if layer['name'] == 'thkox')
    return oxide['gds_layer'], oxide['purposes']['drawing']


def boundary_xy(stream, purpose):
    """Locate the single XY record of the oxide BOUNDARY in the coupon cell."""
    records = []
    offset = 0
    while offset < len(stream):
        size, kind, dtype = unpack_from('>HBB', stream, offset)
        end = offset + size
        assert size >= 4 and size % 2 == 0 and end <= len(stream)
        records.append((offset, end, kind, dtype))
        offset = end
    assert stream[records[-1][0]:] == pack('>HBB', 4, 0x04, 0)  # ENDLIB
    cell_start, = [i for i, (start, end, kind, dtype) in enumerate(records)
                   if (kind, dtype) == (0x06, 6)
                   and stream[start+4:end].rstrip(b'\0') == COUPON.encode('ascii')]
    cell_end = next(i for i in range(cell_start+1, len(records)) if records[i][2] == 0x07)
    start, end, _, _ = records[cell_end]
    assert stream[start:end] == pack('>HBB', 4, 0x07, 0)  # ENDSTR

    # The exact coupon writer emits BOUNDARY, LAYER, DATATYPE, XY, ENDEL.
    layer_records = [pack('>H', value) for value in purpose]
    matches = []
    for i in range(cell_start+1, cell_end-4):
        element = records[i:i+5]
        if [record[2:] for record in element] != [(0x08, 0), (0x0d, 2), (0x0e, 2), (0x10, 3), (0x11, 0)]:
            continue
        if [stream[start+4:end] for start, end, _, _ in element[1:3]] != layer_records:
            continue
        start, end, _, _ = element[-1]
        assert stream[start:end] == pack('>HBB', 4, 0x11, 0)  # ENDEL
        matches.append(element[3][:2])
    (start, end), = matches
    return start, end, tuple(iter_unpack('>ii', stream[start+4:end]))


def boundary_edits(stream, purpose):
    start, end, points = boundary_xy(stream, purpose)
    assert points[0] == points[-1]
    x, y = points[-1]
    # The rectangle's last edge runs left toward the first point.
    assert points[-2][1] == y and x + 10 < points[-2][0]
    return {
        'shortened': stream[:start] + pack('>H', end-start-8) + stream[start+2:end-8] + stream[end:],
        'moved': stream[:end-8] + pack('>ii', x+10, y) + stream[end:],
    }


def check_boundary_closure(out, doc):
    """Exercise the public DRC command on both encodings of the original bytes."""
    from checks.drc.runtime import items
    from checks.drc.thkox import public_exact

    original = out/'io-boundary.gds'
    clean, _ = write_nominal(original, doc)
    stream = original.read_bytes()
    edits = boundary_edits(stream, oxide_purpose(doc))
    refused = [(name, shapes, {REFUSAL}) for name, shapes, _ in clean]
    runs = 0
    for compressed in (False, True):
        layout = original.with_suffix('.gds.gz') if compressed else original
        for label, payload in [('clean', stream), *edits.items(), ('restored', stream)]:
            layout.write_bytes(gzip.compress(payload) if compressed else payload)
            report = out/f'{layout.name}-{label}.lyrdb'
            public_exact(refused if label in edits else clean, layout, report)
            for row in items(report):
                assert [v for v in row['values'] if v.startswith('text:')] == [
                    "text: 'unverifiable input stream'"], (label, row)
            runs += 1
    return runs


def drawing_regions(path, doc):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    regions = {}
    for layer in doc['layers.json']['layers']:
        index = layout.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
        if index is not None:
            regions[layer['name']] = db.Region(top.begin_shapes_rec(index)).flatten().merged()
    return regions


@unittest.skipUnless(kit_version() >= (1, 2), 'requires thick-oxide layout')
class ThickOxideBoundaryClosure(unittest.TestCase):
    def test_unclosed_boundary_imports_identical_masks(self):
        from checks.drc.runtime import identities
        from generators.klayout.generate import load_tech

        identities()
        doc = load_tech()
        purpose = oxide_purpose(doc)
        build = Path(__file__).resolve().parents[1]/'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='thkox-boundary-', dir=build) as scratch:
            layout = Path(scratch)/'nominal.gds'
            _, marker = write_nominal(layout, doc)
            original = layout.read_bytes()
            start, end, points = boundary_xy(original, purpose)
            # The GDS writer orders the nominal rectangle clockwise.
            self.assertEqual(points, (marker[0], *reversed(marker[1:]), marker[0]))
            masks = drawing_regions(layout, doc)
            self.assertEqual(masks['thkox'].area(), 816_000)

            edits = boundary_edits(original, purpose)
            self.assertEqual(edits.keys(), {'shortened', 'moved'})
            for label, edited in edits.items():
                with self.subTest(edit=label):
                    layout.write_bytes(edited)
                    changed = layout.read_bytes()
                    new_start, new_end, new_points = boundary_xy(changed, purpose)
                    self.assertNotEqual(new_points[0], new_points[-1])
                    self.assertEqual(new_start, start)
                    self.assertEqual(changed[:start], original[:start])
                    self.assertEqual(changed[new_end:], original[end:])
                    if label == 'shortened':
                        self.assertEqual(len(changed), len(original)-8)
                        self.assertEqual(new_end, end-8)
                        self.assertEqual(new_points, points[:-1])
                    else:
                        self.assertEqual(len(changed), len(original))
                        self.assertEqual(new_end, end)
                        x, y = points[-1]
                        self.assertEqual(new_points, (*points[:-1], (x+10, y)))

                    imported = drawing_regions(layout, doc)
                    self.assertEqual(imported.keys(), masks.keys())
                    for layer, region in masks.items():
                        self.assertTrue((region ^ imported[layer]).is_empty(), layer)

            layout.write_bytes(original)
            restored = layout.read_bytes()
            self.assertEqual(restored, original)
            _, _, restored_points = boundary_xy(restored, purpose)
            self.assertEqual(restored_points[0], restored_points[-1])
