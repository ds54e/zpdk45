# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the physical faults in the tank masks submitted to flat LVS."""
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
TANK_SELECTED = kit_version() >= (1, 2)
if TANK_SELECTED:
    from checks.examples.tank import check as tank_check
    from examples.inductor.tank import design
    from examples.inductor.tank.generate import install
    from generators.klayout import netlist_ref
    from generators.klayout.release import Projection
    from generators.symbols.generate import generate as generate_symbols
    from tests.test_stdcell_gds import geometry, library_units, records


def intersection(a, b):
    return max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])


def positive_area(box):
    x1, y1, x2, y2 = box
    return x1 < x2 and y1 < y2


def clipped(boxes, region):
    return tuple(part for box in boxes if positive_area(part := intersection(box, region)))


def components(boxes):
    """Group rectangles joined by area or an edge of positive length."""
    pending = set(boxes)
    while pending:
        part = [min(pending)]
        pending.remove(part[0])
        for box in part:
            neighbors = []
            for other in pending:
                x1, y1, x2, y2 = intersection(box, other)
                if (x1 < x2 and y1 <= y2) or (x1 <= x2 and y1 < y2):
                    neighbors.append(other)
            part.extend(sorted(neighbors))
            pending.difference_update(neighbors)
        yield tuple(sorted(part))


def mask_delta(before, after):
    """Return removed and added area as cells on a common coordinate grid."""
    boxes = (*before, *after)
    xs = sorted({edge for x1, _, x2, _ in boxes for edge in (x1, x2)})
    ys = sorted({edge for _, y1, _, y2 in boxes for edge in (y1, y2)})
    columns = {x: i for i, x in enumerate(xs)}
    rows = {y: i for i, y in enumerate(ys)}

    def covered(rectangles):
        return {(xs[i], ys[j], xs[i + 1], ys[j + 1])
                for x1, y1, x2, y2 in rectangles
                for i in range(columns[x1], columns[x2])
                for j in range(rows[y1], rows[y2])}

    nominal, actual = covered(before), covered(after)
    return nominal - actual, actual - nominal


@dataclass(frozen=True)
class Mask:
    specimen: str
    marker: tuple
    b_pins: tuple
    inner_cuts: tuple
    underpass: tuple
    winding: tuple
    b_labels: tuple
    boxes: Counter
    labels: Counter


@unittest.skipUnless(TANK_SELECTED, 'Spiral inductor requires kit 1.2')
class TankFaultMasks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        layer_map = Projection().data['layers.json']
        cls.dbu_nm = Fraction(str(layer_map['database_unit_nm']['value']))
        cls.layers = {row['name']: row for row in layer_map['layers']}

        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=build)))
        kit = cls.work/'kit'
        generate_symbols(kit)
        installed = install(kit)
        cls.nominal = installed/'layout/TANK.gds'
        netlist = installed/'netlist/tank.spice'
        reference, _ = netlist_ref.parse(netlist.read_text(), 'TANK')
        changed = dict(design.MOM, fingers=design.MOM['fingers']//2)

        cls.captured = {}

        def capture(path, cause, _source):
            if cause in cls.captured:
                raise AssertionError(f'Duplicate refusal for {cause}')
            cls.captured[cause] = path.read_bytes()

        statuses = iter(('match', 'mismatch', 'match'))

        def compare(argv, **_kwargs):
            status = next(statuses)
            Path(argv[argv.index('--report') + 1]).write_text(status)
            return SimpleNamespace(returncode=int(status == 'mismatch'), stderr='',
                                   stdout=f'LVS: {status} (connectivity and drawn device parameters)')

        with (patch.object(tank_check.runtime, 'invoke', return_value={'version': 'test'}),
              patch.object(tank_check, 'report_counts', return_value=({}, {})),
              patch.object(tank_check.subprocess, 'run', side_effect=compare),
              patch.object(tank_check, 'refused', side_effect=capture)):
            tank_check.physical(cls.work, installed, netlist, reference, changed)

    def layer(self, name, purpose='drawing'):
        row = self.layers[name]
        return row['gds_layer'], row['purposes'][purpose]

    def read_mask(self, specimen, data):
        context = f'{specimen} [all layers]'
        try:
            stream = list(records(data))
        except ValueError as error:
            self.fail(f'{context}: {error}')
        kinds = [record[1] for record in stream]
        self.assertEqual(kinds[:6], [0, 1, 2, 3, 5, 6],
                         f'{context}: Expected one GDS library and structure')
        self.assertEqual(stream[5][2:], (6, b'TANK'), f'{context}: Expected the TANK structure')
        self.assertEqual(kinds[-2:], [7, 4], f'{context}: Expected ENDSTR and ENDLIB')
        self.assertLessEqual(set(kinds[6:-2]), {8, 12, 13, 14, 16, 17, 22, 25},
                             f'{context}: Expected a single flat rectangle and text structure')
        try:
            units = library_units(data)
            boxes, labels = geometry(data)
        except (ValueError, struct.error) as error:
            self.fail(f'{context}: {error}')
        self.assertEqual(units,
                         (float(self.dbu_nm / 1000), float(self.dbu_nm / 10**9)),
                         f'{context}: GDS UNITS must match the selected database unit')

        def on_layer(name, purpose='drawing'):
            layer = self.layer(name, purpose)
            return tuple(sorted(box[2:] for box in boxes.elements() if box[:2] == layer))

        markers = on_layer('inductor')
        self.assertEqual(len(markers), 1, f'{specimen} [inductor]: Expected one spiral marker')
        marker, = markers
        cuts = tuple(box for box in on_layer('via9') if positive_area(intersection(box, marker)))
        b_labels = tuple(label[3:] for label in labels.elements()
                         if label[:2] == self.layer('metal9', 'label') and label[2] == design.PORTS[1])
        return Mask(specimen, marker, on_layer('metal9', 'pin'), cuts,
                    on_layer('metal9'), on_layer('metal10'), b_labels, boxes, labels)

    def check_anchors(self, nominal, actual):
        specimen = actual.specimen
        self.assertEqual(actual.marker, nominal.marker, f'{specimen} [inductor]: Spiral marker changed')
        self.assertEqual(actual.b_pins, nominal.b_pins,
                         f'{specimen} [metal9]: B access pin at the marker edge changed')
        self.assertEqual(actual.b_labels, nominal.b_labels, f'{specimen} [metal9]: B access label changed')
        self.assertEqual(actual.inner_cuts, nominal.inner_cuts, f'{specimen} [via9]: Inner via9 cuts changed')

    def anchor_component(self, specimen, metal, anchors, description):
        context = f'{specimen} [metal9]'
        touched = [part for part in metal if any(clipped(part, box) for box in anchors)]
        self.assertEqual(len(touched), 1, f'{context}: Missing {description} metal9 anchor at {anchors}')
        removed, _ = mask_delta(anchors, touched[0])
        self.assertFalse(removed, f'{context}: Missing {description} metal9 coverage at {sorted(removed)}')
        return touched[0]

    def underpass_ends(self, mask):
        context = f'{mask.specimen} [metal9]'
        self.assertEqual(len(mask.b_pins), 1, f'{context}: Expected one B access pin')
        pin, = mask.b_pins
        mx1, my1, _, my2 = mask.marker
        self.assertTrue(pin[0] < mx1 < pin[2] and my1 <= pin[1] < pin[3] <= my2,
                        f'{context}: B access pin {pin} must cross the left spiral marker edge')
        self.assertEqual(len(mask.b_labels), 1, f'{context}: Expected one B label')
        self.assertTrue(mask.inner_cuts, f'{mask.specimen} [via9]: Missing inner via9 cuts')
        removed, _ = mask_delta(mask.inner_cuts, mask.winding)
        self.assertFalse(removed,
                         f'{mask.specimen} [metal10]: Missing metal10 over inner via9 cuts at {sorted(removed)}')
        metal = tuple(components(mask.underpass))
        # Trace a one-DBU strip through the pin center across the reference plane.
        pin_center_y = (pin[1] + pin[3])//2
        access = (pin[0], pin_center_y, pin[2], pin_center_y + 1)
        outer = self.anchor_component(mask.specimen, metal, (access,), 'B access')
        inner = self.anchor_component(mask.specimen, metal, mask.inner_cuts, 'inner via9 landing')
        (x, y), = mask.b_labels
        self.assertTrue(any(x1 <= x <= x2 and y1 <= y <= y2 for x1, y1, x2, y2 in outer),
                        f'{context}: B label {(x, y)} is disconnected from the B access')
        return outer, inner

    def check_open(self, nominal, actual):
        self.check_anchors(nominal, actual)
        self.assertEqual(mask_delta(nominal.winding, actual.winding), (set(), set()),
                         f'{actual.specimen} [metal10]: Open underpass changed the metal10 winding')
        outer, inner = self.underpass_ends(nominal)
        self.assertEqual(outer, inner, f'{nominal.specimen} [metal9]: Tank has an open metal9 underpass')
        outer, inner = self.underpass_ends(actual)
        self.assertNotEqual(outer, inner,
                            f'{actual.specimen} [metal9]: Metal9 underpass is still connected from B {actual.b_pins} '
                            f'to via9 {actual.inner_cuts} in component {outer}')

    def facing_runs(self, nominal):
        context = f'{nominal.specimen} [metal10]'
        # Inspect the middle half of the marker, clear of the end bends.
        x1, y1, x2, y2 = nominal.marker
        inset = (x2 - x1)//4
        left, right = x1 + inset, x2 - inset
        band = clipped(nominal.winding, (left, y1, right, y2))
        runs = sorted(components(band), key=lambda part: min(box[1] for box in part))
        self.assertGreaterEqual(len(runs), 2, f'{context}: Expected two facing nominal runs')
        faces = []
        for part in runs[:2]:
            bounds = (left, min(box[1] for box in part), right, max(box[3] for box in part))
            self.assertEqual(mask_delta((bounds,), part), (set(), set()),
                             f'{context}: Run {bounds} must be straight across the middle band')
            faces.append(bounds)
        low, high = faces
        gap = (left, low[3], right, high[1])
        self.assertTrue(positive_area(gap) and not clipped(band, gap),
                        f'{context}: Expected an empty gap between runs {low} and {high}')
        return low, high, gap

    def check_bridge(self, nominal, actual):
        self.check_anchors(nominal, actual)
        self.assertEqual(mask_delta(nominal.underpass, actual.underpass), (set(), set()),
                         f'{actual.specimen} [metal9]: Bridged turn changed the metal9 underpass')
        removed, added = mask_delta(nominal.winding, actual.winding)
        self.assertFalse(removed,
                         f'{actual.specimen} [metal10]: Bridged turn removed nominal metal10 at {sorted(removed)}')
        low, high, gap = self.facing_runs(nominal)
        contacts = [(part, any(box[1] == gap[1] for box in part),
                     any(box[3] == gap[3] for box in part))
                    for part in components(clipped(added, gap))]
        self.assertTrue(any(touches_low and touches_high for _, touches_low, touches_high in contacts),
                        f'{actual.specimen} [metal10]: Missing metal10 turn-to-turn connection '
                        f'between {low} and {high} '
                        f'across gap {gap}. Added components and low/high contacts: {contacts}')

    def read_edit(self, name, data):
        specimen = self.work/(name + '.gds')
        specimen.write_bytes(data)
        return specimen.read_bytes()

    def rewrite_boundaries(self, data, specimen, layer, originals, replacements):
        """Replace all selected drawing records in one serialized GDS edit."""
        drawing = self.layer(layer)
        expected = {(*drawing, *box) for box in originals}
        matches, found = [], set()
        for pos, kind, _, value in records(data):
            if kind in (8, 12):
                start = pos
                boundary = kind == 8
            elif kind == 13:
                number, = struct.unpack('>h', value)
            elif kind == 14:
                purpose, = struct.unpack('>h', value)
            elif kind == 16:
                xy = pos
            elif kind == 17 and boundary and (number, purpose) == drawing:
                end = pos + 4
                boxes, _ = geometry(data[start:end])
                box, = boxes
                if box in expected:
                    matches.append((start, xy, end))
                    found.add(box)
        context = f'{specimen} [{layer}]'
        self.assertTrue(expected, f'{context}: No source rectangles selected for the edit')
        self.assertEqual(found, expected, f'{context}: Missing source rectangles for the edit')

        start, xy, end = matches[0]
        edited = [data[:start]]
        for x1, y1, x2, y2 in replacements:
            coords = struct.pack('>10i', x1, y1, x1, y2, x2, y2, x2, y1, x1, y1)
            edited.append(data[start:xy + 4] + coords + data[xy + 4 + len(coords):end])
        for (_, _, end), (following, _, _) in zip(matches, matches[1:]):
            edited.append(data[end:following])
        edited.append(data[matches[-1][2]:])
        return b''.join(edited)

    def bridge_records(self, nominal, actual):
        _, _, gap = self.facing_runs(nominal)
        # The gap is empty in the nominal mask. Include every source record
        # that contributes to the connected footprint in that gap.
        parts = tuple(components(clipped(actual.winding, gap)))
        self.assertEqual(len(parts), 1,
                         f'{actual.specimen} [metal10]: Expected one added component in gap {gap}, got {parts}')
        footprint, = parts
        source = tuple(box for box in actual.winding if clipped(footprint, box))
        return gap, footprint, source

    def split_rectangles(self, data, specimen, layer, boxes, axis):
        halves = []
        for x1, y1, x2, y2 in boxes:
            if axis == 'x':
                mid = (x1 + x2)//2
                halves.extend(((mid, y1, x2, y2), (x1, y1, mid, y2)))
            else:
                mid = (y1 + y2)//2
                halves.extend(((x1, mid, x2, y2), (x1, y1, x2, mid)))
        self.assertTrue(all(positive_area(box) for box in halves),
                        f'{specimen} [{layer}]: Empty rectangle from the shared-edge split of {boxes}')
        return self.rewrite_boundaries(data, specimen, layer, boxes, halves)

    def split_bridge(self, nominal, data):
        actual = self.read_mask('captured bridge', data)
        _, _, bridge = self.bridge_records(nominal, actual)
        underpass = tuple(box for box in actual.underpass if clipped(actual.inner_cuts, box))
        data = self.split_rectangles(data, actual.specimen, 'metal10', bridge, 'y')
        data = self.split_rectangles(data, actual.specimen, 'metal9', underpass, 'x')
        return self.read_edit('bridge-split', data)

    def test_saved_fault_layouts(self):
        self.assertEqual(tuple(self.captured), ('IND_UNDERPASS', 'IND_WINDING'))
        nominal = self.read_mask('nominal', self.nominal.read_bytes())
        self.check_open(nominal, self.read_mask('captured open', self.captured['IND_UNDERPASS']))
        self.check_bridge(nominal, self.read_mask('captured bridge', self.captured['IND_WINDING']))

    def test_open_controls(self):
        nominal_data = self.nominal.read_bytes()
        nominal = self.read_mask('nominal', nominal_data)
        saved = self.captured['IND_UNDERPASS']
        opened = self.read_mask('captured open', saved)
        outer = [box for box in opened.underpass if box[2] > nominal.marker[0]
                 and clipped(nominal.b_pins, box)]
        inner = [box for box in opened.underpass if clipped(nominal.inner_cuts, box)]
        self.assertEqual(len(outer), 1, f'{opened.specimen} [metal9]: Expected one B access piece')
        self.assertEqual(len(inner), 1, f'{opened.specimen} [metal9]: Expected one inner via9 landing piece')
        outer, = outer
        inner, = inner
        x1, y1, _, _ = outer
        dogleg = (x1, y1, 6600, 27800)
        contact = intersection(dogleg, inner)
        self.assertEqual((contact[2] - contact[0], contact[3] - contact[1]), (200, 3000),
                         'connected-dogleg [metal9]: Expected a 200 × 3000 DBU overlap')
        connected = self.rewrite_boundaries(saved, opened.specimen, 'metal9', (outer,), (dogleg,))
        connected = self.read_mask('connected-dogleg', self.read_edit('connected-dogleg', connected))
        self.assertEqual(connected.labels, nominal.labels, 'connected-dogleg [all layers]: Labels changed')
        self.assertEqual((len(nominal.boxes - connected.boxes), len(connected.boxes - nominal.boxes)), (1, 2),
                         'connected-dogleg [metal9]: Expected one removed and two added records')
        with self.assertRaisesRegex(AssertionError,
                                    r'connected-dogleg \[metal9\]: Metal9 underpass is still connected'):
            self.check_open(nominal, connected)

        missing = self.rewrite_boundaries(saved, opened.specimen, 'metal9', (inner,), ())
        missing = self.read_mask('missing-inner-metal', self.read_edit('missing-inner-metal', missing))
        with self.assertRaisesRegex(AssertionError,
                                    r'missing-inner-metal \[metal9\]: Missing inner via9 landing metal9 anchor'):
            self.check_open(nominal, missing)
        self.check_open(nominal, opened)

    def check_bridge_controls(self, nominal, saved, specimen):
        actual = self.read_mask(specimen, saved)
        gap, footprint, bridge = self.bridge_records(nominal, actual)
        x1 = min(box[0] for box in footprint)
        x2 = max(box[2] for box in footprint)
        bottom, top = gap[1], gap[3]
        inset, shift = (top - bottom)//4, (top - bottom)//2

        layer = self.layer('metal10')
        untouched = actual.boxes.copy()
        for box in bridge:
            del untouched[(*layer, *box)]

        for name, bounds, touches_low, touches_high in (
            ('isolated-island', (x1, bottom + inset, x2, top - inset), False, False),
            ('one-sided-stub', (x1, bottom, x2, bottom + shift), True, False),
            ('shifted-bridge', (x1, bottom + shift, x2, top + shift), False, True),
        ):
            if specimen != 'captured bridge':
                name += f'-from-{specimen}'
            with self.subTest(specimen=name):
                edited = self.rewrite_boundaries(saved, specimen, 'metal10', bridge, (bounds,))
                mask = self.read_mask(name, self.read_edit(name, edited))
                self.assertEqual(mask.labels, nominal.labels, f'{name} [all layers]: Labels changed')
                expected = untouched.copy()
                expected.update([(*layer, *bounds)])
                self.assertEqual(mask.boxes, expected, f'{name} [metal10]: Expected only the bridge edit')
                diagnosis = (rf'{name} \[metal10\]: Missing metal10 turn-to-turn connection .*'
                             rf'{touches_low}, {touches_high}\)\]$')
                with self.assertRaisesRegex(AssertionError, diagnosis):
                    self.check_bridge(nominal, mask)
        self.check_bridge(nominal, actual)

    def test_bridge_controls(self):
        nominal = self.read_mask('nominal', self.nominal.read_bytes())
        self.check_bridge_controls(nominal, self.captured['IND_WINDING'], 'captured bridge')

    def test_bridge_controls_accept_split_capture(self):
        nominal = self.read_mask('nominal', self.nominal.read_bytes())
        saved = self.split_bridge(nominal, self.captured['IND_WINDING'])
        self.check_bridge_controls(nominal, saved, 'bridge-split')

    def test_faults_survive_shared_edge_splits(self):
        nominal_data = self.nominal.read_bytes()
        nominal = self.read_mask('nominal', nominal_data)
        low, _, _ = self.facing_runs(nominal)
        saved = self.captured['IND_UNDERPASS']
        opened = self.read_mask('captured open', saved)
        winding = tuple(box for box in opened.winding if clipped((box,), low))
        pieces = tuple(box for box in opened.underpass if clipped((box,), opened.marker))
        underpass = tuple(box for box in nominal.underpass if clipped(nominal.inner_cuts, box))
        open_split = self.split_rectangles(saved, opened.specimen, 'metal9', pieces, 'x')
        open_split = self.split_rectangles(open_split, opened.specimen, 'metal10', winding, 'x')
        nominal_split = self.split_rectangles(nominal_data, nominal.specimen, 'metal9', underpass, 'x')
        nominal_split = self.read_mask('nominal-split', self.read_edit('nominal-split', nominal_split))
        self.check_open(nominal_split, self.read_mask('open-split', self.read_edit('open-split', open_split)))
        bridge_split = self.split_bridge(nominal, self.captured['IND_WINDING'])
        self.check_bridge(nominal, self.read_mask('bridge-split', bridge_split))
