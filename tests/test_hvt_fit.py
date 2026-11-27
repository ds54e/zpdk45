# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Nominal HVT fit isolation, row coverage and SVT writer regression."""
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import DEFAULT, Mock, patch

import numpy as np

from generators.klayout.pdk import install_inputs
from models.fit import config, shipped
from models.fit.hvt import inputs, nominal
from models.fit.measure import Measurements
from models.fit.spice import MeasurementError, Simulator
from tests.test_hvt_targets import nominal_fixture, off

ROOT = inputs.ROOT


def residual_rows(spec):
    rows = []
    for row in spec['nominal']:
        key = row['id']
        if key not in ('G-01', 'G-03'):
            rows.extend([key] * (2 if key.endswith(nominal.EDGE_ROWS) else 1))
    return rows


def failing_nominal_fixture(spec):
    prefix = spec['polarity'][0].upper()
    values = nominal_fixture(spec)
    values.update({
        'G-02': 2.2,
        f'{prefix}-S-04': off(0),
        f'{prefix}-L-02': .429,
        f'{prefix}-L-04': off(.004),
        f'{prefix}-L-05': 15.1,
        f'{prefix}-S-09': 181,
        f'{prefix}-P-03': dict(source=1.55, drain=1.0),
    })
    return values


class FitOptionTests(unittest.TestCase):
    def test_named_devices_and_default_decks(self):
        for p in ('n', 'p'):
            sim = Simulator(option='hvt')
            name = p + 'fet_hvt'
            deck = sim.default_deck(p)
            self.assertIn(f'.model {name} {p}mos (', deck)
            self.assertIn(f'm0 d g s 0 {name} ', deck)
            self.assertIn('vd d 0 ' + ('1' if p == 'n' else '-1'), deck)
            self.assertEqual([line.split('=')[0] for line in deck.splitlines() if '=' in line
                              and line.startswith('+')], ['+ level', '+ version', '+ tnom'])
            self.assertNotIn('_core', deck)
            loaded = '\n'.join(sim.circuit(p, {}, [{'l': .05e-6}]))
            self.assertIn(f'.model {name}.1 {p}mos (', loaded)
            self.assertIn(f'm0 d0 g0 s0 0 {name} ', loaded)
            self.assertIn(p + 'fet_core.1', config.model(p, {}))
        for option in ('', 'lvt', None):
            with self.assertRaisesRegex(ValueError, 'option'):
                Simulator(option=option)
            with self.assertRaisesRegex(ValueError, 'option'):
                config.model('n', {}, option=option)
        with self.assertRaisesRegex(ValueError, 'polarity'):
            Simulator(option='hvt').default_deck('x')

    def test_svt_writers_with_installed_contracts(self):
        legacy_digest = 'ed11b650a4220530fdb698ab7129c3879f4016ec1e13979d666ff30a4a5de941'
        expected = (ROOT / 'models/lib/zpdk45.lib').read_bytes()
        self.assertEqual(shipped.render()[0].encode(), expected)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_inputs(root)
            program = """
import hashlib
from pathlib import Path
import sys
kit, source = map(Path, sys.argv[1:])
sys.path[:0] = [str(kit), str(source)]
from generators.pcells import contracts
assert Path(contracts.__file__).is_relative_to(kit)
from models.fit import config, shipped
fixed = config.FIXED_INPUTS
config.ROOT = kit
for p in ('n', 'p'):
    name = p + 'fet_hvt'
    relative = Path('devices/hvt') / (name + '.json')
    assert (kit / relative).read_bytes() == (source / relative).read_bytes()
    assert config.model_spec(p, 'hvt')[0] == name
print(hashlib.sha256(config.library(fixed).encode()).hexdigest())
assert shipped.render()[0].encode() == (source / 'models/lib/zpdk45.lib').read_bytes()
"""
            result = subprocess.run([sys.executable, '-IB', '-c', program, root, ROOT],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), legacy_digest)

    def test_top_level_width_declarations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_inputs(root)
            fixed = config.FIXED_INPUTS
            with patch.object(config, 'ROOT', root):
                original = config.library(fixed)
                hvt = root / 'devices/nfet_hvt.json'
                hvt.write_text(json.dumps({'width_semantics': 'per_finger'}))
                self.assertEqual(config.library(fixed), original)
                hvt.write_text(json.dumps({'width_semantics': 'total'}))
                with self.assertRaisesRegex(ValueError, 'per_finger'):
                    config.library(fixed)

    def test_hvt_contract_polarity_and_threshold(self):
        for p, opposite in [('n', 'p'), ('p', 'n')]:
            name = p + 'fet_hvt'
            contract = config._hvt_contracts(ROOT)[name]
            for field, wrong in [('core', opposite + 'fet_core'), ('threshold', 'svt')]:
                with self.subTest(name=name, field=field), patch.object(
                    config, '_hvt_contracts', return_value={name: {**contract, field: wrong}}
                ), self.assertRaisesRegex(ValueError, 'HVT contract polarity or threshold differs'):
                    config.model_spec(p, 'hvt')

    def test_hvt_refuses_legacy_fixed_inputs(self):
        for p in ('n', 'p'):
            with self.assertRaisesRegex(ValueError, 'legacy fixed inputs require SVT'):
                config.model(p, config.FIXED_INPUTS[p], option='hvt', check_fixed=True)

    def test_fixed_oxide_rejects_equivalent_thickness_at_another_permittivity(self):
        defaults = dict(epsrox=3.9, toxp=1.5e-9, toxe=2e-9, toxm=2e-9)
        # Doubling the permittivity and all thicknesses preserves both oxide ratios.
        card = {key: 2 * value for key, value in defaults.items()}
        sim = Mock(option='hvt')
        sim.ac.return_value = [[1e-12, 0, 2e-12, 0]]
        sim.point.return_value = [0.] * 6
        rows = [r for r in nominal.target('n')['nominal'] if r['id'] in ('G-01', 'G-03')]
        oxide_target = {'nominal': rows}
        # Run the real geometry and row mapping with only the two oxide rows.
        with patch.object(nominal, 'target', return_value=oxide_target), patch.multiple(
            Measurements, iv=DEFAULT, resistance=DEFAULT, parasitics=DEFAULT
        ):
            reference = nominal.measure(sim, 'n', {}, defaults=defaults)
            self.assertEqual(nominal.criteria.check_nominal(oxide_target, reference), [])
            with self.assertRaisesRegex(ValueError, 'G-01: EPSROX must be exactly 3[.]9'):
                nominal.measure(sim, 'n', card, defaults=defaults)

    def test_nominal_iv_off_currents_and_temperature(self):
        vg = np.linspace(0, 1, 201)
        for p, sign in [('n', 1), ('p', -1)]:
            sim = Mock(spec=Simulator)

            def sweep(polarity, parameters, devices, *, vd, temp):
                magnitude = 1e-9 * vd + 4e-6 * vg
                return sign * np.column_stack((
                    vg, np.full_like(vg, vd),
                    magnitude, -1.25 * magnitude, .25 * magnitude,
                    2 * magnitude, -3 * magnitude, magnitude,
                ))

            sim.dc.side_effect = sweep
            sim.point.return_value = [1e-6, -1.25e-6, .25e-6]
            bench = Measurements(sim, p, {})
            bench.values['G-04'] = 20  # Cinv, in fF/µm², for mobility extraction.
            bench.iv(nominal_only=True)
            self.assertEqual([call.kwargs for call in sim.dc.call_args_list],
                             [dict(vd=.05, temp=27), dict(vd=1, temp=27)])
            sim.point.assert_called_once()
            self.assertEqual(sim.point.call_args.args[-1], 27)
            self.assertEqual(bench.errors, {})
            self.assertGreater(bench.required_value(p.upper() + '-L-07'), 0)
            self.assertEqual(bench.off_points, {
                p.upper() + '-S-04': dict(Is_A=sign * 1e-9, Id_A=-sign * 1.25e-9,
                                          Ig_A=sign * .25e-9, floor_A=1e-15),
                p.upper() + '-L-04': dict(Is_A=sign * 2e-9, Id_A=-sign * (3 * 1e-9),
                                          Ig_A=sign * 1e-9, floor_A=1e-15),
            })
            # Without Cinv only the nominal mobility row has a dependency error.
            del bench.values['G-04']
            bench.iv(nominal_only=True)
            self.assertEqual(set(bench.errors), {p.upper() + '-L-07'})

    def test_nonfinite_residual(self):
        row = next(r for r in nominal.target('n')['nominal'] if r['id'] == 'N-L-02')
        for value in (float('nan'), float('inf'), -float('inf'), True):
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError, 'N-L-02: missing or nonfinite measurement'
            ):
                nominal._residual(row, value, {})
        values = nominal_fixture(nominal.target('n'))
        with self.assertRaisesRegex(ValueError, 'nonfinite HVT objective residual'):
            nominal.score('n', {**values, 'G-02': sys.float_info.max})

    def test_nominal_objective_and_missing_rows(self):
        for p in ('n', 'p'):
            spec = nominal.target(p)
            values = nominal_fixture(spec)
            good = nominal.score(p, values)
            self.assertEqual(good['failed_rows'], [])
            self.assertEqual(len(good['residuals']), 25)  # 23 minus two fixed, plus four second edges.
            for key in values:
                with self.subTest(missing=key), self.assertRaisesRegex(ValueError, key):
                    nominal.score(p, {k: v for k, v in values.items() if k != key})
            ion = p.upper() + '-S-03'
            row = next(r for r in spec['nominal'] if r['id'] == ion)
            changed = nominal.score(p, {**values, ion: row['acceptance']['max'] * 1.1})
            self.assertEqual(changed['failed_rows'], [ion])
            self.assertGreater(max(changed['residuals']), 1)
            self.assertEqual(nominal.score(p, {**values, ion + '-difference': 1}), good)
            access = p.upper() + '-S-09'
            overshoot = nominal.score(p, {**values, access: values[access] + 1})
            self.assertEqual(overshoot['failed_rows'], [access])
            self.assertNotEqual(overshoot['residuals'], good['residuals'])
            for key in ('G-01', 'G-03'):
                with self.assertRaisesRegex(ValueError, key):
                    nominal.score(p, {**values, key: 0})

    def test_zero_margin_preserves_residual_bytes(self):
        # Hashes of all three vectors from the original objective.
        for polarity, digest in (
            ('n', '5cea3c5ddfe7f87052253852d0011b639d46deb29397f34c70a533051d1549c5'),
            ('p', 'f335e97aff4848b45e66a60bb687c47441ce2f1a4ad9e57bd946ec263a438261'),
        ):
            with self.subTest(polarity=polarity):
                spec = nominal.target(polarity)
                passing = nominal_fixture(spec)
                # With the passing thresholds, the reported DIBL sets the L-05 residual.
                reported_dibl_failure = {**passing, f'{polarity.upper()}-L-05': 15.1}
                original_bytes = bytearray()
                for values in (passing, failing_nominal_fixture(spec), reported_dibl_failure):
                    default = nominal.score(polarity, values)['residuals']
                    explicit = nominal.score(polarity, values, margin=0)['residuals']
                    self.assertEqual(struct.pack('!25d', *explicit), struct.pack('!25d', *default))
                    original_bytes.extend(struct.pack('!25d', *explicit))
                self.assertEqual(hashlib.sha256(original_bytes).hexdigest(), digest)

    def test_margin_moves_nominal_aims_with_original_scales(self):
        for polarity in ('n', 'p'):
            prefix = polarity.upper()
            spec = nominal.target(polarity)
            values = nominal_fixture(spec)
            slots = residual_rows(spec)
            leakage_key = f'{prefix}-L-04'
            ceiling = next(row['acceptance']['max'] for row in spec['nominal']
                           if row['id'] == leakage_key)
            for suffix, probes in (
                ('L-02', ((.431, 0), (.43075, 0), (.43, .05))),
                ('L-04', ((.94 * ceiling, 0), (.95 * ceiling, 0), (ceiling, -math.log10(.95)))),
                ('L-05', ((14, 0), (14.25, 0), (15, .05))),
                ('S-09', ((175.5, -.05), (177.75, 0), (180, .05))),
            ):
                key = f'{prefix}-{suffix}'
                for value, expected in probes:
                    with self.subTest(row=key, value=value):
                        actual = {**values, key: off(value) if key == leakage_key else value}
                        result = nominal.score(polarity, actual, margin=.05)
                        self.assertAlmostEqual(result['residuals'][slots.index(key)], expected)

            # The reported long DIBL is below the objective aim. The DIBL
            # derived from the thresholds is above it, but within acceptance.
            derived = nominal.score(polarity, {**values, f'{prefix}-L-02': .431}, margin=.05)
            self.assertEqual(derived['failed_rows'], [])
            self.assertAlmostEqual(derived['residuals'][slots.index(f'{prefix}-L-05')],
                                   (14 / .95 - 14.25) / 15)

    def test_margin_moves_edge_centres_with_ceiling_and_factor_scales(self):
        lower_edge = dict(id='lower', acceptance=dict(kind='band', min=10, max=60, ceiling=15, centre=10))
        self.assertAlmostEqual(nominal._residual(lower_edge, 10.25, {}, margin=.05), 0)
        self.assertAlmostEqual(nominal._residual(lower_edge, 10, {}, margin=.05), -.05)
        upper_edge = dict(id='upper', acceptance=dict(kind='band', min=1, max=9, centre=9))
        self.assertAlmostEqual(nominal._residual(upper_edge, 8.6, {}, margin=.05), 0)
        self.assertAlmostEqual(nominal._residual(upper_edge, 9, {}, margin=.05),
                               math.log(9 / 8.6) / math.log(3))

    def test_margin_keeps_frozen_verdicts_and_other_residuals(self):
        for polarity in ('n', 'p'):
            prefix = polarity.upper()
            spec = nominal.target(polarity)
            slots = residual_rows(spec)
            affected = {f'{prefix}-{suffix}' for suffix in ('L-02', 'L-04', 'L-05', 'S-09')}
            bad_rows = [f'{prefix}-{suffix}' for suffix in
                        ('S-04', 'L-02', 'L-04', 'L-05', 'S-09', 'P-03')]
            near_limits = {
                **nominal_fixture(spec),
                f'{prefix}-L-02': .43075,
                f'{prefix}-L-04': off(.0032),
                f'{prefix}-L-05': 15,
                f'{prefix}-S-09': 180,
            }
            for values, failures in (
                (near_limits, []),
                ({**near_limits, f'{prefix}-L-02': .43}, [f'{prefix}-L-05']),
                (failing_nominal_fixture(spec), bad_rows),
            ):
                baseline = nominal.score(polarity, values)
                for margin in (0, .05, .5, .999):
                    with self.subTest(polarity=polarity, failures=failures, margin=margin):
                        result = nominal.score(polarity, values, margin=margin)
                        self.assertEqual(result['failed_rows'], failures)
                        for key, before, after in zip(slots, baseline['residuals'],
                                                      result['residuals'], strict=True):
                            if key not in affected:
                                self.assertEqual(after.hex(), before.hex(), key)

    def test_invalid_margin_is_refused(self):
        values = nominal_fixture(nominal.target('n'))
        for margin in (-.01, 1, 1.1, float('nan'), float('inf'), True, None):
            with self.subTest(margin=margin), self.assertRaisesRegex(ValueError, 'margin'):
                nominal.score('n', values, margin=margin)

    def test_edge_currents_resolution_and_threshold_relative_bounds(self):
        p = 'p'
        values = nominal_fixture(nominal.target(p))
        key = 'P-P-05'
        for edge in ('source', 'drain'):
            with self.subTest(edge=edge):
                changed = {**values, key: {**values[key], edge: .3}}
                self.assertEqual(nominal.score(p, changed)['failed_rows'], [key])
            with self.assertRaisesRegex(ValueError, key):
                nominal.score(p, {**values, key: {edge: .2}})
        key = 'P-L-04'
        point = dict(Is_A=0, Id_A=3e-8, Ig_A=3e-8, floor_A=1e-15)
        self.assertEqual(nominal.score(p, {**values, key: point})['failed_rows'], [])
        for field in point:
            with self.subTest(missing=field), self.assertRaisesRegex(ValueError, field):
                nominal.score(p, {**values, key: {k: v for k, v in point.items() if k != field}})
        point['floor_A'] = 1e-11
        self.assertEqual(nominal.score(p, {**values, key: point})['failed_rows'], [key])
        point['floor_A'] = 2e-9
        unresolved = nominal.score(p, {**values, 'P-S-04': point})
        self.assertEqual(unresolved['failed_rows'], ['P-S-04'])
        self.assertIn(nominal.MEASUREMENT_ERROR_RESIDUAL, unresolved['residuals'])
        boundary = nominal.score(p, {**values, 'P-L-02': .430})
        self.assertEqual(boundary['failed_rows'], ['P-L-05'])
        below = nominal.score(p, {**values, 'P-L-02': .425})
        self.assertEqual(set(below['failed_rows']), {'P-L-05', 'P-L-02'})

    def test_measurement_mapping(self):
        for p in ('n', 'p'):
            spec = nominal.target(p)
            expected = nominal_fixture(spec)
            keys = [row['id'] for row in spec['nominal']]
            bench, source = Mock(), Mock()
            bench.execution_errors = source.execution_errors = []
            bench.card_values = {'toxp': 1.5e-9, 'toxe': 2e-9, 'epsrox': 3.9}
            bench.values = {key: value for key, value in expected.items()}
            bench.off_points = {k: expected[k] for k in keys if k.endswith(nominal.OFF_ROWS)}
            for key in keys:
                if key.endswith(nominal.EDGE_ROWS):
                    expected[key] = dict(source=.12, drain=.09)
                    bench.values[key] = .09
            bench.required_value.side_effect = bench.values.__getitem__
            source.required_value.return_value = .12
            with patch.object(nominal, 'Measurements', side_effect=[bench, source]):
                actual = nominal.measure(Simulator(option='hvt'), p, {})
            for key in keys:
                if key == 'G-03':
                    self.assertAlmostEqual(actual[key], expected[key])
                else:
                    self.assertEqual(actual[key], expected[key])
            self.assertEqual(list(actual), keys)
            bench.iv.assert_called_once_with(nominal_only=True)
            source.parasitics.assert_called_once_with(exchanged=True)
            with self.assertRaisesRegex(ValueError, 'HVT simulator'):
                nominal.measure(Simulator(), p, {})
            for key in tuple(bench.off_points):
                with self.subTest(missing=key), patch.object(
                    nominal, 'Measurements', side_effect=[bench, source]
                ), patch.object(bench, 'off_points', {k: v for k, v in bench.off_points.items() if k != key}):
                    with self.assertRaisesRegex(ValueError, key + ': missing off point'):
                        nominal.measure(Simulator(option='hvt'), p, {})
            for failed in (bench, source):
                with patch.object(nominal, 'Measurements', side_effect=[bench, source]), patch.object(
                    failed, 'execution_errors', ['bench failed']
                ), self.assertRaisesRegex(MeasurementError, 'bench failed'):
                    nominal.measure(Simulator(option='hvt'), p, {})


class HvtEntryPointTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'kit'
        for relative in set(inputs.current_paths(inputs.declared('n'))) | set(inputs.current_paths(inputs.declared('p'))):
            dest = self.root / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, dest)
        # Fake just the version banner and showmod output. Native execution is
        # checked separately. Let this fixture also run on newer host Pythons.
        lock = self.root / 'env/tools.lock.json'
        data = json.loads(lock.read_text())
        next(r for r in data['inputs'] if r['name'] == 'python')['version'] = '%d.%d' % sys.version_info[:2]
        lock.write_text(json.dumps(data))
        self.prefix = self.root / 'build/tools'
        exe = self.prefix / 'bin/ngspice'
        exe.parent.mkdir(parents=True)
        exe.write_text(
            '#!/bin/sh\n'
            'case "$*" in\n'
            '  "-n -Dno_spinit --version") echo ngspice-44.2 ;;\n'
            '  "-n -Dno_spinit -b bench.cir") echo "toxe 3e-9\ntoxp 3e-9\nepsrox 3.9\nvth0 0.7" ;;\n'
            '  *) echo "Unexpected simulator arguments: $*" >&2; exit 2 ;;\n'
            'esac\n'
        )
        exe.chmod(0o755)

    def launch(self, *args, prefix=True):
        env = {**os.environ, 'PYTHONPATH': '', 'TOOLS_PREFIX': str(self.prefix)}
        if not prefix:
            del env['TOOLS_PREFIX']
        return subprocess.run([sys.executable, '-B', '-m', 'models.fit.hvt', *args],
                              cwd=self.root, text=True, capture_output=True, timeout=15,
                              env=env)

    def assert_refused(self, reason, *args, prefix=True):
        run = self.launch('--polarity', 'n', *args, prefix=prefix)
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn(reason, run.stderr)
        self.assertFalse(list(self.root.rglob('executions.jsonl')))

    def test_fresh_inputs_and_separate_runs(self):
        for p in ('n', 'p', 'n'):
            run = self.launch('--polarity', p)
            self.assertEqual(run.returncode, 0, run.stderr)
            output = self.root / run.stdout.strip()
            self.assertEqual(output.parent, self.root / 'build/model-fit/hvt' / p)
            record = json.loads((output / 'defaults.json').read_text())
            self.assertEqual(record['model'], p + 'fet_hvt')
            self.assertEqual(record['inputs_sha256'].keys(), set(inputs.current_paths(inputs.declared(p))))
            self.assertEqual(len(record['nominal_rows']), 23)
            self.assertEqual(record['defaults']['toxp'], 3e-9)
            self.assertEqual((output / 'default.cir').read_text(), Simulator(option='hvt').default_deck(p))
        self.assertEqual(len(list((self.root / 'build/model-fit/hvt/n').glob('*/defaults.json'))), 2)

    def test_unknown_option_and_checkpoint(self):
        checkpoint = self.root / 'build/model-fit/fit-n-S0.json'
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text(json.dumps(dict(option='svt', polarity='n', status='COMPLETED')))
        for args, reason in [(('--option', 'lvt'), 'unrecognized'),
                             (('--checkpoint', str(checkpoint)), 'cannot take a checkpoint')]:
            with self.subTest(args=args):
                self.assert_refused(reason, *args)

    def test_inventory_refuses_stale_target_and_criteria(self):
        for name in (inputs.FROZEN + 'nmos.json', inputs.CRITERIA):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(original + b'\n')
                self.assert_refused('ValueError: stale frozen input ' + name)
                path.write_bytes(original)

    def test_inventory_requires_listed_digest(self):
        sums = self.root / inputs.FROZEN / 'SHA256SUMS'
        lines = sums.read_text().splitlines(keepends=True)
        for name in (inputs.FROZEN + 'nmos.json', inputs.CRITERIA):
            with self.subTest(name=name):
                sums.write_text(''.join(line for line in lines if line.split()[1] != name))
                self.assert_refused('ValueError: stale frozen input ' + name)

    def test_missing_tool_prefix(self):
        self.assert_refused('TOOLS_PREFIX is required for the pinned ngspice runtime', prefix=False)

    def test_unpinned_python(self):
        lock = self.root / 'env/tools.lock.json'
        data = json.loads(lock.read_text())
        next(r for r in data['inputs'] if r['name'] == 'python')['version'] = '0.0'
        lock.write_text(json.dumps(data))
        self.assert_refused('pinned Python 0.0 required')

    def test_symlinked_output_directory(self):
        outside = self.root.parent / 'other-output'
        outside.mkdir()
        (self.root / 'build/model-fit').symlink_to(outside, target_is_directory=True)
        self.assert_refused('HVT output directory must be inside the build tree')
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_input(self):
        original = self.root / 'tech/rules.json'
        copy = self.root.parent / 'rules.json'
        original.rename(copy)
        original.symlink_to(copy)
        self.assert_refused('ValueError: symlink in HVT input list')

    def test_guard_refuses_writes_to_library_and_declared_input(self):
        library = self.root / 'models/lib/zpdk45.lib'
        library.parent.mkdir()
        library.write_text('library fixture\n')
        module = self.root / 'models/fit/config.py'
        source = module.read_text()
        for path in (library, self.root / 'tech/rules.json'):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                module.write_text(source + f"\nopen({str(path)!r}, 'w').close()\n")
                self.assert_refused('PermissionError: unlisted HVT fit input or output: ' + path.name)
                self.assertEqual(path.read_bytes(), original)

    def test_unlisted_import_time_and_runtime_inputs_are_refused(self):
        forbidden = 'models/targets/nmos.json'
        (self.root / forbidden).write_text('[]')
        outside = self.root.parent / 'other-target.json'
        outside.write_text('[]')
        for name, statement in [('config.py', f"open('{forbidden}').read()\n"),
                                ('spice.py', f"        open({str(outside)!r}).read()\n")]:
            file = self.root / 'models/fit' / name
            source = file.read_text()
            file.write_text(source + statement if name == 'config.py' else
                            source.replace('    def version(self):\n', '    def version(self):\n' + statement))
            run = self.launch('--polarity', 'n')
            self.assertNotEqual(run.returncode, 0)
            self.assertIn('unlisted HVT fit input', run.stderr)
            file.write_text(source)
