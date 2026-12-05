# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Test compact placement bindings and run planted faults with the pinned tools."""

import json
from pathlib import Path
import tempfile
import unittest

from checks.mixed import comparator_compact_pex_check as check
from examples.analog import comparator_pex as pex
from examples.analog.layout import comparator_compact as compact
from examples.analog.sim import benches, netlist
from generators.pcells.tapvia import Inputs
from generators.pex.layout_ports import parse_placements, parse_schematic


class CompactPlacement(unittest.TestCase):
    def test_placements_bind_all_devices_to_two_shared_taps(self):
        design = netlist.load('comparator')
        source = netlist.render(design)
        schematic = parse_schematic(source)
        physical = compact.build()
        self.assertEqual(compact.build(), physical)
        bindings = parse_placements(json.dumps(physical.placements), schematic, Inputs())
        self.assertEqual(set(bindings), {'X' + device['name'] for device in design['devices']})
        nmos = [bindings['X' + d['name']] for d in design['devices'] if d['device'] == 'nfet_core']
        pmos = [bindings['X' + d['name']] for d in design['devices'] if d['device'] == 'pfet_core']
        self.assertEqual(len({binding.tap for binding in nmos}), 1)
        self.assertEqual(len({binding.tap for binding in pmos}), 1)
        self.assertNotEqual(nmos[0].tap, pmos[0].tap)
        for n, p in (('MINP', 'MLOAD1'), ('MINN', 'MLOAD2'), ('MN1', 'MP1'), ('MN2', 'MP2')):
            xn, yn = bindings['X' + n].mos.origin
            xp, yp = bindings['X' + p].mos.origin
            self.assertEqual(xn, xp)
            self.assertLess(yn, yp)
        self.assertEqual([item[2] for item in physical.layout.pins], list(pex.PINS))
        self.assertEqual([item[2] for item in physical.layout.labels], design['nets'])

    def test_capacitance_limits_and_corner_order(self):
        extractions = {
            corner: dict(wire_C_sum_F=cap * 1e-15, net_capacitance_F={'AMP': 1e-15})
            for corner, cap in zip(pex.RC_CORNERS, (18, 20, 22), strict=True)
        }
        self.assertEqual(check.check_capacitance(extractions), [])
        extractions['typ']['wire_C_sum_F'] = 30e-15
        extractions['high']['net_capacitance_F']['AMP'] = 5e-15
        self.assertCountEqual(check.check_capacitance(extractions),
                              ('wire_capacitance_corner_order', 'typ_wire_capacitance_reduction',
                               'typ_wire_capacitance_limit', 'high_amp_capacitance_limit'))


class NativeControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kit = check.KIT
        cls.work = Path(tempfile.mkdtemp(prefix='test-comparator-compact-', dir=check.ROOT/'build'))
        cls.source = check.source_for(cls.kit)
        cls.physical = compact.build(cls.kit)
        gds, placements = compact.write(cls.physical, cls.work, root=cls.kit)
        original = compact.write(cls.physical, cls.work/'repeat', root=cls.kit)
        for first, second in zip((gds, placements), original, strict=True):
            if first.read_bytes() != second.read_bytes():
                raise AssertionError(f'Non-deterministic comparator artifact {first.name}')
        nominal = check.drc(cls.work, gds, cls.kit)
        lvs = check.lvs(cls.work, cls.physical.layout, cls.source, cls.kit)
        if nominal['non_density_violations'] or lvs != dict(status=0, matches=True, layout_mos=10, reference_mos=10):
            raise AssertionError('Native controls require a clean, matched nominal fixture')
        cls.extracted, cls.evidence = check.extract(cls.work, cls.kit, cls.source, gds, placements, 'high')
        pex.ngspice_version(cls.work)

    def test_native_drc_spacing_fault(self):
        work = self.work/'spacing'
        work.mkdir()
        verdict = check.metal_spacing_control(work, self.physical, self.kit)
        self.assertEqual(verdict['status'], 1)
        self.assertGreater(verdict['violations']['METAL1.2'], 0)

    def test_native_lvs_open_amp_jumper(self):
        work = self.work/'open'
        work.mkdir()
        verdict = check.amp_open_control(work, self.physical, self.kit, self.source)
        self.assertEqual(verdict, dict(status=1, matches=False, layout_mos=10, reference_mos=10))

    def test_native_offset_regression_from_amp_capacitance(self):
        point = pex.Point('ss', 125, benches.COMPARATOR_INPUTS_V['comparator_low'], benches.SUPPLY_V, 10)
        nominal = pex.simulate(self.work/'unloaded', self.kit, self.extracted, point)
        verdict = check.amp_load_control(self.work, self.kit, self.extracted, point)
        limit = float(benches.COMPARATOR_OFFSET_LIMIT_V * 1000)
        self.assertLessEqual(abs(nominal['offset_mV']), limit)
        self.assertEqual(verdict['status'], 1)
        self.assertGreater(abs(verdict['metrics']['offset_mV']), limit)

    def test_extraction_audit_rejects_schematic_substitution(self):
        verdict = check.stripped_control(self.kit, self.source, self.evidence)
        self.assertEqual(verdict['status'], 2)
        self.assertTrue(verdict['digest']['caught'])
        self.assertTrue(verdict['nonzero_rc']['caught'])


def load_tests(loader, tests, pattern):
    # Keep repository discovery tool-free. Explicit module runs include the
    # native controls, which are also part of the native smoke command.
    return tests if pattern is None else loader.loadTestsFromTestCase(CompactPlacement)
