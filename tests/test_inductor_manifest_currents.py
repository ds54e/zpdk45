# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the packaged typical spiral benches against their DC resistances."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = 'ind_spiral'
SECTION = 'typ'
BENCH = 'dc_current'
DEFAULT = 'ind_spiral__typ__default__dc_current.cir'
MAXIMUM = 'ind_spiral__typ__maximum_span_turns__dc_current.cir'
GEOMETRIES = {DEFAULT: 'default', MAXIMUM: 'maximum_span_turns'}


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class InductorManifestCurrentsTests(unittest.TestCase):
    def records_by_filename(self, manifest, dimensions):
        by_basename = {
            filename: [record for record in manifest
                       if Path(record.get('file') or '').name == filename]
            for filename in GEOMETRIES
        }
        typical = [record for record in manifest
                   if (record.get('contract'), record.get('section'), record.get('bench'))
                   == (CONTRACT, SECTION, BENCH)]
        for filename, label in GEOMETRIES.items():
            self.assertEqual(len(by_basename[filename]), 1, f'{filename}: manifest basename count')
            files = [record.get('file') for record in typical if record.get('geometry_label') == label]
            self.assertEqual(files, [filename], f'{filename}: typical {label} identity')
        self.assertCountEqual([record.get('file') for record in typical], GEOMETRIES.keys())

        records = {filename: matches[0] for filename, matches in by_basename.items()}
        for filename, record in records.items():
            for field in ('geometry', 'values'):
                with self.subTest(filename=filename, field=field):
                    actual = {key: Decimal(str(value)) for key, value in record.get(field, {}).items()}
                    self.assertEqual(actual, dimensions[filename])
        return records

    def bound_discrepancies(self, records, expected):
        discrepancies = {}
        for filename, fields in expected.items():
            saved = records[filename].get('response_bound', {})
            fields_differing = set()
            for key, value in fields.items():
                saved_value = saved.get(key)
                if saved_value != value or (key in ('sweep', 'column') and type(saved_value) is not int):
                    fields_differing.add(key)
            if fields_differing:
                discrepancies[filename] = fields_differing
        return discrepancies

    def assert_endpoint_verdicts(self, records, traces, accepted, phase):
        from checks.schematic.waveforms import assess

        for filename, record in records.items():
            for trace_filename, trace in traces.items():
                with self.subTest(phase=phase, filename=filename, trace=trace_filename):
                    expected = [] if trace_filename == accepted[filename] else ['response_bound']
                    self.assertEqual(assess(0, '', [trace], record), expected)

    def test_packaged_typical_current_bounds(self):
        from generators.klayout.release import device_contracts
        from generators.pcells.inductor import ind_spiral
        from generators.symbols.schematic import install
        from models.passive.generate import Inputs
        from models.passive.inductor import resistance

        data = Inputs(ROOT)
        parameters = device_contracts(ROOT)[CONTRACT]['parameters']
        minimum = {key: data.geometry.resolve(spec['min']) for key, spec in parameters.items()}
        maximum = dict(minimum, DOUT=data.geometry.resolve(parameters['DOUT']['max']),
                       N=data.geometry.resolve(parameters['N']['max']))
        dimensions = {DEFAULT: minimum, MAXIMUM: maximum}

        expected = {}
        traces = {}
        for filename, geometry in dimensions.items():
            coil = ind_spiral(root=ROOT, **{key: float(value) for key, value in geometry.items()})
            current = 1 / resistance(data, coil)
            expected[filename] = dict(nominal=current, minimum=current / 10, maximum=current * 10,
                                      factor=10, sweep=0, column=1)
            voltages = [index / 100 for index in range(101)]
            traces[filename] = 'v-sweep value_out\n' + ''.join(
                f'{voltage:.17g} {voltage * current:.17g}\n' for voltage in voltages)

        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        kit = Path(self.enterContext(TemporaryDirectory(prefix='spiral-manifest-', dir=build)))
        install(kit, root=ROOT)
        benches = kit / 'libs.tech/ngspice/testbench/zpdk45'
        manifest = benches / 'manifest.json'
        original = manifest.read_bytes()
        clean = json.loads(original)
        decks = {filename: (benches / filename).read_bytes() for filename in GEOMETRIES}
        matching = {filename: filename for filename in GEOMETRIES}
        exchanged = {DEFAULT: MAXIMUM, MAXIMUM: DEFAULT}
        drift = {'nominal', 'minimum', 'maximum'}

        def compare_clean(phase):
            records = self.records_by_filename(json.loads(manifest.read_bytes()), dimensions)
            self.assertEqual(self.bound_discrepancies(records, expected), {}, phase)
            self.assert_endpoint_verdicts(records, traces, matching, phase)

        compare_clean('clean package')
        for replacements, phase in ((exchanged, 'exchanged bounds'),
                                    ({DEFAULT: MAXIMUM}, 'one-way copy')):
            modified = deepcopy(clean)
            records = self.records_by_filename(modified, dimensions)
            originals = self.records_by_filename(clean, dimensions)
            for filename, donor in replacements.items():
                records[filename]['response_bound'] = originals[donor]['response_bound']

            try:
                manifest.write_text(json.dumps(modified, indent=2) + '\n')
                reopened = json.loads(manifest.read_bytes())
                records = self.records_by_filename(reopened, dimensions)
                self.assertEqual(self.bound_discrepancies(records, expected),
                                 {filename: drift for filename in replacements}, phase)
                for filename, saved in decks.items():
                    self.assertEqual((benches / filename).read_bytes(), saved, f'{phase}: {filename}')
                self.assert_endpoint_verdicts(records, traces, matching | replacements, phase)
                for filename in replacements:
                    records[filename]['response_bound'] = originals[filename]['response_bound']
                self.assertEqual(reopened, clean, f'{phase}: other manifest fields changed')
            finally:
                manifest.write_bytes(original)
            compare_clean(f'restored after {phase}')

        modified = deepcopy(clean)
        records = self.records_by_filename(modified, dimensions)
        records[DEFAULT]['response_bound'].update(sweep=False, column=True)
        reopened = json.loads(json.dumps(modified))
        records = self.records_by_filename(reopened, dimensions)
        self.assertEqual(self.bound_discrepancies(records, expected),
                         {DEFAULT: {'sweep', 'column'}}, 'boolean response indices')
