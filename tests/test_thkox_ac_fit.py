# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Clean-room boundaries, geometry, benches and fit method without EDA tools."""
import ast
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks.models.thkox import ac_criteria, ac_grid, check
from checks.status_inputs import input_digests
from generators.klayout import release
from models.fit import junction_geometry
from models.fit.thkox import nominal
from models.fit.thkox.ac13 import bench, inputs, search
from models.fit.thkox.ac13 import __main__ as entry


AC_ATTRIBUTES = {
    'read_fit', 'band', 'accepts', 'bias_residual_ok', 'deembed_gds', 'cdb_accepted',
    'frequency_consistent', 'OBSERVABLES', 'DRAIN_EXTENSION_M', 'MANIFEST_SHA256',
    'BIAS_CURRENT_RELATIVE', 'BIAS_UNIT_CURRENT_FLOOR_A', 'BIAS_VOLTAGE_RESIDUAL_V',
    'LOAD_RELATIVE', 'LOAD_ADMITTANCE_FLOOR_S', 'FREQUENCIES_HZ', 'FREQUENCY_RELATIVE',
    'TEMPERATURE_RELATIVE', 'CONSISTENCY_FLOOR_FRACTION', 'CDB_SATURATION_RELATIVE',
}
CHILD = '''
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from models.fit.thkox.ac13 import inputs

polarity, output, action, *names = sys.argv[1:]
inputs.guard(polarity, Path(output), Path(sys.executable).resolve())
if action == 'read':
    try:
        (inputs.ROOT / names[0]).read_bytes()
    except PermissionError as exc:
        sys.exit(inputs.diagnostic(exc))
else:
    rows, _, calls = inputs.load(polarity)
    assert len(rows) == 480 and calls == []
    from checks.models.thkox import ac_criteria
    for name in inputs.GENERATORS:
        try:
            getattr(ac_criteria, name)(None)
        except RuntimeError as exc:
            assert str(exc).endswith(name)
        else:
            raise AssertionError(name)
    assert calls == list(inputs.GENERATORS)
'''
REAL_CHILD = '''
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from models.fit.thkox.ac13 import __main__ as entry

output, holdout = sys.argv[1:]
load = entry.inputs.load
def attempt_holdout(polarity):
    Path(holdout).read_bytes()
    return load(polarity)
entry.inputs.load = attempt_holdout
sys.argv = ['ac13', '--polarity', 'n', '--mode', 'inventory',
            '--child', output, str(Path(sys.executable).resolve())]
sys.exit(entry.main())
'''


class InputBoundaryTests(unittest.TestCase):
    def child(self, polarity, action, *args):
        parent = inputs.ROOT / inputs.RUN_ROOT
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='guard-test-', dir=parent) as output:
            return subprocess.run([sys.executable, '-I', '-B', '-c', CHILD, polarity, output, action, *args],
                                  cwd=inputs.ROOT, capture_output=True, text=True, timeout=15)

    def refused(self, name, polarity='n'):
        proc = self.child(polarity, 'read', str(name))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stderr.strip(), f'unlisted ac13 fit input or output: {Path(name).name}')

    def test_refuses_n_holdout(self):
        self.refused(inputs.AC_ROOT + '/n-holdout.json')

    def test_refuses_p_holdout(self):
        self.refused(inputs.AC_ROOT + '/p-holdout.json')

    def test_real_child_installs_guard_before_loading(self):
        parent = inputs.ROOT / inputs.RUN_ROOT
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='inventory-n-guard-test-', dir=parent) as output:
            holdout = inputs.ROOT / inputs.AC_ROOT / 'n-holdout.json'
            proc = subprocess.run([sys.executable, '-I', '-B', '-c', REAL_CHILD, output, str(holdout)],
                                  cwd=inputs.ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stderr.strip(), f'ac13: unlisted ac13 fit input or output: {holdout.name}')

    def test_refuses_opposite_fit(self):
        for p, opposite in ('np', 'pn'):
            with self.subTest(polarity=p):
                self.refused(inputs.fit_table(opposite), p)

    def test_refuses_opposite_dc(self):
        for p, opposite in ('np', 'pn'):
            with self.subTest(polarity=p):
                self.refused(inputs.dc_table(opposite), p)

    def test_refuses_comparison(self):
        self.refused('models/targets/thkox/comparison.json')

    def test_refuses_installed_model_library(self):
        self.refused('models/lib/zpdk45.lib')

    def test_refuses_fit_logs(self):
        self.refused('models/fit/log/thkox/n/fit.yaml')

    def test_refuses_earlier_fit_output(self):
        parent = inputs.ROOT / inputs.RUN_ROOT
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='earlier-test-', dir=parent) as previous:
            receipt = Path(previous) / 'receipt.json'
            receipt.write_text('{}')
            self.refused(receipt)

    def test_refuses_other_repository_files(self):
        self.refused('tech/kit.json')

    def test_guard_allows_only_own_frozen_tables(self):
        for p in 'np':
            with self.subTest(polarity=p):
                for path in (inputs.fit_table(p), inputs.dc_table(p)):
                    proc = self.child(p, 'read', path)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                proc = self.child(p, 'disabled')
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_complete_generator_trap_inventory(self):
        self.assertEqual(inputs.GENERATORS,
                         ('reference_row', 'reference_table', '_channel', '_calibrate', '_junction', 'JUNCTION'))

    def test_manifest_pin_precedes_any_payload_reads(self):
        def corrupted(path):
            self.assertEqual(path, inputs.ROOT / inputs.AC_MANIFEST)
            return b'corrupt manifest'
        with patch.object(Path, 'read_bytes', corrupted):
            with self.assertRaisesRegex(ValueError, 'independent fit pin'):
                inputs.verify('n')

    def test_selected_bytes_only_and_corrupted_payload(self):
        original = Path.read_bytes
        for p in 'np':
            with self.subTest(polarity=p):
                permitted = inputs.COMMON | {inputs.AC_MANIFEST, inputs.DC_MANIFEST, inputs.DC_CRITERIA,
                                             inputs.fit_table(p), inputs.dc_table(p)}
                reads = []
                def recording(path):
                    name = path.relative_to(inputs.ROOT).as_posix()
                    reads.append(name)
                    self.assertIn(name, permitted)
                    return original(path)
                with patch.object(Path, 'read_bytes', recording):
                    inputs.verify(p)
                self.assertCountEqual(reads, permitted)
                for changed in (inputs.fit_table(p), inputs.dc_table(p), inputs.DC_CRITERIA):
                    def corrupted(path):
                        data = recording(path)
                        return data + b'\n' if path == inputs.ROOT / changed else data
                    with patch.object(Path, 'read_bytes', corrupted):
                        with self.assertRaisesRegex(ValueError, re.escape(changed)):
                            inputs.verify(p)

    def test_signed_criteria_pin_is_zeroed_once(self):
        original = Path.read_bytes
        def wrong_embedded_pin(path):
            data = original(path)
            if path == inputs.ROOT / inputs.AC_CRITERIA:
                return data.replace(inputs.MANIFEST_SHA256.encode(), b'0' * 64, 1)
            return data
        with patch.object(Path, 'read_bytes', wrong_embedded_pin):
            with self.assertRaisesRegex(ValueError, 'one matching embedded'):
                inputs.verify('p')

    def test_load_rejects_corrupted_selected_payload(self):
        target = inputs.ROOT / inputs.fit_table('n')
        read_bytes = Path.read_bytes

        def corrupted(path):
            content = read_bytes(path)
            return content + b'\n' if path == target else content

        with patch.object(Path, 'read_bytes', corrupted), patch.object(ac_criteria, 'read_fit') as read_fit:
            with self.assertRaisesRegex(ValueError, re.escape(inputs.fit_table('n'))):
                inputs.load('n')
            read_fit.assert_not_called()

    def test_rejects_dc_criteria_with_matching_but_altered_manifest(self):
        criteria, manifest = (inputs.ROOT / name for name in (inputs.DC_CRITERIA, inputs.DC_MANIFEST))
        read_bytes = Path.read_bytes
        changed = criteria.read_bytes() + b'\n# altered criteria\n'
        original_manifest = manifest.read_bytes()
        pinned = inputs.parse_manifest(original_manifest)[inputs.DC_CRITERIA]
        altered_manifest = original_manifest.replace(
            f'{pinned}  {inputs.DC_CRITERIA}'.encode(), f'{sha256(changed).hexdigest()}  {inputs.DC_CRITERIA}'.encode(), 1)
        self.assertNotEqual(altered_manifest, original_manifest)
        replacements = {criteria: changed, manifest: altered_manifest}

        def tampered(path):
            return replacements[path] if path in replacements else read_bytes(path)

        with patch.object(Path, 'read_bytes', tampered):
            with self.assertRaisesRegex(ValueError, 'DC manifest digest differs'):
                inputs.verify('n')

    def assert_fit_source(self, source, filename):
        tree = ast.parse(source)
        references = {'ac_criteria', 'ac_grid'}
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in references:
                parent = parents[node]
                if isinstance(parent, ast.Attribute) and parent.value is node:
                    self.assertIn(parent.attr, AC_ATTRIBUTES)
                else:
                    self.assertTrue(
                        filename == 'inputs.py' and node.id == 'ac_criteria' and isinstance(parent, ast.Call)
                        and isinstance(parent.func, ast.Name) and parent.func.id == 'setattr'
                        and parent.args[0] is node,
                        f'bare {node.id} reference in {filename}:{node.lineno}',
                    )
            if isinstance(node, ast.Import):
                self.assertFalse({'numpy', 'scipy', 'random'} & {a.name.split('.')[0] for a in node.names})
                self.assertFalse(any(part in a.name.split('.') for a in node.names for part in references))
            if isinstance(node, ast.ImportFrom):
                module = (node.module or '').split('.')
                self.assertNotIn(module[0], ('numpy', 'scipy', 'random'))
                self.assertFalse(references.intersection(module))
                for alias in node.names:
                    if alias.name in references:
                        self.assertIsNone(alias.asname)

    def test_package_source_uses_only_fit_reader_and_acceptance_attributes(self):
        for path in sorted((inputs.ROOT / inputs.PACKAGE).glob('*.py')):
            with self.subTest(path=path.name):
                self.assert_fit_source(path.read_text(), path.name)

    def test_source_control_rejects_aliased_generator_reference(self):
        source = 'from checks.models.thkox import ac_criteria\ncrit = ac_criteria\ncrit.reference_row(None)'
        with self.assertRaisesRegex(AssertionError, 'bare ac_criteria reference'):
            self.assert_fit_source(source, 'search.py')


class BenchTests(unittest.TestCase):
    def test_drawn_junction_terms_match_pcell_at_both_widths(self):
        expressions = {name: expr for name, expr in re.findall(
            r'(a[ds]|p[ds])=\{([^}]+)\}', junction_geometry.instance_terms(nf='1'))}
        for w in (1e-6, 1.25e-6):
            for name, value in bench.geometry(w).items():
                with self.subTest(width=w, term=name):
                    measured = eval(expressions[name], {'__builtins__': {}}, dict(w=w, max=max, floor=math.floor))
                    self.assertTrue(math.isclose(value, measured, rel_tol=1e-15))

    def test_dc_defaults_replay_operating_conditions(self):
        # Compare the independently compiled DC sweeps and drive points at
        # the exact bias and geometry used by the 1.2 defaults measurement.
        for p in 'np':
            rail = 0 if p == 'n' else 1.8
            rows = nominal.target(p)
            deck = bench.dc_deck(p, rail, dict(nominal.fixed_inputs(p), tnom=27), rows, drawn=False)
            replay = nominal._nominal_deck(p)
            def commands(source):
                return [tuple([line.split()[0], *[float(word.split('=')[-1]) for word in line.split()[2:]]])
                        for line in source.splitlines() if line.startswith(('dc vg ', 'alter vg ', 'alter vd '))]
            self.assertEqual(commands(deck), commands(replay))
            self.assertIn('.temp 27', deck)
            self.assertEqual(deck.count('nf=1 m=1 ad=0 as=0 pd=0 ps=0'), 2)
            self.assertIn('i(vsense0) i(vsense1)', deck)
            measure = bench.dc_deck(p, rail, dict(nominal.fixed_inputs(p), tnom=27), rows)
            self.assertNotIn('ad=0', measure)

    def test_bias_bracket_rejects_clamp_current_and_improper_endpoints(self):
        for p, sign in ('n+', 'p-'):
            point = self.point(p)
            direction = point.sign
            target = float(point.unit_uA)
            point.require_current_bracket(0, direction * 2 * target)
            for low, high in ((target, 3*target), (0, target), (0, -target)):
                with self.subTest(sign=sign, low=low, high=high):
                    with self.assertRaises(bench.Unreachable):
                        point.require_current_bracket(direction * low, direction * high)
            fixture = bench.ac_circuit(p, dict(bench.FIXED, capmod=1), point, 0)
            deck = bench.finish(fixture + bench.dc_gate_solve(point, 0, direction * 2*target*1e-6))
            self.assertIn('direction * i(vdevice)', deck)
            self.assertNotRegex(deck, r'(?m)^\s*\.(include|lib|source)\b')
            self.assertNotRegex(deck, r'\b(nrd|nrs|sa|sb)=')

    def test_frequency_and_ideal_clamp_controls(self):
        with TemporaryDirectory() as output:
            path = Path(output)
            sample = [100000, *([0] * 20)]
            (path / 'drain.dat').write_text(' '.join(map(str, sample)))
            with self.assertRaisesRegex(bench.MeasurementError, 'frequency vector'):
                bench.drive_response(path, 'drain', (300000,), 'D')
            with self.assertRaisesRegex(bench.MeasurementError, 'drive/clamp'):
                bench.drive_response(path, 'drain', (100000,), 'D')
            sample[11] = 1
            (path / 'drain.dat').write_text(' '.join(map(str, sample)))
            self.assertIn(100000, bench.drive_response(path, 'drain', (100000,), 'D'))

    def test_deck_meters_device_branch_separately_from_clamp(self):
        point = self.point('n')
        simulator = Mock()
        simulator.run.side_effect = bench.MeasurementError('deck captured')
        with self.assertRaisesRegex(bench.MeasurementError, 'deck captured'):
            bench.measure_ac(simulator, 'n', bench.FIXED, point, bench.FREQUENCIES, gate=1)
        lines = simulator.run.call_args.args[0].splitlines()
        self.assertIn('vdevice d di 0', lines)
        self.assertIn('vload d dl 0', lines)
        self.assertTrue(any(line.startswith('m1 di g s b dut ') for line in lines))
        self.assertIn('wrdata on_dc.dat i(vdevice) v(di) v(g) v(s) v(b) @m1[vdsat] new_gate', lines)
        ac_readings = [line.split()[2:5] for line in lines
                       if line.startswith(('wrdata gate.dat ', 'wrdata source.dat ', 'wrdata drain.dat ', 'wrdata off.dat '))]
        self.assertEqual(ac_readings, [['i(vdevice)', 'i(vd)', 'i(vload)']] * 12)

    def test_discrete_linear_ac_rejects_logarithmic_frequency_spacing(self):
        steps = [line for line in bench.ac_steps(bench.FREQUENCIES, off_only=True) if line.startswith('ac ')]
        self.assertEqual(steps, ['ac lin 1 100000 100000', 'ac lin 1 300000 300000', 'ac lin 1 1000000 1000000'])
        with TemporaryDirectory() as output:
            directory = Path(output)
            data = directory / 'off.dat'

            def write(frequencies):
                row = [0] * 20
                row[10] = 1  # The drain is the only excited terminal.
                data.write_text(''.join(' '.join(map(str, [f, *row])) + '\n' for f in frequencies))

            write(bench.FREQUENCIES)
            self.assertEqual(tuple(bench.drive_response(directory, 'off', bench.FREQUENCIES, 'D')), bench.FREQUENCIES)
            write((100000, 316227.766, 1000000))
            with self.assertRaisesRegex(bench.MeasurementError, 'frequency vector'):
                bench.drive_response(directory, 'off', bench.FREQUENCIES, 'D')

    def test_distinguishes_simulator_refusals_from_integrity_failures(self):
        with TemporaryDirectory() as output:
            executable = Path(sys.executable)
            sim = bench.Simulator(Path(output), executable)
            for control, status, expected in (
                ('Warning: k1 should be specified with k2.', 0, bench.SimulatorRefusal),
                ('Warning: Voffcv = -0.5 is too small.', 0, bench.SimulatorRefusal),
                ('doAnalyses: DC solution failed', 1, bench.SimulatorRefusal),
                ('unrecognized parameter (bad_name)', 0, bench.MeasurementError),
                ('Warning from checkvalid: missing vector', 0, bench.MeasurementError),
                ('Warning: Can\'t open log file. Parameter checking skipped.', 0, bench.MeasurementError),
                ('', 2, bench.MeasurementError),
            ):
                with self.subTest(control=control):
                    reply = SimpleNamespace(returncode=status, stdout=control, stderr='')
                    with patch.object(subprocess, 'run', return_value=reply):
                        with self.assertRaisesRegex(expected, re.escape(control or f'exit {status}')) as caught:
                            sim.run('standalone\n.end\n', 'control')
                        self.assertIs(type(caught.exception), expected)
            for directive in ('.include secret', '.lib secret', 'source secret', '  .INC n-holdout.json'):
                with self.assertRaisesRegex(bench.MeasurementError, 'external read'):
                    sim.run(directive, 'external')
            with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired(['ngspice'], 30)):
                with self.assertRaisesRegex(bench.MeasurementError, 'simulation timed out') as caught:
                    sim.run('standalone\n.end\n', 'timeout')
                self.assertIs(type(caught.exception), bench.MeasurementError)
            receipt = Path(output, 'commands.jsonl').read_text().splitlines()
            self.assertEqual(json.loads(receipt[0])['argv'][1:3], ['-n', '-Dno_spinit'])

    @staticmethod
    def point(polarity):
        rows, _ = ac_criteria.read_fit(polarity + 'mos')
        return next(iter(search.points(polarity, rows).values()))


class MethodTests(unittest.TestCase):
    def test_fixed_parameters_match_the_bench(self):
        self.assertEqual(search.method()['fixed'], bench.FIXED)

    def test_stage_inventory_and_unprojected_overlap_start(self):
        config = search.method()
        self.assertEqual([len(stage['coordinates']) for stage in config['stages'].values()], [2, 12, 7])
        self.assertEqual(config['stages']['S']['coordinates']['cgso_cgdo']['bounds'], [0, 2e-9])
        self.assertEqual(config['measured_overlap_default_F_per_m'], 1.0359e-9)
        defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0)
        defaults.update(cgso=1.03593906e-9, cgdo=1.03593906e-9, k1=0, vth0=-0.7, voffcv=0)
        self.assertEqual(search.stage_start('S', config, defaults, 0)['cgso_cgdo'], defaults['cgso'])
        for spec in config['stages']:
            for index in range(3):
                self.assertEqual(len(search.stage_start(spec, config, defaults, index)),
                                 len(config['stages'][spec]['coordinates']))
        with self.assertRaisesRegex(ValueError, 'exceeds the bound'):
            search.stage_start('S', config, dict(defaults, cgso=3e-9), 0)

    def test_stage_bounds_and_second_tier_starts(self):
        config = search.method()
        defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0)
        defaults.update(cgso=1e-9, k1=0, vsat=80000, delta=0.01, pvag=0, voffcv=0)
        for stage, length in search.STAGE_LENGTH.items():
            first_tier = search.stage_coordinates(stage, config)
            coordinates = search.stage_coordinates(stage, config, tier_two=True)
            self.assertEqual(coordinates.keys() - first_tier.keys(),
                             {f'{name}_{length}' for name in ('delta', 'a0', 'noff', 'pvag')})
            self.assertEqual(coordinates[f'vsat_{length}']['bounds'][0], -6)
            self.assertEqual(coordinates[f'voffcv_{length}']['kind'], 'offset')
            self.assertEqual(coordinates[f'voffcv_{length}']['bounds'], [-0.49, 0.5])
            self.assertEqual(coordinates[f'delta_{length}']['bounds'][0], 0.001)
            noff = coordinates[f'noff_{length}']
            self.assertGreaterEqual(search.parameter_value(defaults['noff'], noff['kind'], noff['bounds'][0]), 0.1)
            for index in range(3):
                vector = search.stage_start(stage, config, defaults, index, tier_two=True)
                self.assertEqual(vector.keys(), coordinates.keys())
                self.assertEqual(vector[f'voffcv_{length}'], (0, -0.1, 0.1)[index])
                card = search.model({}, defaults, 2, vector)
                for name in ('voffcv', 'delta', 'a0', 'noff', 'pvag'):
                    other = 1800 if length == 180 else 180
                    self.assertAlmostEqual(card[name] + card['l' + name] / (length / 1000),
                                           vector[f'{name}_{length}'])
                    self.assertAlmostEqual(card[name] + card['l' + name] / (other / 1000), defaults[name])
        pdiblc2 = config['stages']['S']['coordinates']['pdiblc2_180']
        self.assertEqual((pdiblc2['kind'], pdiblc2['bounds']), ('ratio', [0, 4]))

    def junction_case(self):
        rows, dc = ac_criteria.read_fit('nmos')
        key, point = next((key, point) for key, point in search.points('n', rows).items()
                          if key[1].frequency_Hz == bench.CENTER)
        config = search.method()
        defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0)
        defaults['k1'] = 0
        sim = SimpleNamespace(invocations=0)
        obj = search.Objective(sim, 'n', {}, defaults, 2, {key: point}, {key: rows[key]}, dc, config)
        return obj, config, float(rows[key]['targets']['Cdb']), point.N

    def test_objective_accepts_in_band_rows_outside_optimizer_margin(self):
        obj, _, target, scale = self.junction_case()
        lo, hi = ac_criteria.band('Cdb', target)
        for residual in (0.9, 1.01):
            measurement = {bench.CENTER: (target + residual * (hi - lo) / 2) / scale}
            with self.subTest(residual=residual), patch.object(bench, 'measure_off', return_value=measurement):
                result = obj.evaluate({}, 'J', (bench.CENTER,))
                self.assertAlmostEqual(result['max_abs_residual'], residual)
                self.assertEqual(result['passed'], residual <= 1.0)
                self.assertFalse(result['meets_optimizer_goal'])
        self.assertEqual(search.band_residual(hi, target, lo, hi), 1.0)
        self.assertEqual(search.band_residual(lo, target, lo, hi), -1.0)

    def test_objective_counts_simulator_refusals_with_fixed_loss(self):
        obj, config, target, scale = self.junction_case()
        reading = {bench.CENTER: target / scale}
        refusal = bench.SimulatorRefusal('simulated warning')
        integrity = bench.MeasurementError('simulated read-back mismatch')
        with patch.object(bench, 'measure_off', side_effect=[refusal, integrity, reading]):
            result = obj.evaluate({}, 'J', (bench.CENTER,))
            self.assertEqual(result['refusal'], str(refusal))
            self.assertFalse(result['passed'])
            self.assertEqual(result['unreachable'], 0)
            self.assertEqual(result['loss'], config['objective']['refusal_loss'])
            with self.assertRaisesRegex(bench.MeasurementError, 'read-back mismatch'):
                obj.evaluate({}, 'J', (bench.CENTER,))
            self.assertTrue(obj.evaluate({}, 'J', (bench.CENTER,))['passed'])

    def test_defaults_records_a_single_unreached_bias(self):
        rows, dc = ac_criteria.read_fit('nmos')
        points = search.points('n', rows)
        geometry = search.bias_key(next(iter(points.values())))[:3]
        currents = sorted({float(point.unit_uA) * 1e-6 for point in points.values()
                           if search.bias_key(point)[:3] == geometry})
        upper = (currents[-2] + currents[-1]) / 2

        def endpoints(sim, polarity, card, point):
            return 0, upper if search.bias_key(point)[:3] == geometry else 1

        def measure_ac(sim, polarity, card, point, frequencies, *, bracket):
            point.require_current_bracket(*(value * 1e6 for value in bracket))
            values = {}
            for frequency in frequencies:
                targets = rows[25, bench.point_at(point, frequency).comparison_key]['targets']
                values[frequency] = {name: float(value) / point.N for name, value in targets.items()}
                values[frequency]['on_Cdb'] = values[frequency]['Cdb']
            return dict(values=values)

        def measure_off(sim, polarity, card, point, frequencies):
            return {f: float(rows[25, bench.point_at(point, f).comparison_key]['targets']['Cdb']) / point.N
                    for f in frequencies}

        config = search.method()
        defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0) | {
            'k1': 0, 'voffcv': 0, 'cgso': 1.0359e-9, 'cgdo': 1.0359e-9}
        dc_values = {row['id']: float(row['value']) for row in dc[1:]}
        lock = {record['name']: record['version'] for record in search.read_json(inputs.LOCK)['inputs']}
        sim = SimpleNamespace(invocations=0, version=lambda: f"** ngspice-{lock['ngspice']} :")
        python_version = tuple(map(int, lock['python'].split('.')))
        args = SimpleNamespace(mode='defaults', polarity='n')
        with (TemporaryDirectory() as output, patch.object(sys, 'version_info', python_version),
              patch.object(inputs, 'guard'),
              patch.object(inputs, 'load', return_value=(rows, dc, [])),
              patch.object(inputs, 'inventory', return_value={inputs.METHOD: 'test'}),
              patch.object(bench, 'Simulator', return_value=sim),
              patch.object(bench, 'defaults', return_value=defaults),
              patch.object(bench, 'measure_dc', return_value=dc_values),
              patch.object(bench, 'endpoints', side_effect=endpoints),
              patch.object(bench, 'measure_ac', side_effect=measure_ac),
              patch.object(bench, 'measure_off', side_effect=measure_off) as off):
            entry.child(args, Path(output), Path(sys.executable))
            report = json.loads((Path(output) / 'defaults.json').read_text())

        self.assertEqual(len(report['evaluations']), 2)
        self.assertEqual(off.call_count, 4)
        for result in report['evaluations']:
            self.assertNotIn('refusal', result)
            self.assertTrue(math.isfinite(result['loss']))
            self.assertLess(result['loss'], config['objective']['refusal_loss'])
            self.assertEqual(result['unreachable'], 1)
            self.assertGreater(result['failed_rows'], 0)
            self.assertFalse(result['passed'])
            self.assertEqual(result['max_abs_residual'], config['objective']['missing_ac_residual'])
            unreached = [row for row in result['observations'] if not row['bias']['reached']]
            self.assertTrue(unreached)
            for row in unreached:
                self.assertGreater(row['bias']['reach'], 1)
                for values in row['scaled'].values():
                    self.assertEqual(set(values), {'Cdb'})
                    self.assertGreater(values['Cdb'], 0)

    def test_length_pair_and_orthogonal_coordinates(self):
        for short, long in ((0.1, 10), (-0.6, -0.8), (8e4, 8e4), (2e-9, 3e-9)):
            value, term = search.length_pair(short, long)
            self.assertTrue(math.isclose(value + term / 0.18, short, rel_tol=1e-13))
            self.assertTrue(math.isclose(value + term / 1.8, long, rel_tol=1e-13))

    def test_binned_zero_remains_nonnegative_after_simulator_rounding(self):
        defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0) | {'k1': 0}
        for name in ('pdiblc2', 'eta0'):
            for short, long in ((0.0, 0.006350000000000001), (0.004, 0.0)):
                vector = {f'{name}_180': short, f'{name}_1800': long}
                card = search.model({}, defaults, 2, vector)
                base, term = search.length_pair(short, long)
                for length, target in zip(search.LENGTHS, (short, long), strict=True):
                    inverse_length = 1e-6 / (float(length) * 1e-9)
                    if target == 0:
                        self.assertLess(base + term * inverse_length, 0)
                    actual = card[name] + card['l' + name] * inverse_length
                    self.assertGreaterEqual(actual, 0)
                    self.assertAlmostEqual(actual, target, delta=8 * math.ulp(max(short, long)))

    def test_explicit_threshold_pair_at_default_and_boundaries(self):
        for vth0 in (0.7, -0.7):
            defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0) | {'k1': 0, 'vth0': vth0}
            base = search.model({}, defaults, 1, {})
            self.assertEqual((base['vth0'], base['lvth0']), (vth0, 0))
            for coordinate, changed_length in (('vth0_180', 0.18), ('vth0_1800', 1.8)):
                for ratio in (0.2, 1 - 1e-6, 1, 1 + 1e-6, 2.5):
                    with self.subTest(vth0=vth0, coordinate=coordinate, ratio=ratio):
                        card = search.model({}, defaults, 1, {coordinate: vth0 * ratio})
                        for length in (0.18, 1.8):
                            observed = card['vth0'] + card['lvth0'] / length
                            expected = vth0 * (ratio if length == changed_length else 1)
                            self.assertAlmostEqual(observed, expected, places=14)
                            self.assertGreater(observed * vth0, 0)

    def test_exact_cache_counts_and_junction_bias_inventory(self):
        grid = {point.key: point for point in ac_grid.read_grid() if point.use == 'fit'}
        for p, expected in (('n', 97), ('p', 87)):
            rows, dc = ac_criteria.read_fit(p + 'mos')
            points = search.points(p, rows)
            report = search.inventory(rows, dc, points)
            self.assertEqual((report['fit_rows'], report['center_rows'], report['unique_decks']), (480, 160, expected))
            self.assertEqual(len(report['reverse_biases_V']), 7)
            for key, point in points.items():
                original = grid[key]
                self.assertEqual((point.sign, point.N, point.gate_end_VGS_V, point.unit_uA),
                                 (original.sign, original.N, original.gate_end_VGS_V, original.unit_uA))
                self.assertEqual(point.terminal_volts(point.gate_end_VGS_V),
                                 original.terminal_volts(original.gate_end_VGS_V))

    def test_one_frequency_disagreement_fails(self):
        def result(frequencies, passed=True):
            return dict(row_pass=[dict(key=['site', str(f)], passed=passed) for f in frequencies],
                        dc={}, max_abs_residual=0, loss=0)
        inner = result((bench.CENTER,))
        full = result(bench.FREQUENCIES)
        search.frequency_agreement(inner, full)
        full['row_pass'][2]['passed'] = False
        with self.assertRaisesRegex(bench.MeasurementError, 'band outcomes disagree'):
            search.frequency_agreement(inner, full)
        full['row_pass'][2]['passed'] = True
        full['loss'] = 1
        with self.assertRaisesRegex(bench.MeasurementError, 'loss disagree'):
            search.frequency_agreement(inner, full)

    def test_tie_break_uses_all_declared_fields(self):
        base = dict(failed_rows=0, max_abs_residual=0.8, loss=1, capmod=1, start=0)
        for field, other in (('failed_rows', 1), ('max_abs_residual', 0.9), ('loss', 2), ('capmod', 2), ('start', 1)):
            self.assertLess(search.rank(base), search.rank(dict(base, **{field: other})))

    def smoke_objective(self, disagree_at=None):
        defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0)
        defaults.update(cgso=1e-9, k1=0, voffcv=0)
        calls = []

        def evaluate(vector, stage, frequencies):
            calls.append((stage, frequencies))
            row_pass = [dict(key=['site', str(f)], passed=stage != disagree_at or f != 100000) for f in frequencies]
            return dict(vector=vector, capmod=1, failed_rows=0, max_abs_residual=0, loss=0, dc={},
                        row_pass=row_pass, seconds=0.01, cache_hits=0, frequencies_Hz=frequencies)

        return SimpleNamespace(defaults=defaults, evaluate=evaluate), calls

    def test_smoke_rejects_frequency_disagreement(self):
        for stage in ('J', 'final'):
            with self.subTest(stage=stage):
                objective, _ = self.smoke_objective(disagree_at=stage)
                with self.assertRaisesRegex(bench.MeasurementError, 'band outcomes disagree'):
                    search.smoke([objective], search.method(), 2)

    def test_smoke_cap_counts_extra_evaluations_and_retains_verification(self):
        for cap in (2, 3):
            with self.subTest(cap=cap):
                objective, calls = self.smoke_objective()
                report = search.smoke([objective], search.method(), cap)
                self.assertEqual(report['evaluations'], 9 * cap + 2)
                self.assertEqual([count['evaluation_count'] for count in report['stage_candidates']], [cap] * 9)
                for stage in ('J', 'S', 'L'):
                    self.assertEqual([frequencies for name, frequencies in calls if name == stage],
                                     ([(bench.CENTER,)] * (cap - 1) + [bench.FREQUENCIES]) * 3)
                self.assertEqual(calls[-2:], [('final', (bench.CENTER,)), ('final', bench.FREQUENCIES)])

    def test_smoke_continues_after_counted_refusal(self):
        objective, calls = self.smoke_objective()
        evaluate = objective.evaluate

        def refuse_first(vector, stage, frequencies):
            result = evaluate(vector, stage, frequencies)
            if len(calls) == 2:
                result.update(refusal='verification warning', loss=1e6, max_abs_residual=1e6, passed=False)
            return result

        objective.evaluate = refuse_first
        report = search.smoke([objective], search.method(), 2)
        first = report['stage_candidates'][0]
        self.assertEqual(first['refusal'], 'verification warning')
        self.assertEqual(first['evaluation_count'], 2)
        self.assertFalse(first.get('selected_for_next_stage', False))
        self.assertEqual(report['evaluations'], len(calls))

    def test_smoke_keeps_inner_refusal_when_verification_succeeds(self):
        objective, calls = self.smoke_objective()
        evaluate = objective.evaluate

        def refuse_inner(vector, stage, frequencies):
            result = evaluate(vector, stage, frequencies)
            result.update(passed=True, meets_optimizer_goal=True)
            if len(calls) == 1:
                result.update(refusal='inner warning', loss=1e6, max_abs_residual=1e6)
            return result

        objective.evaluate = refuse_inner
        report = search.smoke([objective], search.method(), 2)
        first = report['stage_candidates'][0]
        self.assertEqual(first['refusal'], 'inner warning')
        self.assertEqual(first['inner_refusals'], ['inner warning'])
        self.assertEqual(first['frequencies_Hz'], bench.FREQUENCIES)
        self.assertEqual(first['loss'], 1e6)
        self.assertFalse(first['passed'])
        self.assertFalse(first['meets_optimizer_goal'])
        self.assertFalse(first.get('selected_for_next_stage', False))

    def test_smoke_stops_if_no_contender_can_advance(self):
        objective, calls = self.smoke_objective()
        evaluate = objective.evaluate

        def refuse(vector, stage, frequencies):
            return dict(evaluate(vector, stage, frequencies), refusal='simulator warning')

        objective.evaluate = refuse
        with self.assertRaisesRegex(bench.SimulatorRefusal, 'no verified smoke contender in stage J'):
            search.smoke([objective], search.method(), 2)
        self.assertEqual(calls, [('J', (bench.CENTER,)), ('J', bench.FREQUENCIES)] * 3)


class NativeHookTests(unittest.TestCase):
    def test_probe_validates_continuity_and_legacy_dc_receipts(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        work = root / 'work'
        work.mkdir()
        readings = dict(N_TO_05=0.4, N_TO_06=0.3, N_TO_07=100, N_TO_08=20)
        modes = (1, 2)
        junction = [dict(parameter=name) for name in range(6)] + [dict(control=name) for name in range(6)]
        changes = dict.fromkeys(('ID_A', 'gm', 'gds', 'Cgs', 'Cgd', 'Cdb', 'on_Cdb'), 1e-6)
        cases = {
            'defaults': (inputs.RUN_ROOT / 'defaults-n-fixture',
                         dict(evaluations=[dict(capmod=mode, unreachable=0) for mode in modes], nominal_1_2_dc=readings)),
            'identity': (inputs.RUN_ROOT / 'identity-n-fixture',
                         dict(identities=[dict(capmod=mode, junction=junction, length_pair=[180, 1800],
                                               simulator_controls=['unknown_parameter', 'bsim4_warning'],
                                               threshold_continuity=[dict(length_nm=length, max_relative_changes=changes.copy())
                                                                     for length in (180, 1800)])
                                          for mode in modes])),
            'legacy': (check.inputs.RUN_ROOT / 'n/defaults-fixture',
                       dict(measurements=[dict(id=name, value=value) for name, value in readings.items()])),
        }
        for name, (relative, receipt) in cases.items():
            if name != 'legacy':
                receipt.update(mode=name, polarity='n', target_generator_calls=[])
            path = root / relative / f'{name if name != "legacy" else "defaults"}.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(receipt))

        def child(argv, **kwargs):
            mode = argv[argv.index('--mode') + 1] if argv[3] == 'models.fit.thkox.ac13' else 'legacy'
            return subprocess.CompletedProcess(argv, 0, str(cases[mode][0]) + '\n', '')

        with (patch.object(check, 'ROOT', root), patch.object(check.inputs, 'ROOT', root),
              patch.object(check.subprocess, 'run', side_effect=child)):
            receipt = check.ac13_probe(work, root / 'tools', 'n')
            self.assertEqual(receipt['nominal_default_identities'], 4)
            self.assertEqual(receipt['threshold_continuity_checks'], 4)
            relative, identity = cases['identity']
            path = root / relative / 'identity.json'
            continuity = identity['identities'][0]['threshold_continuity']
            removed = continuity.pop()
            path.write_text(json.dumps(identity))
            with self.assertRaisesRegex(ValueError, 'threshold continuity must cover both lengths'):
                check.ac13_probe(work, root / 'tools', 'n')
            continuity.append(removed)
            removed['max_relative_changes']['Cgd'] = 0.01
            path.write_text(json.dumps(identity))
            with self.assertRaisesRegex(ValueError, 'threshold continuity invalid or out of bound'):
                check.ac13_probe(work, root / 'tools', 'n')
            removed['max_relative_changes']['Cgd'] = changes['Cgd']
            path.write_text(json.dumps(identity))
            relative, legacy = cases['legacy']
            legacy['measurements'][0]['value'] += 0.001
            (root / relative / 'defaults.json').write_text(json.dumps(legacy))
            with self.assertRaisesRegex(ValueError, 'independent DC bench differs from the 1.2 defaults'):
                check.ac13_probe(work, root / 'tools', 'n')

    def test_continuity_measurement_rejects_jumping_threshold_response(self):
        point = BenchTests.point('n')
        defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.0)
        defaults.update(k1=0, vth0=0.7)
        card = search.model(dict(toxe=4e-9, epsrox=3.9), defaults, 2, {})

        def jumping(_, __, parameters, probe, frequencies, **kwargs):
            length_um = probe.comparison_key.L_nm / 1000
            threshold = parameters['vth0'] + parameters['lvth0'] / length_um
            charge = 1e-15 if math.isclose(threshold, 0.7) else 2e-15
            return dict(ID_A=1e-6, values={frequency: dict(Cgd=charge) for frequency in frequencies})

        with patch.object(bench, 'measure_ac', side_effect=jumping):
            with self.assertRaisesRegex(bench.MeasurementError, 'vth0 response is discontinuous'):
                search.threshold_continuity(None, 'n', defaults, card, point)

    def test_native_check_runs_ac_probe_from_1_3_onward(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        binary = root / 'bin/ngspice'
        binary.parent.mkdir()
        binary.touch()
        replay = subprocess.CompletedProcess([], 0, 'successful-fixture', '')
        for selected, expected in (((1, 2), []), ((1, 3), ['n', 'p']), ((1, 4), ['n', 'p'])):
            with (self.subTest(selected=selected), patch.dict(check.os.environ, TOOLS_PREFIX=str(root)),
                  patch.object(check, 'kit_version', return_value=selected),
                  patch.object(check.subprocess, 'run', return_value=replay),
                  patch.object(check, 'replay_directory', return_value=root),
                  patch.object(check, 'read_receipt', return_value=dict(ngspice='44.2', rows=[])),
                  patch.object(check, 'compare_replay', return_value=(root, {}, {})),
                  patch.object(check, 'validate_receipt_rows'),
                  patch.object(check, 'receipt_controls', return_value=[]),
                  patch.object(check, 'comparison_controls', return_value=[]),
                  patch.object(check, 'ac13_probe', side_effect=lambda *args: dict(default_unreachable={})) as probe):
                result = check.run(root)
                self.assertEqual([call.args[2] for call in probe.call_args_list], expected)
                self.assertEqual(list(result['measurements'].get('ac13_defaults', {})), expected)

    def test_status_digest_tracks_release_selection_release_helper_and_rules(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        marker = root / 'tech/kit.json'
        marker.parent.mkdir()
        helper = root / 'generators/klayout/release.py'
        helper.parent.mkdir(parents=True)
        helper.write_text('# release helper\n')
        rules = root / 'tech/rules.json'
        rules.write_bytes((inputs.ROOT / 'tech/rules.json').read_bytes())
        name = 'models/thkox'
        digests = []
        config = release.read(inputs.ROOT / 'tech/kit.json') | {
            'selectable_versions': ['1.2', '1.3']}
        for selection in ('1.2', '1.3'):
            marker.write_text(json.dumps(dict(config, version=selection)))
            digests.append(input_digests(root, [name])[name])
        self.assertNotEqual(*digests)
        helper.write_text('# changed release helper\n')
        changed_helper = input_digests(root, [name])[name]
        self.assertNotEqual(digests[-1], changed_helper)
        rules.write_bytes(rules.read_bytes() + b'\n')
        self.assertNotEqual(changed_helper, input_digests(root, [name])[name])

    def test_release_ownership_for_ac_fit_package_and_suite(self):
        ownership = release.ownership(inputs.ROOT / 'tech')
        for path in (inputs.METHOD, *sorted(f'{inputs.PACKAGE}/{p.name}' for p in
                                             (inputs.ROOT / inputs.PACKAGE).glob('*.py')),
                     'tests/test_thkox_ac_fit.py'):
            for minor in range(4):
                with self.subTest(path=path, release=(1, minor)):
                    self.assertEqual(ownership.includes(path, (1, minor)), minor >= 3)
