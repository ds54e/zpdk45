# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Record identity, public interfaces, refusal witnesses and mixed-TT comparisons."""
import hashlib
import json
from pathlib import Path
import re
import shutil
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from checks.models import libraries
from checks.models.hvt import nominal as point_reader
from checks.schematic.hvt import compare
from generators.pcells.contracts import load_contracts
from generators.symbols import generate as symbols
from models.fit.hvt import library, nominal
from models.fit.junction_geometry import PARAMETERS
from models.fit.config import ROOT


class HvtOperatingPoint(unittest.TestCase):
    def setUp(self):
        self.contract = load_contracts()['nfet_hvt']
        self.point = dict(W=1000, L=50, NF=2, M=2)
        drawn = (1e-14, 3e-7, 2e-14, 4e-7)
        swapped = (drawn[2], drawn[0], drawn[3], drawn[1])
        override = tuple(2 * value for value in drawn)
        self.enterContext(patch.object(point_reader, 'drawn_totals',
                                       return_value=dict(zip(('as', 'ps', 'ad', 'pd'), drawn))))
        dimensions = (2e-6, 50e-9, 2)
        self.geometry = np.array([[0., *dimensions, 1, *drawn,
                                   *dimensions, 2, *drawn,
                                   *dimensions, 2, *swapped,
                                   *dimensions, 2, *drawn,
                                   *dimensions, 2, *swapped,
                                   *dimensions, 2, *override]])
        self.geometry_columns = ['g']
        # ngspice emits the direct or hierarchical name and the requested field.
        drawn_fields = ('w', 'l', 'nf', 'm', 'as', 'ps', 'ad', 'pd')
        exchanged_fields = ('w', 'l', 'nf', 'm', 'as', 'ad', 'ps', 'pd')
        for instance, fields in [('m_unit', drawn_fields), ('m_direct', drawn_fields),
                                 ('m_exchanged', exchanged_fields), ('m.x_drawn.m1', drawn_fields),
                                 ('m.x_exchanged.m1', exchanged_fields),
                                 ('m.x_override.m1', drawn_fields)]:
            self.geometry_columns.extend(f'@{instance}[{field}]' for field in fields)
        self.geometry_header = ' '.join(self.geometry_columns)
        self.source = np.array([[0., 1., 2., -2., 2., -2.]])
        self.source_header = ('g i(vs_m_unit) i(vs_m_direct) i(vs_m_exchanged) '
                              'i(vs_x_drawn) i(vs_x_exchanged)')
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict('os.environ', {'TOOLS_PREFIX': str(work)}))
        self.sim = point_reader.LibrarySimulator(work, ())

    def read_point(self, source=None, source_header=None, *, geometry=None, geometry_header=None):
        if source is None:
            source = self.source
        if source_header is None:
            source_header = self.source_header
        if geometry is None:
            geometry = self.geometry
        if geometry_header is None:
            geometry_header = self.geometry_header

        def write_outputs(command, *, cwd, **kwargs):
            np.savetxt(cwd/'geometry.dat', geometry, header=geometry_header, comments='')
            np.savetxt(cwd/'source.dat', source, header=source_header, comments='')
            return CompletedProcess(command, 0, stdout='', stderr='')

        with patch.object(point_reader.LiveSimulator, '_invoke', side_effect=write_outputs):
            point_reader.check_point(self.sim, self.contract, self.point)

    def test_complete_operating_point(self):
        self.read_point()

    def test_duplicate_geometry_probe_with_equal_widths(self):
        self.read_point()
        drawn, override = '@m.x_drawn.m1[w]', '@m.x_override.m1[w]'
        self.assertEqual(self.geometry[0, self.geometry_columns.index(drawn)],
                         self.geometry[0, self.geometry_columns.index(override)])
        duplicate = self.geometry_header.replace(override, drawn)
        diagnostic = (f'nfet_hvt {self.point}: geometry.dat probe identities: '
                      f"missing probes ['{override}'], unexpected probes [], "
                      f"repeated probes ['{drawn}']")
        with self.assertRaisesRegex(point_reader.GeometryNameError, re.escape(diagnostic)):
            self.read_point(geometry_header=duplicate)
        self.read_point()

    def test_reordered_geometry_columns(self):
        order = [0, *range(48, 0, -1)]
        header = ' '.join(self.geometry_columns[i] for i in order)
        self.read_point(geometry=self.geometry[:, order], geometry_header=header)

    def test_geometry_scale(self):
        for scale in ('i(vg)', ''):
            with self.subTest(scale=scale):
                malformed = ' '.join([scale, *self.geometry_columns[1:]])
                with self.assertRaisesRegex(point_reader.GeometryNameError,
                                            "geometry.dat expected leading scale 'g'"):
                    self.read_point(geometry_header=malformed)
        self.read_point()

    def test_geometry_row_count(self):
        self.read_point()
        for count in (0, 2):
            with self.subTest(count=count):
                geometry = np.repeat(self.geometry, count, axis=0)
                diagnostic = (f'nfet_hvt {self.point}: geometry.dat expected shape (1, 49), '
                              f'observed shape ({count}, 49)')
                with self.assertRaisesRegex(point_reader.GeometryShapeError, re.escape(diagnostic)):
                    self.read_point(geometry=geometry)
        self.read_point()

    def test_geometry_with_wrong_override_value(self):
        self.read_point()
        geometry = self.geometry.copy()
        geometry[0, self.geometry_columns.index('@m.x_override.m1[as]')] /= 2
        with self.assertRaises(AssertionError) as caught:
            self.read_point(geometry=geometry)
        self.assertIn(f'nfet_hvt {self.point}: geometry.dat', str(caught.exception))
        self.assertIn('Mismatched elements: 1 / 48', str(caught.exception))
        self.read_point()

    def test_nonfinite_geometry_table(self):
        geometry = self.geometry.copy()
        geometry[0, -1] = np.inf
        with self.assertRaisesRegex(point_reader.MeasurementError, 'empty or nonfinite output geometry.dat'):
            self.read_point(geometry=geometry)
        self.read_point()

    def test_duplicate_source_current_probe(self):
        self.read_point(self.source)
        duplicate = self.source_header.replace('i(vs_x_exchanged)', 'i(vs_x_drawn)')
        diagnostic = (f'nfet_hvt {self.point}: source.dat probe identities: '
                      "missing probes ['i(vs_x_exchanged)'], unexpected probes [], "
                      "repeated probes ['i(vs_x_drawn)']")
        with self.assertRaisesRegex(AssertionError, re.escape(diagnostic)):
            self.read_point(self.source, duplicate)
        self.read_point(self.source)

    def test_reordered_source_current_probes(self):
        reordered = self.source_header.replace('i(vs_x_drawn) i(vs_x_exchanged)',
                                               'i(vs_x_exchanged) i(vs_x_drawn)')
        with self.assertRaisesRegex(AssertionError, 'source.dat probe identities: expected probe order'):
            self.read_point(self.source, reordered)

    def test_malformed_source_current_tables(self):
        cases = [('missing final probe', self.source[:, :-1], (1, 5)),
                 ('unit only', self.source[:, :2], (1, 2)),
                 ('extra operating point', np.repeat(self.source, 2, axis=0), (2, 6)),
                 ('extra probe', np.column_stack((self.source, [2.])), (1, 7))]
        for name, source, observed_shape in cases:
            with self.subTest(case=name):
                header = ' '.join((self.source_header + ' i(extra)').split()[:observed_shape[1]])
                diagnostic = (f'nfet_hvt {self.point}: source.dat expected shape (1, 6), '
                              f'observed shape {observed_shape}')
                with self.assertRaisesRegex(AssertionError, re.escape(diagnostic)):
                    self.read_point(source, header)

    def test_header_only_source_current_table(self):
        diagnostic = f'nfet_hvt {self.point}: source.dat expected shape (1, 6), observed shape (0, 6)'
        with self.assertRaisesRegex(AssertionError, re.escape(diagnostic)):
            self.read_point(self.source[:0])

    def test_nonfinite_source_current_table(self):
        self.source[0, -1] = np.nan
        with self.assertRaisesRegex(point_reader.MeasurementError, 'empty or nonfinite output source.dat'):
            self.read_point(self.source)

    def test_complete_source_current_table_with_wrong_current(self):
        self.source[0, -1] = -20.
        with self.assertRaisesRegex(ValueError, 'M scaling or source/drain exchange'):
            self.read_point(self.source)


class HvtLibraries(unittest.TestCase):
    def test_regenerate_from_selected_endpoints(self):
        hashes = {
            'zpdk45_hvt.lib': '8c7365fbc70882e49ef89d01cc1eaa99d61b4209107fb0c01f67778eaf3a303a',
            'zpdk45_hvt_x.lib': '735e8b38b0c82cda2f95201237679a13f38b0a9587097fa2c3da864179902b34',
        }
        rebuilt = library.render()
        self.assertEqual(rebuilt.keys(), hashes.keys())
        for name, digest in hashes.items():
            self.assertEqual(hashlib.sha256(rebuilt[name].encode()).hexdigest(), digest)
            self.assertEqual((ROOT/'models/lib'/name).read_bytes(), rebuilt[name].encode())
        for p, card in library.endpoints().items():
            for name, prefix in [(library.DIRECT, ''), (library.GUARDED, 'zpdk45_')]:
                field = f'.model {prefix}{p}fet_hvt.1 {p}mos (\n'
                body = rebuilt[name].split(field)[1].split('+ )')[0]
                values = {k: float(v) for k, v in re.findall(r'^\+ (\w+)=(\S+)$', body, re.M)}
                self.assertEqual({k: values[k] for k in card}, card)
                self.assertEqual(values.keys()-card.keys(), {
                    'level', 'version', 'tnom', 'binunit', 'lmin', 'lmax', 'wmin', 'wmax'})

    def records(self, root):
        directory = Path('models/fit/log/hvt')
        for name in library.RECORDS:
            dest = root/directory/name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT/directory/name, dest)
        shutil.copytree(ROOT/'models/targets/hvt', root/'models/targets/hvt')
        return root/directory

    def test_bins_wrappers_and_symbols_follow_the_same_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.records(root)
            for folder in ('tech', 'devices'):
                shutil.copytree(ROOT/folder, root/folder)
            path = root/'devices/nfet_core.json'
            contract = json.loads(path.read_text())
            contract['parameters']['W']['max'] = 15000
            path.write_text(json.dumps(contract))
            path = root/'devices/hvt/nfet_hvt.json'
            variant = json.loads(path.read_text())
            variant['spice_wrapper'] = 'alternate_nmos_x'
            path.write_text(json.dumps(variant))
            cards = library.render(root)
            out = root/'models/lib'
            out.mkdir()
            for name, content in cards.items():
                (out/name).write_text(content)
                first, = re.findall(r'^\+ wmax=(\S+)', content.split('pfet_hvt')[0], re.M)
                self.assertEqual(float(first), 15e-6)
            sections = symbols.discover(root)
            self.assertIn('alternate_nmos_x', sections[library.GUARDED]['tt']['subckts'])
            symbol = symbols.symbol(symbols.all_contracts(root)['nfet_hvt'], root)
            self.assertIn('@pinlist alternate_nmos_x w=', symbol)
            self.assertIn('zpdk45_W_max=15000', symbol)

    def test_each_record_identity_is_required(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            records = self.records(root)
            for name in library.RECORDS:
                with self.subTest(record=name):
                    path = records/name
                    original = path.read_bytes()
                    path.write_bytes(original+b'\n')
                    with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch: ' + name):
                        library.endpoints(root)
                    path.write_bytes(original)

    def test_unqualified_or_unfinished_selected_records_are_refused(self):
        changes = [('n/verification.toml', '"qualified" = true', '"qualified" = false'),
                   ('n/starts.toml', '"status" = "completed"', '"status" = "failed"'),
                   ('p/verification.json', '"selected": "S0"', '"selected": "S1"'),
                   ('p/results.json', '"status": "COMPLETED"', '"status": "TRUNCATED"')]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            records = self.records(root)
            for name, before, after in changes:
                with self.subTest(record=name):
                    path = records/name
                    original = path.read_text()
                    self.assertIn(before, original)
                    path.write_text(original.replace(before, after, 1))
                    # Even an explicitly re-pinned negative fixture needs qualification.
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    with patch.dict(library.RECORDS, {name: digest}), self.assertRaisesRegex(
                            ValueError, 'unqualified|failed qualification'):
                        library.endpoints(root)
                    path.write_text(original)

    def test_interface_and_guard_witnesses_for_each_polarity(self):
        sections = symbols.discover()
        self.assertEqual(sections[library.DIRECT]['tt']['models'], {'nfet_hvt', 'pfet_hvt'})
        info = sections[library.GUARDED]['tt']
        self.assertEqual(info['models'], set())
        self.assertEqual(set(info['subckts']), {'nfet_hvt_x', 'pfet_hvt_x'})
        rendered = library.render()[library.GUARDED]
        for c in load_contracts().values():
            if c['threshold'] != 'hvt':
                continue
            model = c['spice_wrapper']
            interface = info['subckts'][model]
            self.assertEqual(interface['pins'], ['d', 'g', 's', 'b'])
            self.assertEqual(set(interface['parameters']), set(PARAMETERS) | {'w', 'l', 'nf', 'm'})
            body = rendered.split('.subckt '+model+' ')[1].split('.ends '+model)[0]
            guards = list(libraries.guard_cases(model, Path(library.GUARDED), 'tt', model,
                                                c['parameters']))
            expected = {key+'_'+fault for key in ('wf', 'l', 'nf', 'm') for fault in (
                'below_min', 'above_max', 'not_integer' if key in ('nf', 'm') else 'off_grid')}
            self.assertEqual({g.refusal.removeprefix('zpdk45_refuse_') for g in guards}, expected)
            for cause in expected | {'junction_geometry_partial'}:
                self.assertRegex(body, r'(?m)^Mref_'+cause+r' d g s b zpdk45_refuse_'+cause+r' ')
            self.assertIn('M1 d g s b zpdk45_' + c['spice_model'] +
                          ' w={w} l={l} nf={nf_count} m={m_count}', body)

    def test_missing_hvt_polarity_and_unsupported_sections(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ('devices', 'tech', 'models/lib'):
                shutil.copytree(ROOT/folder, root/folder)
            path = root/'models/lib'/library.GUARDED
            text, count = re.subn(r'(?ms)^\.subckt pfet_hvt_x .*?^\.ends pfet_hvt_x\n',
                                  '', path.read_text())
            self.assertEqual(count, 1)
            path.write_text(text)
            with self.assertRaisesRegex(ValueError, 'hvt section lacks MOS wrappers: pfet_hvt_x'):
                symbols.discover(root)
        discovered = symbols.discover()
        mixed = symbols.mixed_selector(discovered)
        self.assertEqual(mixed.count('[zpdk45_select zpdk45_mc.lib tt zpdk45_hvt_x.lib]'), 1)
        for section in ('ss', 'ff', 'fs', 'sf', 'tt_mc', 'ff_mc', 'ss_mc', 'fs_mc',
                        'sf_mc', 'other_mc', 'SS'):
            with self.assertRaisesRegex(ValueError, 'unsupported mixed Vt section: ' + section):
                symbols.mixed_selector(discovered, section)

    def test_long_leakage_resolution_order_and_ceiling(self):
        for p in 'np':
            values = {'hvt': {}, 'core': {}}
            for row in nominal.target(p)['paired']:
                base, _, operation = row['id'].rpartition('-')
                if operation == 'shift':
                    h, s = .425, .330
                elif operation == 'difference':
                    h, s = 1., 2.
                else:
                    h = dict(Is_A=1e-13, Id_A=2e-13, Ig_A=1e-13, floor_A=1e-15)
                    s = dict(h, Is_A=1e-12)
                values['hvt'][base], values['core'][base] = h, s
            key = p.upper()+'-L-04'
            for fi, hi, si, status in [(1e-15, 1e-13, 1e-12, 'reported'),
                                       (1e-15, 1e-15, 1e-12, 'resolution_limited'),
                                       (1e-15, 1e-13, 1e-15, 'resolution_limited')]:
                values['hvt'][key].update(Is_A=hi, floor_A=fi)
                values['core'][key]['Is_A'] = si
                row = compare(p, values)[key+'-ratio']
                self.assertEqual(row['status'], status)
                self.assertEqual(row['value'], hi/si if status == 'reported' else None)
            for h, s, floor, cause in [(1e-13, 1e-13, 1e-15, 'must be lower'),
                                       (2e-13, 1e-13, 1e-15, 'must be lower'),
                                       (1., 2., 1e-15, 'absolute off-current ceiling'),
                                       (0., 1e-12, 1., 'absolute off-current ceiling')]:
                values['hvt'][key].update(Is_A=h, floor_A=floor)
                values['core'][key]['Is_A'] = s
                with self.assertRaisesRegex(ValueError, cause):
                    compare(p, values)
