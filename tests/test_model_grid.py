# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hand-written model waveforms, physical boundaries and fail-closed outcomes."""
import copy
from contextlib import redirect_stdout
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.models.grid import capacitance, check, decks, readers, facts
from tests.hvt_fit_fixture import child_pids


def child_identities():
    identities = set()
    for pid in child_pids():
        try:
            info = Path(f'/proc/{pid}/stat').read_bytes()
        except FileNotFoundError:
            continue
        # The command name may contain spaces and parentheses. The fields
        # after it start at field 3, with PPID at 4 and start time at 22.
        fields = info.rsplit(b')', 1)[1].split()
        if int(fields[1]) == os.getpid():
            identities.add((pid, int(fields[19])))
    return identities


def point(**kwargs):
    return dict(dict(w=1, l=.1, corner='tt', temp=27, polarity='n'), **kwargs)


def analytic(p=None):
    p = p or point()
    sign = 1 if p['polarity'] == 'n' else -1
    tables = {'op': [[0, sign, sign, 1e-5, -1e-5, 0, 1e-5, -1e-5, 0]]}
    for label in decks.ANALYSES[1:]:
        rows = []
        for i in range(501):
            x = i*.002
            vd = (.05 if label == 'vg_005' else 1) if label.startswith('vg') else x
            vg = x if label.startswith('vg') else int(label[3:])/100
            current = p['w']/p['l']/10*1e-8*math.exp(10*(vg+(p['temp']-27)*.001))*(1-math.exp(-vd/.1))
            rows.append([sign*x, sign*vd, sign*vg, sign*current, -sign*current, 0,
                         sign*current, -sign*current, 0])
        tables[label] = rows
    return tables


def write_table(path, rows):
    path.write_text(' '.join(decks.COLUMNS)+'\n'+'\n'.join(
        ' '.join(format(v, '.17g') for v in row) for row in rows)+'\n')


class GridDeckTests(unittest.TestCase):
    def test_grid_and_guarded_decks(self):
        points = decks.grid()
        self.assertEqual(len(points), 1200)
        self.assertEqual(len({decks.point_id(p) for p in points}), 1200)
        for key, axis in (('w', {.09, .2, 1, 5, 20}),
                          ('l', {.05, .07, .1, .2, .4, 1, 5, 20}),
                          ('corner', {'tt', 'ff', 'ss', 'fs', 'sf'}),
                          ('temp', {-40, 27, 125}), ('polarity', {'n', 'p'})):
            self.assertEqual({p[key] for p in points}, axis)
        for p in points:
            deck = decks.deck(p)
            self.assertEqual(deck.count('\n.lib '), 1)
            self.assertEqual(deck.count('\nop\n'), 1)
            self.assertEqual(deck.count('\ndc '), 6)
            self.assertNotIn('.options', deck)
            self.assertIn('Xn dn gn sn bn '+p['polarity']+'fet_core_x', deck)
            self.assertIn('Xs ss gs ds bs '+p['polarity']+'fet_core_x', deck)
            self.assertIn('zpdk45_mc.lib' if p['corner'] == 'tt' else 'zpdk45_corner.lib', deck)
            for label in decks.ANALYSES:
                self.assertIn('wrdata '+label+'.dat', deck)
        with self.assertRaises(ValueError):
            decks.deck(point(), 'bad"path')

    def test_contract_edges_are_read(self):
        real = decks.contract
        def changed(polarity, root):
            value = real(polarity, root)
            value['parameters']['W']['min'] = 95
            return value
        with patch.object(decks, 'contract', side_effect=changed):
            self.assertEqual(min(p['w'] for p in decks.grid()), .095)

    def test_terminal_order_follows_contract(self):
        device = decks.contract('n')
        device['terminals'] = list(reversed(device['terminals']))
        with patch.object(decks, 'contract', return_value=device):
            payload = decks.deck(point())
        self.assertIn('Xn bn sn gn dn nfet_core_x', payload)
        self.assertIn('Xs bs ds gs ss nfet_core_x', payload)

    def test_discontinuity_is_only_one_inserted_element(self):
        original = (check.ROOT/'models/lib/zpdk45_corner.lib').read_text()
        changed = decks.control_card(original)
        self.assertEqual(changed.replace(decks.CONTROL_ELEMENT, '', 1), original)
        self.assertEqual(changed.count(decks.CONTROL_ELEMENT), 1)
        with self.assertRaises(ValueError):
            decks.control_card(changed)
        with self.assertRaises(ValueError):
            decks.control_card('no wrapper')


class GridReaderTests(unittest.TestCase):
    def test_derivative_boundary_and_grid(self):
        x = [i*.002 for i in range(501)]
        d = readers.derivative(x, [v*v for v in x])
        self.assertAlmostEqual(d[0], .002)
        self.assertAlmostEqual(d[-1], 1.998)
        for i in range(1, 500):
            self.assertAlmostEqual(d[i], 2*x[i])
        for x, y in (([0, 0], [1, 2]), ([0, 1], [1]), ([0], [1])):
            with self.assertRaises(ValueError):
                readers.derivative(x, y)

    def test_monotonic_and_gds_boundaries(self):
        self.assertEqual(readers.monotonic([1, 1, 2])['verdict'], 'PASS')
        self.assertEqual(readers.monotonic([1, 1-2e-12])['verdict'], 'FAIL')
        self.assertEqual(readers.monotonic([1, 1-5e-13])['verdict'], 'PASS')
        self.assertEqual(readers.nonnegative([0, 1])['verdict'], 'PASS')
        self.assertEqual(readers.nonnegative([-2e-12, 1])['verdict'], 'FAIL')
        self.assertEqual(readers.nonnegative([-5e-13, 1])['verdict'], 'PASS')

    def test_gm_ratio_and_continuity_boundaries(self):
        for temp in decks.TEMPS:
            bound = readers.Q/(readers.K*(temp+273.15))
            self.assertEqual(readers.gm_ratio([1, 2], [bound, 2*bound], temp)['verdict'], 'PASS')
            self.assertEqual(readers.gm_ratio([1, 2], [bound*(1+2e-12), 2*bound], temp)['verdict'], 'FAIL')
        self.assertEqual(readers.gm_ratio([0, 1], [0, 1], 27)['verdict'], 'FAIL')
        self.assertEqual(readers.gm_continuity([.95, 1])['verdict'], 'PASS')
        self.assertEqual(readers.gm_continuity([.95-1e-11, 1])['verdict'], 'FAIL')
        self.assertEqual(readers.gm_continuity([0, 0])['verdict'], 'PASS')

    def test_exchange_boundaries_and_historical_diagnostic(self):
        for a, b, expected in ((0, 1e-15, 'PASS'), (0, 1.0001e-15, 'FAIL'),
                               (1, 1+.999e-6, 'PASS'), (1, 1+1.001e-6, 'FAIL')):
            self.assertEqual(readers.symmetry([a], [b])['verdict'], expected)
        self.assertEqual(readers.symmetry([1], [])['verdict'], 'FAIL')
        # A hand-written half-Ig correlation is retained without causal attribution.
        row = [0, .002, .25, -11e-9, 9e-9, 2e-9, -12e-9, 8e-9, 4e-9]
        detail, = readers.exchange_details([row])
        self.assertAlmostEqual(detail['gate_removed_difference'], 0, places=22)
        self.assertAlmostEqual(detail['signed_difference'], -detail['half_gate_difference'])
        self.assertEqual(detail['normal_drain'], 9e-9)

    def test_temperature_strict_order_and_threshold_boundary(self):
        rows = [readers.assess(point(temp=t), analytic(point(temp=t))) for t in decks.TEMPS]
        self.assertEqual(readers.temperature(rows)['verdict'], 'PASS')
        self.assertEqual(readers.temperature(rows[:2])['verdict'], 'NOT_TESTED')
        for field, key in (('ioff', 'source_current'), ('vth_lin', 'vth')):
            bad = copy.deepcopy(rows)
            bad[1]['extractions'][field][key] = bad[0]['extractions'][field][key]
            self.assertEqual(readers.temperature(bad)['verdict'], 'FAIL')
        cross = readers.crossing([0, .5, 1], [0, 1e-7, 2e-7], [0, 2e-9, 4e-9], 1e-7)
        self.assertEqual(cross['vth'], .5)
        self.assertTrue(cross['gate_flag'])
        with self.assertRaises(ValueError):
            readers.crossing([0, 1], [0, 1e-8], [0, 0], 1e-7)

    def test_assessor_both_polarities_and_planted_failures(self):
        for polarity in ('n', 'p'):
            rows = [readers.assess(point(polarity=polarity, temp=t),
                                  analytic(point(polarity=polarity, temp=t))) for t in decks.TEMPS]
            readers.attach_temperature(rows)
            check.check_evaluable(rows)
            for row in rows:
                self.assertTrue(all(v['verdict'] == 'PASS' for v in row['checks'].values()))
        tables = analytic()
        tables['vg_100'][250][3] *= 100
        checks = readers.assess(point(), tables)['checks']
        for c in ('monotonic', 'gm_over_id', 'gm_continuity', 'symmetry'):
            self.assertEqual(checks[c]['verdict'], 'FAIL')
        tables = analytic()
        tables['vd_050'][250][3] *= .01
        self.assertEqual(readers.assess(point(), tables)['checks']['gds']['verdict'], 'FAIL')
        rows[0]['extractions'].pop('vth_lin')
        with self.assertRaises(check.CouldNotRun):
            check.check_evaluable(rows)

    def test_convergence_and_bias_fail_closed(self):
        for log in ('Error: bad command', 'Warning: singular matrix', 'doAnalyses: failed',
                    'DC simulation aborted', 'no such vector', 'fatal failure'):
            self.assertEqual(readers.convergence(0, log, analytic())['verdict'], 'FAIL')
        self.assertEqual(readers.convergence(1, '', analytic())['verdict'], 'FAIL')
        tables = analytic()
        del tables['op']
        self.assertEqual(readers.assess(point(), tables)['checks']['convergence']['verdict'], 'FAIL')
        tables = analytic()
        tables['op'][0][0] = tables['op'][0][1]
        self.assertEqual(readers.assess(point(), tables)['checks']['convergence']['verdict'], 'PASS')
        tables['vg_005'][20][1] = 1
        self.assertEqual(readers.assess(point(), tables)['checks']['convergence']['verdict'], 'FAIL')
        self.assertEqual(readers.assess(point(polarity='p'), analytic())['checks']['convergence']['verdict'], 'FAIL')

    def test_signed_dc_sweep_scale(self):
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        criteria = ('monotonic', 'gds', 'gm_over_id', 'gm_continuity', 'symmetry')
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            for polarity, label, indices in (('p', 'vg_005', range(501)), ('n', 'vd_050', (100,))):
                with self.subTest(polarity=polarity, analysis=label):
                    p = point(polarity=polarity)
                    tables = analytic(p)
                    for name, rows in tables.items():
                        path = Path(tmp)/(name+'.dat')
                        write_table(path, rows)
                        tables[name] = readers.read_table(path, op=name == 'op')
                    checks = readers.assess(p, tables)['checks']
                    for criterion in ('convergence', *criteria):
                        self.assertEqual(checks[criterion]['verdict'], 'PASS')

                    rows = tables[label]
                    for i in indices:
                        rows[i][0] *= -1
                    path = Path(tmp)/(label+'.dat')
                    write_table(path, rows)
                    tables[label] = readers.read_table(path)
                    result = readers.assess(p, tables)
                    checks = result['checks']
                    self.assertEqual(checks['convergence']['verdict'], 'FAIL')
                    self.assertEqual(checks['convergence']['diagnostics'],
                                     ['Error: table sweep scale does not match registered analysis '+label])
                    for criterion in criteria:
                        self.assertEqual(checks[criterion]['verdict'], 'NOT_TESTED')
                    self.assertEqual(result['extractions'], {})

    def test_source_current_defines_criteria_and_gate_flags(self):
        tables = analytic()
        baseline = readers.assess(point(), tables)
        for row in tables['vg_100']:
            row[4] *= 100
            row[5] = row[3]*.02
        changed = readers.assess(point(), tables)
        for criterion in ('monotonic', 'gds', 'gm_over_id', 'gm_continuity'):
            self.assertEqual(changed['checks'][criterion], baseline['checks'][criterion])
        self.assertTrue(changed['extractions']['ioff']['gate_flag'])
        self.assertEqual(changed['extractions']['vth_lin'], baseline['extractions']['vth_lin'])

    def test_parser_rejects_corrupt_tables(self):
        # Build outputs, including temporary reader fixtures, stay in build/.
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            path = Path(tmp)/'table.dat'
            rows = analytic()['vg_005']
            write_table(path, rows)
            self.assertEqual(readers.read_table(path), rows)
            for corrupt in (rows[:-1], rows+[rows[-1]], [r[:-1] for r in rows]):
                write_table(path, corrupt)
                with self.assertRaises(ValueError):
                    readers.read_table(path)
            for column, value in ((0, .009), (3, float('nan')), (3, float('inf'))):
                bad = copy.deepcopy(rows)
                bad[4][column] = value
                write_table(path, bad)
                with self.assertRaises(ValueError):
                    readers.read_table(path)
            path.write_text('wrong header\n')
            with self.assertRaises(ValueError):
                readers.read_table(path)
            write_table(path, analytic()['op'])
            self.assertEqual(len(readers.read_table(path, op=True)), 1)


class GridOutcomeTests(unittest.TestCase):
    def assert_no_new_children(self, prior_children):
        self.assertEqual(child_identities() - prior_children, set())

    def test_width_refusal_requires_guard_and_no_simulated_rows(self):
        log = 'zpdk45_refuse_wf_below_min: could not find a valid modelname'
        self.assertTrue(check.width_refused(1, log))
        self.assertFalse(check.width_refused(0, log))
        self.assertFalse(check.width_refused(1, 'could not find a valid modelname'))
        self.assertFalse(check.width_refused(1, log+'\nNo. of Data Rows : 1'))

    def fixture(self):
        planned = decks.grid()
        rows = [dict(point=p, checks={c: dict(verdict='PASS') for c in ('convergence', *check.CRITERIA)})
                for p in planned]
        return planned, rows, {c: [] for c in check.CRITERIA}

    def test_exact_classes_both_directions_and_count(self):
        planned, rows, expected = self.fixture()
        self.assertTrue(check.compare(rows, planned, expected)['passed'])
        self.assertFalse(check.compare(rows[:-1], planned, expected)['passed'])
        self.assertFalse(check.compare(rows[:-1]+rows[:1], planned, expected)['passed'])
        identity = decks.point_id(planned[0])
        expected['gds'] = [identity]
        self.assertEqual(check.compare(rows, planned, expected)['changes']['gds']['absent'], [identity])
        rows[0]['checks']['gds']['verdict'] = 'FAIL'
        self.assertTrue(check.compare(rows, planned, expected)['passed'])
        expected['gds'] = []
        self.assertEqual(check.compare(rows, planned, expected)['changes']['gds']['new'], [identity])
        rows[0]['checks']['convergence']['verdict'] = 'FAIL'
        expected['gds'] = [identity]
        self.assertFalse(check.compare(rows, planned, expected)['passed'])
        expected['convergence'] = [identity]
        with self.assertRaises(ValueError):
            check.validate_expected(expected, planned)

    def test_bad_expectations_and_unevaluated_are_not_accepted(self):
        planned, rows, expected = self.fixture()
        for values in (['unknown'], [decks.point_id(planned[0])]*2, 'invalid', [3]):
            with self.assertRaises(ValueError):
                check.validate_expected(dict(expected, gds=values), planned)
        rows[0]['checks']['temperature']['verdict'] = 'NOT_TESTED'
        self.assertFalse(check.compare(rows, planned, expected)['passed'])
        committed = json.loads(check.EXPECTED.read_text())
        self.assertEqual(check.validate_expected(committed, planned), committed)

    def test_timeout_reaps_child_and_never_counts_as_model_failure(self):
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            simulator = check.Simulator(sys.executable, timeout=.03)
            try:
                # An executable local script ignores ngspice arguments.
                program = Path(tmp)/'simulator'
                program.write_text('#!'+sys.executable+'\nimport time\ntime.sleep(10)\n')
                program.chmod(0o755)
                simulator.executable = program
                prior_children = child_identities()
                with self.assertRaises(check.CouldNotRun):
                    simulator.execute(Path(tmp)/'case', 'ignored')
                self.assertEqual(simulator.active, set())
                self.assert_no_new_children(prior_children)
            finally:
                simulator.close()

    def test_child_reaping_check_tolerates_an_unrelated_baseline_child(self):
        with subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE) as child:
            try:
                prior_children = child_identities()
                self.assertIn(child.pid, {pid for pid, _ in prior_children})
                self.assert_no_new_children(prior_children)
            finally:
                child.communicate(b'finish\n', timeout=5)

    def test_child_reaping_check_catches_a_zombie(self):
        prior_children = child_identities()
        with subprocess.Popen([sys.executable, '-c', 'pass']) as child:
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            with self.assertRaises(AssertionError):
                self.assert_no_new_children(prior_children)
        self.assert_no_new_children(prior_children)

    def test_child_reaping_check_catches_a_reused_pid(self):
        pid = 1234
        times = iter((500, 501))

        def stat_line(path):
            self.assertEqual(path, Path(f'/proc/{pid}/stat'))
            fields = ('Z', str(os.getpid()), *('0',) * 17, str(next(times)))
            return (f'{pid} (simulator (stub)) ' + ' '.join(fields)).encode()

        with patch(f'{__name__}.child_pids', return_value={pid}), patch.object(Path, 'read_bytes', stat_line):
            prior_children = child_identities()
            self.assertEqual(prior_children, {(pid, 500)})
            with self.assertRaisesRegex(AssertionError, r'\(1234, 501\)'):
                self.assert_no_new_children(prior_children)

    def test_missing_tool_exits_two_with_small_json(self):
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp, patch.dict('os.environ', {}, clear=True):
            out = Path(tmp)/'result.json'
            # Keep the infrastructure-control receipt away from native findings.
            output = io.StringIO()
            with patch.object(check, 'BUILD', Path(tmp)/'run'), redirect_stdout(output):
                self.assertEqual(check.main(['--out', str(out)]), 2)
            value = json.loads(out.read_text())
            self.assertEqual(json.loads(output.getvalue())['execution'], 'could not run')
            self.assertEqual(value['execution'], 'could not run')
            self.assertEqual(value['counts']['completed_points'], 0)

    def test_planned_count_comes_from_the_plan(self):
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp, \
                patch.dict('os.environ', {}, clear=True), \
                patch.object(decks, 'grid', return_value=[point()]), \
                patch.object(check, 'BUILD', Path(tmp)/'run'):
            out = Path(tmp)/'result.json'
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(check.main(['--out', str(out)]), 2)
            self.assertEqual(json.loads(output.getvalue())['execution'], 'could not run')
            self.assertEqual(json.loads(out.read_text())['counts']['planned_points'], 1)

    def test_batch_retains_completed_results_on_infrastructure_failure(self):
        planned = [point(w=w) for w in (.09, .2, 1, 5, 20)]
        rows = []
        completed = []
        def simulate(simulator, p, directory, library):
            if p['w'] == .2:
                raise check.CouldNotRun('named timeout')
            row = dict(point=p)
            completed.append(row)
            return row
        with patch.object(check, 'run_point', side_effect=simulate):
            with self.assertRaisesRegex(check.CouldNotRun, 'n-w0.2-l0.1-tt-t27: named timeout'):
                check.run_grid(None, planned, Path('unused'), Path('unused'), 1, rows)
        self.assertIn(dict(point=planned[0]), rows)
        self.assertEqual(rows, completed)
        self.assertLess(len(rows), len(planned))


class ExchangeRevisionTests(unittest.TestCase):
    def test_selected_tightened_deck(self):
        payload = decks.deck(point(), analyses=('vd_025',), tightened=True)
        self.assertIn('.options '+decks.TIGHT_OPTIONS, payload)
        self.assertEqual(payload.count('\ndc '), 1)
        self.assertNotIn('\nop\n', payload)
        self.assertIn('alter Vg = 0.25\ndc Vd 0 1 0.002', payload)
        for labels in ((), ('bad',)):
            with self.assertRaises(ValueError):
                decks.deck(point(), analyses=labels)

    def test_resistor_control_changes_only_one_channel_connection(self):
        original = (check.ROOT/'models/lib/zpdk45_corner.lib').read_text()
        for resistance in (100000, 1000):
            changed = decks.exchange_control_card(original, resistance)
            self.assertEqual(changed.count('Rgrid_exchange'), 1)
            restored = changed.replace(
                f'Rgrid_exchange d grid_internal_d {resistance:g}\nM1 grid_internal_d g s b ',
                'M1 d g s b ', 1)
            self.assertEqual(restored, original)
            with self.assertRaises(ValueError):
                decks.exchange_control_card(changed, resistance)
        with self.assertRaises(ValueError):
            decks.exchange_control_card(original, 0)

    def test_both_resistor_controls_require_a_converged_tightened_miss(self):
        planned = [decks.control_point(), point(w=.09, l=20, corner='ff')]
        results = [dict(point=p, checks={c: dict(verdict='PASS')
                   for c in ('convergence', *check.CRITERIA)}) for p in planned]
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        class GuardSimulator:
            def execute(self, directory, payload):
                directory.mkdir(parents=True, exist_ok=True)
                (directory/'ngspice.log').write_text(
                    'zpdk45_refuse_wf_below_min\ncould not find a valid modelname\n')
                return dict(exit_status=1)
        for convergence, tightened, detected in (('PASS', 'FAIL', True),
                                                 ('PASS', 'PASS', False),
                                                 ('FAIL', 'FAIL', False)):
            def run(simulator, p, directory, library):
                row = copy.deepcopy(next(r for r in results if r['point'] == p))
                if directory.name == 'discontinuity':
                    row['checks']['gm_continuity']['verdict'] = 'FAIL'
                else:
                    resistance = 1000 if directory.name.endswith('_small') else 100000
                    self.assertIn(f'Rgrid_exchange d grid_internal_d {resistance:g}',
                                  (library/'zpdk45_corner.lib').read_text())
                    self.assertEqual(p, planned[1 if resistance == 1000 else 0])
                    row['exchange_retry'] = dict(convergence=dict(verdict=convergence),
                                                 tightened=dict(verdict=tightened))
                return row
            with tempfile.TemporaryDirectory(dir=root) as tmp, patch.object(check, 'run_point', side_effect=run):
                controls = check.negative_controls(GuardSimulator(), planned, results,
                                                  Path(tmp), check.ROOT/'models/lib')
            self.assertEqual(controls['exchange_asymmetry'], detected)
            self.assertEqual(controls['exchange_asymmetry_small'], detected)
            self.assertTrue(all(controls[c] for c in check.CONTROLS if not c.startswith('exchange_')))

    def test_accuracy_difference_boundaries_and_reference(self):
        def row(current):
            return [0, .002, .25, current, 0, 0, current, 0, 0]
        for default, tightened, exceeds in ((2e-15, 1e-15, False), (2.01e-15, 1e-15, True),
                                            (1.000001, 1, False), (1.000002, 1, True)):
            result = readers.accuracy_difference([row(default)], [row(tightened)])
            self.assertEqual(result['exceeds_allowance'], exceeds)
            self.assertAlmostEqual(result['max_relative']['relative_error'], abs(default-tightened)/tightened)
        self.assertIsNone(readers.accuracy_difference([row(1)], [row(0)])['max_relative']['relative_error'])
        self.assertTrue(readers.accuracy_difference([row(1)], [row(-1)])['exceeds_allowance'])
        with self.assertRaises(ValueError):
            readers.accuracy_difference([row(1)], [])
        other = row(1); other[1] = .004
        with self.assertRaises(ValueError):
            readers.accuracy_difference([row(1)], [other])

    def run_fixture(self, default, tightened, omit=False):
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        class FakeSimulator:
            def __init__(self):
                self.calls = []
            def execute(self, directory, payload):
                self.calls.append(payload)
                directory.mkdir(parents=True, exist_ok=True)
                (directory/'ngspice.log').write_text('')
                data = tightened if '.options' in payload else default
                for label, rows in data.items():
                    if 'wrdata '+label+'.dat' in payload and not (omit and '.options' in payload):
                        write_table(directory/(label+'.dat'), rows)
                return dict(exit_status=0)
        simulator = FakeSimulator()
        with tempfile.TemporaryDirectory(dir=root) as work:
            result = check.run_point(simulator, point(), Path(work), Path('unused'))
        return result, simulator.calls

    def test_accuracy_maxima_keep_independent_points(self):
        def comparison(default, tightened):
            def row(current):
                return [0, .002, .25, current, 0, 0, current, 0, 0]
            return readers.accuracy_difference([row(default)], [row(tightened)])
        rows = [dict(point=point(w=width), exchange_retry=dict(accuracy={'vd_025': value}))
                for width, value in ((.09, comparison(2e-12, 1e-12)),
                                     (1, comparison(1.001, 1)))]
        summary = check.accuracy_summary(rows)
        self.assertEqual(summary['compared_points'], 2)
        self.assertEqual(summary['max_absolute']['point']['w'], 1)
        self.assertEqual(summary['max_relative']['point']['w'], .09)
        self.assertEqual(check.accuracy_summary([]), dict(compared_points=0))

    def test_only_exchange_uses_retry_and_both_results_are_retained(self):
        accurate = analytic()
        default = copy.deepcopy(accurate)
        default['vd_025'][1][3] *= 1.1
        baseline = readers.assess(point(), default)
        result, calls = self.run_fixture(default, accurate)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result['exchange_retry']['analyses'], ['vd_025'])
        self.assertEqual(result['exchange_retry']['convergence']['analyses'], ['vd_025'])
        self.assertEqual(calls[1].count('\ndc '), 1)
        self.assertEqual(result['exchange_retry']['default'], baseline['checks']['symmetry'])
        self.assertEqual(result['checks']['symmetry']['verdict'], 'PASS')
        self.assertTrue(result['exchange_retry']['accuracy']['vd_025']['exceeds_allowance'])
        self.assertEqual(result['exchange_retry']['default_misses'], baseline['exchange_misses'])
        for criterion in ('convergence', 'monotonic', 'gds', 'gm_over_id', 'gm_continuity'):
            self.assertEqual(result['checks'][criterion], baseline['checks'][criterion])
        self.assertEqual(result['extractions'], baseline['extractions'])

    def test_clean_default_has_no_retry_and_persistent_miss_fails(self):
        data = analytic()
        result, calls = self.run_fixture(data, data)
        self.assertEqual(len(calls), 1)
        self.assertNotIn('exchange_retry', result)
        data['vd_025'][1][3] *= 1.1
        result, calls = self.run_fixture(data, data)
        self.assertEqual(result['checks']['symmetry']['verdict'], 'FAIL')
        self.assertTrue(result['exchange_retry']['tightened_misses'])

    def test_incomplete_retry_is_never_accepted(self):
        data = analytic()
        data['vd_025'][1][3] *= 1.1
        result, calls = self.run_fixture(data, data, omit=True)
        self.assertEqual(result['checks']['convergence']['verdict'], 'PASS')
        self.assertEqual(result['checks']['symmetry']['verdict'], 'NOT_TESTED')
        self.assertEqual(result['exchange_retry']['convergence']['verdict'], 'FAIL')

    def test_retry_rejects_wrong_sweep_scale(self):
        tightened = analytic()
        default = copy.deepcopy(tightened)
        default['vd_025'][1][3] *= 1.1
        tightened['vd_025'][100][0] *= -1
        result, calls = self.run_fixture(default, tightened)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result['checks']['convergence']['verdict'], 'PASS')
        self.assertEqual(result['checks']['symmetry']['verdict'], 'NOT_TESTED')
        convergence = result['exchange_retry']['convergence']
        self.assertEqual(convergence['verdict'], 'FAIL')
        self.assertEqual(convergence['diagnostics'],
                         ['Error: table sweep scale does not match registered analysis vd_025'])


class CapacitanceReportTests(unittest.TestCase):
    def test_geometry_biases_orientations_and_excitation(self):
        from checks.models.grid import capacitance as cap
        points = cap.points()
        self.assertEqual(len(points), 10)
        for polarity in ('n', 'p'):
            self.assertEqual({(p['w'], p['l']) for p in points if p['polarity'] == polarity},
                             {(.09, .05), (.09, 20), (20, .05), (20, 20), (1, .2)})
        for p in points:
            for gate in (0, 1):
                for excitation in ('d', 's', 'b'):
                    payload = cap.deck(p, gate, excitation, 'lib')
                    self.assertEqual(payload.count('\n.lib '), 1)
                    self.assertIn('Xs ss gs ds bs '+p['polarity']+'fet_core_x', payload)
                    sign = 1 if p['polarity'] == 'n' else -1
                    self.assertIn('Vgn gn 0 DC {} AC 0'.format(sign*gate), payload)
                    self.assertIn('V{0}n {0}n 0 DC 0 AC 1'.format(excitation), payload)
        with self.assertRaises(ValueError):
            cap.deck(point(), 0, 'x', 'lib')

    def test_ac_reader_sign_units_ratios_and_invalid_samples(self):
        from checks.models.grid import capacitance as cap
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        header = 'frequency '+' '.join('imag(i(v{}{}))'.format(t, tag) for tag in ('n', 's') for t in cap.TERMINALS)
        with tempfile.TemporaryDirectory(dir=root) as work:
            path = Path(work)/'ac.dat'
            values = [cap.FREQUENCY] + [v*2*math.pi*cap.FREQUENCY*1e-15 for v in (2, 3, 4, -9, 4, 3, 2, -9)]
            path.write_text(header+'\n'+' '.join(map(str, values))+'\n')
            read = cap.read(path)
            self.assertAlmostEqual(read['normal']['d']/1e-15, 2)
            samples = {axis: copy.deepcopy(read) for axis in ('d', 's', 'b')}
            for axis in ('d', 's'):
                for orientation in ('normal', 'swapped'):
                    samples[axis][orientation][axis] *= -1
            report = cap.summarize(samples, 0)
            self.assertAlmostEqual(report['normal']['body_drain_source_ratio'], .5)
            self.assertAlmostEqual(report['swapped']['body_drain_source_ratio'], 2)
            self.assertAlmostEqual(report['normal']['cdd_f']/1e-15, 2)
            self.assertAlmostEqual(report['normal']['css_f']/1e-15, 4)
            self.assertAlmostEqual(report['normal']['terminal_larger_smaller_ratio'], 2)
            self.assertAlmostEqual(report['normal']['cbd_f']/1e-15, -9)
            self.assertAlmostEqual(report['normal']['cbs_f']/1e-15, -9)
            self.assertNotIn('cdb_f', cap.summarize(samples, 1)['normal'])
            invalid = copy.deepcopy(samples)
            invalid['s']['normal']['s'] = 0
            with self.assertRaises(ValueError):
                cap.summarize(invalid, 1)
            for text in ('bad\n', header+'\n1 2\n', header+'\n'+' '.join(['nan']*9)+'\n',
                         header+'\n'+' '.join(map(str, [1]+values[1:]))+'\n'):
                path.write_text(text)
                with self.assertRaises(ValueError):
                    cap.read(path)


class RecordedFactsTests(unittest.TestCase):
    def test_report_rounds_values_but_keeps_extremum_locations(self):
        def row(current):
            return [0, .002, .25, current, 0, 0, current, 0, 0]
        differences = readers.accuracy_difference([row(2.23456789e-12)], [row(1e-12)])
        accuracy = check.accuracy_summary([dict(point=point(), exchange_retry=dict(
            accuracy={'vd_025': differences}))])
        sample = dict(point=point(), gate_magnitude_v=0, drain_normalized_v=0,
                      frequency_hz=capacitance.FREQUENCY, capacitances=dict(
                          normal=dict(cgd_f=1.23456789e-15), swapped=dict(cgd_f=2.34567891e-15)))
        second = dict(sample, point=point(polarity='p'))
        samples = [sample, second]
        report = facts.report(accuracy, 1, samples, planned_points=7)
        self.assertEqual(report['default_accuracy']['planned_points'], 7)
        self.assertEqual(report['default_accuracy']['tightened_points'], 1)
        maximum = report['default_accuracy']['max_absolute']
        self.assertEqual(maximum['point'], decks.point_id(point()))
        self.assertEqual(maximum['analysis'], 'vd_025')
        self.assertEqual(maximum['orientation'], 'normal')
        self.assertEqual(maximum['absolute_error'], 1.23457e-12)
        self.assertEqual(maximum['default_current'], 2.23457e-12)
        self.assertEqual(maximum['tightened_current'], 1e-12)
        self.assertEqual(report['capacitance']['frequency_hz'], capacitance.FREQUENCY)
        self.assertEqual(report['capacitance']['observations'][0]['capacitances']['normal']['cgd_f'],
                         1.23457e-15)
        for frequency in (17, None, math.nextafter(capacitance.FREQUENCY, math.inf)):
            with self.subTest(frequency=frequency):
                bad = dict(second, frequency_hz=frequency)
                if frequency is None:
                    del bad['frequency_hz']
                with self.assertRaisesRegex(ValueError, r'frequency_hz.*sample 2'):
                    facts.report(accuracy, 1, [sample, bad], planned_points=7)

    def test_rounding_boundary_and_nonfinite_values(self):
        self.assertEqual(facts.rounded([1.234564e-13, 1.2345651e-13]),
                         [1.23456e-13, 1.23457e-13])
        for value in (float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                facts.rounded(dict(value=value))

    def test_exact_counts_locations_and_both_directions_of_drift(self):
        baseline = dict(points=104, location='n-w1-l1-tt-t27', value=1.23456e-13)
        self.assertEqual(facts.differences(baseline, baseline), [])
        for key, value in (('points', 103), ('points', 105), ('location', 'other'),
                           ('value', 1.23455e-13), ('value', 1.23457e-13)):
            self.assertEqual(facts.differences(dict(baseline, **{key: value}), baseline), [key])
        for changed in ({}, dict(baseline, extra=1), dict(baseline, points='104')):
            self.assertTrue(facts.differences(changed, baseline))

    def test_record_requires_explicit_request_and_success(self):
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as work:
            path = Path(work)/'measured.json'
            baseline = dict(count=104, value=1.23456e-13)
            result = facts.reconcile(baseline, record=True, eligible=True, path=path)
            self.assertTrue(result['matched'])
            original = path.read_bytes()
            self.assertFalse(facts.reconcile(dict(baseline, count=103), path=path)['matched'])
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaises(ValueError):
                facts.reconcile(dict(baseline, count=103), record=True, path=path)
            self.assertEqual(path.read_bytes(), original)
            self.assertTrue(facts.reconcile(baseline, path=path)['matched'])

    def test_report_keeps_independent_extrema_and_all_capacitance_sides(self):
        record = json.loads(facts.PATH.read_text())
        accuracy = record['default_accuracy']
        self.assertNotEqual(accuracy['max_absolute']['point'], accuracy['max_relative']['point'])
        observations = record['capacitance']['observations']
        self.assertEqual(len(observations), 90)
        self.assertEqual(len({(v['point'], v['gate_magnitude_v'], v['drain_normalized_v']) for v in observations}), 90)
        for row in observations:
            self.assertEqual(set(row['capacitances']), {'normal', 'swapped'})
        ranges = facts.capacitance_ranges(record)
        self.assertGreater(ranges['n']['gate_source_drain_zero'][1], 1)
        for polarity in ('n', 'p'):
            self.assertEqual(ranges[polarity]['body_drain_source_zero'], [1, 1])
        bad = copy.deepcopy(record)
        bad['capacitance']['observations'].pop()
        with self.assertRaises(ValueError):
            facts.capacitance_ranges(bad)
        bad = copy.deepcopy(record)
        bad['capacitance']['observations'][0]['capacitances']['normal']['cgd_f'] *= 2
        self.assertTrue(facts.differences(bad, record))

    def test_capacitance_summaries_require_declared_frequency(self):
        record = json.loads(facts.PATH.read_text())
        for frequency in (17, None, str(capacitance.FREQUENCY),
                          math.nextafter(capacitance.FREQUENCY, math.inf)):
            bad = copy.deepcopy(record)
            if frequency is None:
                del bad['capacitance']['frequency_hz']
            else:
                bad['capacitance']['frequency_hz'] = frequency
            for summarize in (facts.capacitance_ranges, facts.near_zero_facts):
                with self.subTest(summary=summarize.__name__, frequency=frequency):
                    with self.assertRaisesRegex(ValueError, 'frequency_hz'):
                        summarize(bad)

    def test_limits_read_recorded_numbers_and_explain_orientation(self):
        from models.fit.limits import grid_lines
        record = json.loads(facts.PATH.read_text())
        sweep = next(r for r in record['gate_sweep']
                     if r['point'] == 'n-w20-l20-tt-t27' and r['gate_magnitude_v'] == .3)
        sweep['terminal_total_ratio'] = 123.456
        sweep['gate_source_f'] = -abs(sweep['gate_drain_f'])
        record['default_accuracy']['planned_points'] = 1234
        record['default_accuracy']['tightened_points'] = 17
        record['default_accuracy']['max_relative']['relative_error'] = .01234
        record['default_accuracy']['max_absolute']['absolute_error'] = 9.876e-13
        record['default_accuracy']['max_relative']['default_current'] = -8.765e-12
        record['default_accuracy']['max_absolute']['default_current'] = -4.321e-11
        on = next(r for r in record['capacitance']['observations']
                  if r['gate_magnitude_v'] == 1 and r['drain_normalized_v'] == 0)
        on['capacitances']['normal']['terminal_larger_smaller_ratio'] = 9.876
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as work:
            target = Path(work)/'checks/models/grid/measured.json'
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps(record))
            junction = Path(work)/'checks/models/junction/facts.json'
            junction.parent.mkdir(parents=True)
            junction.write_text((check.ROOT/'checks/models/junction/facts.json').read_text())
            cap, leakage = grid_lines(Path(work))
        text = '\n'.join(cap+leakage)
        for phrase in ('1,234-point project run', 'allowance at 17 points', '1.234 %',
                       '9.876e-13 A', '8.8 pA', '43 pA', 'LVS accepts either',
                       'zero drain bias', 'abstol=1e-18', '1 pA at any current',
                       '1 pA to tens', 'Points where the orientations agreed were not compared'):
            self.assertIn(phrase, text)
        for phrase in ('reference', 'fitted separately', 'equal starting values', 'repair this asymmetry',
                       'about 1 pA and below', 'default diffusion areas', 'acceptance criterion', 'selectors',
                       'target rows'):
            self.assertNotIn(phrase, text.lower())
        for phrase in ('body share', 'can be negative', 'Terminal-total ratio',
                       'higher voltage for nMOS', 'lower voltage for pMOS',
                       'tied together', 'pass transistor', 'including shared diffusions',
                       'contact lobes', '9.7%', 'ratios grow at every sampled step', '`capmod`', '`xpart`', "model's target measurements"):
            self.assertIn(phrase, text)
        self.assertIn('| 9.88 |', text)
        self.assertIn('largest recorded nMOS terminal-total ratio is 123', text)
        self.assertIn('W/L = 20/20 µm and |Vgs| = 0.3 V', text)
        self.assertIn('accepts these terms on direct and checked instances, including a partial set\n'
                      'that the simulator refuses on a checked subcircuit.', text)
        self.assertNotIn('on direct instances only', text)
        self.assertIn('gate shares have opposite signs', text)
        self.assertIn('complex currents at the two channel terminals agree', text)
        self.assertIn('give all four or none', text)
        self.assertIn("schematic's drain passes LVS", text)
        self.assertNotIn('PCell', text)
        self.assertNotIn('do not yet', text)

    def test_terminal_totals_body_shares_and_sign_exchange_are_recorded(self):
        from checks.models.grid import capacitance as cap
        record = json.loads(facts.PATH.read_text())
        rows = facts.capacitance_rows(record)
        for p in cap.points():
            by_bias = {r['drain_normalized_v']: r['capacitances'] for r in rows
                       if r['point'] == cap.point_id(p) and r['gate_magnitude_v'] == 1}
            for left, right in (('cgd_f', 'cgs_f'), ('cbd_f', 'cbs_f'), ('cdd_f', 'css_f')):
                minus, zero, plus = [by_bias[bias]['normal'] for bias in (-1e-12, 0, 1e-12)]
                self.assertEqual(minus[left], plus[right])
                self.assertEqual(minus[right], plus[left])
                self.assertEqual(zero[left], plus[left])
                self.assertEqual(zero[right], plus[right])
                for bias in (-1e-12, 1e-12):
                    self.assertEqual(by_bias[bias]['normal'][left], by_bias[bias]['swapped'][left])
            for side in ('normal', 'swapped'):
                values = by_bias[0][side]
                self.assertAlmostEqual(values['terminal_larger_smaller_ratio'],
                    max(values['cdd_f'], values['css_f'])/min(values['cdd_f'], values['css_f']), places=4)
        summary = facts.near_zero_facts(record)
        self.assertEqual(len(summary), 10)
        for row in summary:
            self.assertGreater(row['terminal_ratio'], 1)
            self.assertEqual(set(row['crossings_v']), {'gate', 'terminal'})
        bad = copy.deepcopy(record)
        bad['capacitance']['observations'] = [r for r in rows if r['drain_normalized_v'] != 1e-12]
        with self.assertRaises(ValueError):
            facts.near_zero_facts(bad)

    def test_grid_cli_caps_jobs_and_refuses_invalid_budget_before_work(self):
        root = check.ROOT/'build/grid-tests'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as work, \
                patch.dict('os.environ', {'ZPDK45_JOBS': '2'}, clear=True), \
                patch.object(check, 'BUILD', Path(work)/'run'):
            for options, wanted in (([], 2), (['--jobs', '6'], 2), (['--jobs', '1'], 1)):
                out = Path(work)/'out.json'
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(check.main(['--out', str(out), *options]), 2)
                self.assertEqual(json.loads(output.getvalue())['execution'], 'could not run')
                self.assertEqual(json.loads(out.read_text())['jobs'], wanted)
            for value in ('0', 'abc', '65'):
                with patch.dict('os.environ', ZPDK45_JOBS=value), patch.object(check, 'run_grid') as run:
                    with self.assertRaises(ValueError):
                        check.main([])
                    run.assert_not_called()
