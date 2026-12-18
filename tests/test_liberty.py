# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure Python tests: generated topology, bench refusals and Liberty controls."""
from collections import defaultdict
from copy import deepcopy
from functools import cache
from itertools import pairwise, product
import json
import math
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.digital.liberty import bench, config, writer
from generators.digital.liberty.parse import parse
from generators.digital.liberty.config import ALL_NAMES
from generators.digital.stdcells.generate import build, cdl, topology


TIMESTEP_ABORT = SimpleNamespace(returncode=1, stdout=('doAnalyses: TRAN:  Timestep too small; time = 2.47867e-09\n'))
SETTLED_FALL = SimpleNamespace(returncode=0, stdout=('delay = 5.577173e-11\ntransition = 2e-11\ny_before = 0.9\n'
                                                     'y_after = 0\nq_late = 0\n'))


def fixture(names=ALL_NAMES, corner='tt', slews=(10, 40, 160), loads=(1, 4, 16)):
    specs = config.contracts(tuple(names))
    rng = random.Random(20020)
    keys = sorted(writer.expected_keys(specs, slews, loads))
    return dict(schema=1, corner=corner, cells=specs, slews_ps=list(slews), loads_ff=list(loads),
                values=[dict(zip(writer.FIELDS, key), value=rng.uniform(.01, .1)) for key in keys])


def link_max_libraries(source, target, record):
    target.mkdir()
    for filename, info in record['files'].items():
        if info['view'] == 'max':
            (target/filename).symlink_to(source/filename)


class LibertyTests(unittest.TestCase):
    def test_parser_rejects_malformed_tokens_and_arguments(self):
        for statement in ('delay_model : "unclosed ;', 'note : /* unclosed;',
                          r'cell \ (INV_X1) {}', 'cell (INV_X1,) {}', 'values ("1.0",);'):
            with self.subTest(statement=statement), self.assertRaises(ValueError):
                parse('library (test) { ' + statement + ' }')

    def test_parser_reports_stray_backslash_with_attribute_context(self):
        backslash = '\\'
        for statement, context in ((r'area /* comment */ : 1314.2262 \;', " in attribute 'area'"),
                                   (r'cell \ (INV_X1) {}', ''),
                                   (r'values (\1);', ''),
                                   (r'area : 1; \ cell () {}', '')):
            with self.subTest(statement=statement):
                text = 'library (test) { ' + statement + ' }'
                with self.assertRaises(ValueError) as error:
                    parse(text)
                self.assertEqual(str(error.exception),
                                 f'Invalid Liberty token {backslash!r}{context} at offset {text.index(backslash)}')

    def test_parser_preserves_continuations_escapes_and_valid_arguments(self):
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=newline):
                text = ('library \\' + newline + '(test) { '
                        r'note : "escaped \"quote\", \\ and /*"; '
                        'group () {} ff (IQ, \\' + newline + 'IQN) {} }')
                lib = parse(text)
                self.assertEqual(lib.args, ('test',))
                self.assertEqual(lib.attrs['note'], 'escaped "quote", \\ and /*')
                self.assertEqual(lib.groups[0].args, ())
                self.assertEqual(lib.groups[1].args, ('IQ', 'IQN'))

    def test_inventory_and_topology_truth(self):
        specs = config.contracts()
        self.assertEqual(set(specs), set(ALL_NAMES))
        self.assertEqual(len(specs), 38)
        expected = {'NAND4_X1': lambda a,b,c,d: not(a and b and c and d),
                    'NOR4_X1': lambda a,b,c,d: not(a or b or c or d), 'AND3_X1': lambda a,b,c: a and b and c,
                    'OR3_X1': lambda a,b,c: a or b or c, 'XNOR2_X1': lambda a,b: a == b,
                    'AOI211_X1': lambda a,b,c,d: not((a and b) or c or d),
                    'OAI211_X1': lambda a,b,c,d: not((a or b) and c and d)}
        for name, spec in specs.items():
            self.assertEqual(spec['inputs'] + ([spec['output']] if spec['output'] else []) + spec['supplies'], list(topology(name)[0]))
            for arc in spec['arcs']:
                self.assertEqual(bench.sensitized(name, arc, specs), arc['positive'])
                bad = dict(arc, positive=not arc['positive'])
                with self.assertRaises(ValueError): bench.sensitized(name, bad, specs)
            if name in expected:
                for bits in product((0, 1), repeat=len(spec['inputs'])):
                    self.assertEqual(config.logic_value(name, dict(zip(spec['inputs'], bits))), int(expected[name](*bits)))
        self.assertEqual([n for n,s in specs.items() if s['output'] is None],
                         ['TAPCELL_X1', 'FILL_X1', 'FILL_X2', 'FILL_X4'])
        for rows in ([], [('N', 'n', 'Y', 'VDD', 'VSS'), ('P', 'p', 'Y', 'VSS', 'VDD')]):
            with self.assertRaises(ValueError): config.switch_value(rows, {}, 'Y')

    def test_every_corner_uses_checked_subcircuits(self):
        cells = [build(name) for name in ALL_NAMES]
        netlists = [cdl(cell) for cell in cells]
        for corner in config.CORNERS:
            for cell, netlist in zip(cells, netlists, strict=True):
                text = config.corner_cdl(netlist, corner)
                self.assertFalse(any(l.startswith('M') for l in text.splitlines()))
                if cell.devices: self.assertIn('fet_core_x', text)
            voltage, temperature, _ = config.corner_conditions(corner)
            text = bench.logic_deck('INV_X1', config.contracts()['INV_X1']['arcs'][0], True, 40, 4, config.contracts(), corner)
            self.assertIn('.lib '+('zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib')+' '+corner, text)
            self.assertIn(f'.temp {temperature}', text)
            self.assertIn('val='+format(.5*voltage, '.16g'), text)
        with self.assertRaises(ValueError): config.corner_cdl('Mbad x y z b unknown W=1n', 'tt')
        with self.assertRaises(ValueError): config.corner_conditions('unknown')

    def test_all_cells_corners_round_trip_and_design_limits(self):
        for corner in config.CORNERS:
            data = fixture(corner=corner)
            text = writer.emit(data)
            self.assertEqual(writer.round_trip(data, text), len(data['values']))
            lib = parse(text)
            self.assertEqual(lib.attrs['default_max_transition'], '0.16')
            self.assertEqual(len(lib.children('cell')), 38)
            self.assertNotIn('internal_power', text)
        pilot = config.GRIDS['pilot']
        data = fixture(config.PILOT_CELLS, slews=pilot.slews_ps, loads=pilot.loads_ff)
        self.assertEqual(writer.round_trip(data, writer.emit(data)), len(data['values']))

    def test_writer_sense_follows_each_truth_table_condition(self):
        from checks.liberty.validation import sensitizing_states, switch_function
        names = ('XOR2_X1', 'XNOR2_X1', 'MUX2_X1', 'AOI21_X1')
        text = writer.emit(fixture(names))
        for cell in parse(text).children('cell'):
            name, = cell.args
            output, = (p for p in cell.children('pin') if p.args == ('Y',))
            inputs = topology(name)[0][:-3]
            expected = {}
            for source in inputs:
                sides = [pin for pin in inputs if pin != source]
                for bits in product((0, 1), repeat=len(sides)):
                    state = dict(zip(sides, bits))
                    before = switch_function(name, {**state, source: 0})
                    after = switch_function(name, {**state, source: 1})
                    if before != after:
                        condition = ' & '.join(('' if bit else '!')+pin for pin, bit in state.items())
                        expected[source, condition] = 'positive_unate' if after > before else 'negative_unate'
            self.assertEqual({(a.attrs['related_pin'], a.attrs['when']): a.attrs['timing_sense']
                              for a in output.children('timing')}, expected)
            self.assertEqual(len(output.children('timing')), len(expected))
        for sense in ('negative_unate', 'non_unate'):
            bad = text.replace('timing_sense : positive_unate;', f'timing_sense : {sense};', 1)
            with self.assertRaisesRegex(ValueError, 'sensitizing states or senses'):
                sensitizing_states(parse(bad))

    def test_reemit_only_changes_the_previous_conditional_sense_lines(self):
        names = ('XOR2_X1', 'AOI21_X1', 'DFF_X1')
        data = fixture(names)
        expected = writer.emit(data)
        cell_start = expected.index('  cell (XOR2_X1)')
        cell_stop = expected.index('  cell (AOI21_X1)')
        old_cell = expected[cell_start:cell_stop]
        for sense in ('positive_unate', 'negative_unate'):
            old_cell = old_cell.replace(f'timing_sense : {sense};', 'timing_sense : non_unate;')
        old = expected[:cell_start] + old_cell + expected[cell_stop:]
        new = writer.reemit_arc_senses(old, 'tt', names=names)
        self.assertEqual(new, expected)
        changed = [(a, b) for a, b in zip(old.splitlines(), new.splitlines(), strict=True) if a != b]
        self.assertCountEqual(changed, [('        timing_sense : non_unate;', f'        timing_sense : {sense};')
                                        for sense in ('negative_unate', 'positive_unate') for _ in range(2)])
        with self.assertRaisesRegex(ValueError, 'previous Liberty writer'):
            writer.reemit_arc_senses(old.replace('        when :', '         when :', 1), 'tt', names=names)

    def test_named_axes_and_malformed_seven_point_tables(self):
        import re
        self.assertEqual(config.GRIDS, {'shipped': config.Grid((10, 40, 160), (1, 4, 16)),
                                        'pilot': config.Grid((2, 5, 10, 20, 40, 80, 160), (.25, .5, 1, 2, 4, 8, 16))})
        names = config.PILOT_CELLS
        for grid in config.GRIDS.values():
            data = fixture(names, slews=grid.slews_ps, loads=grid.loads_ff)
            text = writer.emit(data)
            self.assertEqual(writer.read_grid(parse(text)), grid)
            self.assertEqual(writer.read_library(text, 'tt', names=names),
                             writer.read_library(text, 'tt', names=names, grid=grid))
        grid = config.GRIDS['pilot']
        text = writer.emit(fixture(names, slews=grid.slews_ps, loads=grid.loads_ff))
        row = re.search(r'values \("([^"]+)", ', text)
        short = text[:row.start(1)] + row[1].rsplit(', ', 1)[0] + text[row.end(1):]
        with self.assertRaisesRegex(ValueError, 'column count'):
            writer.read_library(short, 'tt', names=names)
        short = text[:row.start(1)] + text[row.end(1)+4:]
        with self.assertRaisesRegex(ValueError, 'row count'):
            writer.read_library(short, 'tt', names=names)
        with self.assertRaisesRegex(ValueError, 'recorded grid'):
            writer.read_library(text, 'tt', names=names, grid=config.SHIPPED_GRID)
        with self.assertRaisesRegex(ValueError, 'Constraint axes'):
            writer.read_library(text.replace('0.002, 0.005', '0.003, 0.005', 1), 'tt', names=names)

    def test_trial_library_preserves_unselected_cells_and_uses_both_template_sets(self):
        from checks.liberty.validation import trial_library
        grid = config.GRIDS['pilot']
        names = ('INV_X1', 'DFFR_X1')
        shipped = writer.emit(fixture())
        pilot = writer.emit(fixture(names, slews=grid.slews_ps, loads=grid.loads_ff))
        trial = trial_library(shipped, pilot, 'tt', names)
        templates = writer.table_templates(parse(trial))
        self.assertEqual(set(templates), {'delay', 'constraint', 'pilot_delay', 'pilot_constraint'})
        self.assertEqual(writer.table_axes(templates['pilot_delay']), (grid.slews_ps, grid.loads_ff))
        self.assertEqual(writer.table_axes(templates['pilot_constraint']), (grid.slews_ps, grid.slews_ps))
        self.assertEqual({key: value for key, value in writer.read_values(trial).items() if key[0] in names},
                         writer.read_values(pilot))
        self.assertEqual({key: value for key, value in writer.read_values(trial).items() if key[0] not in names},
                         {key: value for key, value in writer.read_values(shipped).items() if key[0] not in names})
        with self.assertRaisesRegex(ValueError, 'recorded grid'):
            trial_library(shipped, writer.emit(fixture(names)), 'tt', names)

    def test_required_negative_controls(self):
        from checks.liberty.validation import mutations
        data = fixture()
        text = writer.emit(data)
        controls = mutations(text)
        self.assertEqual(set(controls), {'rise_fall', 'setup_hold', 'ten_percent', 'function', 'unordered_index', 'conditional_arc', 'sequential_arc'})
        for name, bad in controls.items():
            with self.subTest(control=name), self.assertRaises(ValueError): writer.round_trip(data, bad)

    def test_extra_structure_units_pins_and_operating_conditions(self):
        data = fixture()
        text = writer.emit(data)
        for bad in (text.replace('"1ns"', '"1ps"'), text.replace('temperature : 27;', 'temperature : 25;'),
                    text.replace('area :', 'unknown : 1; area :', 1),
                    text.replace('pin (A)', 'pin (WRONG)', 1),
                    text.replace('pg_pin (VDD)', 'pg_pin (BAD)', 1),
                    text.replace('clocked_on : "CLK"', 'clocked_on : "D"'),
                    text.replace('default_max_transition : 0.16;', 'default_max_transition : 0.32;'),
                    text.replace('max_capacitance : 0.016;', 'max_capacitance : 0.017;', 1),
                    text.replace('variable_1 : input_net_transition', 'variable_1 : total_output_net_capacitance')):
            with self.assertRaises((ValueError, KeyError)): writer.round_trip(data, bad)

    def test_record_refusals(self):
        original = fixture(('INV_X1',))
        for mutate in (lambda d: d['values'].pop(), lambda d: d['values'].append(d['values'][0]),
                       lambda d: d['values'][0].update(value=math.nan), lambda d: d.update(slews_ps=[40, 10, 160]),
                       lambda d: d['cells']['INV_X1'].update(function='A')):
            data = deepcopy(original); mutate(data)
            with self.assertRaises(ValueError): writer.emit(data)

    def test_measurement_and_search_controls(self):
        good = 'delay = 1e-11\ntransition = 2e-11\ny_before = 0\ny_after = 1\n'
        self.assertTrue(bench.functional(bench.measurements(good), False))
        for bad in (good+'delay = 0\n', good.replace('transition', 'missing'), good.replace('1e-11', 'nan')):
            with self.assertRaises(ValueError): bench.measurements(bad)
        result = bench.bisect_constraint(lambda v: v >= 17.25, -512, 512)
        self.assertLessEqual(result['fail_ps'], 17.25)
        self.assertGreaterEqual(result['pass_ps'], 17.25)
        self.assertLessEqual(result['pass_ps']-result['fail_ps'], 1)
        for predicate in (lambda v: True, lambda v: False):
            with self.assertRaises(ValueError): bench.bisect_constraint(predicate, -512, 512)
        with self.assertRaises(ValueError): bench.independent_constraint(lambda *a: 10, True, 'setup')

    def test_constraint_bound_uses_decimal_midpoints(self):
        from checks.liberty.check import compare_value
        for kind in ('setup', 'hold', 'recovery', 'removal'):
            with self.subTest(kind=kind):
                result = compare_value(kind, .0305, .0315)
                self.assertEqual(result['absolute_difference'], .001)
                self.assertTrue(result['passed'])
                self.assertFalse(compare_value(kind, .0305, .03150001)['passed'])

    def test_only_pilot_constraint_timestep_abort_retries(self):
        from generators.digital.liberty.run import NgspiceTimestepError, Simulator
        killed = SimpleNamespace(returncode=-9, stdout='')
        for grid, probe, outcomes, error, steps in (
            ('pilot', True, [TIMESTEP_ABORT, SETTLED_FALL], None, ('0.625', '0.3125')),
            ('pilot', True, [TIMESTEP_ABORT]*2, NgspiceTimestepError, ('0.625', '0.3125')),
            ('pilot', True, [killed], ValueError, ('0.625',)),
            ('pilot', False, [TIMESTEP_ABORT], NgspiceTimestepError, ('0.1',)),
            ('shipped', True, [TIMESTEP_ABORT], NgspiceTimestepError, ('0.1',)),
        ):
            x, clock = (40, 5) if grid == 'pilot' else (40, 10)
            with self.subTest(grid=grid, probe=probe, error=error, steps=steps), \
                    patch.object(Path, 'mkdir'), patch.object(Path, 'write_bytes'), \
                    patch.object(Path, 'write_text') as written, \
                    patch('generators.digital.liberty.run.subprocess.run', side_effect=outcomes) as native:
                sim = Simulator(Path('runs'), config.contracts(('DFFR_X1',)), 'ss', 'ngspice', config.GRIDS[grid])
                if error:
                    with self.assertRaises(error):
                        sim.sequential('DFFR_X1', 'capture', False, x, clock, 4, 30, probe=probe)
                else:
                    value = sim.sequential('DFFR_X1', 'capture', False, x, clock, 4, 30, probe=probe)
                    self.assertEqual(value['delay'], 5.577173e-11)
                self.assertEqual(native.call_count, len(steps))
                decks = [call.args[0] for call in written.call_args_list if '.tran ' in call.args[0]]
                self.assertEqual(len(decks), len(steps))
                for deck, step in zip(decks, steps, strict=True):
                    self.assertIn(f'.tran {step}p 5n 0 {step}p', deck)
                self.assertEqual(len(sim.retries), len(steps)-1)
                if sim.retries:
                    self.assertEqual(sim.retries[0]['completed'], error is None)
                    if error:
                        self.assertIsNone(sim.retries[0]['completed_delay_ps'])

    def test_constraint_retry_receipts_count_native_runs(self):
        from generators.digital.liberty import run
        names = ('DFFR_X1',)
        specs = config.contracts(names)
        invalid = SimpleNamespace(returncode=0, stdout='delay measurement failed\n')
        good = SETTLED_FALL
        search_outcomes = [good, good, invalid, invalid, good, good, good, good, invalid, invalid, invalid, good, good]
        for grid, clock, expected_calls in (('pilot', 5, 14), ('shipped', 10, 13)):
            axes = config.GRIDS[grid]
            case = next(case for case in run.plan(specs, axes.slews_ps, axes.loads_ff)
                        if case.get('arc', {}).get('timing') == 'setup_rising'
                        and (case['edge'], case['x'], case['y']) == ('fall', 40, clock))
            outcomes = search_outcomes.copy()
            if grid == 'pilot':
                outcomes.insert(11, TIMESTEP_ABORT)
            simulators = []
            simulator = run.Simulator

            def capture_simulator(*args):
                instance = simulator(*args)
                simulators.append(instance)
                return instance

            with self.subTest(grid=grid), TemporaryDirectory() as directory, \
                    patch.object(run, 'Simulator', side_effect=capture_simulator), \
                    patch.object(run, 'plan', return_value=[case]), \
                    patch.object(run, 'job_budget', return_value=1), \
                    patch.object(run.subprocess, 'check_output', return_value=b'ngspice-44.2'), \
                    patch.object(run.subprocess, 'run', side_effect=outcomes) as native, \
                    patch.object(writer, 'emit', return_value='fixture'), \
                    patch.object(writer, 'round_trip'):
                out = Path(directory)
                report = run.generate(out, names, grid, corners=('ss',))
                self.assertEqual(report['status'], 'pass')
                self.assertEqual(report['simulations'], expected_calls)
                self.assertEqual(native.call_count, expected_calls)
                runs = out/'runs/ss'
                receipts = sorted(runs.glob('constraint-*.json'))
                self.assertEqual(len(receipts), 1)
                search = json.loads(receipts[0].read_text())['search']
                self.assertEqual(search['simulator_calls'], expected_calls)
                self.assertEqual((search['fail_ps'], search['pass_ps'], search['estimate_ps']), (28, 29, 28.5))
                expected_retries = []
                if grid == 'pilot':
                    expected_retries.append(dict(corner='ss', cell='DFFR_X1', arc=case['arc'], table_edge='fall',
                                                 pulse_edge='fall', slew_ps=40, clock_slew_ps=5, load_ff=4, setup_ps=30,
                                                 hold_ps=512, aborted_run=dict(label='run-000011', step_ps=.625),
                                                 retry_run=dict(label='run-000011-retry', step_ps=.3125),
                                                 completed=True, completed_delay_ps=5.577173e-11*1e12))
                    for label, output in (('run-000011', TIMESTEP_ABORT), ('run-000011-retry', SETTLED_FALL)):
                        self.assertEqual((runs/(label+'.log')).read_text(), output.stdout)
                self.assertEqual(json.loads((out/'run.json').read_text())['retries'], expected_retries)
                self.assertEqual(report['retries'], expected_retries)
                self.assertEqual(report['retry_count'], len(expected_retries))
                self.assertEqual(report['table_entries_with_retries'], len(expected_retries))
                self.assertEqual(json.loads((runs/'retries.json').read_text()), expected_retries)
                labels = [row['retry_run']['label'] for row in expected_retries]
                self.assertEqual(search['retry_labels'], labels)

                # Reusing a probe preserves its retry link and makes no native calls.
                simulators[0].measure(case)
                reused = json.loads(sorted(runs.glob('constraint-*.json'))[-1].read_text())['search']
                self.assertEqual(reused['simulator_calls'], 0)
                self.assertEqual(reused['retry_labels'], labels)
                self.assertEqual(native.call_count, expected_calls)

    def test_charge_window_negative_controls(self):
        samples = [(0.,0.,-1e-6,-1e-9,1.), (1e-9,1.,-1e-6,-1e-9,1.)]
        self.assertAlmostEqual(bench.integrate_wave(samples, 2, 0, 1e-9), -1e-15)
        for bad in (samples[:1], samples[::-1], [samples[0], samples[0]], [samples[0], (1e-9, math.nan, 0, 0, 0)]):
            with self.assertRaises(ValueError): bench.integrate_wave(bad, 2, 0, 1e-9)

    def test_independent_waveform_readers_and_controls(self):
        from checks.liberty.oracle import crossing, interpolate, integral
        wave = [(0.,0.,0.,0.,0.), (1.,1.,2.,3.,4.), (2.,0.,0.,0.,0.)]
        self.assertEqual(interpolate(wave,2,.25), .5)
        self.assertEqual(crossing(wave,2,1.,True,0.), .5)
        self.assertEqual(crossing(wave,2,1.,False,0.), 1.5)
        self.assertEqual(integral(wave,2,0.,2.), 2.)
        self.assertEqual(integral(wave,2,.5,1.5), 1.5)
        with self.assertRaises(ValueError): crossing(wave,2,3.,True,0.)
        with self.assertRaises(ValueError): interpolate(wave,2,3.)
        with self.assertRaises(ValueError): integral(wave,2,0.,3.)

    def test_sample_coverage_and_corner_ordering_controls(self):
        from checks.liberty.check import sample_keys, kind, case_from_liberty
        from checks.liberty.validation import ordering
        data = fixture()
        values = writer.validated(data)
        samples = sample_keys(values)
        self.assertEqual(samples,sample_keys(values))
        self.assertGreaterEqual(len(samples),133)
        self.assertEqual({k[0] for k in samples},{k[0] for k in values})
        self.assertTrue({'delay','transition','setup','hold','capacitance','leakage'} <= {kind(k) for k in samples})
        lib = parse(writer.emit(data))
        for key in samples:
            spec,case,edge = case_from_liberty(lib,key)
            self.assertTrue(spec['output'])
            self.assertIn(edge,('rise','fall'))
        ordered = {'tt':values, 'ss':{k:v*2 for k,v in values.items()},
                   'ff':{k:v*(2 if kind(k)=='leakage' else .5) for k,v in values.items()}}
        self.assertEqual(ordering(ordered)['exceptions'],[])
        key = next(k for k in values if kind(k)=='delay')
        ordered['ss'][key] = 0
        self.assertEqual(len(ordering(ordered)['exceptions']),1)

    def test_user_limits_are_generated(self):
        from models.fit.limits import liberty_lines
        text = ' '.join(' '.join(liberty_lines()).split())
        for token in ('pre-layout', 'predictive', '2, 5, 10, 20, 40, 80, 160 ps', '0.25, 0.5, 1, 2, 4, 8, 16 fF',
                      'tt at 1 V and 27 °C', 'ss at 0.9 V and 125 °C', 'ff at 1.1 V and -40 °C',
                      'Internal power is not characterized', '512 ps', '20%',
                      '53-cell library has two Liberty files at each of three corners',
                      'minimum library for early paths (hold and removal)',
                      'maximum library for late paths (setup and recovery)',
                      'cells whose nets have finished their previous transition', 'shortest interval between its edges',
                      '`set_max_transition` limit', 'data pin its capacitance with the clock low (about 1.1 to 1.2 fF)',
                      'With the clock high the pin loads its net with about 0.23 fF', 'while its latch is still open',
                      'hold margin of those other cells',
                      'Sequential arcs use only the DC start. Clock-to-output delays and '
                      'transitions and all constraint tables are identical in both libraries.',
                      'The history replay samples 192 of the 223,440 minimum and maximum delay '
                      'and transition entries across the three corners.',
                      '| Maximum delay, all groups | +1.15 | +1.02 | +1.25 |',
                      '| Minimum transition, all groups | −6.9 | −10.5 | −9.0 |',
                      '| Maximum transition, all groups | +3.1 | +5.0 | +4.6 |'):
            with self.subTest(token=token):
                self.assertIn(token, text)
        self.assertNotIn('The characterization records for each cell and corner list the retries', text)

    def test_limits_use_the_history_sample_plan(self):
        from checks.liberty import history
        from models.fit.limits import liberty_lines
        with patch.object(history, 'sample_plan', return_value=[object()]) as plan:
            text = ' '.join(' '.join(liberty_lines()).split())
        self.assertEqual({call.args[-1] for call in plan.call_args_list}, {'tt', 'ss', 'ff'})
        self.assertIn('The history replay samples 12 of the 223,440', text)
        self.assertIn('measurement at 3 seeded combinational grid points', text)

    def test_output_transition_limits_match_the_published_tables(self):
        from models.fit.limits import ROOT, liberty_lines
        liberty = ROOT/'liberty'
        files = json.loads((liberty/'record.json').read_text())['files']
        crossings, transitions = {}, {}
        cells = ('NAND2_X1', 'NOR4_X1', 'INV_X1', 'BUF_X8')
        for filename, metadata in files.items():
            corner = metadata['corner']
            if metadata['view'] != 'max' or corner not in ('tt', 'ss'):
                continue
            library_text = (liberty/filename).read_text()
            library = parse(library_text)
            limit = float(library.attrs['default_max_transition'])*1000
            self.assertEqual(limit, 160)
            for cell in library.children('cell'):
                if cell.args[0] in cells:
                    output, = (pin for pin in cell.children('pin') if pin.attrs['direction'] == 'output')
                    self.assertEqual(float(output.attrs['max_capacitance'])*1000, 16)
            arcs = defaultdict(list)
            for key, value in writer.read_values(library_text).items():
                cell, _, _, timing, quantity, slew, load, _ = key
                if (cell in cells and timing == 'combinational'
                        and quantity in ('rise_transition', 'fall_transition') and slew == 10):
                    arcs[key[:5] + key[7:]].append((load, value*1000))
            for cell in cells:
                rows = [sorted(row) for key, row in arcs.items() if key[0] == cell]
                transitions[cell, corner] = max(row[-1][1] for row in rows if row[-1][0] == 16)
                if cell in ('NAND2_X1', 'NOR4_X1'):
                    crossings[cell, corner] = min(x0 + (limit - y0)/(y1 - y0)*(x1 - x0) for row in rows
                                                  for (x0, y0), (x1, y1) in pairwise(row) if y0 < limit <= y1)
        text = ' '.join(' '.join(liberty_lines()).split())
        for token in ('output transition (160 ps) and capacitance (16 fF)',
                      '10 ps input transition, interpolating the maximum-library tables',
                      f"`NAND2_X1` at about {crossings['NAND2_X1', 'tt']:.1f} fF at the typical corner "
                      f"and {crossings['NAND2_X1', 'ss']:.1f} fF at the slow corner",
                      f"For `NOR4_X1` the corresponding loads are {crossings['NOR4_X1', 'tt']:.1f} fF "
                      f"and {crossings['NOR4_X1', 'ss']:.1f} fF",
                      f"`INV_X1` are {transitions['INV_X1', 'tt']:.0f} ps at typical and "
                      f"{transitions['INV_X1', 'ss']:.0f} ps at slow",
                      f"`BUF_X8` drives 16 fF with transitions of at most {transitions['BUF_X8', 'tt']:.0f} ps "
                      f"at typical and {transitions['BUF_X8', 'ss']:.0f} ps at slow",
                      'Check both slew and capacitance at every corner.'):
            with self.subTest(token=token):
                self.assertIn(token, text)

    def test_every_declared_grid_deck_and_refused_points(self):
        specs = config.contracts()
        for grid in config.GRIDS.values():
            slews, loads = grid.slews_ps, grid.loads_ff
            for corner in config.CORNERS:
                for name, spec in specs.items():
                    for arc in spec['arcs']:
                        for x, y in product(slews, loads):
                            for rising in (True, False):
                                text = bench.logic_deck(name, arc, rising, x, y, specs, corner, grid=grid)
                                self.assertIn('.include '+name+'.cdl', text)
                    for arc in spec['measurements']:
                        for x, y in product(slews, loads):
                            for edge in arc['edges']:
                                if name == 'DFF_X1':
                                    text = bench.dff_deck(edge=='rise', 512, 512, y, temperature_c=27,
                                                          slew_ps=x, corner=corner, grid=grid)
                                else:
                                    text = bench.sequential_deck(name, arc['measurement'], edge=='rise',
                                                                 x, y, corner=corner, grid=grid)
                                self.assertIn('.lib ', text)
            for x, y in ((0, loads[0]), (slews[0], 0), (-1, loads[0]), (slews[-1]+1, loads[-1])):
                with self.assertRaises(ValueError):
                    bench.logic_deck('INV_X1', specs['INV_X1']['arcs'][0], True, x, y, specs, grid=grid)
        with self.assertRaises(ValueError):
            bench.logic_deck('INV_X1', specs['INV_X1']['arcs'][0], True, 2, .25, specs)

    def test_initialized_clock_charge_and_sign_controls(self):
        specs=config.contracts()
        for corner in config.CORNERS:
            voltage=config.corner_conditions(corner)[0]
            for case in bench.clk_cap_plan(specs):
                for edge in case['edges']:
                    text=bench.clk_cap_deck(case,edge,specs,'capture',corner)
                    bit=int(edge=='fall')
                    wave=[(t,voltage*(bit if t<=1.8e-9 else 1-bit), (-1 if edge=='rise' else 1)*1e-6,0,
                           case['storage_state']*voltage) for t in (0,1.2e-9,1.8e-9,2.4e-9,5e-9)]
                    value=bench.initialized_clk_capacitance(text,wave,case,edge,specs,corner)
                    self.assertGreater(value,0)
                    wrong_state=[(t,v,i,s,voltage-q) for t,v,i,s,q in wave]
                    with self.assertRaises(ValueError): bench.initialized_clk_capacitance(text,wrong_state,case,edge,specs,corner)
                    bad=[(t,v,-i,s,q) for t,v,i,s,q in wave]
                    with self.assertRaises(ValueError): bench.initialized_clk_capacitance(text,bad,case,edge,specs,corner)
                    with self.assertRaises(ValueError): bench.initialized_clk_capacitance(text,wave[:2],case,edge,specs,corner)
                    with self.assertRaises(ValueError):
                        bench.initialized_clk_capacitance(text.replace('0.45n','0.35n'),wave,case,edge,specs,corner)

    def test_sequential_reuse_does_not_cross_corners_or_stimuli(self):
        from unittest.mock import Mock
        from generators.digital.liberty.run import Simulator
        with TemporaryDirectory() as directory:
            names = config.contracts(('DFF_X1',))
            for corner in ('tt','ff'):
                simulator = Simulator(Path(directory)/corner, names, corner, 'ngspice')
                simulator.timing = Mock(return_value={'delay': .1})
                first = simulator.sequential('DFF_X1','capture',True,40,40,4,probe=True)
                self.assertEqual(first,simulator.sequential('DFF_X1','capture',True,40,40,4,probe=True))
                self.assertEqual(simulator.timing.call_count,1)
                simulator.sequential('DFF_X1','capture',True,40,40,4,setup=256,probe=True)
                self.assertEqual(simulator.timing.call_count,2)
                self.assertIn(' '+corner,simulator.timing.call_args.args[0])

    def test_benchmark_cannot_replace_default_grid_via_relative_path(self):
        from unittest.mock import patch
        from generators.digital.liberty.run import main
        with patch('sys.argv',['liberty','--benchmark','--out','build/pdk/liberty']), \
             patch('generators.digital.liberty.run.generate') as generate:
            with self.assertRaises(SystemExit) as raised: main()
            self.assertEqual(raised.exception.code,2)
            generate.assert_not_called()

    def test_wide_clock_initialization_is_ordered_and_small_grid_is_preserved(self):
        import re
        for slew in config.GRID_SLEWS_PS:
            self.assertEqual(bench.initial_clock_center(slew),.5e-9)
        grid = config.Grid((*config.GRIDS['pilot'].slews_ps, 320), (4,))
        for clock in grid.slews_ps:
            for data in grid.slews_ps:
                for text in (bench.dff_deck(True, 512, 512, 4, slew_ps=data, clock_slew_ps=clock, grid=grid),
                             bench.sequential_deck('DFFR_X1', 'removal', True, data, 4, clock_slew_ps=clock, grid=grid)):
                    for match in re.finditer(r'PWL\(([^)]+)\)', text):
                        tokens = match[1].split()
                        times = [float(t) for t in tokens[::2]]
                        self.assertTrue(all(b > a for a, b in zip(times, times[1:])))
                    clock_line = next(line for line in text.splitlines() if line.startswith('VCLK '))
                    tokens = re.search(r'PWL\(([^)]+)\)', clock_line)[1].split()
                    times = [float(t) for t in tokens[::2]]
                    self.assertAlmostEqual((times[5]+times[6])/2, 2e-9, delta=1e-24)
                    if clock == 320:
                        self.assertAlmostEqual(times[3]-times[2], 100e-12, delta=1e-24)

    def test_independent_pulses_have_exact_rails_and_ordered_edges(self):
        from checks.liberty.oracle import Oracle
        for voltage in (.9,1.,1.1):
            oracle=Oracle('.', 'unused', voltage, 27, 'unused', 'tt')
            for slew in config.GRID_SLEWS_PS:
                for rising in (True,False):
                    pulse=oracle.pulse(rising,512,512,slew)
                    tokens=pulse[4:-1].split()
                    times=list(map(float,tokens[::2]))
                    values=list(map(float,tokens[1::2]))
                    self.assertTrue(all(b>a for a,b in zip(times,times[1:])))
                    self.assertEqual(set(values),{0.,voltage})

    def test_native_stop_rounding_is_one_float_only_and_truncation_still_fails(self):
        from checks.liberty.oracle import validate_samples
        stop=math.nextafter(5e-9,-math.inf)
        first=(0.,0.,0.,0.,0.)
        validate_samples([first,(5e-9,0.,0.,0.,0.)])
        validate_samples([first,(stop,0.,0.,0.,0.)])
        for last in (math.nextafter(stop,-math.inf),4.9e-9,2e-9):
            with self.assertRaises(ValueError): validate_samples([first,(last,0.,0.,0.,0.)])
        for bad in ([first], [first,first], [first,(5e-9,math.nan,0,0,0)]):
            with self.assertRaises(ValueError): validate_samples(bad)

class ShippedLibertyTests(unittest.TestCase):
    v50_liberty = Path(__file__).resolve().parents[1] / 'liberty/v50/zpdk45_v50_tt_1p00V_27C.lib'

    def test_strict_parser_preserves_shipped_release_installation(self):
        from generators.digital.liberty import min_pulse_width, record

        parser = config.ROOT/'generators/digital/liberty/parse.py'
        self.assertIn(record.digest(parser.read_bytes()), min_pulse_width.BASE_INPUTS['parse.py'][:-1])
        with TemporaryDirectory() as directory:
            target = Path(directory)
            min_pulse_width.install_projection(target, config.ROOT/'liberty')
            self.assertTrue((target/'record.json').is_file())

    def test_parser_accepts_all_shipped_libraries(self):
        liberty = self.v50_liberty.parents[1]
        for directory in (liberty, liberty / 'v40', liberty / 'v50'):
            paths = sorted(directory.glob('*.lib'))
            self.assertTrue(paths, directory)
            for path in paths:
                with self.subTest(library=path.name):
                    self.assertTrue(parse(path.read_text()).children('cell'))

    def test_v50_timing_group_removal_stays_in_target_cell(self):
        from checks.liberty import validation

        text = self.v50_liberty.read_text()
        boundary = '  }\n  cell (NAND2_X1) {'
        self.assertEqual(text.count(boundary), 1)
        original = parse(text)
        for suffix in ('', ' ', ' /* INV_X1 */', '\t // }', '\n  /* { */'):
            with self.subTest(suffix=suffix):
                variant = text.replace(boundary, '  }' + suffix + '\n  cell (NAND2_X1) {')
                self.assertEqual(parse(variant), original)
                with self.assertRaisesRegex(ValueError, '^Missing timing-group control input$'):
                    validation.remove_timing_group(variant, 'INV_X1', 'B')
        with self.assertRaises(ValueError):
            validation.remove_timing_group(text, 'MISSING_X1', 'B')

        changed = validation.remove_timing_group(text, 'NAND2_X1', 'B')
        cell = next(cell for cell in original.children('cell') if cell.args == ('NAND2_X1',))
        output, = (pin for pin in cell.children('pin') if pin.args == ('Y',))
        self.assertEqual([arc.attrs['related_pin'] for arc in output.children('timing')], ['A', 'B'])
        output.groups.remove(output.children('timing')[1])
        self.assertEqual(parse(changed), original)

    def test_timing_controls_ignore_braces_and_headers_in_comments_and_strings(self):
        from checks.liberty import validation

        fake = '      timing () {\n        related_pin : "B";\n      }\n'
        arc = ('      timing () {\n        related_pin : "B";\n'
               '        /* } */\n        note : "a } and a {";\n      }\n')
        before = ('library (test) {\n/*\n  cell (INV_X1) {\n  }\n*/\n'
                  '  cell /* { */ ("INV_X1") {\n    note : "before\n  }\nafter";\n'
                  '    pin (Y) {\n/*\n' + fake + '*/\n')
        after = '    }\n  }\n  cell (NAND2_X1) { }\n}\n'
        with self.assertRaisesRegex(ValueError, '^Missing timing-group control input$'):
            validation.remove_timing_group(before + after, 'INV_X1', 'B')
        self.assertEqual(validation.remove_timing_group(before + arc + after, 'INV_X1', 'B'),
                         before + after)

    def test_condition_control_stays_in_target_pin(self):
        from checks.liberty import validation

        condition = '        timing_type : rising_edge;\n        when : "SE";'
        arc = '      timing () {\n' + condition + '\n      }\n'
        header = 'library (test) {\n  cell (SDFF_X1) {\n    pin (Q) {\n'
        next_pin = '    pin (SI) {\n' + arc + '    }\n  }\n}\n'
        for boundary in ('    } \n', '    } /* } */\n', '   }\n'):
            with self.subTest(boundary=boundary):
                with self.assertRaisesRegex(ValueError, '^Missing Liberty control target: SDFF_X1$'):
                    validation.change_condition(header + boundary + next_pin,
                                                'SDFF_X1', 'Q', 'rising_edge', 'SE', '!SE')
                commented = '/*\n' + arc + '*/\n'
                changed = validation.change_condition(header + commented + arc + boundary + next_pin,
                                                      'SDFF_X1', 'Q', 'rising_edge', 'SE', '!SE')
                self.assertEqual(changed, header + commented + arc.replace('"SE"', '"!SE"')
                                 + boundary + next_pin)

    def test_v50_sensitizing_and_sequential_timing(self):
        from checks.liberty import validation

        text = self.v50_liberty.read_text()
        lib = parse(text)
        self.assertEqual(len(lib.children('cell')), 56)
        self.assertEqual(validation.sensitizing_states(lib), 199)
        self.assertEqual(validation.sequential_timing_groups(lib), 48)
        with self.assertRaisesRegex(ValueError, 'Expected one SDFF_X1 test cell'):
            validation.scan_test_cell(lib)

        for bits in product((0, 1), repeat=3):
            state = dict(zip(('A', 'B', 'CI'), bits))
            self.assertEqual(validation.switch_function('FA_X1', state, 'S'), sum(bits) % 2)
            self.assertEqual(validation.switch_function('FA_X1', state, 'CO'), int(sum(bits) >= 2))
        for name, output in (('CLKBUF_X4', 'Y'), ('FA_X1', 'S'), ('FA_X1', 'CO')):
            with self.subTest(cell=name, output=output):
                bad = parse(text)
                cell = next(cell for cell in bad.children('cell') if cell.args == (name,))
                pin = next(pin for pin in cell.children('pin') if pin.args == (output,))
                pin.groups.remove(pin.children('timing')[0])
                with self.assertRaisesRegex(ValueError, 'sensitizing states or senses'):
                    validation.sensitizing_states(bad)
        bad = validation.remove_timing_group(text, 'FA_X1', 'A', condition='!B & !CI')
        with self.assertRaisesRegex(ValueError, 'sensitizing states or senses: FA_X1/S'):
            validation.sensitizing_states(parse(bad))
        for source, condition in (('RN', None), ('CLK', '!D & SI & RN')):
            with self.subTest(source=source, condition=condition):
                bad = validation.remove_timing_group(text, 'SDFFR_X1', source, condition=condition)
                with self.assertRaisesRegex(ValueError, 'sequential timing groups: SDFFR_X1'):
                    validation.sequential_timing_groups(parse(bad))

    def test_v50_combinational_timing_rejects_empty_when_operands(self):
        from checks.liberty import validation

        lib = parse(self.v50_liberty.read_text())
        cells = {cell.args[0]: cell for cell in lib.children('cell')}
        for name, output, old, bad in (
                ('FA_X1', 'S', '!B & !CI', '!B &  & !CI'),
                ('FA_X1', 'S', '!B & !CI', '!B & !CI & '),
                ('FA_X1', 'CO', '!B & CI', ' & !B & CI'),
                ('CLKBUF_X4', 'Y', None, ' & '),
                ('CLKBUF_X4', 'Y', None, '')):
            with self.subTest(cell=name, output=output, when=bad):
                pin, = (pin for pin in cells[name].children('pin') if pin.args == (output,))
                arc, = (arc for arc in pin.children('timing')
                        if arc.attrs['related_pin'] == 'A' and arc.attrs.get('when') == old)
                with patch.dict(arc.attrs, when=bad):
                    with self.assertRaisesRegex(ValueError, 'Invalid independent side-input condition'):
                        validation.sensitizing_states(lib)

    def test_v50_sequential_timing_rejects_empty_when(self):
        from checks.liberty import validation

        lib = parse(self.v50_liberty.read_text())
        cell, = (cell for cell in lib.children('cell') if cell.args == ('SDFFR_X1',))
        pin, = (pin for pin in cell.children('pin') if pin.args == ('Q',))
        arc, = (arc for arc in pin.children('timing') if arc.attrs['timing_type'] == 'clear')
        self.assertNotIn('when', arc.attrs)
        arc.attrs['when'] = ''
        with self.assertRaisesRegex(ValueError, 'sequential timing groups: SDFFR_X1'):
            validation.sequential_timing_groups(lib)

    def test_v50_scan_structure_requires_both_test_cells(self):
        from checks.digital import scan_liberty
        from checks.liberty import validation

        text = self.v50_liberty.read_text()
        scan = scan_liberty.test_cell()
        reset_pin = '      pin (RN) { direction : input; }\n'
        clear = ' clear : "!RN";'
        reset_scan = scan.replace('next_state : "D";', 'next_state : "D";' + clear)
        reset_scan = reset_scan.replace('      pin (Q)', reset_pin + '      pin (Q)')
        scan_text = scan_liberty.add_test_cell(text)
        lib = parse(scan_text)
        self.assertEqual(validation.scan_test_cell(lib).args, ('SDFF_X1',))
        netlist = ('.SUBCKT SDFF_X1 D SI SE CLK Q VDD VSS\n.ENDS\n'
                   '.SUBCKT SDFFR_X1 D SI SE CLK RN Q VDD VSS\n.ENDS\n')
        self.assertEqual(validation.scan_structure(lib, netlist), 48)
        with self.assertRaisesRegex(ValueError, 'terminal order mismatch: SDFFR_X1'):
            validation.scan_structure(lib, netlist.replace('CLK RN Q', 'RN CLK Q'))

        for group, replacement, error in (
                (scan, '', 'Expected one SDFF_X1 test cell'),
                (reset_scan, '', 'Expected one SDFFR_X1 test cell'),
                (reset_scan, reset_scan * 2, 'Expected one SDFFR_X1 test cell'),
                (reset_scan, reset_scan.replace(reset_pin, ''), 'Incorrect SDFFR_X1 test cell'),
                (reset_scan, reset_scan.replace(reset_pin, reset_pin.replace('input', 'output')),
                 'Incorrect SDFFR_X1 test cell'),
                (reset_scan, reset_scan.replace(clear, ''), 'Incorrect SDFFR_X1 test cell'),
                ('  cell (INV_X1) {\n', '  cell (INV_X1) {\n' + scan, 'Unexpected Liberty test cell')):
            with self.subTest(error=error, replacement=replacement):
                with self.assertRaisesRegex(ValueError, error):
                    validation.scan_test_cell(parse(scan_text.replace(group, replacement, 1)))

    def test_independent_and_producer_geometry_every_transistor(self):
        from checks.liberty.oracle import checked_netlist
        import re
        for name in ALL_NAMES:
            original = cdl(build(name))
            mos = [line.split() for line in original.splitlines() if line.startswith('M')]
            for corner in config.CORNERS:
                for bound in (config.corner_cdl(original, corner), checked_netlist(original)):
                    instances = [line.split() for line in bound.splitlines() if line.startswith('X')]
                    self.assertEqual(len(mos), len(instances))
                    for before, after in zip(mos, instances):
                        self.assertEqual(after[0], 'X'+before[0][1:])
                        self.assertEqual(after[1:5], before[1:5])
                        self.assertEqual(after[5], before[5]+'_x')
                        self.assertEqual(after[6:], before[6:])
                        terms = dict(token.split('=', 1) for token in after[6:])
                        self.assertTrue({'AS','AD','PS','PD'} <= terms.keys())
            if mos:
                bad = re.sub(r' AS=\S+', '', original, count=1)
                for convert in (lambda text: config.corner_cdl(text, 'tt'), checked_netlist):
                    with self.assertRaises(ValueError): convert(bad)
                    with self.assertRaises(ValueError): convert(original.replace(' AS=', ' AD=', 1))

    def test_short_sample_all_kinds_and_corners(self):
        from checks.liberty.check import short_sample_keys, sample_seed, kind
        texts = {c: writer.emit(fixture(corner=c)) for c in config.CORNERS}
        seed = sample_seed(texts)
        samples = []
        for corner in config.CORNERS:
            values = writer.validated(fixture(corner=corner))
            sample = short_sample_keys(values, seed, corner)
            samples.append(tuple(sample))
            self.assertEqual(len(sample), 8)
            self.assertEqual({kind(k) for k in sample},
                {'delay','transition','setup','hold','recovery','removal','capacitance','leakage'})
            self.assertEqual(sample, short_sample_keys(values, seed, corner))
            self.assertEqual(sample, short_sample_keys(dict(reversed(list(values.items()))), seed, corner))
            for c in config.CORNERS:
                changed = dict(texts); changed[c] += '\n'
                other = sample_seed(changed)
                self.assertNotEqual(seed, other)
                self.assertNotEqual(sample, short_sample_keys(values, other, corner))
        self.assertEqual(len(set(samples)), len(config.CORNERS))

    def test_bilinear_uses_linear_axes(self):
        from checks.liberty.interpolation import bilinear, bracket, distribution, interior_points
        key = ('INV_X1', 'A', 'Y', 'combinational', 'cell_rise', 10, 1, '')
        for grid in config.GRIDS.values():
            values = {(*key[:5], x, y, ''): 2*x+3*y+x*y for x in grid.slews_ps for y in grid.loads_ff}
            for axis in (grid.slews_ps, grid.loads_ff):
                for point, interval in zip(interior_points(axis), zip(axis, axis[1:])):
                    self.assertEqual(bracket(axis, point), interval)
                for bad in (*axis, axis[0]-1, axis[-1]+1):
                    with self.assertRaises(ValueError):
                        bracket(axis, bad)
            for x, y in product(interior_points(grid.slews_ps), interior_points(grid.loads_ff)):
                self.assertAlmostEqual(bilinear(values, key, x, y, grid), 2*x+3*y+x*y)
        result = distribution([dict(relative_difference=v, absolute_difference_ns=2*v) for v in (1,3,8)])
        self.assertEqual(result['relative_difference']['median'], 3)
        self.assertEqual(result['relative_difference']['maximum'], 8)
        with self.assertRaises(KeyError): bilinear({}, key, 20, 2, config.SHIPPED_GRID)

    def test_shipped_record_controls_and_installation(self):
        import json
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from generators.digital.liberty import record
        from checks.liberty.validation import ordering
        data = {c: fixture(corner=c) for c in config.CORNERS}
        texts = {c: writer.emit(d) for c,d in data.items()}
        identities = {'cells/INV_X1.cdl':'cell', 'models/lib/zpdk45_mc.lib':'model',
                      'configuration':'grid', 'generators/digital/liberty/bench.py':'bench'}
        receipt = dict(schema=2, simulator='ngspice-44.2', grid=record.grid_entry('shipped'), inputs=identities,
            files={record.filename(c):record.digest(t.encode()) for c,t in texts.items()},
            corners={c:dict(counts=record.counts(d)) for c,d in data.items()},
            ordering=ordering(
                {c:writer.read_values(t) for c,t in texts.items()}),
            independent=dict(entries=399, passed=399, per_corner={c:dict(entries=133) for c in config.CORNERS}))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); source = root/'liberty'; source.mkdir()
            for c,t in texts.items(): (source/record.filename(c)).write_text(t)
            path = source/'record.json'; path.write_text(json.dumps(receipt))
            self.assertEqual(record.verify(source, current=identities), receipt)
            for name in identities:
                changed = dict(identities); changed[name] += 'changed'
                with self.assertRaisesRegex(ValueError, 'stale.*make liberty'):
                    record.verify(source, current=changed)
            with patch.object(record, 'input_identities', return_value=identities):
                installed = record.install(root/'pdk', root=root)
                self.assertEqual((installed/record.filename('tt')).read_text(), texts['tt'])
            bad = dict(receipt, grid=record.grid_entry('pilot'))
            path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, 'stale') as raised:
                record.verify(source, current=identities)
            self.assertIn('axes differ', str(raised.exception.__cause__))
            bad = deepcopy(receipt); bad['corners']['tt']['counts']['arcs'] += 1
            path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, 'stale'): record.verify(source, current=identities)
            path.write_text(json.dumps(receipt))
            bad = deepcopy(receipt); bad['ordering']['leakage_slow_above_typical'] += 1
            path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, 'stale'): record.verify(source, current=identities)
            path.write_text(json.dumps(receipt))
            lib = source/record.filename('tt'); lib.write_text(texts['tt'].replace('cell_rise', 'cell_fall', 1))
            with self.assertRaisesRegex(ValueError, 'stale'): record.verify(source, current=identities)

    def test_leakage_order_is_descriptive_and_values_are_physical(self):
        from checks.liberty.validation import ordering
        key = ('INV_X1','','','leakage','leakage_power',0,0,'!A')
        for fast in (.1, 3):
            result = ordering({'tt':{key:1},'ss':{key:2},'ff':{key:fast}})
            self.assertEqual(result['exceptions'], [])
            self.assertEqual(result['leakage_fast_above_typical'], int(fast>1))
        self.assertEqual(ordering({'tt':{key:1},'ss':{key:1},'ff':{key:.1}})['exceptions'], [])
        for invalid in (0, -1, math.inf, math.nan):
            self.assertEqual(len(ordering({'tt':{key:1},'ss':{key:invalid},'ff':{key:.1}})['exceptions']), 1)
        keys = [(*key[:-1], str(i)) for i in range(3)]
        values = {'tt':dict.fromkeys(keys, 1), 'ss':dict(zip(keys, (2, 2, .5))), 'ff':dict(zip(keys, (.5, .5, 2)))}
        facts = ordering(values)
        self.assertEqual(facts['leakage_slow_above_typical'], 2)
        self.assertEqual(facts['leakage_fast_above_typical'], 1)
        self.assertEqual(facts['leakage_minority_states'], [dict(key=list(keys[2]), tt=1, ss=.5, ff=2)])

    def test_republication_refreshes_only_file_and_writer_input_hashes(self):
        from checks.liberty.validation import ordering
        from generators.digital.liberty import record
        data = {c: fixture(corner=c) for c in config.CORNERS}
        texts = {c: writer.emit(d, _legacy_arc_senses=True) for c, d in data.items()}
        writer_input = 'generators/digital/liberty/writer.py'
        identities = {writer_input: 'old writer', 'cells/INV_X1.cdl': 'cell'}
        receipt = dict(schema=2, simulator='ngspice-44.2', grid=record.grid_entry('shipped'),
            inputs=identities, files={record.filename(c): record.digest(t.encode()) for c, t in texts.items()},
            corners={c: dict(counts=record.counts(d)) for c, d in data.items()},
            ordering=ordering({c: writer.read_values(t) for c, t in texts.items()}),
            independent=dict(entries=399, passed=399, per_corner={c: dict(entries=133) for c in config.CORNERS},
                             source_sha256={'checks/liberty/check.py': 'original comparison'}),
            interpolation={'entries': 288})
        with TemporaryDirectory() as directory:
            source = Path(directory)
            for corner, text in texts.items():
                (source/record.filename(corner)).write_text(text)
            path = source/'record.json'
            path.write_text(json.dumps(receipt))
            current = {**identities, writer_input: 'new writer'}
            with patch.object(record, 'input_identities', return_value={**current, 'cells/INV_X1.cdl': 'new cell'}):
                with self.assertRaisesRegex(ValueError, 'inputs outside arc-sense publication'):
                    record.republish_arc_senses(source)
            with patch.object(record, 'input_identities', return_value=current):
                typical = source/record.filename('tt')
                typical.write_text(texts['tt']+'\n')
                with self.assertRaisesRegex(ValueError, 'hash differs'):
                    record.republish_arc_senses(source)
                self.assertEqual(json.loads(path.read_text()), receipt)
                typical.write_text(texts['tt'])
                destination = source/'publication'
                updated = record.republish_arc_senses(source, destination=destination)
            files = {record.filename(c): record.digest((destination/record.filename(c)).read_bytes())
                     for c in config.CORNERS}
            self.assertTrue(all(files[name] != receipt['files'][name] for name in files))
            self.assertEqual(updated, {**receipt, 'inputs': current, 'files': files})
            self.assertEqual(json.loads((destination/'record.json').read_text()), updated)
            self.assertEqual(json.loads(path.read_text()), receipt)

    def test_input_hashes_cover_generated_netlists_models_config_and_sources(self):
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from generators.digital.liberty import record
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = ['models/lib/'+n for n in record.MODELS] + [
                'generators/digital/liberty/config.py', 'generators/digital/liberty/bench.py',
                'checks/liberty/oracle.py']
            for name in files:
                path = root/name; path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('original')
            with patch.object(record, 'build', side_effect=lambda name, root: name), \
                 patch.object(record, 'cdl', side_effect=lambda name: name+' original'):
                original = record.input_identities(root)
                self.assertEqual(sum(k.startswith('cells/') for k in original), 38)
                for name in files:
                    path = root/name; path.write_text('changed')
                    changed = record.input_identities(root)
                    informational = name.startswith('checks/')
                    self.assertEqual([k for k in original if original[k] != changed[k]],
                                     [] if informational else [name])
                    if informational:
                        self.assertIn(name, record.comparison_identities(root))
                    path.write_text('original')
                with patch.object(record, 'cdl', side_effect=lambda name: name+' changed'):
                    changed = record.input_identities(root)
                self.assertEqual(sum(original[k] != changed[k] for k in original), 38)
                self.assertNotEqual(original['configuration'], record.input_identities(root, grid='pilot')['configuration'])

    def test_interpolation_and_ordering_limits_come_from_the_published_record(self):
        from models.fit import limits
        published = json.loads((limits.ROOT/'liberty/record.json').read_text())
        self.assertEqual(published['schema'], 4)
        checks = published['checks']
        checks['interpolation'].update(relative_difference=dict(maximum=.25, median=.05),
                                       absolute_difference_ns=dict(maximum=.003, median=.001))
        # Give each view distinct facts to catch a lookup that reads only one view.
        checks['ordering']['min'].update(leakage_slow_above_typical=381,
                                         leakage_minority_states=[dict(key=['TIEHI'], ss=1, tt=2)])
        checks['ordering']['max'].update(leakage_fast_above_typical=42,
                                         leakage_minority_states=[dict(key=['TIELO'], ss=1, tt=2)])
        checks['ordering']['max']['checked']['delay'] += 1
        with TemporaryDirectory() as directory:
            root = Path(directory)
            link_max_libraries(limits.ROOT/'liberty', root/'liberty', published)
            (root/'liberty/record.json').write_text(json.dumps(published))
            with patch.object(limits, 'ROOT', root):
                text = '\n'.join(limits.liberty_lines())
            self.assertEqual(text, '\n'.join(limits.liberty_lines(root)))
            for token in ('largest relative difference is 25%', 'median is 5%',
                          'largest absolute difference is 3 ps', 'median is 1 ps',
                          'no acceptance bound', 'None is a worst-case leakage corner',
                          'Fast process at high temperature is not characterized',
                          'In the minimum libraries, the slow corner has higher leakage than typical in 381 of 382 states.\n'
                          'The fast corner has higher leakage than typical in 10 states.\n'
                          'The cells with states at or below typical at the slow corner are `TIEHI`.',
                          'In the maximum libraries, the slow corner has higher leakage than typical in 380 of 382 states.\n'
                          'The fast corner has higher leakage than typical in 42 states.\n'
                          'The cells with states at or below typical at the slow corner are `TIELO`.',
                          'no leakage ordering criterion',
                          'only its first sensitizing state is measured',
                          'The published files passed the full independent simulation comparison and corner ordering.',
                          'The record shows 569 of 569 independent entries matched.\n'
                          'Corner ordering exceptions total 0 for the minimum view and 0 for the maximum view.',
                          'The history replay samples 192 of the 223,446',
                          '`make check` checks file and input identities',
                          'different selection per corner'):
                with self.subTest(token=token):
                    self.assertIn(token, text)
            self.assertNotIn('consult the native check result', text)

    def test_history_limits_follow_each_published_setting(self):
        from checks.liberty import history
        from models.fit import limits

        # Only the release metadata changes. Sample the same table text once
        # per corner while rendering every changed record.
        self.enterContext(patch.object(history, 'release_sample', cache(history.release_sample)))
        record = json.loads((limits.ROOT/'liberty/record.json').read_text())
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root/'liberty/record.json'
            link_max_libraries(limits.ROOT/'liberty', path.parent, record)
            for key, value, sentence in (
                    ('initial_dwell_ps', 615, 'starts at least 615 ps after the previous input edge'),
                    ('dwell_step_ps', 175, 'The wait grows in 175 ps increments'),
                    ('maximum_dwell_ps', 3600, 'up to 3600 ps'),
                    ('launch_tolerance_v', .000731, 'with the output within 0.731 mV of its DC level')):
                with self.subTest(setting=key):
                    changed = deepcopy(record)
                    changed['method']['history'][key] = value
                    path.write_text(json.dumps(changed))
                    self.assertIn(sentence, ' '.join(' '.join(limits.liberty_lines(root)).split()))

    def test_a_failed_published_check_cannot_print_a_passing_verdict(self):
        from checks.liberty import history
        from models.fit import limits
        self.enterContext(patch.object(history, 'release_sample', cache(history.release_sample)))
        record = json.loads((limits.ROOT/'liberty/record.json').read_text())
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root/'liberty/record.json'
            link_max_libraries(limits.ROOT/'liberty', path.parent, record)
            for failure, counts in (('independent', '568 of 569 independent entries matched'),
                                    ('min', 'exceptions total 1 for the minimum view and 0 for the maximum view'),
                                    ('max', 'exceptions total 0 for the minimum view and 1 for the maximum view')):
                with self.subTest(failure=failure):
                    changed = deepcopy(record)
                    checks = changed['checks']
                    if failure == 'independent':
                        checks['independent']['passed'] -= 1
                    else:
                        checks['ordering'][failure]['exceptions'].append({'key': ['INV_X1']})
                    path.write_text(json.dumps(changed))
                    text = '\n'.join(limits.liberty_lines(root))
                    self.assertIn('had failures in the independent simulation comparison or corner ordering', text)
                    self.assertIn(counts, text)
                    self.assertNotIn('passed the full independent simulation comparison and corner ordering', text)

    def test_command_budget_is_shared_by_generation_and_verification(self):
        import contextlib
        import io
        import os
        from unittest.mock import patch
        from generators.digital.liberty import run
        for requested, expected in ((3, 3), (8, 8)):
            with self.subTest(requested=requested), \
                 patch.dict(os.environ, {'ZPDK45_JOBS': str(requested)}), \
                 patch('sys.argv', ['liberty', '--benchmark', '--out', 'build/budget-example']), \
                 patch.object(run, 'generate', return_value={'status':'pass'}) as generate, \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(run.main(), 0)
                self.assertEqual(os.environ['ZPDK45_JOBS'], str(expected))
                generate.assert_called_once()


    def test_committed_round_trip_is_canonical_and_has_no_value_copy(self):
        from generators.digital.liberty import record
        from checks.liberty.validation import mutations
        for corner in config.CORNERS:
            data = fixture(corner=corner)
            text = writer.emit(data)
            parsed = writer.read_library(text, corner)
            self.assertEqual(writer.read_values(text), writer.validated(parsed))
            self.assertEqual(record.counts(parsed), record.counts(data))
            # A numeric change remains canonical; hashes bind measured values.
            changed = mutations(text)['ten_percent']
            writer.read_library(changed, corner)
            self.assertNotEqual(record.digest(text.encode()), record.digest(changed.encode()))
            for wrong in (mutations(text)['function'], mutations(text)['unordered_index'],
                          text+'\n', text.replace('capacitance : ', 'capacitance : 8', 1)):
                with self.assertRaises(ValueError): writer.read_library(wrong, corner)
            with self.assertRaises(ValueError): writer.read_library(text, 'ss' if corner == 'tt' else 'tt')

    def test_sta_report_comparison_and_required_sample_classes(self):
        from checks.liberty.sta import selections, reported, inventory
        values = writer.validated(fixture())
        samples = selections(values)
        self.assertEqual(samples, selections(values))
        self.assertEqual(len(samples), 6)
        self.assertEqual({keys[0][0] for keys in samples}, {'INV_X1','BUF_X1','NAND3_X1','DFF_X1'})
        for keys in samples:
            source, target = keys[0][1:3]
            label = 'Check' if 'constraint' in keys[0][4] else 'Delay'
            text = ''
            for key in keys:
                edge = '^' if 'rise' in key[4] else 'v'
                text += f'{source} ^ -> {target} {edge}\n{label} = {values[key]:.9f}\n...\n'
            self.assertTrue(all(r['passed'] for r in reported(text, keys, values)))
            changed = text.replace(f'{values[keys[0]]:.9f}', f'{values[keys[0]]*1.1:.9f}', 1)
            self.assertFalse(all(r['passed'] for r in reported(changed, keys, values)))
            nonfinite = text.replace(f'{values[keys[0]]:.9f}', 'nan', 1)
            self.assertFalse(all(r['passed'] for r in reported(nonfinite, keys, values)))
            for wrong in ('', text+text, text.replace(label+' =', 'Other =')):
                with self.assertRaises(AssertionError): reported(wrong, keys, values)
        specs = config.contracts(('INV_X1',))
        body = 'INVENTORY INV_X1\n VDD power\n VSS ground\n A input\n Y output\nEND_INVENTORY\n'
        self.assertEqual(inventory(body, specs), 4)
        for wrong in (body.replace('input','output'), body.replace(' A input\n',''),
                      body+body, body.replace(' VDD power\n','')):
            with self.assertRaises(AssertionError): inventory(wrong, specs)

    def test_sta_missing_program_and_shared_diagnostic_rule(self):
        import tempfile
        import os
        import subprocess
        from unittest.mock import patch
        from checks.liberty import sta
        from checks.digital.tools.check import clean, READLINE_NOTICE
        self.assertIs(sta.clean, clean)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'TOOLS_PREFIX':directory}):
            with self.assertRaises(FileNotFoundError): sta.program()
        def result(text): return subprocess.CompletedProcess([], 0, text, '')
        self.assertTrue(sta.clean(result(READLINE_NOTICE+'\n'), allow_readline=True))
        for text in (READLINE_NOTICE+' extra', READLINE_NOTICE+'\n'+READLINE_NOTICE,
                     READLINE_NOTICE+'\nWarning: bad library', 'Error: syntax error'):
            self.assertFalse(sta.clean(result(text), allow_readline=True))

    def test_sta_selects_recovery_and_removal_from_the_same_pin_pair(self):
        from checks.liberty.sta import reported
        keys = [('DFFR_X1', 'CLK', 'RN', timing+'_rising', 'rise_constraint', 5, 40, '')
                for timing in ('recovery', 'removal')]
        values = dict(zip(keys, (.012, -.034)))
        text = ('Arc type: removal\nCLK ^ -> RN ^\nCheck = -0.034\n...\n'
                'Arc type: recovery\nCLK ^ -> RN ^\nCheck = 0.012\n...\n')
        for key in keys:
            self.assertTrue(reported(text, [key], values)[0]['passed'])
        self.assertFalse(reported(text.replace('-0.034', '-0.033'), [keys[1]], values)[0]['passed'])
        with self.assertRaises(AssertionError):
            reported(text.replace('Arc type: recovery', 'Arc type: removal'), [keys[0]], values)

    def test_all_sensitizing_states_are_independently_required(self):
        from unittest.mock import patch
        from checks.liberty.validation import sensitizing_states, switch_function, remove_conditional_arc
        text = writer.emit(fixture())
        with patch.object(config, 'logic_value', side_effect=AssertionError('Producer function used')):
            self.assertEqual(sensitizing_states(parse(text)), 104)
            with self.assertRaisesRegex(ValueError, 'sensitizing states'):
                sensitizing_states(parse(remove_conditional_arc(text)))
        for name, spec in config.contracts().items():
            if spec['output'] != 'Y' or not spec['inputs']:
                continue
            for bits in product((0, 1), repeat=len(spec['inputs'])):
                state = dict(zip(spec['inputs'], bits))
                self.assertEqual(switch_function(name, state), config.logic_value(name, state))
        for bad in (text.replace('when : "!A1 & !A2"', 'when : "A1 & A2"', 1),
                    text.replace('when : "!A1 & !A2"', 'when : "!A1"', 1)):
            with self.assertRaises(ValueError): sensitizing_states(parse(bad))
        from generators.digital.liberty import record
        self.assertEqual(record.counts(fixture()), dict(cells=38, arcs=117, values=4402))

    def test_sequential_timing_groups_are_independent_and_exact(self):
        from unittest.mock import patch
        from checks.liberty.validation import sequential_timing_groups, mutations
        text = writer.emit(fixture())
        with patch.object(config, 'contracts', side_effect=AssertionError('Producer contract used')), \
             patch.object(writer, 'arcs', side_effect=AssertionError('Producer arcs used')):
            self.assertEqual(sequential_timing_groups(parse(text)), 13)
            with self.assertRaisesRegex(ValueError, 'sequential timing groups: DLH_X1'):
                sequential_timing_groups(parse(mutations(text)['sequential_arc']))
            for cell in parse(text).children('cell'):
                if cell.args[0] not in ('DFF_X1', 'DFFR_X1', 'DLH_X1'):
                    continue
                for pin in cell.children('pin'):
                    for arc in pin.children('timing'):
                        for change in ('remove', 'duplicate', 'source', 'target', 'type', 'edge', 'condition', 'sense'):
                            with self.subTest(cell=cell.args[0], pin=pin.args[0], timing=arc.attrs['timing_type'], change=change):
                                lib = parse(text)
                                other = next(c for c in lib.children('cell') if c.args == cell.args)
                                target = next(p for p in other.children('pin') if p.args == pin.args)
                                group = target.children('timing')[pin.children('timing').index(arc)]
                                if change == 'remove': target.groups.remove(group)
                                elif change == 'duplicate': target.groups.append(deepcopy(group))
                                elif change == 'source': group.attrs['related_pin'] = 'WRONG'
                                elif change == 'target': target.args = ('WRONG',)
                                elif change == 'type': group.attrs['timing_type'] = 'falling_edge'
                                elif change == 'edge': group.groups.pop()
                                elif change == 'condition': group.attrs['when'] = 'D'
                                elif change == 'sense': group.attrs['timing_sense'] = 'negative_unate'
                                with self.assertRaisesRegex(ValueError, 'sequential timing groups'):
                                    sequential_timing_groups(lib)

    def test_conditional_path_reports_require_paths_and_extrema(self):
        from checks.liberty.sta import conditional_pins, path_queries, path_reports
        selected = conditional_pins(config.contracts())
        self.assertEqual(len(selected), 21)
        self.assertEqual(sum(len(arcs) for _, _, arcs in selected), 56)
        values = writer.validated(fixture())
        markers = {'rise': '^', 'fall': 'v'}
        for name, source, arcs in selected:
            for directional, active in ((False, arcs), (True, arcs[:1])):
                text = ''
                for mode, edge, input_edge in path_queries(directional):
                    text += f'PATH {mode} {edge} {input_edge}\n'
                    candidates = [values[(name, source, 'Y', 'combinational', 'cell_'+edge, 40, 4, a['when'])]
                                  for a in active if not directional or (input_edge == edge) == a['positive']]
                    if not candidates:
                        text += 'No paths found.\n'
                        continue
                    value = (min if mode == 'min' else max)(candidates)
                    text += (f'Startpoint: {source} (input port)\nEndpoint: Y (output port)\n'
                             f'0.0 0.0 {markers.get(input_edge, "^")} {source} (in)\n'
                             f'{value:.9f} {value:.9f} {markers[edge]} dut/Y ({name})\n')
                def reports(output):
                    return path_reports(output, name, source, active, values, (40, 4), directional=directional)
                self.assertTrue(all(r['passed'] for r in reports(text)))
                for bad in (text.replace('Startpoint:', 'Missing:'), text.replace('PATH min rise', 'PATH max rise')):
                    with self.assertRaises(AssertionError):
                        reports(bad)
                self.assertFalse(all(r['passed'] for r in reports(text.replace(f'{value:.9f}', 'nan'))))
                absent = ''.join(f'PATH {mode} {edge} {input_edge}\nNo paths found.\n'
                                 for mode, edge, input_edge in path_queries(directional))
                self.assertFalse(all(r['passed'] for r in reports(absent)))

    def test_simulator_limits_and_producer_abort_classification(self):
        from pathlib import Path
        from unittest.mock import patch
        import tempfile
        import subprocess
        from generators.digital.liberty import run
        from checks.liberty.oracle import Oracle
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sim = run.Simulator(root/'producer', config.contracts(('INV_X1',)), 'tt', 'ngspice')
            oracle = Oracle(root, 'ngspice', 1., 27, 'model', 'tt')
            for error in (subprocess.TimeoutExpired('ngspice', 900), OSError('Cannot start ngspice')):
                with patch.object(subprocess, 'run', side_effect=error) as command:
                    with self.assertRaises(type(error)): sim.execute('deck')
                    self.assertEqual(command.call_args.kwargs['timeout'], 900)
                    with self.assertRaises(type(error)):
                        oracle.capture('INV_X1', ['A'], 'Y', {'A':'0'}, 4, 'A', 'probe')
                    self.assertEqual(command.call_args.kwargs['timeout'], 900)
                with patch.object(subprocess, 'check_output', return_value=b'ngspice-44.2'), \
                     patch.object(run.Simulator, 'measure', side_effect=error), \
                     patch('os.environ', {'ZPDK45_JOBS':'1'}):
                    result = run.generate(root/'regeneration', names=('INV_X1',))
                self.assertEqual(result['status'], 'could not run')
                self.assertIn(str(error), result['reason'])
                self.assertFalse((root/'regeneration/tt.lib').exists())

    def test_version_probe_failures_exit_two(self):
        import contextlib
        import io
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from generators.digital.liberty import run, record
        failures = [
            ('absent', dict(side_effect=FileNotFoundError('Simulator missing')), 'Simulator missing'),
            ('not executable', dict(side_effect=PermissionError('Simulator not executable')), 'Simulator not executable'),
            ('wrong version', dict(return_value=b'ngspice-43\n'), 'Expected pinned ngspice 44.2'),
            ('undecodable output', dict(return_value=b'\xff'), 'codec can\'t decode'),
            ('timeout', dict(side_effect=subprocess.TimeoutExpired('ngspice', 900)), 'timed out'),
        ]
        for label, probe_result, reason in failures:
            with self.subTest(failure=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root/'models/lib').mkdir(parents=True)
                for name in record.MODELS:
                    (root/'models/lib'/name).write_text('unused model fixture')
                published = root/'published'; published.mkdir()
                sentinel = published/'unchanged.lib'; sentinel.write_text('existing library')
                output = io.StringIO()
                with patch.object(run, 'ROOT', root), \
                     patch.object(record, 'input_identities', return_value={}), \
                     patch.object(record, 'publish') as publish, \
                     patch.object(run, 'Simulator') as simulator, \
                     patch.object(run.subprocess, 'check_output', **probe_result) as probe, \
                     patch('sys.argv', ['liberty', '--out', str(published)]), \
                     contextlib.redirect_stdout(output):
                    self.assertEqual(run.main(), 2)
                self.assertEqual(probe.call_args.kwargs['timeout'], 900)
                simulator.assert_not_called()
                publish.assert_not_called()
                self.assertEqual(sentinel.read_text(), 'existing library')
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                self.assertTrue(output.getvalue().startswith('Liberty regeneration could not run: '))
                self.assertIn(reason, output.getvalue())
                self.assertNotIn('Traceback', output.getvalue())
                report = json.loads((root/'build/liberty-regeneration/run.json').read_text())
                self.assertEqual(report['status'], 'could not run')
                self.assertEqual(report['simulations'], 0)

    def test_short_check_wiring_and_sequential_control_reason(self):
        import contextlib
        import io
        from checks import common
        from checks.liberty import check
        data = {c: fixture(corner=c) for c in config.CORNERS}
        texts = {c: writer.emit(entries) for c, entries in data.items()}
        values = {c: writer.read_values(t) for c, t in texts.items()}
        hashes = {c: check.record.digest(t.encode()) for c, t in texts.items()}
        sta_controls = [dict(corner=c, control=name, detected=True) for c in config.CORNERS
                        for name in ('sta_changed_value', 'sta_syntax')]
        sta_controls.extend(dict(corner=c, control=name, detected=True, cell='XOR2_X1', pin='A', condition='!B')
                            for c in config.CORNERS for name in ('sta_flipped_sense', 'sta_non_unate_sense'))
        sequential = check.sequential_timing_groups
        for case in ('complete', 'unrelated sequential error'):
            with self.subTest(case=case), TemporaryDirectory() as directory:
                root = Path(directory)
                unrelated_error = case == 'unrelated sequential error'
                valid_calls, control_calls = [], []
                def sequential_check(lib):
                    try:
                        count = sequential(lib)
                    except ValueError:
                        control_calls.append(lib.args)
                        if unrelated_error:
                            raise ValueError('Unrelated validation failure')
                        raise
                    valid_calls.append(lib.args)
                    return count
                def measurement(out, corner, parsed, key, binary, index):
                    return values[corner][key]
                result = root/'result.json'
                with patch.object(check, 'ROOT', root), \
                     patch.object(common, 'BUILD', root/'checks'), \
                     patch.object(check.sta, 'program'), \
                     patch.object(check.sta, 'evaluate', return_value=dict(
                         version='stub', rows=[], path_rows=[], controls=sta_controls)), \
                     patch.object(check.subprocess, 'check_output', return_value=b'ngspice-44.2'), \
                     patch.object(check, 'measure_key', side_effect=measurement) as measure, \
                     patch.object(check, 'sequential_timing_groups', side_effect=sequential_check), \
                     patch('sys.argv', ['check', '--out', str(result)]), contextlib.redirect_stdout(io.StringIO()):
                    def validate(out):
                        return check.validate_tables(out, texts, data, full=False, hashes=hashes)
                    self.assertEqual(common.main('liberty', validate), int(case != 'complete'))
                receipt = json.loads(result.read_text())
                self.assertEqual(receipt['status'], 'pass' if case == 'complete' else 'fail')
                if unrelated_error:
                    self.assertIn('Undetected controls', receipt['error'])
                    for corner in config.CORNERS:
                        self.assertIn(f'{corner} sequential_arc', receipt['error'])
                    self.assertIn('Unrelated validation failure', (root/'checks/liberty/error.log').read_text())
                self.assertEqual(receipt['counts']['sequential_timing_groups'], 39)
                expected_calls = [parse(texts[c]).args for c in config.CORNERS]
                self.assertEqual(valid_calls, expected_calls)
                self.assertEqual(control_calls, expected_calls)
                controls = json.loads((root/'checks/liberty/controls.json').read_text())
                detected = 30 if unrelated_error else 33
                self.assertEqual(controls['expected'], 33)
                self.assertEqual(len(controls['rows']), 33)
                self.assertEqual(controls['detected'], detected)
                self.assertEqual(receipt['counts']['negative_controls'], detected)
                self.assertEqual([r for r in controls['rows'] if r['control'] == 'sequential_arc'], [
                    dict(corner=c, control='sequential_arc', detected=not unrelated_error)
                    for c in config.CORNERS])
                samples = []
                for corner in config.CORNERS:
                    keys = sorted(call.args[3] for call in measure.call_args_list if call.args[1] == corner)
                    self.assertEqual(keys, check.short_sample_keys(values[corner], check.sample_seed(texts), corner))
                    self.assertEqual(len(keys), 8)
                    self.assertEqual({check.kind(k) for k in keys}, {
                        'delay', 'transition', 'setup', 'hold', 'recovery', 'removal', 'capacitance', 'leakage'})
                    samples.append(tuple(keys))
                self.assertEqual(len(set(samples)), len(config.CORNERS))

    def test_validate_requires_reported_controls_to_match_plan(self):
        import contextlib
        import io
        from checks import common
        from checks.liberty import check
        data = fixture(names=('INV_X1', 'XOR2_X1', 'AOI21_X1'))
        text = writer.emit(data)
        values = writer.read_values(text)
        mutate = check.mutations
        timing_error = 'OpenSTA warning or error evaluating tt'
        planned_target = dict(cell='XOR2_X1', pin='A', condition='!B')
        wrong_targets = dict(cell='INV_X1', pin='B', condition='B')
        sense = 'tt sta_flipped_sense (XOR2_X1.A when !B)'
        cases = (('complete', None, 10, 10),
                 ('missing sense', 'Missing controls (tt sta_non_unate_sense (XOR2_X1.A when !B))', 9, 9),
                 ('undetected sense', f'Undetected controls ({sense})', 10, 9),
                 ('missing mutation', 'Missing controls (tt ten_percent)', 9, 9),
                 ('ineffective conditional arc', 'Undetected controls (tt conditional_arc)', 10, 9),
                 ('cell', f'Wrong control targets ({sense} ran on INV_X1.A when !B)', 10, 10),
                 ('pin', f'Wrong control targets ({sense} ran on XOR2_X1.B when !B)', 10, 10),
                 ('condition', f'Wrong control targets ({sense} ran on XOR2_X1.A when B)', 10, 10),
                 ('timing error', timing_error, 9, 9), ('timing assertion', timing_error, 6, 6))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'tt.json').write_text(json.dumps(data))
            (root/'tt.lib').write_text(text)
            for case, reason, ran, detected in cases:
                with self.subTest(case=case):
                    timing_controls = [dict(corner='tt', control=name, detected=True)
                                       for name in ('sta_changed_value', 'sta_syntax')]
                    target = dict(planned_target)
                    if case in wrong_targets:
                        target[case] = wrong_targets[case]
                    timing_controls.append(dict(corner='tt', control='sta_flipped_sense',
                        detected=case != 'undetected sense', **target))
                    if case not in ('missing sense', 'timing error'):
                        timing_controls.append(dict(corner='tt', control='sta_non_unate_sense',
                            detected=True, **planned_target))
                    timing = dict(version='stub', rows=[], path_rows=[], controls=timing_controls)
                    if case == 'timing error':
                        timing['error'] = timing_error
                    timing_assertion = AssertionError(timing_error) if case == 'timing assertion' else None

                    def make_mutations(source, *, plan):
                        faults = mutate(source, plan=plan)
                        if case == 'missing mutation':
                            del faults['ten_percent']
                        if case == 'ineffective conditional arc':
                            faults['conditional_arc'] = source
                        return faults

                    def validate(out):
                        return check.validate(out, directory=root, corners=('tt',))

                    result = root/'result.json'
                    with patch.object(common, 'BUILD', root/'checks'), \
                         patch.object(check.sta, 'program'), \
                         patch.object(check.sta, 'evaluate', return_value=timing, side_effect=timing_assertion), \
                         patch.object(check.subprocess, 'check_output', return_value=b'ngspice-44.2'), \
                         patch.object(check, 'measure_key', side_effect=lambda *args: values[args[3]]), \
                         patch.object(check, 'mutations', side_effect=make_mutations), \
                         patch('sys.argv', ['check', '--out', str(result)]), contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(common.main('liberty', validate), int(reason is not None))
                    receipt = json.loads(result.read_text())
                    self.assertEqual(receipt['status'], 'pass' if reason is None else 'fail')
                    controls = json.loads((root/'checks/liberty/controls.json').read_text())
                    self.assertEqual(controls['expected'], 10)
                    self.assertEqual(len(controls['rows']), ran)
                    self.assertEqual(controls['detected'], detected)
                    self.assertEqual(receipt['counts']['negative_controls'], detected)
                    if reason is not None:
                        self.assertIn(reason, receipt['error'])
                        if case.startswith('missing'):
                            self.assertIn('Control count mismatch', receipt['error'])
                    if case.startswith('timing'):
                        self.assertEqual(receipt['error'].split(';', 1)[0], timing_error)
                        self.assertIn('Missing controls', (root/'checks/liberty/error.log').read_text())
                    self.assertEqual([r for r in controls['rows'] if r['control'] == 'conditional_arc'], [
                        dict(corner='tt', control='conditional_arc', detected=case != 'ineffective conditional arc')])

    def test_check_timeout_and_start_failure_exit_two(self):
        import contextlib
        import io
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from checks import common
        from checks.liberty import check
        texts = {c: writer.emit(fixture(corner=c)) for c in config.CORNERS}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for c, text in texts.items():
                (root/(c+'.lib')).write_text(text)
                (root/(c+'.json')).write_text(json.dumps(fixture(corner=c)))
            for error in (subprocess.TimeoutExpired('ngspice', 900), OSError('Cannot start ngspice')):
                result = root/'result.json'
                with patch.object(check, 'ROOT', root), patch.object(common, 'BUILD', root/'checks'), \
                     patch.object(check.sta, 'program'), \
                     patch.object(check.subprocess, 'check_output', return_value=b'ngspice-44.2'), \
                     patch.object(check, 'measure_key', side_effect=error), \
                     patch('sys.argv', ['check', '--out', str(result)]), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(common.main('liberty', lambda out: check.validate(out, directory=root)), 2)
                receipt = json.loads(result.read_text())
                self.assertEqual(receipt['status'], 'could not run')
                self.assertIn(str(error), receipt['error'])
