# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Default-only IO scoring, input isolation and independent legacy writer regressions."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from models.fit import config
from models.fit.spice import Simulator
from models.fit.thkox import inputs, nominal
from models.fit.thkox.spice import Simulator as ThickOxideSimulator


class LegacyWriterTests(unittest.TestCase):
    def test_shipped_svt_writer_bytes(self):
        from models.fit import shipped
        self.assertEqual(shipped.render()[0].encode(), (inputs.ROOT / 'models/lib/zpdk45.lib').read_bytes())

    def test_svt_hvt_writers_and_decks(self):
        # Digests of both polarities from the unmodified workspace.
        for option, digest in (
            ('svt', '1c74c49d74a7383bda161ed54c50b03e8418566ccea48b1f8356fd0d9da7259c'),
            ('hvt', '6b4a9e8e496039cc93efd0850deb6e8bb82985657e3dacd6673b4e7a48bf3943'),
        ):
            with self.subTest(option=option):
                data = ''
                for p in ('n', 'p'):
                    simulator = Simulator(option=option)
                    data += config.model(p, {}, option=option)
                    data += simulator.default_deck(p)
                    data += simulator.finish(simulator.circuit(p, {}, [{'l': 1e-6}]))
                self.assertEqual(hashlib.sha256(data.encode()).hexdigest(), digest)

    def test_io_residuals_match_shared_scorer(self):
        from models.fit.scoring import numeric_residual
        for p in ('n', 'p'):
            _, *rows = nominal.target(p)
            for fraction in (-1, 0, 0.25, 0.5, 1, 2):
                measured, expected = {}, []
                for row in rows:
                    lo, hi = (row['tolerance'][k] for k in ('min', 'max'))
                    value = lo + fraction * (hi - lo)
                    measured[nominal.row_key(row)] = value
                    expected.append(numeric_residual(value, lo, hi))
                self.assertEqual(nominal.score(p, nominal.fixed_inputs(p), measured)['residuals'], expected)


class ObjectiveTests(unittest.TestCase):
    def test_only_fixed_oxide_and_four_drawn_geometry_rows(self):
        for p in ('n', 'p'):
            oxide, *rows = nominal.target(p)
            values = {nominal.row_key(row): row['value'] for row in rows}
            fixed = nominal.fixed_inputs(p)
            self.assertEqual(nominal.score(p, fixed, values), dict(residuals=[0] * 4, failed_rows=[]))
            for row in rows:
                key = nominal.row_key(row)
                with self.subTest(row=key):
                    missing = dict(values)
                    del missing[key]
                    with self.assertRaisesRegex(ValueError, 'missing'):
                        nominal.score(p, fixed, missing)
                    for bad in (math.nan, math.inf, -math.inf, True):
                        with self.assertRaisesRegex(ValueError, 'nonfinite'):
                            nominal.score(p, fixed, {**values, key: bad})
                    for extra in [(key[0], 1250, key[2]), (key[0], 1000, 500),
                                  (p.upper() + '-TO-09', 1000, key[2])]:
                        with self.assertRaisesRegex(ValueError, 'foreign'):
                            nominal.score(p, fixed, {**values, extra: 0})
                    result = nominal.score(p, fixed, {**values, key: -values[key]})
                    self.assertEqual(result['failed_rows'], [key[0]])
            for name in fixed:
                with self.assertRaisesRegex(ValueError, oxide['id']):
                    nominal.score(p, {**fixed, name: fixed[name] * 2}, values)

    def test_contract_identity_and_model_selection(self):
        for p in ('n', 'p'):
            selected = inputs.contract(p)
            name = p + 'fet_thkox'
            self.assertEqual(selected['spice_model'], name)
            self.assertEqual(selected['parameters']['L']['values'], [180, 1800])
            width = selected['parameters']['W']
            self.assertEqual((width['min'], width['max']), (1000, 1250))
            path, contract_path, _ = inputs.frozen(p)
            files = inputs.verified(p)
            contract = json.loads(files[contract_path])
            for field, reason in (
                ('name', 'foreign: inconsistent class across views'),
                ('spice_model', f'{name}: inconsistent class across views'),
                ('spice_wrapper', f'{name}: expected guarded wrapper'),
                ('polarity', f'thick-oxide contract/model mismatch for {name}'),
            ):
                bad = {**files, contract_path: json.dumps({**contract, field: 'foreign'})}
                with (self.subTest(polarity=p, field=field),
                      patch.object(inputs, 'verified', return_value=bad),
                      self.assertRaisesRegex(ValueError, f'^{reason}$')):
                    nominal.default_deck(p)
            foreign = inputs.frozen('p' if p == 'n' else 'n')[0]
            with patch.object(inputs, 'verified', return_value={path: (inputs.ROOT / foreign).read_bytes()}):
                with self.assertRaisesRegex(ValueError, 'foreign'):
                    nominal.target(p)
            with self.assertRaisesRegex(ValueError, 'frozen oxide'):
                nominal._circuit(p, {'vth0': 0.1}, [(1000, 180)], 0)
        with self.assertRaisesRegex(ValueError, 'option'):
            config.model_spec('n', 'unknown')
        with self.assertRaisesRegex(ValueError, 'polarity'):
            nominal.default_deck('x')


def drain_column_errors(polarity, deck, rows):
    """Trace the two current columns in each saved nominal wrdata request."""
    models, devices, meters, biases, requests = [], [], [], [], []
    in_control = False
    for line in deck.splitlines()[1:]:  # The first line is the SPICE title.
        fields = re.split(r'[;$]', line.lower(), maxsplit=1)[0].split()
        if not fields or fields[0].startswith('*'):
            continue
        card = fields[0]
        if card == '.end':
            break
        if card == '.control':
            in_control = True
        elif card == '.endc':
            in_control = False
        elif in_control:
            if card == 'wrdata':
                requests.append(fields[1:])
        elif card == '.model':
            models.append(fields)
        elif card.startswith('m'):
            devices.append(fields)
        elif card == 'vd':
            biases.append(fields)
        elif card.startswith('v') and card not in ('vg', 'vrail'):
            meters.append(fields)
    else:
        raise ValueError('bench.cir: missing .end')

    for cards, count, label in ((models, 1, 'model declaration'), (devices, 2, 'MOS devices'),
                                (meters, 2, 'sense sources'), (biases, 1, 'driven drain source'),
                                (requests, 2, 'wrdata requests')):
        if len(cards) != count:
            raise ValueError(f'bench.cir: expected {count} {label}, found {len(cards)}')
    if len({fields[0] for fields in devices + meters}) != 4:
        raise ValueError('bench.cir: duplicate device or sense source name')
    expected_rows = {'transfer.dat': rows[:2], 'drive.dat': rows[2:]}
    if {filename for filename, *_ in requests} != expected_rows.keys():
        raise ValueError('bench.cir: expected one request each for transfer.dat and drive.dat')
    model = polarity + 'fet_thkox'
    if models[0][1:3] != [model, polarity + 'mos']:
        raise ValueError(f'bench.cir: expected .model {model} {polarity}mos')

    common = biases[0][1]
    geometry = {}
    for name, drain, _, _, _, used_model, *parameters in devices:
        seen = set()
        for parameter in parameters:
            assignment = re.fullmatch(r'([a-z][a-z0-9_]*)=\d+n?', parameter)
            if not assignment:
                raise ValueError(f'bench.cir: {name} invalid instance parameter {parameter!r}')
            key = assignment[1]
            if key in seen:
                raise ValueError(f'bench.cir: {name} repeats instance parameter {key}')
            seen.add(key)
        size = re.fullmatch(r'w=(\d+)n l=(\d+)n', ' '.join(parameters[:2]))
        if not size or used_model != model or drain == common or drain in geometry:
            raise ValueError(f'bench.cir: {name} must have W/L in nm, model {model} and an individual drain')
        geometry[drain] = tuple(map(int, size.groups()))

    branches = {}
    for name, positive, negative, voltage in meters:
        if positive == common and negative in geometry:
            drain = negative
        elif negative == common and positive in geometry:
            drain = positive
        else:
            raise ValueError(f'bench.cir: {name} must connect {common} and an individual MOS drain')
        if float(voltage) != 0:
            raise ValueError(f'bench.cir: {name} must be a zero-volt sense source')
        branches[name] = drain, positive == common

    errors = []
    for filename, *vectors in requests:
        # wr_singlescale adds the scale before VGS, VDS and the two currents.
        currents = {column: match[1] for column, vector in enumerate(vectors, 2)
                    if (match := re.fullmatch(r'i\((\w+)\)', vector))}
        for column in currents:
            if column < 4:
                raise ValueError(f'{filename} column {column}: {vectors[column - 2]} in bias slot')
        if len(vectors) != 4:
            raise ValueError(f'{filename}: expected two current vectors, found {len(vectors[2:])}')
        for column, node in enumerate(('g', 'd'), 2):
            if not re.fullmatch(rf'v\({node}\)-\(\d+(?:\.\d+)?\)', vectors[column - 2]):
                raise ValueError(f'{filename} column {column}: expected {node} voltage vector in bias slot')
        for column, (vector, row) in enumerate(zip(vectors[2:], expected_rows[filename], strict=True), 4):
            label = f'{filename} column {column}'
            meter = currents.get(column)
            if meter not in branches:
                raise ValueError(f'{label}: {vector} must reference a sense source')
            drain, forward = branches[meter]
            width, length = geometry[drain]
            expected_w, expected_l = row['W_nm'], row['L_nm']
            if (width, length) != (expected_w, expected_l):
                errors.append(f'{label}: expected W/L {expected_w}/{expected_l} nm, observed {width}/{length} nm')
            if not forward:
                errors.append(f'{label}: {meter} reversed for W/L {width}/{length} nm '
                              f'(expected {common} -> {drain}, observed {drain} -> {common})')
    return errors


# Simulate showmod and wrdata only. The two transfer traces have different
# crossings halfway between grid points in log current. The currents are signed.
FAKE_NGSPICE = """
import os
import sys
from pathlib import Path
Path(__file__).with_name('ngspice.started').touch()
scripts = os.environ.get('SPICE_SCRIPTS')
if scripts and '-Dno_spinit' not in sys.argv:
    print((Path(scripts) / 'spinit').read_text())
if '--version' in sys.argv:
    print('ngspice-44.2')
    sys.exit(0)
deck = Path('bench.cir').read_text()
p = 'p' if 'pfet_thkox' in deck else 'n'
sign = -1 if p == 'p' else 1
fixed = '+ toxe=' in deck
print('model ' + p + 'fet_thkox')
print('toxe', 3e-9 if fixed else 4e-9)
print('epsrox 3.9')
print('toxp 4e-9')
print('toxm 4e-9')
print('vth0', sign * 0.7)
if fixed:
    with Path('transfer.dat').open('w') as trace:
        for index in range(181):
            gate = index / 100
            short = sign * 1e-7 * 1000 / 180 * 10 ** (gate - .505)
            long = sign * 1e-7 * 1000 / 1800 * 10 ** (gate - .735)
            print(index, sign * gate, sign * .1, short, long, file=trace)
    gate = sign * 1.8
    Path('drive.dat').write_text(f'0 {gate} {gate} {sign * 2e-4} {sign * 4e-5}\\n')
"""


class EntryPointTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'kit'
        for relative in set(inputs.declared('n')) | set(inputs.declared('p')):
            dest = self.root / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(inputs.ROOT / relative, dest)
        lock = self.root / 'env/tools.lock.json'
        data = json.loads(lock.read_bytes())
        next(i for i in data['inputs'] if i['name'] == 'python')['version'] = '%d.%d' % sys.version_info[:2]
        lock.write_text(json.dumps(data))
        self.prefix = self.root.parent / 'tools'
        self.exe = self.prefix / 'bin/ngspice'
        self.started = self.exe.with_name('ngspice.started')
        self.exe.parent.mkdir(parents=True)
        self.exe.write_text('#!' + sys.executable + '\n' + FAKE_NGSPICE)
        self.exe.chmod(0o755)

    def launch(self, p='n', *args):
        return subprocess.run([sys.executable, '-B', '-m', 'models.fit.thkox', '--polarity', p, *args],
                              cwd=self.root, env={**os.environ, 'PYTHONPATH': '', 'TOOLS_PREFIX': str(self.prefix)},
                              capture_output=True, text=True, timeout=20)

    def test_fresh_default_probe_then_signed_measurements(self):
        seen = set()
        for p in ('n', 'p', 'n'):
            sign = 1 if p == 'n' else -1
            rail = '0' if p == 'n' else 'VDDIO'
            name = p + 'fet_thkox'
            run = self.launch(p)
            self.assertEqual(run.returncode, 0, run.stderr)
            output = self.root / run.stdout.strip()
            self.assertEqual(output.parent, self.root / 'build/model-fit/thkox' / p)
            self.assertNotIn(output, seen)
            seen.add(output)
            record = json.loads((output / 'defaults.json').read_bytes())
            self.assertEqual(record['ngspice'], 'ngspice-44.2')
            self.assertEqual(record['ngspice_sha256'], hashlib.sha256(self.exe.read_bytes()).hexdigest())
            self.assertEqual(record['model'], name)
            self.assertEqual(record['defaults']['toxe'], 4e-9)
            self.assertEqual(record['resolved_oxide'], dict(toxe=3e-9, epsrox=3.9))
            self.assertEqual(record['inputs_sha256'], {
                path: hashlib.sha256((self.root / path).read_bytes()).hexdigest() for path in inputs.declared(p)})
            rows = record['measurements']
            self.assertEqual([r['id'] for r in rows], [f'{p.upper()}-TO-{i:02}' for i in range(5, 9)])
            for r, length, value in zip(rows, (180, 1800, 180, 1800), (.505, .735, 200, 40)):
                self.assertEqual((r['W_nm'], r['L_nm']), (1000, length))
                self.assertAlmostEqual(r['value'], sign * value)
            default = (output / 'default.cir').read_text()
            self.assertEqual(default, nominal.default_deck(p))
            self.assertEqual([line.split('=')[0] for line in default.splitlines() if line.startswith('+ ')],
                             ['+ level', '+ version', '+ )'])
            deck = (output / 'nominal/bench.cir').read_text()
            self.assertEqual(drain_column_errors(p, deck, rows), [])
            for deck_text in (default, deck):
                self.assertIn(f'.model {name} {p}mos (', deck_text)
                self.assertIn(f'm0 d0 g {rail} {rail} {name} w=1000n l=180n nf=1 m=1', deck_text)
                if p == 'p':
                    self.assertIn('vrail VDDIO 0 1.8', deck_text)
            self.assertIn(f'm1 d1 g {rail} {rail} {name} w=1000n l=1800n', deck)
            self.assertNotIn('1250n', deck)
            self.assertIn(f'dc vg 0 {sign * 1.8} {sign * .01}', deck)
            self.assertIn(f'alter vd dc={sign * 1.8}', deck)
            self.assertEqual(len((output / 'executions.jsonl').read_text().splitlines()), 3)

    def test_nominal_drain_column_faults(self):
        for p in ('n', 'p'):
            run = self.launch(p)
            self.assertEqual(run.returncode, 0, run.stderr)
            output = self.root / run.stdout.strip()
            rows = json.loads((output / 'defaults.json').read_bytes())['measurements']
            deck = (output / 'nominal/bench.cir').read_text()
            transfer, drive, meter = [next(line for line in deck.splitlines() if line.startswith(prefix))
                                      for prefix in ('wrdata transfer.dat ', 'wrdata drive.dat ', 'vsense1 ')]
            drive_fields = drive.split()
            for original, replacement, expected in (
                (transfer, transfer.replace('i(vsense1)', 'i(vsense0)'), [
                    'transfer.dat column 5: expected W/L 1000/1800 nm, observed 1000/180 nm',
                ]),
                (drive, ' '.join(drive_fields[:-2] + drive_fields[-2:][::-1]), [
                    'drive.dat column 4: expected W/L 1000/180 nm, observed 1000/1800 nm',
                    'drive.dat column 5: expected W/L 1000/1800 nm, observed 1000/180 nm',
                ]),
                (meter, 'vsense1 d1 d 0', [
                    f'{filename} column 5: vsense1 reversed for W/L 1000/1800 nm (expected d -> d1, observed d1 -> d)'
                    for filename in ('transfer.dat', 'drive.dat')
                ]),
            ):
                with self.subTest(polarity=p, original=original):
                    self.assertEqual(deck.count(original), 1)
                    edited = deck.replace(original, replacement, 1)
                    self.assertEqual(drain_column_errors(p, edited, rows), expected)
                    self.assertEqual(drain_column_errors(p, deck, rows), [])

            device = next(line for line in deck.splitlines() if line.startswith('m1 '))
            transfer_fields = transfer.split()
            transfer_fields[2] = 'i(vsense0)'
            for fault, original, replacement, reason in (
                ('repeated length', device, device + ' l=180n', 'bench.cir: m1 repeats instance parameter l'),
                ('current in gate slot', transfer, ' '.join(transfer_fields),
                 'transfer.dat column 2: i(vsense0) in bias slot'),
            ):
                with self.subTest(polarity=p, fault=fault):
                    self.assertEqual(deck.count(original), 1)
                    edited = deck.replace(original, replacement, 1)
                    with self.assertRaisesRegex(ValueError, f'^{re.escape(reason)}$'):
                        drain_column_errors(p, edited, rows)
                    self.assertEqual(drain_column_errors(p, deck, rows), [])

            # Circuit cards may follow .endc. Ignore the title, comments and
            # cards after .end, and count wrdata only within .control.
            moved = deck.replace(meter + '\n', '', 1).replace('.endc\n', f'.endc\n{meter}\n', 1)
            _, _, body = moved.partition('\n')
            decorated = f'{device}\n* {meter}\n{body}{device}\n'
            decorated = decorated.replace('.endc\n', f'* {drive}\n.endc\n{drive}\n', 1)
            self.assertEqual(drain_column_errors(p, decorated, rows), [])
            for marker, duplicate, reason in (
                ('.end\n', device, 'expected 2 MOS devices, found 3'),
                ('.end\n', meter, 'expected 2 sense sources, found 3'),
                ('.endc\n', drive, 'expected 2 wrdata requests, found 3'),
            ):
                with self.subTest(polarity=p, duplicate=duplicate):
                    with self.assertRaisesRegex(ValueError, f'^bench.cir: {reason}$'):
                        drain_column_errors(p, deck.replace(marker, f'{duplicate}\n{marker}', 1), rows)

    def test_simulator_ignores_spinit(self):
        scripts = self.root.parent / 'scripts'
        scripts.mkdir()
        marker = 'thkox-spinit-marker'
        (scripts / 'spinit').write_text(f'echo {marker}\n')
        with patch.dict(os.environ, {'SPICE_SCRIPTS': str(scripts)}):
            run = self.launch()
        self.assertEqual(run.returncode, 0, run.stderr)
        output = self.root / run.stdout.strip()
        for relative in ('defaults.json', 'showmod.log', 'nominal/showmod.log'):
            with self.subTest(relative=relative):
                self.assertNotIn(marker, (output / relative).read_text())

    def test_foreign_selectors_checkpoint_and_output(self):
        for args, reason in (
            (('x',), "argument --polarity: invalid choice: 'x'"),
            (('n', '--option', 'svt'), 'unrecognized arguments: --option svt'),
            (('n', '--target', 'models/targets/nmos.json'), 'unrecognized arguments: --target models/targets/nmos.json'),
            (('p', '--checkpoint', 'fit-p.json'), 'unrecognized arguments: --checkpoint fit-p.json'),
            (('n', '--output', 'build/model-fit/hvt/n'), 'unrecognized arguments: --output build/model-fit/hvt/n'),
        ):
            with self.subTest(args=args):
                run = self.launch(*args)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn(f'error: {reason}', run.stderr)
                self.assertFalse(self.started.exists())
        parent = self.root / 'build/model-fit'
        outside = parent / 'hvt'
        outside.mkdir(parents=True)
        (parent / 'thkox').symlink_to(outside, target_is_directory=True)
        run = self.launch()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('ValueError: thick-oxide output must be inside its polarity directory', run.stderr)
        self.assertFalse(self.started.exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_simulator_rejects_redirected_log_and_existing_run_contents(self):
        with patch.object(inputs, 'ROOT', self.root):
            output = inputs.new_run('p')
            foreign = self.root / 'build/model-fit/hvt/p'
            for path in (foreign / output.name, self.root / 'build/model-fit/defaults-example'):
                with self.subTest(path=path):
                    with self.assertRaises(ValueError) as refusal:
                        ThickOxideSimulator(path, self.exe)
                    self.assertEqual(str(refusal.exception), f'invalid thick-oxide output directory: {path}')
            with self.assertRaisesRegex(ValueError, 'execution log outside'):
                ThickOxideSimulator(output, self.exe, execution_log=foreign / 'log')
            sim = ThickOxideSimulator(output, self.exe)
            with self.assertRaisesRegex(ValueError, 'polarity differs'):
                sim.defaults('n', deck_path=output / 'default.cir')
            with self.assertRaisesRegex(ValueError, 'default deck outside'):
                sim.defaults('p', deck_path=foreign / 'default.cir')
            (output / 'checkpoint.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'fresh, empty'):
                ThickOxideSimulator(output, self.exe)

    def test_stale_manifest_target_contract_or_criteria(self):
        for relative in (*inputs.frozen('n'), inputs.MANIFEST):
            path = self.root / relative
            original = path.read_bytes()
            path.write_bytes(original + b'\n')
            with self.subTest(relative=relative):
                self.assertIn('stale frozen', self.launch().stderr)
            path.write_bytes(original)
        self.assertFalse(self.started.exists())

    def test_unlisted_data_and_checkpoints_blocked_on_read(self):
        module = self.root / 'models/fit/thkox/nominal.py'
        original = module.read_text()
        for relative in ['models/targets/thkox/comparison.json', 'models/targets/thkox/pmos.json',
                         'models/targets/nmos.json', 'models/targets/hvt/nmos.json', 'devices/nfet_core.json',
                         'devices/ind_spiral.json', 'models/fit/config.py', 'models/fit/spice.py', 'models/fit/scoring.py',
                         'models/fit/log/shipped/n-S2.json', 'build/model-fit/thkox/n/old-checkpoint.json']:
            self.assertNotIn(relative, inputs.declared('n'))
            module.write_text(original + f'\nopen({relative!r}).read()\n')
            with self.subTest(relative=relative):
                run = self.launch()
                self.assertIn(f'PermissionError: unlisted thick-oxide fit input or output: {Path(relative).name}',
                              run.stderr)
                self.assertFalse(self.started.exists())

    def test_symlink_in_input_list_names_thick_oxide(self):
        lock = self.root / 'env/tools.lock.json'
        moved = lock.with_suffix('.original.json')
        lock.rename(moved)
        lock.symlink_to(moved)
        run = self.launch()
        self.assertIn('ValueError: symlink in thick-oxide input list', run.stderr)
        self.assertFalse(self.started.exists())

    def test_refuses_wrong_runtime_model_version_or_resolved_oxide(self):
        for old, new, reason in [('ngspice-44.2', 'ngspice-43', 'ngspice 44.2 required'),
                                 ("print('model ' + p", "print('model foreign' + p", 'expected resolved model'),
                                 ('3e-9 if fixed', '4e-9 if fixed', 'resolved toxe differs')]:
            self.exe.write_text('#!' + sys.executable + '\n' + FAKE_NGSPICE.replace(old, new))
            with self.subTest(reason=reason):
                self.assertIn(reason, self.launch().stderr)
