# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise real layout faults and SPICE stitch/provenance controls."""
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import run_all
from checks.common import ROOT, write_json
from checks.mixed import dual_domain_pex_check as check
from examples.mixed.converter import dual_domain_pex as pex
from generators.io.frame import Frame
from generators.klayout.manifest import executable
from generators.top.routing import Routing


class StitchTests(unittest.TestCase):
    def setUp(self):
        (ROOT/'build').mkdir(exist_ok=True)
        scratch = TemporaryDirectory(dir=ROOT/'build', prefix='pex-unit-')
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)

    def test_check_is_not_an_unregistered_entry_point(self):
        self.assertNotIn('checks/mixed/dual_domain_pex_check.py', run_all.unregistered())

    def test_spice_units_and_ground(self):
        for token, value in (('1fF', 1e-15), ('1pF', 1e-12), ('1nF', 1e-9), ('1uF', 1e-6),
                             ('1n', 1e-9), ('1U', 1e-6), ('1M', 1e-3), ('1MEG', 1e6),
                             ('1ohm', 1.), ('1MoHm', 1e-3), ('1Kohm', 1e3), ('1G', 1e9), ('1t', 1e12)):
            for kind in ('R', 'C'):
                with self.subTest(token=token, kind=kind):
                    self.assertEqual(pex.Element.read([kind+'1', 'a', 'b', token]).value, value)
        for a, b, value in [('vddc', 'vddio', '1'), ('vddc', '0', '1'), ('a', 'b', '0'), ('a', 'A', '1')]:
            with self.subTest(a=a, b=b, value=value), self.assertRaises(pex.PhysicalError):
                pex.collapses([pex.Element.read(['Rshort', a, b, value])], ('vddc', 'vddio', '0'))

    def test_io_leaf_rail_short_to_global_ground(self):
        for name in pex.ACTIVE:
            cdl = pex.io_check.reference_cards()[name]
            _, pins, _ = pex.definitions(cdl)[name.lower()]
            with self.subTest(leaf=name), self.assertRaisesRegex(pex.PhysicalError, 'short between'):
                pex.audit_io_leaf((name, [*pins, *(pex.RING_OUT if name in pex.RING_PADS else ())],
                                   [['Rprobe', 'VDDIO', 'px_0_1', '1meg'],
                                    ['Rground_probe', 'px_0_1', '0', '1meg']]), name, cdl)

    def test_simulator_failure_exit_codes(self):
        cases = ((-9, 'killed', 2), (1, 'internal error', 2), (1, 'singular matrix', 1))
        for returncode, diagnostic, status in cases:
            result = subprocess.CompletedProcess(['ngspice'], returncode, '', diagnostic)

            def qualify(work, pdk, report):
                pex.ngspice_op('ngspice', work, '', work)

            with (self.subTest(returncode=returncode, diagnostic=diagnostic),
                  patch.object(check, 'ROOT', self.work), patch.object(check, 'qualify', qualify),
                  patch.object(pex, 'command', return_value=result)):
                self.assertEqual(check.main(['--out', str(self.work/'report.json')]), status)

    def test_missing_op_vector_after_successful_stepping_is_an_interface_error(self):
        result = subprocess.CompletedProcess(['ngspice'], 0, 'No. of Data Rows : 1\n',
                                             'Note: Starting dynamic gmin stepping\n'
                                             'Note: Dynamic gmin stepping completed\n'
                                             'Error: no such vector v(xtop.unknown)\n')
        with patch.object(pex, 'command', return_value=result):
            with self.assertRaisesRegex(ValueError, 'could not resolve an operating-point probe'):
                pex.ngspice_op('ngspice', self.work, '', self.work)

    def test_substituted_controller_is_refused_before_assembly(self):
        gds, cdl = (self.work/name for name in ('controller.gds', 'controller.cdl'))
        gds.write_bytes(b'controller geometry')
        cdl.write_text('.subckt ramp_ctrl a b\n.ends ramp_ctrl\n')
        sources = {'controller': (gds, cdl)}
        for corner, resistance in (('min', 1), ('typ', 2)):
            (self.work/corner).mkdir()
            identity = pex.partition_identity('controller', corner, sources['controller'])
            text = pex.block('ramp_ctrl', ['a', 'b'], [['Rwire', 'a', 'b', str(resistance)]])
            receipt = pex.write_partition(self.work, identity, text)
        self.assertIn('ramp_ctrl', pex.read_partition(self.work, 'controller', 'typ', (gds, cdl), receipt))
        shutil.copyfile(self.work/'min/controller.spice', self.work/'typ/controller.spice')
        with self.assertRaisesRegex(ValueError, 'typ/controller: native partition provenance mismatch'):
            pex.assemble_corner(self.work, 'typ', sources, {'controller': receipt}, {})

    def test_manifest_keys_are_exact_and_unique(self):
        deck = self.work/'die.spice'
        deck.write_text('fixture')
        path = self.work/'manifest.json'
        manifest = dict(top=pex.die.TOP, ports=dict(pex.PORTS), probes=pex.PROBES, temperature_C=25,
                        die_pex_sha256=pex.digest(deck), spice_sha256=pex.digest(deck), rc_corner='typ')
        circuit = (pex.die.TOP, pex.die.PORT_ORDER, [['Xprobes', *pex.PROBES, 'probes']])
        with patch.object(pex, 'reconcile_top', return_value={pex.die.TOP.lower(): circuit}):
            write_json(path, manifest)
            self.assertEqual(check.manifest_contract(deck, path, 'typ'), manifest)
            duplicate = json.dumps(manifest).replace('"pad_clk": "clk"', '"pad_clk": "clk", "pad_clk": "clk"')
            self.assertNotEqual(duplicate, json.dumps(manifest))
            for text in (duplicate, '{"top": "duplicate", ' + json.dumps(manifest)[1:]):
                path.write_text(text)
                with self.assertRaisesRegex(ValueError, 'Duplicate JSON'):
                    check.manifest_contract(deck, path, 'typ')
            manifest['ports']['pad_clock'] = manifest['ports'].pop('pad_clk')
            write_json(path, manifest)
            with self.assertRaisesRegex(ValueError, 'manifest interface'):
                check.manifest_contract(deck, path, 'typ')

    def test_manifest_probes_must_name_electrical_terminals(self):
        deck, path = self.work/'die.spice', self.work/'manifest.json'
        deck.write_text('fixture')
        manifest = dict(top=pex.die.TOP, ports=pex.PORTS, probes=dict(pex.PROBES), temperature_C=25,
                        die_pex_sha256=pex.digest(deck), spice_sha256=pex.digest(deck), rc_corner='typ')
        cards = [['Xcontroller', *pex.PROBES, 'ramp_ctrl'],
                 ['Xextra', 'cmp', 'other_master', 'params:', 'size=1'],
                 ['M1', 'a', 'b', 'c', 'd', 'mos_model', 'l=1'],
                 ['D1', 'a', 'b', 'diode_model'], ['Rwire', 'a', 'b', 'resistor_model', '1k'],
                 ['C1', 'a', 'b', 'capacitor_model', '1p']]
        circuit = (pex.die.TOP, pex.die.PORT_ORDER, cards)
        with patch.object(pex, 'reconcile_top', return_value={pex.die.TOP.lower(): circuit}):
            for value in ('ramp_ctrl', 'other_master', 'mos_model', 'diode_model', 'resistor_model',
                          'capacitor_model'):
                with self.subTest(value=value):
                    manifest['probes']['cmp'] = value
                    write_json(path, manifest)
                    with self.assertRaisesRegex(ValueError, 'manifest interface'):
                        check.manifest_contract(deck, path, 'typ')

    def test_canonical_spice_ignores_native_ids_edge_order_and_roundoff(self):
        first = [
            ['Xd', 'px_1_110', 'a', 'device'],
            ['Rinput', 'a', 'px_1_100', '1.0000000000000002'],
            ['Rdevice', 'px_1_110', 'px_1_100', '2'],
            ['Rstub', 'px_1_100', 'px_1_111', '3'],
            ['C0', 'b', 'a', '1fF'],
        ]
        second = [
            ['Xd', 'px_1_111', 'a', 'device'],
            ['C9', 'a', 'b', '1e-15'],
            ['Rstub_rev', 'px_1_99', 'px_1_110', '3'],
            ['Rinput_rev', 'px_1_99', 'a', '1'],
            ['Rdevice_rev', 'px_1_99', 'px_1_111', '2'],
        ]
        files = [self.work/f'{i}/die_pex.spice' for i in range(2)]
        for rows, path in zip((first, second), files, strict=True):
            path.parent.mkdir()
            path.write_text(pex.canonical_block('fixture', ['a', 'b'], rows))
        self.assertEqual(pex.digest(files[0]), pex.digest(files[1]))

    def test_compact_pin_rows_get_separate_escape_geometry(self):
        # The compact comparator places all three signal landings on one row,
        # and VDD and VRAMP have nearly the same X on different rows.
        accesses = {'IBIAS': (405, -2350), 'VRAMP': (4505, -2350), 'VIN': (6555, -2350),
                    'VDD': (4500, 6150), 'VSS': (0, -3200), 'CMP': (10250, 500)}
        nets = []
        for i, (pin, (x, y)) in enumerate(accesses.items()):
            target = f'comparator.{pin}'
            x, y = x+330000, y+400000
            start = 600000+2000*i
            ports = {'external': pex.die.Contact('metal6', (start, 500000), (start, 500000)),
                     target: pex.die.Contact('metal1', (x, y), (x-12000-i*2000, y))}
            ends = (target, 'external') if pin == 'CMP' else ('external', target)
            nets.append(pex.die.routed_net(pin, ends, ports, 925000+2500*i))

        def verify(routes):
            routing = Routing(Frame().inputs, (1440000, 1200000))
            for net in routes:
                path, = net['paths']
                ends = ('metal1', 'metal6') if path['from'].startswith('comparator.') else ('metal6', 'metal1')
                routing.path(net['name'], path['points'], path['segments'], ends)
            return routing.geometry

        with self.assertRaisesRegex(ValueError, 'Two nets'):
            verify(nets)
        geometry = verify(pex.comparator_routes({'nets': nets})['nets'])
        self.assertTrue(all(sum(layer == 'metal1' for layer, _ in shapes) == 1 for shapes in geometry.values()))


class NativeStitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        scratch = TemporaryDirectory(dir=build, prefix='pex-stitch-tests-')
        cls.addClassCleanup(scratch.cleanup)
        cls.work = Path(scratch.name)
        cls.pdk = pex.die.DEFAULT_PDK
        cls.store = build/'v17-pex/sections'
        cls.clean = pex.coupon(cls.work/'clean', cls.pdk, cls.store)

    def test_removed_top_level_via(self):
        with self.assertRaisesRegex(pex.PhysicalError, 'Open'):
            pex.coupon(self.work/'broken', self.pdk, self.store, broken=True)

    def test_dropped_parallel_coupling_cap(self):
        outcome = check.cap_controls(self.clean)
        self.assertEqual(outcome['dropped_parallel_cap']['status'], 1)

    def test_separate_fields_include_both_halves_of_boundary_coupling(self):
        for part in ('left', 'right'):
            rows = self.clean['partition_caps'][part]
            contribution, = [row['farads'] for row in rows if (row['a'], row['b']) == ('a', 'b')]
            self.assertGreater(contribution, 0)
            self.assertLess(contribution, self.clean['flat']['coupling_C_F'])
        self.assertLessEqual(self.clean['delta_percent']['coupling_C_F'], 1)

    def test_top_and_controller_crossing_stitches_one_reciprocal_capacitor(self):
        work = self.work/'crossing'
        work.mkdir()
        script = work/'crossing.py'
        script.write_text(
            'from pathlib import Path\n'
            'import pya, sys\n'
            f'sys.path.insert(0, {str(ROOT)!r})\n'
            'from examples.mixed.converter import dual_domain_pex as pex\n'
            f'kit, work, store = map(Path, {(str(self.pdk), str(work), str(self.store))!r})\n'
            'corner = pex.layout_rc.selected_corner(kit, "typ")\n'
            'tech = pex.routed_io.technology(corner)\n'
            'width = int(140 / tech["dbu_nm"])\n'
            'top = {"ibias": {"metal6": pya.Region(pya.Box(0, 0, 10*width, width))}}\n'
            'internal = "N636f756e745b305d"\n'
            'controller = {internal: {"metal3": pya.Region(pya.Box(0, -4*width, width, 6*width))}}\n'
            'move = pya.Trans(4*width, 0)\n'
            'parent, leaf, taps = pex.die_route_fields(\n'
            '    work, (top, {}), controller, ["VSS"], ["VSSC"], move, tech, store, corner)\n'
            'ambient = dict(top, **{pex.CONTROLLER_TAP + internal: {\n'
            '    "metal3": controller[internal]["metal3"].transformed(move)}})\n'
            'flat = pex.field_caps(ambient, tech, store, corner, "0", work/"flat")\n'
            'pex.write_json(work/"crossing.json", dict(parent=parent, leaf=leaf, taps=taps, flat=flat))\n')
        log = work/'crossing.log'
        result = pex.command([executable('klayout'), '-b', '-r', script], log)
        self.assertEqual(result.returncode, 0, log.read_text())
        data = pex.strict_json(work/'crossing.json')
        internal = 'N636f756e745b305d'
        pair = {pex.CONTROLLER_TAP + internal, 'ibias'}
        self.assertEqual(data['taps'], [internal])
        self.assertTrue(all('ibias' not in (cap['a'], cap['b']) for cap in data['leaf']))
        parent, flat = ([cap['farads'] for cap in data[part] if {cap['a'], cap['b']} == pair]
                        for part in ('parent', 'flat'))
        self.assertEqual(len(parent), 1)
        self.assertEqual(len(flat), 1)
        self.assertGreater(parent[0], 0)
        self.assertAlmostEqual(parent[0] / flat[0], 1, places=12)

    def test_active_pad_ring_to_device_resistance(self):
        self.assertGreater(self.clean['flat']['ring_to_device_R_ohm'], 0)
        self.assertLessEqual(self.clean['delta_percent']['ring_to_device_R_ohm'], 1)

    def test_actual_compact_override_when_fixture_is_available(self):
        fixture = os.environ.get('ZPDK45_TEST_COMPACT_COMPARATOR')
        if fixture is None:
            try:
                from examples.analog.layout import comparator_compact
            except ImportError:
                self.skipTest('Compact comparator generator is unavailable in this checkout')
            gds, _ = comparator_compact.write(comparator_compact.build(), self.work)
        else:
            gds = Path(fixture).resolve()
        work = self.work/'compact-die'
        work.mkdir()
        source = work/'comparator.cdl'
        source.write_text(pex.die.render(pex.analog.load('comparator')))
        pins = pex.die.terminals(gds, 'COMPARATOR', Frame(), ('VIN', 'VRAMP'))
        self.assertEqual(pins['VIN'][0][0::2], pins['VRAMP'][0][0::2])
        die_dir, _, sources, stock = pex.prepare(work, self.pdk, None, gds, source)
        self.assertFalse(stock)
        destination = work/'compact.spice'
        script = work/'compact.py'
        master, reference = sources['COMPARATOR']
        script.write_text(
            'from pathlib import Path\n'
            'import pya, sys\n'
            f'sys.path.insert(0, {str(ROOT)!r})\n'
            'from examples.mixed.converter import dual_domain_pex as pex\n'
            'pex.extract.application_version(pya.Application.instance().version())\n'
            f'kit, die, store = map(Path, {(str(self.pdk), str(die_dir), str(self.store))!r})\n'
            'corner = pex.layout_rc.selected_corner(kit, "typ")\n'
            'layout = pya.Layout()\n'
            f'layout.read(str(die/{pex.die.GDS!r}))\n'
            'receipt = pex.strict_json(die/"placement.json")\n'
            'pex.validate_comparator_routes(layout, receipt, pex.Inputs(kit), pex.routed_io.technology(corner))\n'
            f'gds, cdl, out = map(Path, {(str(master), str(reference), str(destination))!r})\n'
            'out.write_text(pex.comparator_native(gds, cdl, corner, kit, store, None))\n')
        log = work/'compact.log'
        result = pex.command([executable('klayout'), '-b', '-r', script], log)
        self.assertEqual(result.returncode, 0, log.read_text())
        actual = pex.definitions(destination.read_text())['comparator']
        pex.reconcile_leaf(actual, pex.definitions(source.read_text())['comparator'])
        resistors, caps = pex.elements(actual[2])
        self.assertTrue(resistors and caps)

    def test_duplicate_boundary_and_changed_cap_units(self):
        outcome = check.cap_controls(self.clean)
        self.assertEqual(outcome['duplicate_boundary_cap']['status'], 1)
        self.assertEqual(outcome['cap_unit_mismatch']['status'], 1)

    def test_wrong_corner_io_leaf_is_rejected_after_producer_returns(self):
        work = self.work/'substituted-io'
        (work/'min').mkdir(parents=True)
        library = work/'io'
        pex.active.install(library)
        installed = library/'libs.ref'/pex.active.LIBRARY
        name = 'IO_DOWN'
        sources = {name: (installed/'gds'/f'{name}.gds', installed/'cdl'/f'{name}.cdl')}
        raw_min = work/'raw-min.spice'
        command = pex.command

        def substitute(argv, log, **kwargs):
            run = command(argv, log, **kwargs)
            self.assertEqual(run.returncode, 0, log.read_text())
            output, selector = argv[6:8]
            self.assertEqual(pex.digest(output), json.loads(run.stdout)['spice_sha256'])
            if selector == 'min':
                shutil.copyfile(output, raw_min)
            else:
                self.assertNotEqual(output.read_bytes(), raw_min.read_bytes())
                shutil.copyfile(raw_min, output)
            return run

        def extract_die(directory, pdk, **kwargs):
            (directory/'typ').mkdir()
            pex.io_spice(directory, pdk, sources, 'typ', self.store)

        output = work/'published'
        log = StringIO()
        with patch.object(pex, 'ACTIVE', (name,)), patch.object(pex, 'command', side_effect=substitute):
            pex.io_spice(work, self.pdk, sources, 'min', self.store)
            with (patch.object(pex, 'extract_die', side_effect=extract_die),
                  patch.object(pex, 'canonical_block', wraps=pex.canonical_block) as canonical,
                  redirect_stderr(log)):
                self.assertEqual(pex.main(['--out', str(output), '--rc-corner', 'typ']), 2)
                canonical.assert_not_called()
        self.assertIn('IO_DOWN: stale native RC provenance', log.getvalue())
        self.assertFalse(output.exists())

    def test_stale_gds_and_wrong_route_rc(self):
        alternate = pex.coupon(self.work/'alternate', self.pdk, self.store, alternate=True)
        paths = [self.work/f'{name}.spice' for name in ('nominal', 'alternate')]
        for path, layout in zip(paths, (self.clean, alternate), strict=True):
            caps = layout['flat']['caps']
            resistance = layout['flat']['series_R_ohm']
            path.write_text(pex.block('PEX_COUPON', ['a', 'b'],
                                      [['Rseries', 'a', 'end', str(resistance)], *caps]))
        gds = self.work/'clean/flat.gds'
        manifest = dict(gds_sha256=pex.digest(gds), spice_sha256=pex.digest(paths[0]))
        self.assertEqual(pex.verify_route(paths[0], manifest, manifest, gds=gds), paths[0].read_text())
        stale = dict(manifest, gds_sha256=pex.digest(self.work/'alternate/flat.gds'))
        self.assertNotEqual(stale['gds_sha256'], manifest['gds_sha256'])
        with self.assertRaisesRegex(ValueError, 'RC provenance mismatch'):
            pex.verify_route(paths[0], stale, stale, gds=gds)
        outcomes = check.provenance_controls(paths[0], manifest, paths[1], gds=gds)
        self.assertEqual({key: row['status'] for key, row in outcomes.items()},
                         {'stale_gds_sha256': 2, 'wrong_route_rc': 2})


def load_tests(loader, suite, pattern):
    if os.environ.get('ZPDK45_TEST_MODE') == 'fast' or pattern is not None:
        return loader.loadTestsFromTestCase(StitchTests)
    return suite
