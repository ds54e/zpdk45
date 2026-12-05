# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the compact comparator die and its faults with the pinned tools."""

import json
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import mkdtemp, TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from checks.common import ROOT, write_json
from checks.mixed import dual_domain_compact_die_check as check
from checks.mixed import dual_domain_die_lvs as native
from checks.run_all import unregistered
from examples.analog import comparator_pex as pex
from examples.analog.sim import netlist
from examples.mixed.converter import dual_domain_compact_die as builder
from examples.mixed.converter import dual_domain_die as die


class CompactDieContract(unittest.TestCase):
    def test_check_is_callable_by_import(self):
        path = Path(check.__file__).relative_to(ROOT).as_posix()
        self.assertNotIn(path, unregistered())

    def test_comparator_port_contract(self):
        self.assertEqual(tuple(netlist.load('comparator')['pins']), pex.PINS)
        self.assertEqual(set(builder.ESCAPES), set(pex.PINS))
        self.assertEqual(die.PORT_ORDER, (
            'VDDC', 'VSSC', 'VDDIO', 'VSSIO', 'vin', 'vramp', 'ibias', 'clk',
            'rst_n', 'start', 'ramp_en', 'done', 'data0', 'data1', 'data2', 'data3',
        ))


class ConsumerExtractionContract(unittest.TestCase):
    def setUp(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        scratch = self.enterContext(TemporaryDirectory(dir=build, prefix='test-compact-consumer-'))
        self.root = Path(scratch)
        self.output = self.root/'converter'
        self.pdk = die.DEFAULT_PDK
        self.args = dict(die_dir=self.output/'die', comparator_gds=self.output/'handoff/comparator.gds',
                         comparator_spice=self.output/'handoff/comparator.cdl')
        files = {
            f'die/{die.GDS}': 'assembled layout', f'die/{die.CDL}': 'assembled schematic',
            'handoff/comparator.gds': 'compact layout', builder.COMPACT_GDS: 'compact layout',
            'handoff/comparator.cdl': 'comparator schematic',
        }
        for name, contents in files.items():
            path = self.output/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
        digests = {name: builder.digest(self.output/name) for name in files}
        self.record = dict(
            sha256=dict(gds=digests[f'die/{die.GDS}'], cdl=digests[f'die/{die.CDL}']),
            masters=dict(COMPARATOR=dict(gds=digests['handoff/comparator.gds'],
                                         cdl=digests['handoff/comparator.cdl'])),
        )
        write_json(self.output/'die/placement.json', self.record)
        digests['die/placement.json'] = builder.digest(self.output/'die/placement.json')
        write_json(self.output/'handoff/handoff.json', dict(
            schema_version=1, cwd='..', argv=builder.HANDOFF_ARGV, sha256=digests))

        self.consumer = ModuleType(check.PEX_MODULE)
        self.consumer.prepare = Mock(side_effect=self.prepare)
        self.consumer.extract_die = Mock()
        self.enterContext(patch.dict(sys.modules, {check.PEX_MODULE: self.consumer}))

    def prepare(self, work, pdk, die_dir, comparator_gds, comparator_spice):
        leaves = work/'leaves'
        leaves.mkdir()
        gds, cdl = leaves/'comparator.gds', leaves/'comparator.cdl'
        copyfile(comparator_gds, gds)
        copyfile(comparator_spice, cdl)
        record = json.loads((die_dir/'placement.json').read_bytes())
        return die_dir, record, dict(COMPARATOR=(gds, cdl)), False

    def extract(self, work, pdk, *, die_dir, comparator_gds, comparator_spice, selectors):
        _, record, masters, stock = self.consumer.prepare(work, pdk, die_dir, comparator_gds, comparator_spice)
        gds, cdl = masters['COMPARATOR']
        write_json(work/'request.json', dict(receipt=record, selectors=selectors, sources=dict(
            standard_comparator=stock, partitions={'comparator': [str(gds), str(cdl)]})))
        typical = work/'typ'
        typical.mkdir()
        spice = typical/'die_pex.spice'
        ports = ' '.join(die.PORT_ORDER)
        pins = ' '.join(pex.PINS)
        spice.write_text(f'.subckt {die.TOP} {ports}\n'
                         f'Xcomp VDDC VSSC vramp vin ibias done {pex.MASTER}\n.ends {die.TOP}\n'
                         f'.subckt {pex.MASTER} {pins}\nC1 VIN VSS 1.4e-15\n.ends {pex.MASTER}\n')
        digest = builder.digest(spice)
        write_json(typical/'pex_manifest.json', dict(
            rc_corner='typ', stack_corner='typ', top=die.TOP,
            gds_sha256=record['sha256']['gds'], cdl_sha256=record['sha256']['cdl'],
            die_pex_sha256=digest, spice_sha256=digest, wire_C_sum_F=1e-12))

    def verify(self, *, change=None, after_digest=None):
        work = Path(mkdtemp(dir=self.root))
        producer_spice = work/'typ.spice'
        producer_spice.write_text('producer typical extraction')
        typ = dict(layout_sha256=self.record['masters']['COMPARATOR']['gds'],
                   spice_sha256=builder.digest(producer_spice))

        def extract(work, pdk, **kwargs):
            self.extract(work, pdk, **kwargs)
            if change is not None:
                change(work)
            digest = builder.digest(work/'typ/pex_manifest.json')
            if after_digest is not None:
                after_digest(work)
            return {'typ': {'manifest_sha256': digest}}

        self.consumer.extract_die.side_effect = extract
        return check.verify_pex_handoff(work, self.pdk, self.output, self.record, typ)

    def test_runs_consumer_typical_extraction(self):
        self.assertEqual(self.verify(), 'pass')
        live, pdk = self.consumer.extract_die.call_args.args
        self.assertEqual(live.name, 'pex-handoff')
        self.assertEqual(live.parent.parent, self.root)
        self.assertEqual(pdk, self.pdk)
        self.consumer.extract_die.assert_called_once_with(live, pdk, **self.args, selectors=('typ',))
        self.consumer.prepare.assert_called_once_with(live, pdk, *self.args.values())

    def test_missing_consumer_module_fails_the_handoff(self):
        with patch.dict(sys.modules, {check.PEX_MODULE: None}):
            with self.assertRaisesRegex(RuntimeError, 'Required PEX consumer module is missing'):
                self.verify()
        self.consumer.extract_die.assert_not_called()

    def test_missing_consumer_outputs_fail_after_prepare(self):
        for name in ('die_pex.spice', 'pex_manifest.json'):
            with self.subTest(name=name):
                self.consumer.prepare.reset_mock()
                with self.assertRaisesRegex(ValueError, 'missing or malformed'):
                    self.verify(after_digest=lambda live: (live/'typ'/name).unlink())
                self.consumer.prepare.assert_called_once()

    def test_consumer_manifest_digest_and_stack_corner(self):
        def change_corner(live):
            path = live/'typ/pex_manifest.json'
            manifest = json.loads(path.read_bytes())
            manifest['stack_corner'] = 'high'
            write_json(path, manifest)

        with self.assertRaisesRegex(ValueError, 'manifest digest mismatch'):
            self.verify(after_digest=change_corner)
        with self.assertRaisesRegex(ValueError, 'manifest has stale'):
            self.verify(change=change_corner)

    def test_stale_manifest_digests_fail_after_prepare(self):
        for key in ('gds_sha256', 'cdl_sha256', 'die_pex_sha256', 'spice_sha256'):
            with self.subTest(key=key):
                def stale(live):
                    path = live/'typ/pex_manifest.json'
                    manifest = json.loads(path.read_bytes())
                    manifest[key] = '0'*64
                    write_json(path, manifest)

                self.consumer.prepare.reset_mock()
                with self.assertRaisesRegex(ValueError, 'manifest has stale'):
                    self.verify(change=stale)
                self.consumer.prepare.assert_called_once()

    def test_stale_comparator_inputs_fail_after_prepare(self):
        for name in ('comparator.gds', 'comparator.cdl'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'stale compact comparator'):
                self.verify(change=lambda live: (live/'leaves'/name).write_text('stale master'))

    def test_malformed_manifest_fails(self):
        with self.assertRaisesRegex(ValueError, 'missing or malformed'):
            self.verify(change=lambda live: write_json(live/'typ/pex_manifest.json', []))

    def test_stock_comparator_request_fails(self):
        def use_stock(live):
            path = live/'request.json'
            request = json.loads(path.read_bytes())
            request['sources']['standard_comparator'] = True
            write_json(path, request)

        with self.assertRaisesRegex(ValueError, 'stale compact comparator'):
            self.verify(change=use_stock)

    def replace_spice(self, live, replacement):
        spice = live/'typ/die_pex.spice'
        spice.write_text(replacement(spice.read_text()))
        path = live/'typ/pex_manifest.json'
        manifest = json.loads(path.read_bytes())
        manifest['die_pex_sha256'] = manifest['spice_sha256'] = builder.digest(spice)
        write_json(path, manifest)

    def test_invalid_consumer_spice_fails_even_with_matching_digests(self):
        with self.assertRaises(ValueError):
            self.verify(change=lambda live: self.replace_spice(live, lambda _: ''))

    def test_consumer_capacitance_bound(self):
        with self.assertRaisesRegex(ValueError, 'capacitance is out of bounds'):
            self.verify(change=lambda live: self.replace_spice(live, lambda text: text.replace('1.4e-15', '26e-15')))

    def test_consumer_capacitance_bound_with_mixed_case(self):
        def add_capacitor(text):
            return text.replace('C1 VIN VSS 1.4e-15\n', 'C1 VIN VSS 1.4e-15\nc2 VRAMP VSS 26e-15\n')

        with self.assertRaisesRegex(ValueError, 'capacitance is out of bounds'):
            self.verify(change=lambda live: self.replace_spice(live, add_capacitor))


class NativeCompactDie(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pdk = die.DEFAULT_PDK
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(mkdtemp(dir=build, prefix='test-compact-die-'))
        cls.library = builder.build_leaves(cls.work, cls.pdk)
        cls.output = cls.work/'converter'
        cls.record = builder.assemble(cls.work, cls.library, cls.output)
        cls.reference = native.reference_cdl(cls.work, cls.library)
        cls.evidence = check.verify_die(cls.work, cls.output, cls.record, cls.reference)

    def test_native_nominal_and_handoff(self):
        self.assertEqual(check.DEVICE_COUNT, 2574)
        self.assertEqual(self.record['die_um'], [720, 600])
        self.assertEqual(self.evidence['drc']['non_density'], 0)
        for kind in ('self_lvs', 'reference_lvs'):
            self.assertEqual(self.evidence[kind]['verdict'], 'match')
            self.assertEqual(self.evidence[kind]['devices'], check.DEVICE_COUNT)
        self.assertEqual(self.evidence['devices_by_instance']['comparator'],
                         {'nfet_core': 6, 'pfet_core': 4})
        for placement in self.record['placements']:
            cell = placement['cell']
            if cell in builder.io_slew_cells.NAMES:
                self.assertEqual(self.evidence['devices_by_instance'][placement['instance']],
                                 check.DEVICE_COUNTS[cell])
        self.assertEqual(self.evidence['rail_access_points'],
                         {'VDDC': 27, 'VSSC': 27, 'VDDIO': 39, 'VSSIO': 39})
        self.assertEqual(self.evidence['comparator_pins'],
                         dict(VDD='VDDC', VSS='VSSC', VIN='vin', VRAMP='vramp', IBIAS='ibias', CMP='cmp'))
        extractions = check.verify_extractions(self.work, self.pdk, self.output,
                                               self.work/'comparator_placements.json')
        self.assertEqual(tuple(extractions), ('low', 'typ', 'high'))
        low, typ, high = (row['wire_C_sum_F'] for row in extractions.values())
        self.assertTrue(0 < low < typ < high <= 25e-15)
        for row in extractions.values():
            self.assertEqual(row['core_mos'], 10)
            self.assertEqual(row['layout_sha256'], self.record['masters']['COMPARATOR']['gds'])
        live = check.verify_pex_handoff(self.work, self.pdk, self.output, self.record, extractions['typ'])
        self.assertEqual(live, 'pass')

    def test_deterministic_die_and_handoff(self):
        repeat = self.work/'repeat'
        builder.assemble(self.work, self.library, repeat)
        relative = sorted(path.relative_to(self.output) for path in self.output.rglob('*') if path.is_file())
        self.assertEqual(relative, sorted(path.relative_to(repeat) for path in repeat.rglob('*')
                                          if path.is_file()))
        for path in relative:
            with self.subTest(path=path):
                self.assertEqual((self.output/path).read_bytes(), (repeat/path).read_bytes())
        manifest = self.output/'handoff/handoff.json'
        data = json.loads(manifest.read_text())
        command_root = (manifest.parent/data['cwd']).resolve()
        self.assertEqual(data['argv'], ['--die-dir', 'die', '--comparator-gds', 'handoff/comparator.gds',
                                       '--comparator-spice', 'handoff/comparator.cdl'])
        for filename, digest in data['sha256'].items():
            self.assertEqual(builder.digest(command_root/filename), digest)
        self.assertEqual(builder.digest(self.output/builder.COMPACT_GDS),
                         self.record['masters']['COMPARATOR']['gds'])

    def test_legacy_comparator_substitution(self):
        evidence = check.legacy_substitution(self.work, self.output, self.record, self.pdk)
        self.assertTrue(evidence['digest_mismatch'])
        self.assertTrue(evidence['capacitance_bound_exceeded'])
        self.assertGreater(evidence['wire_C_sum_F'], 25e-15)
        self.assertNotEqual(evidence['layout_sha256'], self.record['masters']['COMPARATOR']['gds'])

    def test_cross_rail_bridge(self):
        evidence = native.cross_rail_bridge(self.work, self.output/'die', self.record)
        self.assertEqual(evidence, dict(lvs='mismatch', shorted_ports=['VDDC', 'VDDIO']))

    def test_cross_rail_bridge_rejects_additional_public_short(self):
        import klayout.db as db

        placements = {row['instance']: row for row in self.record['placements']}
        [(metal, x1, y1)] = placements['pad_clk']['pins']['PAD']
        [(other_metal, x2, y2)] = placements['pad_rst_n']['pins']['PAD']
        self.assertEqual((metal, other_metal), ('metal10', 'metal10'))
        self.assertEqual(y1, y2)
        with TemporaryDirectory(dir=self.work, prefix='double-short-') as name:
            scratch = Path(name)
            source = self.output/'die'
            native.insert_bar(source/die.GDS, scratch/die.GDS, metal, db.Box(x1, y1 - 10, x2, y2 + 10))
            copyfile(source/die.CDL, scratch/die.CDL)
            with self.assertRaisesRegex(AssertionError, r"found \[\['VDDC', 'VDDIO'\], \['clk', 'rst_n'\]\]"):
                native.cross_rail_bridge(scratch, scratch, self.record)

    def test_swapped_inputs(self):
        evidence = check.swapped_inputs(self.work, self.library, self.reference)
        self.assertEqual(evidence, dict(self_lvs='match', reference_lvs='mismatch'))

    def test_top_route_spacing(self):
        evidence = native.top_route_spacing(self.work, self.output/'die', self.record)
        self.assertGreater(evidence['non_density'], 0)
        self.assertGreater(evidence['violations_by_rule']['METAL6.2'], 0)


def load_tests(loader, tests, pattern):
    # Explicit module invocation runs EDA; repository discovery stays tool-free.
    if pattern is None:
        return tests
    return loader.suiteClass(loader.loadTestsFromTestCase(case) for case in (
        CompactDieContract, ConsumerExtractionContract))
