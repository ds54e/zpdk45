# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Banked ring placement tests plus the explicitly invoked native die check."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.common import BUILD
from checks.io.segmented_fixture import plan
from checks.top.banked_ring_check import TOP, build, fixture, run
from generators.io import active, segmented
from generators.io.frame import Frame
from generators.top.banked_assemble import assemble, ring


def load_tests(loader, tests, pattern):
    # The pure Python suite discovers the placement tests. An explicit run
    # of this module also exercises the check's real pinned EDA tools.
    if pattern is not None:
        return loader.loadTestsFromTestCase(RingPlacement)
    return tests


def passive_ring(pitch):
    die, expected = plan(pitch)
    pads, slots = [], {}
    for cell in expected:
        side = cell.side.lower()
        slot = slots.get(side, -1)
        pads.append(dict(instance=cell.name, cell=cell.master, side=side, slot=slot))
        slots[side] = slot + cell.width//pitch
    return die, pads, expected


class RingPlacement(unittest.TestCase):
    def setUp(self):
        self.pitch = Frame().pitch
        self.die, self.pads, self.expected = passive_ring(self.pitch)

    def test_clockwise_rotation_and_full_coverage(self):
        compiled = list(ring(self.die, list(reversed(self.pads)), self.pitch))
        for (placement, _, _, _), slot in zip(compiled, self.expected, strict=True):
            self.assertEqual(placement.instance, slot.name)
            self.assertEqual(placement.orientation, f'R{90*slot.turn}')
            self.assertEqual(placement.origin, slot.point(0, 0, self.pitch))

    def test_gap_and_overlap_are_refused(self):
        missing = [pad for pad in self.pads if pad['instance'] != 'n1']
        with self.assertRaisesRegex(ValueError, 'gap or overlap'):
            list(ring(self.die, missing, self.pitch))
        duplicate = dict(self.pads[0], instance='duplicate')
        with self.assertRaisesRegex(ValueError, 'duplicate perimeter position'):
            list(ring(self.die, [*self.pads, duplicate], self.pitch))

    def test_corner_banks_and_clockwise_wrap_are_checked(self):
        invalid = deepcopy(self.pads)
        invalid[0]['cell'] = 'IO_CORNER_IO'
        with self.assertRaisesRegex(ValueError, 'Bank continuity violation between nw and core_supply'):
            list(ring(self.die, invalid, self.pitch))
        invalid = deepcopy(self.pads)
        for pad in invalid:
            if pad['instance'] == 'break_w':
                pad['cell'] = 'IO_FILL_1_IO'
            if pad['instance'] == 'w1':
                pad['cell'] = 'IO_FILL_5_IO'
        with self.assertRaisesRegex(ValueError, 'Bank continuity violation between w1 and nw'):
            list(ring(self.die, invalid, self.pitch))

    def test_two_breakers_are_required(self):
        invalid = deepcopy(self.pads)
        for pad in invalid:
            if pad['cell'] in ('IO_BREAK_CORE_IO', 'IO_BREAK_IO_CORE'):
                pad['cell'] = 'IO_FILL_1_CORE'
            else:
                pad['cell'] = pad['cell'].replace('_IO', '_CORE')
            if pad['cell'] in ('IO_VDDIO', 'IO_VSSIO', 'IO_ANA_CORE'):
                pad['cell'] = 'IO_AUX_CORE'
        with self.assertRaisesRegex(ValueError, 'requires one breaker in each direction'):
            list(ring(self.die, invalid, self.pitch))

    def test_both_banks_require_supply_and_return_pad_masters(self):
        for missing, replacement in (('IO_VDDC', 'IO_VSSC'), ('IO_VSSC', 'IO_VDDC'),
                                     ('IO_VDDIO', 'IO_VSSIO'), ('IO_VSSIO', 'IO_VDDIO')):
            with self.subTest(missing=missing):
                invalid = deepcopy(self.pads)
                pad = next(pad for pad in invalid if pad['cell'] == missing)
                pad['cell'] = replacement
                with self.assertRaisesRegex(ValueError, f'Missing required supply pad masters: {missing}$'):
                    list(ring(self.die, invalid, self.pitch))

    def test_list_valued_side_is_refused(self):
        self.pads[0]['side'] = ['north']
        with self.assertRaisesRegex(ValueError, 'invalid perimeter position'):
            list(ring(self.die, self.pads, self.pitch))


def inline_toml(value):
    if isinstance(value, dict):
        return '{' + ', '.join(f'{json.dumps(k)} = {inline_toml(v)}' for k, v in value.items()) + '}'
    if isinstance(value, list):
        return '[' + ', '.join(map(inline_toml, value)) + ']'
    return json.dumps(value)


class NativeBankedDie(unittest.TestCase):
    def test_malformed_routes_are_refused(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=BUILD, prefix='banked-inputs-') as directory:
            work = Path(directory)
            pdk, description = fixture(work)
            for label, diagnostic in (('null-points', 'path points must be an array'),
                                      ('nested-layers', 'invalid horizontal and vertical metals')):
                with self.subTest(label=label):
                    invalid = deepcopy(description)
                    route = invalid['nets'][0]
                    if label == 'null-points':
                        route['paths'][0]['points'] = None
                    else:
                        route['layers'][0] = ['metal5']
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        build(work, pdk, invalid, label)
                    self.assertFalse((work/label).exists())

    def test_native_tools_and_assembly_outputs(self):
        BUILD.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=BUILD, prefix='banked-test-') as directory:
            work = Path(directory)
            evidence = run(work)
            self.assertEqual(evidence['drc_violations'], 0)
            self.assertTrue(evidence['lvs_match'])
            self.assertEqual(evidence['die_um'], [420.0, 480.0])
            self.assertEqual(evidence['perimeter_cells'], 22)
            self.assertEqual(evidence['pads'], 8)
            self.assertEqual(evidence['shifters'], 2)
            self.assertEqual(evidence['devices'], 32)
            self.assertEqual(evidence['nets'], 18)
            self.assertEqual(evidence['rail_seams'], 44)
            self.assertEqual(evidence['controls'], {
                'missing_breaker': 'assembler refusal',
                'unshifted': 'assembler refusal',
                'crossed_pad_landing': 'assembler refusal',
                'short': 'Netgen mismatch',
                'spacing': {'METAL6.2': 1},
                'open': 'Netgen mismatch',
            })

            description = json.loads((work/'chip.json').read_text())
            toml = work/'repeat.toml'
            toml.write_text(''.join(f'{k} = {inline_toml(v)}\n' for k, v in description.items()))
            self.assertEqual(assemble(toml, work/'repeat', work/'kit'), TOP)
            manifest = json.loads((work/'chip/placement.json').read_text())
            for filename in ('top.gds', 'top.cdl', 'placement.json'):
                self.assertEqual((work/'chip'/filename).read_bytes(), (work/'repeat'/filename).read_bytes())
            for kind, digest in manifest['sha256'].items():
                self.assertEqual(digest, sha256((work/'chip'/f'top.{kind}').read_bytes()).hexdigest())
            self.assertEqual(set(manifest['masters']), {p['cell'] for p in manifest['placements']})
            passive = segmented.catalog()
            for cell, master in manifest['masters'].items():
                for kind, digest in master.items():
                    if cell == 'INV_X1':
                        source = work/f'inv.{kind}'
                    else:
                        library = segmented.LIBRARY if cell in passive else active.LIBRARY
                        source = work/'kit/libs.ref'/library/kind/f'{cell}.{kind}'
                    self.assertEqual(digest, sha256(source.read_bytes()).hexdigest())

            for label, a, b, required in (
                ('joined-supplies', 'VDDC', 'up.VDDIO', 'VDDIO'),
                ('joined-returns', 'VSSC', 'up.VSSIO', 'VSSIO'),
            ):
                with self.subTest(label=label):
                    invalid = deepcopy(description)
                    wire = next(net for net in invalid['nets'] if net['name'] == a)
                    source = next(net for net in invalid['nets'] if net['name'] == required)
                    source['pins'].remove(b)
                    wire['pins'].append(b)
                    with self.assertRaisesRegex(ValueError, f'must bind to {required}'):
                        build(work, work/'kit', invalid, label)
                    self.assertFalse((work/label).exists())
