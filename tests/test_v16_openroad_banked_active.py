# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check native active-bank placement and exercise four faults in the real tools."""
from copy import copy
from dataclasses import replace
import unittest
from types import SimpleNamespace

from checks.io.openroad import banked_active_ring as ring
from checks.io.openroad.geometry import DEF_ROTATIONS
from checks.io.segmented_fixture import seams


def rotated_perimeter(source, turns, *, entry, exit_pad, middle):
    import klayout.db as db

    # Move the IO-to-CORE transition one slot before the southwest corner so
    # that an active IO pad can abut it directly, as at the other transition.
    changes = {
        'e2': dict(master=entry),
        'e3': dict(master=middle),
        's1': dict(master=exit_pad),
        's2': dict(master='IO_BREAK_IO_CORE', outgoing=ring.CORE),
        'sw': dict(master='IO_CORNER_CORE', incoming=ring.CORE, outgoing=ring.CORE),
        'break_w': dict(master='IO_FILL_1_CORE', incoming=ring.CORE),
    }
    rotation = db.Trans(turns, False, 0, 0)
    die = db.Box(0, 0, *source.die).transformed(rotation)
    pose = db.Trans(-die.left, -die.bottom) * rotation
    sides = ('NORTH', 'WEST', 'SOUTH', 'EAST')
    corners = ('nw', 'sw', 'se', 'ne')

    rotated = copy(source)
    rotated.die = die.width(), die.height()
    rotated.slots = []
    rotated.shifters = {}
    for slot in source.slots:
        box = db.Box(*slot.box((0, 0, slot.width, source.pitch), source.pitch)).transformed(pose)
        turn = (slot.turn + turns) % len(DEF_ROTATIONS)
        name = corners[turn] if slot.corner else slot.name
        rotated.slots.append(replace(slot, name=name, side=sides[turn], turn=turn, x=box.left, y=box.bottom,
                                     **changes.get(slot.name, {})))
    return rotated


class AbutmentReportTests(unittest.TestCase):
    def test_report_requires_separate_same_use_nets(self):
        slots = (
            SimpleNamespace(name='core', incoming=ring.CORE, outgoing=ring.CORE),
            SimpleNamespace(name='io', incoming=ring.IO, outgoing=ring.IO),
        )
        grounds = 'IO_PAD_NET GROUND core/VSSC\nIO_PAD_NET GROUND io/VSSIO\n'
        powers = 'IO_PAD_NET POWER core/VDDC\nIO_PAD_NET POWER io/VDDIO\n'
        self.assertEqual(ring.check_abutment(grounds + powers, slots)['VDDIO'],
                         {'use': 'POWER', 'terminals': ['io/VDDIO']})
        short = 'IO_PAD_NET POWER core/VDDC io/VDDIO\n'
        with self.assertRaisesRegex(AssertionError, 'IO_PAD_NET abutment'):
            ring.check_abutment(grounds + short, slots)


class NativeRingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ring = ring.new_ring()
        cls.ring.versions()
        cls.clean = cls.ring.place(cls.ring.work/'positive')

    def test_native_ring_def_and_drc(self):
        rails = ring.check_abutment(self.clean.log, self.ring.slots)
        self.assertEqual(set(rails), {'VDDC', 'VSSC', 'VDDIO', 'VSSIO'})
        for pad in ('e2', 's1', 's2'):
            for net in ('VDDIO', 'VSSIO'):
                self.assertIn(f'{pad}/{net}', rails[net]['terminals'])
        self.ring.check_outlines(self.clean)
        self.assertEqual(self.ring.check_pins(self.clean), (44, 12))
        gds = self.ring.stream(self.clean)
        self.assertEqual(self.ring.check_drc(gds)['non_density'], 0)

    def test_native_active_pad_rotations_at_breakers(self):
        masters = tuple(ring.PAD_MASTERS.values())
        orientations = (('E', 'S'), ('N', 'E'), ('W', 'N'), ('S', 'W'))
        for turns, (entry_orient, exit_orient) in enumerate(orientations):
            for index, entry in enumerate(masters):
                exit_pad = masters[(index + 1) % len(masters)]
                middle = masters[(index + 2) % len(masters)]
                with self.subTest(entry=entry, entry_orient=entry_orient, exit_pad=exit_pad, exit_orient=exit_orient):
                    rotated = rotated_perimeter(self.ring, turns, entry=entry, exit_pad=exit_pad, middle=middle)
                    neighbors = {(first.master, second.master) for first, second in seams(rotated.slots)}
                    self.assertIn(('IO_BREAK_CORE_IO', entry), neighbors)
                    self.assertIn((exit_pad, 'IO_BREAK_IO_CORE'), neighbors)
                    native = rotated.place(rotated.work/f'rotation-{entry_orient}-{entry}')
                    self.assertEqual(native.placements['e2'].orient, entry_orient)
                    self.assertEqual(native.placements['s1'].orient, exit_orient)
                    ring.check_abutment(native.log, rotated.slots)
                    self.assertEqual(rotated.check_pins(native), (44, 8))

    def test_shifted_active_pad_rail(self):
        self.assertEqual(ring.shifted_rail(self.ring, self.clean),
                         'IO_PAD_NET abutment differs from four planned rails')
        clean_nets = ring.reported_nets(self.clean.log)
        broken_log = (self.ring.work/'shifted-rail'/'read-back.log').read_text()
        broken_nets = ring.reported_nets(broken_log)
        io_power, = (net for net in clean_nets if 's1/VDDIO' in net)
        del clean_nets[io_power]
        self.assertLessEqual(clean_nets, broken_nets)
        split = list((broken_nets - clean_nets).elements())
        self.assertEqual([net[0] for net in split], ['POWER', 'POWER'])
        self.assertCountEqual([term for net in split for term in net[1:]],
                              [term for term in io_power[1:] if term != 's1/VDDIO'])

    def test_swapped_breaker_polarity(self):
        self.assertEqual(ring.swapped_breaker(self.ring),
                         'IO_PAD_NET abutment differs from four planned rails')

    def test_active_pad_in_core_bank(self):
        self.assertEqual(ring.wrong_bank(self.ring), 'IO_PAD_NET abutment differs from four planned rails')

    def test_overlapping_up_shifter(self):
        self.assertEqual(ring.overlapping_shifter(self.ring), 'lift overlaps lower')


def load_tests(loader, tests, pattern):
    # Repository discovery is tool-free. Explicit module invocation runs the
    # native checks and requires the built kit and pinned tool environment.
    if pattern is not None:
        return loader.loadTestsFromTestCase(AbutmentReportTests)
    return tests
